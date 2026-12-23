"""
pyhik.auth
~~~~~~~~~~
Authentication that follows what the device asks for.

Hikvision devices take Basic or Digest authentication, and a device can change
which one it takes: one that took Basic can ask for Digest after a reboot
(#174). The scheme is therefore not decided once at startup. Every 401 says
which schemes the device wants now, and the next attempt uses one of them.

AuthNegotiator holds that decision for one device. It does no I/O, so every
HTTP client that talks to the device can share it: both requests sessions of
a HikCamera today, and an asyncio client later. HikAuth applies it to
requests.

Copyright (c) 2026 John Mihalic <https://github.com/mezz64>
Licensed under the MIT license.
"""

import logging
import re
import threading
from urllib.parse import urlparse

from requests.auth import AuthBase, HTTPBasicAuth, HTTPDigestAuth

_LOGGING = logging.getLogger(__name__)

BASIC = 'basic'
DIGEST = 'digest'

# A scheme name starts the header or follows a comma, and is followed by its
# parameters, a comma or the end. Quoted values are blanked out first: they can
# hold commas and anything else.
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')
_SCHEME = re.compile(r'(?:^|,)\s*(basic|digest)(?=\s|,|$)', re.IGNORECASE)
_NONCE = re.compile(r'(?:^|[\s,])nonce="([^"]*)"')


def challenge_schemes(www_authenticate):
    """The schemes a WWW-Authenticate header offers that pyhik can use.

    requests joins several WWW-Authenticate headers into one, separated by
    commas, so one string can carry more than one challenge.
    """
    unquoted = _QUOTED.sub('""', www_authenticate or '')
    return {scheme.lower() for scheme in _SCHEME.findall(unquoted)}


# Values that are of no use in a log, and that only the device should hand out.
_SECRET_PARAMS = re.compile(r'\b(nonce|opaque|cnonce)\s*=\s*("(?:[^"\\]|\\.)*"|[^,\s]*)',
                            re.IGNORECASE)


def describe_challenge(www_authenticate):
    """A WWW-Authenticate header for a log: everything but its nonces.

    What is left says which schemes the device offers, and with Digest whether
    it calls the nonce that was sent stale, which is what it does after a
    reboot.
    """
    if not www_authenticate:
        return '<no challenge>'
    return _SECRET_PARAMS.sub(r'\1="…"', www_authenticate)


# Hikvision answers a login while the user is locked out after failed logins
# with a 401 whose body is a <userCheck> document:
#   <lockStatus>lock</lockStatus><unlockTime>1795</unlockTime>
# where unlockTime is the seconds left until the lock ends. The tags can carry
# a namespace prefix.
_LOCK_STATUS = re.compile(rb'<(?:\w+:)?lockStatus>\s*(\w+)\s*<', re.IGNORECASE)
_UNLOCK_TIME = re.compile(rb'<(?:\w+:)?unlockTime>\s*(\d+)\s*<', re.IGNORECASE)


def locked_for(body):
    """Seconds left of a lockout that a 401's body reports.

    Returns None if the body does not report a lockout, and 0 if it reports
    one without saying how long it lasts.
    """
    if not body:
        return None
    status = _LOCK_STATUS.search(body)
    if status is None or status.group(1).lower() != b'lock':
        return None
    unlock = _UNLOCK_TIME.search(body)
    return int(unlock.group(1)) if unlock else 0


class AuthNegotiator:
    """Which authentication scheme to use with one device.

    Starts with Basic, which costs no round trip on devices that take it.
    Moves to Digest whenever a 401 offers it, even next to Basic: a device can
    advertise Basic and still refuse it. Moves back to Basic only when the
    device no longer offers Digest. It does no I/O, and is safe to share
    between threads.
    """

    def __init__(self, scheme=BASIC):
        self._scheme = scheme
        self._lock = threading.Lock()

    @property
    def scheme(self):
        """The scheme to send with the next request."""
        return self._scheme

    def on_unauthorized(self, www_authenticate, sent=None):
        """Take note of a 401, and say whether to send the request again.

        `sent` is the scheme the refused request carried, if it carried
        credentials. It can differ from `scheme` when another thread's 401
        changed the scheme while this request was out.

        Returns True if the scheme the device asks for is not the one sent:
        the next attempt uses it. Returns False if Digest was refused, or
        Basic was refused by a device that offers nothing else, or the 401
        offers nothing pyhik can use: then the credentials were refused, and
        sending them again would not help.
        """
        offered = challenge_schemes(www_authenticate)
        if DIGEST in offered:
            scheme = DIGEST
        elif BASIC in offered:
            scheme = BASIC
        else:
            return False
        with self._lock:
            if sent is None:
                sent = self._scheme
            if scheme != self._scheme:
                _LOGGING.debug('The device asks for %s authentication instead of %s.',
                               scheme.capitalize(), self._scheme.capitalize())
                self._scheme = scheme
            return scheme != sent


class HikAuth(AuthBase):
    """requests authentication that follows an AuthNegotiator.

    Sends the negotiator's scheme. When a 401 makes the negotiator change it,
    sends the request again, once, with the new scheme. With Digest, requests'
    own HTTPDigestAuth answers the device's challenges, including a new nonce
    after the device restarted.

    One HikAuth can serve several sessions and threads: HTTPDigestAuth keeps
    its state per thread.
    """

    def __init__(self, username, password, negotiator=None):
        self.negotiator = negotiator if negotiator is not None else AuthNegotiator()
        self._basic = HTTPBasicAuth(username, password)
        self._digest = HTTPDigestAuth(username, password)
        # Per thread, like HTTPDigestAuth's own state: the last nonce the
        # device accepted.
        self._accepted = threading.local()

    def __call__(self, r):
        if self.negotiator.scheme == DIGEST:
            r = self._digest(r)
        else:
            r = self._basic(r)
        r.register_hook('response', self._handle_401)
        return r

    def _handle_401(self, r, **kwargs):
        """Send the request again if the device asks for another scheme."""
        if r.status_code != 401:
            self._remember(r)
            return r
        # Digest's own retry, if there was one, is already done: its first
        # 401 is in the history.
        _log_refusals((*r.history, r))
        if self._nonce_used_up(r):
            return self._new_challenge(
                r, 'the device refused a nonce it took before', **kwargs)
        if (self._basic_refused_silently(r)
                and self.negotiator.on_unauthorized('Digest', sent=BASIC)):
            return self._new_challenge(
                r, 'the device refused Basic and offered nothing else', **kwargs)
        if not self.negotiator.on_unauthorized(r.headers.get('www-authenticate', ''),
                                               sent=_negotiated_scheme(r.request)):
            return r
        if self.negotiator.scheme == DIGEST:
            # Set up this thread's Digest state for the request, then let
            # HTTPDigestAuth answer the challenge in this 401: it sends the
            # request again with the right header and returns that response.
            # Keep the instance: another thread can replace self._digest, and
            # the state set up here belongs to this one.
            digest = self._digest
            digest(r.request.copy())
            retried = digest.handle_401(r, **kwargs)
            if retried is not r:
                _log_refusals((retried,))
                self._remember(retried)
            return retried
        # Consume the 401 so that its connection can be used again.
        r.content  # pylint: disable=pointless-statement
        r.close()
        prep = r.request.copy()
        self._basic(prep)
        retried = r.connection.send(prep, **kwargs)
        retried.history.append(r)
        retried.request = prep
        _log_refusals((retried,))
        return retried

    def _remember(self, r):
        """Note the nonce of a request that the device took."""
        if r.ok and _scheme_sent(r.request) == 'Digest':
            self._accepted.nonce = _nonce_sent(r.request)

    def _nonce_used_up(self, r):
        """Whether a 401 refused a nonce the device took before, and gave no
        new challenge.

        Some devices stop taking a Digest nonce after a few requests, and then
        refuse it with a 401 that has no WWW-Authenticate header, where they
        should call it stale and send a new one. A DS-KV6113-WPE1(C) door
        station (V3.7.0) refused its nonce at the third or fourth request, with
        badAuthorization. HTTPDigestAuth only answers a 401 that has a
        challenge, and keeps the old nonce, so every later request is refused
        until the session is made again.

        A wrong password is never taken, so its refusals never match here.
        """
        if r.headers.get('www-authenticate'):
            return False
        if self.negotiator.scheme != DIGEST or _scheme_sent(r.request) != 'Digest':
            return False
        accepted = getattr(self._accepted, 'nonce', None)
        return accepted is not None and _nonce_sent(r.request) == accepted

    def _basic_refused_silently(self, r):
        """Whether a 401 refused Basic and offered no scheme at all.

        The DS-KV6113-WPE1(C) door station refuses Basic with a 401 that has
        no WWW-Authenticate header. It gives its Digest challenge only to a
        request that has no credentials. Digest is the only other scheme, so
        the session moves to it, once, as it would on a challenge. Also when
        another thread's refusal moved it there while this request was out.
        """
        return (not r.headers.get('www-authenticate')
                and _scheme_sent(r.request) == 'Basic')

    def _new_challenge(self, r, why, **kwargs):
        """Ask for a Digest challenge with a request that has no credentials,
        and send the request again with its answer. Once: the answer is
        returned as it is."""
        self._accepted.nonce = None
        _LOGGING.debug('%s %s: %s, without a challenge. Asking for a new one.',
                       r.request.method, urlparse(r.request.url).path, why)
        # Consume the 401 so that its connection can be used again.
        r.content  # pylint: disable=pointless-statement
        r.close()
        # A new HTTPDigestAuth forgets the used-up nonce, in every thread: a
        # device that ends one nonce early ends the others the same way, and
        # each thread gets a new one on its next 401. Another thread can
        # replace it again while this request is out, so keep the instance.
        digest = self._digest = HTTPDigestAuth(self._digest.username, self._digest.password)
        prep = r.request.copy()
        del prep.headers['Authorization']
        # Sets up this thread's Digest state. With no challenge yet it adds
        # no header, so the request asks the device for one.
        digest(prep)
        challenged = r.connection.send(prep, **kwargs)
        challenged.history.append(r)
        challenged.request = prep
        if challenged.status_code != 401:
            return challenged
        retried = digest.handle_401(challenged, **kwargs)
        if retried is not challenged:
            _log_refusals((retried,))
            self._remember(retried)
        return retried


def _log_refusals(answers):
    """Log each 401 among `answers`, with what was sent and the challenge."""
    for answer in answers:
        if answer.status_code == 401:
            _LOGGING.debug(
                '%s %s got 401 after %s. Challenge: %s',
                answer.request.method, urlparse(answer.request.url).path,
                _scheme_sent(answer.request),
                describe_challenge(answer.headers.get('www-authenticate')))


def _scheme_sent(request):
    """The scheme of the credentials a request carried, for a log."""
    header = request.headers.get('Authorization') or ''
    return header.split(' ', 1)[0] or 'no credentials'


def _negotiated_scheme(request):
    """BASIC or DIGEST, as the request carried, or None if it carried neither.

    A Digest session with no nonce yet sends no credentials at all.
    """
    scheme = _scheme_sent(request).lower()
    return scheme if scheme in (BASIC, DIGEST) else None


def _nonce_sent(request):
    """The Digest nonce a request carried, or None."""
    header = request.headers.get('Authorization') or ''
    found = _NONCE.search(header)
    return found.group(1) if found else None
