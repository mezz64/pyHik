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

from requests.auth import AuthBase, HTTPBasicAuth, HTTPDigestAuth

_LOGGING = logging.getLogger(__name__)

BASIC = 'basic'
DIGEST = 'digest'

# A scheme name starts the header or follows a comma, and is followed by its
# parameters, a comma or the end. Quoted values are blanked out first: they can
# hold commas and anything else.
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')
_SCHEME = re.compile(r'(?:^|,)\s*(basic|digest)(?=\s|,|$)', re.IGNORECASE)


def challenge_schemes(www_authenticate):
    """The schemes a WWW-Authenticate header offers that pyhik can use.

    requests joins several WWW-Authenticate headers into one, separated by
    commas, so one string can carry more than one challenge.
    """
    unquoted = _QUOTED.sub('""', www_authenticate or '')
    return {scheme.lower() for scheme in _SCHEME.findall(unquoted)}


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

    def on_unauthorized(self, www_authenticate):
        """Take note of a 401, and say whether to send the request again.

        Returns True if the scheme changed, and the next attempt uses the new
        one. Returns False if Digest was refused, or Basic was refused by a
        device that offers nothing else, or the 401 offers nothing pyhik can
        use: then the credentials were refused, and sending them again would
        not help.
        """
        offered = challenge_schemes(www_authenticate)
        if DIGEST in offered:
            scheme = DIGEST
        elif BASIC in offered:
            scheme = BASIC
        else:
            return False
        with self._lock:
            if scheme == self._scheme:
                return False
            _LOGGING.debug('The device asks for %s authentication instead of %s.',
                           scheme.capitalize(), self._scheme.capitalize())
            self._scheme = scheme
            return True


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
            return r
        if not self.negotiator.on_unauthorized(r.headers.get('www-authenticate', '')):
            return r
        if self.negotiator.scheme == DIGEST:
            # Set up this thread's Digest state for the request, then let
            # HTTPDigestAuth answer the challenge in this 401: it sends the
            # request again with the right header and returns that response.
            self._digest(r.request.copy())
            return self._digest.handle_401(r, **kwargs)
        # Consume the 401 so that its connection can be used again.
        r.content  # pylint: disable=pointless-statement
        r.close()
        prep = r.request.copy()
        self._basic(prep)
        retried = r.connection.send(prep, **kwargs)
        retried.history.append(r)
        retried.request = prep
        return retried
