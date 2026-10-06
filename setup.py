# Copyright (c) 2016-2026 John Mihalic <https://github.com/mezz64>
# Licensed under the MIT license.

# Used this guide to create module
# http://peterdowns.com/posts/first-time-with-pypi.html

# git tag 0.1 -m "0.1 release"
# git push --tags origin master
#


from pathlib import Path

from setuptools import setup

here = Path(__file__).parent
long_description = (here / 'README.md').read_text(encoding='utf-8')

# Dependencies live in requirements.txt; skip its comments and blank lines.
install_requires = [
    line.split('#')[0].strip()
    for line in (here / 'requirements.txt').read_text(encoding='utf-8').splitlines()
    if line.split('#')[0].strip()
]

setup(
    name='pyHik',
    packages=['pyhik'],
    version='0.5.1',
    description='Python API for Hikvision cameras and NVRs - event streaming, ISAPI access, and device control.',
    long_description=long_description,
    long_description_content_type='text/markdown',
    author='John Mihalic',
    author_email='mezz64@users.noreply.github.com',
    license='MIT',
    url='https://github.com/mezz64/pyhik',
    download_url='https://github.com/mezz64/pyhik/tarball/0.5.0',
    keywords=['hik', 'hikvision', 'event stream', 'events', 'api wrapper', 'homeassistant', 'isapi', 'nvr', 'camera'],
    classifiers=[
        'Development Status :: 4 - Beta',
        'Intended Audience :: Developers',
        'License :: OSI Approved :: MIT License',
        'Programming Language :: Python :: 3',
        'Programming Language :: Python :: 3.10',
        'Programming Language :: Python :: 3.11',
        'Programming Language :: Python :: 3.12',
        'Programming Language :: Python :: 3.13',
    ],
    python_requires='>=3.10',
    install_requires=install_requires,
    extras_require={
        # xmltodict is now always installed; the extra stays so that
        # 'pip install pyHik[isapi]' keeps working.
        'isapi': [],
    },
)
