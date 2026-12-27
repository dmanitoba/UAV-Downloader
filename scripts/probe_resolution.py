#!/usr/bin/env python
# coding: utf-8
"""Print the video resolution (height in pixels) a download of a supported
source URL would really deliver, plus the page title, without downloading it.

Usage: probe_resolution.py <url>

Prints one line of JSON to stdout. Always present:
  resolution  "1080" etc. - the best quality that can actually be completed,
              NOT the best one advertised. For SupJav each mirror's segments
              are sampled first, because FST routinely lists 1080p streams in
              which ~10% of the segments are permanently blank.
              "unknown" - a playable source exists but has no readable height.
              "none"    - the page loaded, but every source on it is dead.
  title       the page's video title, or "" if unavailable - useful for sites
              (e.g. SupJav numeric-ID URLs) where the JAV code isn't in the
              URL itself.
SupJav only, omitted when empty:
  source          which mirror delivers `resolution` (FST, EVS, ST, ...)
  listed          a higher quality that is advertised but cannot be completed
  listed_source   the mirror advertising it
  problem         why it can't be completed
  transient       mirrors that failed in a way that may pass. A caller that
                  caches should re-check these rather than keep the answer.

Exit code is nonzero (with a message on stderr) if the URL is unsupported or
the source couldn't be reached at all. That is never a fact about the video:
do not cache it.
"""

import os as _os, ssl as _ssl
try:
    import certifi as _certifi
    _ca = _certifi.where()
    if _ca and _os.path.exists(_ca):
        _os.environ.setdefault('SSL_CERT_FILE', _ca)
        _os.environ.setdefault('SSL_CERT_DIR', _os.path.dirname(_ca))
        try:
            _ssl.get_default_verify_paths()
        except (UnicodeDecodeError, SystemError):
            _dvp = _ssl.DefaultVerifyPaths(_ca, _os.path.dirname(_ca),
                                           'SSL_CERT_FILE', _ca,
                                           'SSL_CERT_DIR', _os.path.dirname(_ca))
            _ssl.get_default_verify_paths = lambda: _dvp
except Exception:
    pass

import contextlib
import json
import sys

from uav_downloader import sites as M3U8Sites
from uav_downloader.sites.base import _variant_height_bw
from uav_downloader.sites.supjav import (
    NoPlayableSourceError, SiteSupJav, _is_settled_failure)

SiteSupJav.quick_look = True


def _probe_supjav(site):
    found = site.assess_sources()
    result = {'resolution': str(found['height'] or 'unknown')}
    if found['source']:
        result['source'] = found['source']
    elif not found['transient']:
        result['resolution'] = 'none'  # every source was examined and is unusable
    if (found['listed'] or 0) > (found['height'] or 0):
        result.update(listed=str(found['listed']),
                      listed_source=found['listed_source'], problem=found['problem'])
    if found['transient']:
        result['transient'] = found['transient']
    return result


def _probe_generic(site):
    m3u8url = getattr(site, '_m3u8url', None)
    if not m3u8url:
        return {'resolution': 'unknown'}  # direct MP4: no playlist to inspect
    try:
        m3u8obj = site._load_m3u8(m3u8url)
    except Exception:
        if getattr(site, '_direct_url', None):
            return {'resolution': 'unknown'}  # dead HLS, playable direct MP4
        raise
    heights = [h for h, _bw in (_variant_height_bw(p) for p in (m3u8obj.playlists or [])) if h]
    return {'resolution': str(max(heights)) if heights else 'unknown'}


def probe(url):
    """-> (result dict, '') or (None, reason it could not be determined)."""
    # CreateSite's __init__ already calls get_url_infos() internally.
    site = M3U8Sites.CreateSite(url, silence=True)
    if site is None:
        return None, f'unsupported URL: {url}'
    if not site.is_url_vaildate():
        error = getattr(site, '_last_error', None)
        failures = getattr(site, '_source_failures', {})
        if isinstance(error, NoPlayableSourceError) and all(
                _is_settled_failure(exc) for exc in failures.values()):
            return {'resolution': 'none', 'title': error.title}, ''
        return None, f'no playable source found: {url} ({error})'
    try:
        result = (_probe_supjav(site) if hasattr(site, 'assess_sources')
                  else _probe_generic(site))
    except Exception as exc:
        return None, f'failed to inspect source: {exc}'
    result['title'] = getattr(site, '_targetName', None) or ''
    return result, ''


def main():
    if len(sys.argv) != 2:
        print("usage: probe_resolution.py <url>", file=sys.stderr)
        return 2
    # Site code reports progress and errors with print(); callers parse stdout.
    with contextlib.redirect_stdout(sys.stderr):
        result, problem = probe(sys.argv[1])
    if result is None:
        print(problem, file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # Not sys.exit(): that would wait for sample requests nobody needs any more.
    _os._exit(code)
