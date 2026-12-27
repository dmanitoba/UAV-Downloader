#!/usr/bin/env python
# coding: utf-8

import re
import contextlib
import copy
import html
import os
import sqlite3
import subprocess
import time
import concurrent.futures
import base64
import codecs
import json
import ipaddress
import cloudscraper
try:
    from curl_cffi import requests as cffi_requests
    _use_cffi = True
except ImportError:
    _use_cffi = False
import threading as _threading
import concurrent.futures as _futures
from urllib.parse import quote, urlsplit, urljoin, parse_qsl, urlencode
from uav_downloader.sites.base import *
from uav_downloader.sites.base import (
    _get_session, _http_get, _is_valid_ts_segment, _no_window_kwargs,
    _variant_height_bw)
from uav_downloader.sites.missav import _unpack_js_eval
from bs4 import BeautifulSoup
from uav_downloader.i18n import sites as site_i18n
from uav_downloader.core import config


SUPREMEJAV = 'https://lk1.supremejav.com/supjav.php?c={}'
_BLOCKED_MSG = "所有鏡像都被 Cloudflare 阻擋（可能是你的網路/IP 信譽問題，請改用 VPN 或不同網路）"
_DIRECT_RANGE_WORKERS = 4
_DIRECT_RANGE_RETRIES = 4
_DIRECT_RETRY_BASE_DELAY = 1.0

# Local fork addition, not upstream (everything down to _SourceReport, and the
# "source health" section of SiteSupJav). FST hides MPEG-TS behind a 70-byte
# PNG on an image CDN, and that CDN answers roughly one segment in ten with
# HTTP 200 and ONLY the PNG. Those blanks are permanent (a fresh playlist, a
# cache-busting query and no-cache headers all return the same 70 bytes), so
# such a stream can never be completed - but it used to take ~90% of a 3 GB
# download plus every retry round to find that out, after which the job
# silently fell through to a lower-quality mirror.
#
# 60 evenly spaced samples miss an 8%-blank stream about 0.7% of the time;
# _scrape's own guard catches whatever slips past. Only FST wraps its segments
# this way, so elsewhere a few samples are enough to see that the host delivers.
#
# One confirmed blank settles it, so sampling stops there. On segments the CDN
# hasn't cached, blanks answer within 2s while a few real segments hang for
# 20s or more: waiting for every sample took ~50s a video, the first blank ~1s.
# Hence also _SAMPLE_PATIENCE, after which the answers so far have to do.
_SEGMENT_SAMPLES = 8
_SEGMENT_SAMPLES_BY_SOURCE = {'FST': 60}
_SAMPLE_PATIENCE = 5.0
# A probe (quick_look) answers with what it has once these run out, where a
# download would sit out a mirror's full timeouts and retries.
_RESOLVE_PATIENCE = 8.0
_ASSESS_PATIENCE = 10.0
_SILENCE_PATIENCE = 6.0  # ... for a mirror that hasn't even sent its playlist
# Streamtape answers about 60 requests per half minute, then sends everyone
# from this address an "error occured on our side" page for a few seconds. A
# scan of a whole performer reaches that, so a probe asks it as little as it
# can: not at all while another mirror may do (_RARELY_COMPLETE ones never
# have so far, bar a few of FST's lower-quality streams), and for a file's
# height only once.
_STREAMTAPE_PAUSE = 3.0
_RARELY_COMPLETE = {'FST', 'VOE'}
# No harder on a host than a download itself: at 12 at once LUC starts
# answering 403 for a while, which would sabotage the download being checked.
# FST's segments sit on a large image CDN that shows no such limit.
_SAMPLE_WORKERS = 4
_SAMPLE_WORKERS_BY_SOURCE = {'FST': 60}
_SAMPLE_BYTES = 2048
_SOURCE_RETRY_DELAY = 1.0
_SOURCE_LABELS = {'ST': 'Streamtape'}
_IMAGE_MAGIC = (b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'GIF8', b'RIFF')


class NoPlayableSourceError(Exception):
    """The video page loaded, but none of its mirrors yielded a media URL."""

    def __init__(self, message, title=''):
        super().__init__(message)
        self.title = title


# Set by _transform_segment, read by _scrape on the same worker thread.
_blank_seen = _threading.local()


class SourceUnusableError(Exception):
    """This mirror can never produce a complete file, however often retried."""


def _is_empty_wrapper(data):
    """A complete small image with no MPEG-TS behind it: a blank segment.

    Deliberately not "anything short that isn't TS" - a brief HTML or JSON
    error page served with HTTP 200 is a passing condition, not a blank.
    """
    return (len(data) <= _SAMPLE_BYTES and data.startswith(_IMAGE_MAGIC)
            and not _strip_fake_header(data))


class _SourceReport:
    """What one HLS mirror would actually deliver, judged without downloading it."""

    __slots__ = ('height', 'sampled', 'blank', 'failed', 'silent', 'fragmented')

    def __init__(self, height=None, sampled=0, blank=0, failed=0, silent=0,
                 fragmented=False):
        self.height = height
        self.sampled = sampled
        self.blank = blank
        self.failed = failed    # answered with an error
        self.silent = silent    # no answer yet when patience ran out
        self.fragmented = fragmented

    @property
    def problem(self):
        """Why this source cannot be completed, or '' if it looks usable.

        Wording matters: classify_download_problem() greps error text, so this
        avoids words it keys on ("blocked", "not found", "connection", ...).
        """
        if self.fragmented:
            return 'uses fragmented MP4, which this downloader cannot assemble'
        if self.blank:
            return 'is incomplete (some of its segments are blank)'
        return ''

    @property
    def unreachable(self):
        """Can't be fetched whole at the moment, for a reason that may pass.

        Silence only counts in bulk: a cold CDN leaves a few samples hanging,
        and a slow host its last _SAMPLE_WORKERS. Errors are judged more
        strictly, because one FST host answers HTTP 502 for the same half of a
        video's segments every time.
        """
        good = self.sampled - self.failed - self.silent
        return self.sampled > 0 and (
            not good or self.failed * 5 > self.sampled
            or self.silent > good + _SAMPLE_WORKERS)


def _is_settled_failure(exc):
    """True when asking again soon cannot plausibly give a different answer.

    Everything else (timeouts, 429/5xx, resets, challenges) is transient, and
    callers must not present its absence as a fact about the video.
    """
    if isinstance(exc, (ValueError, SourceUnusableError)):
        return True  # unsafe/malformed provider data, not a network condition
    return bool(re.search(
        r'HTTP (?:404|410)\b|Could not resolve host|certificate', str(exc)))


def _media_height(source, referer=None):
    """Real video height of a local file or direct MP4 URL, or None.

    Reads only the container header. ffmpeg rather than ffprobe because it is
    the one binary this project already guarantees (locate_ffmpeg).
    """
    ffmpeg = locate_ffmpeg()
    if not ffmpeg:
        return None
    command = [ffmpeg, '-hide_banner', '-nostdin']
    if referer is not None:
        # ffmpeg does its own networking, so it would silently bypass a
        # configured proxy. Not knowing the height is better than that.
        if any(config.proxy_request_kwargs().get('proxies', {}).values()):
            return None
        command += ['-protocol_whitelist', 'https,tls,tcp',
                    '-rw_timeout', '15000000',
                    '-headers', f'Referer: {referer}\r\n']
    try:
        result = subprocess.run(
            command + ['-i', source], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=30, **_no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(
        r'Stream #.*?Video:.*?\b\d{2,5}x(\d{2,5})\b',
        result.stderr.decode('utf-8', errors='replace'))
    return int(match.group(1)) if match else None


def _mp4_header_height(data):
    """Video height from the first bytes of an MP4 that starts with its index."""
    at = data.find(b'tkhd')
    while at >= 0:
        # 16.16 fixed point; the 64-bit form of the box is 12 bytes longer.
        start = at + (96 if data[at + 4:at + 5] == b'\x01' else 84)
        height = int.from_bytes(data[start:start + 2], 'big')
        if height:  # zero for audio tracks
            return height
        at = data.find(b'tkhd', at + 4)
    return None


def _direct_height(url, referer):
    """Height of a direct MP4: one small request, or ffmpeg's slower look
    (3-4s remotely) for a file whose index isn't at the front."""
    with _get_session().get(
            url, headers={'Referer': referer, 'Range': 'bytes=0-4095'},
            timeout=10, stream=True, **config.proxy_request_kwargs()) as response:
        if response.status_code not in (200, 206):
            raise RuntimeError(f'ST returned HTTP {response.status_code}')
        if 'text/html' in (response.headers.get('content-type') or ''):
            raise RuntimeError('Streamtape is temporarily unavailable')
        height = _mp4_header_height(next(response.iter_content(4096), b''))
    return height or _media_height(url, referer)


def _direct_height_store(link, height=None):
    """Recall (or, given one, record) the height of the file behind a SupJav
    Streamtape link. The file never changes; its absence is never recorded."""
    try:
        path = os.path.join(
            os.path.dirname(config.queue_csv_path()), 'streamtape_heights.db')
        with contextlib.closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS heights '
                       '(link TEXT PRIMARY KEY, height INTEGER NOT NULL)')
            if height:
                db.execute('INSERT OR REPLACE INTO heights VALUES (?, ?)', (link, height))
                return height
            row = db.execute('SELECT height FROM heights WHERE link = ?', (link,)).fetchone()
            return row[0] if row else None
    except (OSError, sqlite3.Error):
        return None  # only costs a request


_browser_scraper = None
_browser_scraper_lock = _threading.Lock()

def _make_scraper():
    """Fresh scraper: curl_cffi (Cloudflare-capable) if available, else cloudscraper."""
    if _use_cffi:
        return cffi_requests.Session(impersonate='chrome')
    return cloudscraper.create_scraper(browser=request_headers, delay=10)


def _extract_tv_link(html_text):
    soup = BeautifulSoup(html_text, 'html.parser')
    for a in soup.select('a[data-link]'):
        if a.get_text(strip=True) == 'TV':
            return a.get('data-link', '')
    return None


def _extract_m3u8(body):
    body = body.replace('\\/', '/')
    m = re.search(r'urlPlay[\s=:\'"]+(?P<u>https?://[^\s\'"\\]+\.m3u8[^\s\'"\\]*)', body)
    if m:
        return m.group('u')
    m = re.search(r'https?://[^\s\'"\\]+\.m3u8[^\s\'"\\]*', body)
    return m.group(0) if m else None


def _extract_title(soup):
    h1 = soup.find('h1')
    return h1.get_text(strip=True) if h1 else (soup.title.get_text(strip=True) if soup.title else '')


def _strip_fake_header(data):
    """SupJav segments are MPEG-TS hidden behind a fake PNG header. Return the stream
    from the first valid MPEG-TS sync (0x47 on a 188-byte stride). Plain TS is returned unchanged."""
    if data[:1] == b'\x47':
        return data
    limit = min(len(data) - 188 * 4 - 1, 8000)
    i = 0
    while 0 <= i <= limit:
        j = data.find(b'\x47', i)
        if j < 0 or j > limit:
            break
        if all(data[j + 188 * n] == 0x47 for n in range(5)):
            return data[j:]
        i = j + 1
    return b''


def _server_links(html_text):
    """Return {SERVER_NAME: data_link} for every .btn-server anchor on a SupJav
    video page, including EVS, VAS and LUC added in 2026."""
    soup = BeautifulSoup(html_text, 'html.parser')
    out = {}
    for a in soup.select('a.btn-server[data-link]'):
        name = a.get_text(strip=True).upper()
        link = a.get('data-link', '')
        if name and link and name not in out:
            out[name] = link
    return out


def _streamtape_direct_url(html_text):
    """Extract the direct progressive-MP4 URL from a Streamtape embed page.
    Streamtape overwrites #robotlink via JS:  'PREFIX' + ('SUFFIX').substring(a)[.substring(b)]
    — the static div text is a decoy; only the JS-computed value carries the live token."""
    m = re.search(
        r"getElementById\(\s*['\"]robotlink['\"]\s*\)\.innerHTML\s*=\s*"
        r"['\"]([^'\"]*)['\"]\s*\+\s*(?:['\"]{2}\s*\+\s*)?"
        r"\(\s*['\"]([^'\"]*)['\"]\s*\)((?:\.substring\(\s*\d+\s*\))+)",
        html_text)
    if not m:
        return None
    prefix, suffix, subs = m.group(1), m.group(2), m.group(3)
    s = suffix
    for off in re.findall(r'substring\(\s*(\d+)\s*\)', subs):
        s = s[int(off):]
    link = (prefix + s).lstrip('/')
    if 'get_video' not in link:
        return None
    return 'https://' + link


def _extract_packed_m3u8(html_text):
    """Read FST/EVS/LUC packed player data without executing remote JavaScript."""
    for script in re.findall(r'<script[^>]*>(.*?)</script>', html_text, re.DOTALL):
        if 'eval(function' not in script or 'm3u8' not in script:
            continue
        unpacked = _unpack_js_eval(script)
        if not unpacked:
            continue
        match = re.search(
            r"https?://[^'\"\\;\s]+\.m3u8[^'\"\\;\s]*",
            unpacked,
        )
        if match:
            return match.group(0)
    return None


def _public_https_url(value):
    """Reject credentials and explicit local destinations in provider data.

    This is a URL-level guard; it does not replace a deployment's DNS/network
    policy. Provider CDN names can change without an application update.
    """
    if not isinstance(value, str):
        return None
    value = html.unescape(value.replace('\\/', '/')).strip()
    try:
        parts = urlsplit(value)
        hostname = (parts.hostname or '').lower().rstrip('.')
        hostname = hostname.encode('idna').decode('ascii')
        parts.port  # Reject malformed ports before handing the URL to HTTP.
        if (parts.scheme != 'https' or not hostname
                or parts.username is not None or parts.password is not None
                or '\\' in parts.netloc or '%' in hostname):
            return None
        if hostname == 'localhost' or hostname.endswith(('.localhost', '.local', '.internal')):
            return None
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            if '.' not in hostname or all(
                    re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]+)', label)
                    for label in hostname.split('.')):
                return None
        else:
            if not address.is_global or address.is_multicast:
                return None
        return value
    except (ValueError, UnicodeError):
        return None


def _valid_hls_url(value):
    value = _public_https_url(value)
    return value if value and urlsplit(value).path.lower().endswith('.m3u8') else None


def _extract_fc2stream_links(html_text, embed_url):
    """Read FST's static links map in the order selected by its player.

    The first source is often a relative high-quality URL; looking only for an
    absolute .m3u8 silently picks a lower-quality mirror. A declared HLS source
    may also use .txt or no extension. Only JSON data and the known links.hlsN
    OR expression are understood here: remote JavaScript is never executed.
    """
    if not _public_https_url(embed_url):
        return None
    for script in re.findall(r'<script\b[^>]*>(.*?)</script\s*>', html_text,
                             re.DOTALL | re.IGNORECASE):
        if 'eval(function' in script:
            try:
                script = _unpack_js_eval(script)
            except (ValueError, IndexError, OverflowError):
                continue
        if not script:
            continue
        for assignment in re.finditer(r'\b(?:var|let|const)\s+links\s*=\s*', script):
            try:
                links, end = json.JSONDecoder().raw_decode(script, assignment.end())
            except (ValueError, RecursionError):
                continue
            if not isinstance(links, dict):
                continue
            # Require a literal first source, and use its OR-chain rather than
            # dictionary insertion order or a hardcoded quality assumption.
            for source in re.finditer(
                    r'''(?:\bsources|["']sources["'])\s*:\s*\[\s*\{([^{}]*)\}''',
                    script[end:]):
                fields = source.group(1)
                selection = re.search(
                    r'''(?:^|,)\s*(?:file|["']file["'])\s*:\s*'''
                    r'(links\.hls[234](?:\s*\|\|\s*links\.hls[234])*)\s*(?=,|$)',
                    fields)
                if not selection:
                    continue
                hls_type = re.search(
                    r'''(?:^|,)\s*(?:type|["']type["'])\s*:\s*["']hls["']\s*(?=,|$)''',
                    fields, re.IGNORECASE)
                for key in re.findall(r'links\.(hls[234])', selection.group(1)):
                    value = links.get(key)
                    if not isinstance(value, str) or not value.strip():
                        continue
                    try:
                        value = urljoin(embed_url, html.unescape(value.replace('\\/', '/')).strip())
                    except ValueError:
                        continue
                    value = _public_https_url(value) if hls_type else _valid_hls_url(value)
                    if value:
                        return value
    return None


def _fetch_embed(scraper, url, referer):
    """Validate each HTTP redirect before fetching it; cap provider hops."""
    for _ in range(6):
        if not _public_https_url(url):
            raise ValueError('Unsafe playback source URL')
        response = scraper.get(
            url, headers={'Referer': referer}, timeout=25,
            allow_redirects=False, **config.proxy_request_kwargs())
        if not _public_https_url(str(response.url)):
            raise ValueError('Unsafe playback source response URL')
        if response.status_code not in (301, 302, 303, 307, 308):
            return response
        location = response.headers.get('Location') or response.headers.get('location')
        if not location:
            return response
        referer = str(response.url)
        url = urljoin(referer, location)
        close = getattr(response, 'close', None)
        if callable(close):
            close()
    raise ValueError('Too many playback source redirects')


def _extract_voe_m3u8(html_text):
    """Decode VOE's JSON player config; ignore the deliberately unrelated source.

    The provider's loader performs ROT13, removes noise pairs, Base64-decodes,
    subtracts three, reverses, then decodes JSON. No remote code is evaluated.
    """
    soup = BeautifulSoup(html_text, 'html.parser')
    for script in soup.select('script[type="application/json"]'):
        try:
            payload = json.loads(script.get_text())
            if not isinstance(payload, list) or not payload or not isinstance(payload[0], str):
                continue
            encoded = codecs.decode(payload[0], 'rot13')
            for noise in ('@$', '^^', '~@', '%?', '*~', '!!', '#&', '_'):
                encoded = encoded.replace(noise, '')
            shifted = base64.b64decode(encoded, validate=True).decode('ascii')
            reversed_payload = ''.join(chr(ord(char) - 3) for char in shifted)[::-1]
            data = json.loads(base64.b64decode(reversed_payload, validate=True))
            if isinstance(data, dict):
                result = _valid_hls_url(data.get('source'))
                if result:
                    return result
        except (ValueError, TypeError, UnicodeError):
            continue
    return None


def _content_range(value):
    match = re.fullmatch(r'bytes\s+(\d+)-(\d+)/(\d+)', str(value or '').strip(), re.I)
    if not match:
        return None
    start, end, total = (int(part) for part in match.groups())
    if start > end or end >= total:
        return None
    return start, end, total


def _split_byte_ranges(total, workers=_DIRECT_RANGE_WORKERS):
    workers = min(max(1, int(workers)), total)
    chunk, remainder = divmod(total, workers)
    ranges = []
    start = 0
    for index in range(workers):
        size = chunk + (1 if index < remainder else 0)
        end = start + size - 1
        ranges.append((start, end))
        start = end + 1
    return ranges


def _parse_videos(soup):
    videos = []
    seen = set()
    for post in soup.select('div.post'):
        a = post.select_one('a[href*=".html"]')
        if not a:
            continue
        video_url = a['href']
        if video_url in seen:
            continue
        seen.add(video_url)
        title = html.unescape(a.get('title') or a.get_text(strip=True))
        img = post.find('img')
        thumbnail = (img.get('data-original') or img.get('data-src') or '') if img else ''
        if img and not thumbnail:
            src = img.get('src') or ''
            if not src.startswith('data:'):
                thumbnail = src
        meta = post.select_one('div.meta')
        date_match = re.search(
            r'(?<!\d)(20\d{2}/\d{1,2}/\d{1,2})(?!\d)',
            meta.get_text(' ', strip=True) if meta else '',
        )
        videos.append({
            'url': video_url,
            'title': title,
            'thumbnail': thumbnail,
            'duration': '',
            'date': date_match.group(1) if date_match else '',
        })
    return videos


class SiteSupJav(M3U8Crawler):
    playlist_auth_params = ('t', 's')
    website_pattern = r'https://supjav\.com/(?:(?:zh|ja)/)?\d+\.html$'
    website_dirname_pattern = r'https://supjav\.com/(?:(?:zh|ja)/)?(\d+)\.html$'
    direct_site_name = 'SupJav'
    direct_default_referer = 'https://supjav.com/'

    def _transform_segment(self, data):
        stripped = _strip_fake_header(data)
        if not stripped and _is_empty_wrapper(data):
            _blank_seen.hit = True
        return stripped

    _direct_url = None
    _direct_referer = None
    quick_look = False  # local: True when only assess_sources() will be used
    _streamtape_link = ''  # set by a quick look, which leaves ST for last

    def _resolve_server(self, scraper, name, link):
        response = _fetch_embed(
            scraper, SUPREMEJAV.format(quote(link[::-1], safe='')),
            'https://supjav.com/')
        if response.status_code != 200:
            raise RuntimeError(f'{name} returned HTTP {response.status_code}')
        if name == 'VOE':
            # VOE sends a small literal JS redirect page before its player page.
            # Follow only this known redirect shape, with a bounded hop count.
            for _ in range(2):
                if _extract_voe_m3u8(response.text):
                    break
                match = re.search(r"window\.location\.href\s*=\s*['\"](https://[^'\"]+)['\"]", response.text)
                if not match:
                    break
                redirect = match.group(1)
                parts = urlsplit(redirect)
                if not _public_https_url(redirect) or not re.fullmatch(r'/e/[A-Za-z0-9]+/?', parts.path):
                    break
                response = _fetch_embed(scraper, redirect, str(response.url))
                if response.status_code != 200:
                    raise RuntimeError(f'VOE returned HTTP {response.status_code}')
        embed_url = str(response.url)
        parts = urlsplit(embed_url)
        origin = f'{parts.scheme}://{parts.netloc}'
        source_headers = {'Referer': embed_url, 'Origin': origin}
        if name == 'ST':
            media_url = _public_https_url(_streamtape_direct_url(response.text))
            if not media_url and 'try reloading' in response.text:
                # "Ooops.. an error occured on our side", served as HTTP 200.
                # It passes within seconds; a deleted video says so instead.
                raise RuntimeError('Streamtape is temporarily unavailable')
            return media_url, source_headers
        if name == 'VAS':
            filecode = parts.path.rstrip('/').rsplit('/', 1)[-1]
            if not re.fullmatch(r'[A-Za-z0-9]+', filecode) or '/api/stream' not in response.text:
                return None, source_headers
            query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if k != 'filecode'])
            api_url = origin + '/api/stream' + ('?' + query if query else '')
            api_response = scraper.post(
                api_url, headers=source_headers,
                json={'filecode': filecode, 'device': 'web', 'codecs': []},
                timeout=25, allow_redirects=False, **config.proxy_request_kwargs(),
            )
            if api_response.status_code != 200:
                raise RuntimeError(f'VAS returned HTTP {api_response.status_code}')
            data = json.loads(api_response.text)
            return _valid_hls_url(data.get('streaming_url') if isinstance(data, dict) else None), source_headers
        if name == 'VOE':
            return _extract_voe_m3u8(response.text), source_headers
        if name == 'TV':
            return _valid_hls_url(_extract_m3u8(response.text)), {'Referer': 'https://supjav.com/'}
        if name == 'FST':
            media_url = _extract_fc2stream_links(response.text, embed_url)
            if media_url:
                return media_url, source_headers
        return _valid_hls_url(_extract_packed_m3u8(response.text)), source_headers

    def _probe_source_height(self, scraper, media_url, source_headers):
        """Best-effort tallest variant height from one resolved mirror's own
        master m3u8 - used only to rank mirrors in get_url_infos (same
        technique probe_resolution.py uses on whichever source is already
        chosen). Returns None, never raises, on any failure - including a
        mirror whose playlist is single-quality and so has no
        #EXT-X-STREAM-INF variants to read a height from."""
        # Second attempt on a transport error only: losing this ranks a 1080p
        # mirror below a 720p one, which then wins the download.
        for attempt in range(2):
            try:
                response = scraper.get(
                    media_url, headers=source_headers, timeout=15,
                    **config.proxy_request_kwargs())
                if response.status_code != 200 or '#EXTM3U' not in (response.text or ''):
                    return None
                m3u8obj = m3u8.loads(response.text, uri=media_url)
                heights = [h for h, _bw in (_variant_height_bw(p) for p in (m3u8obj.playlists or [])) if h]
                return max(heights) if heights else None
            except Exception as exc:
                if attempt or _is_settled_failure(exc):
                    return None
                time.sleep(_SOURCE_RETRY_DELAY)
        return None

    def get_url_infos(self):
        self._direct_url = None
        self._direct_referer = None
        self._hls_sources = []
        self._source_failures = {}
        with _make_scraper() as scraper:
            def _validate(resp):
                return 'data-link' in resp.text
            htmlfile, host, reason = fetch_with_mirrors(scraper, self._url, 'supjav', _validate, timeout=30)
            if reason == 'blocked':
                raise MirrorsBlockedError(_BLOCKED_MSG)
            if reason != 'ok':
                raise Exception(f"頁面解析失敗（版面改版或影片不存在）: {self._url}")

            soup = BeautifulSoup(htmlfile.text, 'html.parser')
            servers = _server_links(htmlfile.text)
            if not servers:
                raise Exception("此影片沒有可用的伺服器來源（版面改版？）")

            def resolve(name):
                """-> (media_url, headers, None) or (None, None, error)."""
                try:
                    try:
                        return (*self._resolve_server(scraper, name, servers[name]), None)
                    except Exception as exc:
                        # One retry: dropping a mirror over a single bad
                        # response quietly costs the best quality available.
                        # (A refused connection is refused again a second later.)
                        if (isinstance(exc, MirrorsBlockedError) or _is_settled_failure(exc)
                                or 'Could not connect to server' in str(exc)):
                            raise
                        time.sleep(_SOURCE_RETRY_DELAY)
                        return (*self._resolve_server(scraper, name, servers[name]), None)
                except Exception as exc:
                    return None, None, exc

            # Keep independent providers as alternatives: a dead embed/CDN must
            # not suppress the new providers present on the same video page.
            # Local: resolved side by side (they were serial, 3-4s a page), but
            # still collected in this fixed priority order.
            names = [name for name in ('EVS', 'FST', 'VAS', 'LUC', 'VOE', 'TV', 'ST')
                     if name in servers]
            if self.quick_look and 'ST' in servers:
                names.remove('ST')
                self._streamtape_link = servers['ST']
            pool = _futures.ThreadPoolExecutor(max_workers=max(1, len(names)))
            resolving = [pool.submit(resolve, name) for name in names]
            _futures.wait(resolving, timeout=_RESOLVE_PATIENCE if self.quick_look else None)
            pool.shutdown(wait=False, cancel_futures=True)
            for name, future in zip(names, resolving):
                media_url, source_headers, error = (
                    future.result() if future.done()
                    else (None, None, TimeoutError('no answer yet')))
                if error is not None:
                    self._source_failures[name] = error
                elif not media_url:
                    continue
                elif name == 'ST':
                    self._direct_url = media_url
                    self._direct_referer = source_headers['Referer']
                elif not any(url == media_url for _, url, _ in self._hls_sources):
                    self._hls_sources.append((name, media_url, source_headers))
            if not self._direct_url and not self._hls_sources and not self._streamtape_link:
                raise NoPlayableSourceError(
                    "此影片目前無可用下載來源（頁面來源 " + ', '.join(servers) +
                    "；來源失效、存取受限或播放器改版）", _extract_title(soup))

            # SupJav's mirrors are independent encodes, not just redundant
            # hosts for the same stream - one mirror topping out at 720p
            # while another has 1080p for the same scene happens in
            # practice. The loop above keeps every mirror that resolves, in
            # a fixed priority order that has nothing to do with quality, so
            # without this, _hls_sources[0] below would just be whichever
            # mirror happens to come first AND resolve - regardless of what
            # height it actually serves. Rank by each mirror's own tallest
            # variant so the best-quality one is tried first; a mirror whose
            # height can't be determined (single-quality stream, probe
            # failed) sorts after every mirror with a known height but keeps
            # its relative position among other unknowns, so behavior is
            # unchanged when no mirror's quality can be determined at all.
            #
            # Probed concurrently: these are independent hosts, so the
            # probes have no reason to wait on each other, and done serially
            # a page with six resolvable mirrors could add six 15s timeouts
            # (a minute and a half) before the download even starts. Ranking
            # still consumes the results in the original mirror order, so a
            # tie between two equal-height mirrors resolves the same way it
            # would have serially - the concurrency is not observable in the
            # outcome, only in how long it takes.
            #
            # A quick look judges every source anyway, so it skips this.
            if len(self._hls_sources) > 1 and not self.quick_look:
                with _futures.ThreadPoolExecutor(
                        max_workers=min(len(self._hls_sources), 6)) as probe_pool:
                    heights = list(probe_pool.map(
                        lambda source: self._probe_source_height(
                            scraper, source[1], source[2]),
                        self._hls_sources))
                ranked = [
                    (name, url, src_headers, height)
                    for (name, url, src_headers), height
                    in zip(self._hls_sources, heights)
                ]
                ranked.sort(key=lambda item: (item[3] is None, -(item[3] or 0)))
                self._hls_sources = [(name, url, src_headers) for name, url, src_headers, _height in ranked]

        title = _extract_title(soup)
        self._targetName = html.unescape(title)
        self._imageUrl = None
        self._m3u8url = self._hls_sources[0][1] if self._hls_sources else None
        self._extra_headers = self._hls_sources[0][2] if self._hls_sources else {'Referer': 'https://supjav.com/'}

    def is_url_vaildate(self):
        # The base gate is `True if self._m3u8url` — but a Streamtape source resolves to
        # a direct MP4 (_direct_url) with no m3u8. Without this override the caller would
        # treat the URL as invalid and silently skip it (and __init__ would not sanitize
        # the target filename).
        return bool(self._m3u8url or getattr(self, '_direct_url', None)
                    or self._streamtape_link)

    # ---- source health (local fork addition, see _SEGMENT_SAMPLES) ----

    _blank_segment = None      # index of a confirmed blank, once one is seen
    _hls_source_name = ''
    _report = None             # this source's report, while still being filled in
    _range_ignored = False
    delivery_note = ''         # e.g. "720p from Streamtape ⚠ 1080p on FST is ..."

    def _inspect_source(self):
        """Judge the current HLS source (self._m3u8url) without downloading it.

        Follows the same variant selection as _create_m3u8, so the report is
        about the stream a download would really use. Raises whatever the
        playlist requests raise.
        """
        self._range_ignored = False
        playlist = self._load_m3u8(self._m3u8url)
        base = self._playlist_base(playlist, self._m3u8url)
        report = self._report = _SourceReport()  # the height shows before the verdict
        if playlist.playlists:
            best = select_variant(
                playlist.playlists, getattr(self, '_resolution_pref', 'highest'))
            if best:
                report.height = _variant_height_bw(best)[0]
                playlist, base = self._getm3u8PlayList(best.uri, base)
        if getattr(playlist, 'segment_map', None):
            report.fragmented = True
            return report

        segments = playlist.segments or []
        wanted = _SEGMENT_SAMPLES_BY_SOURCE.get(self._hls_source_name, _SEGMENT_SAMPLES)
        step = max(1.0, len(segments) / wanted)
        picks = [segments[int(i * step)] for i in range(min(len(segments), wanted))]
        if not picks:
            return report

        def sample(segment):
            # A host that ignores Range sends whole segments, so stop at the
            # few already in flight.
            if settled.is_set() or self._cancel_job or self._range_ignored:
                return None
            asked.append(segment)
            encrypted = segment.key is not None and segment.key.method != 'NONE'
            url = urljoin(base, segment.uri)
            # A blank is only believed when it is blank twice running: one
            # odd answer must not condemn a good stream.
            verdict = self._segment_is_blank(url, encrypted)
            return self._segment_is_blank(url, encrypted) if verdict else verdict

        settled = _threading.Event()
        asked = []
        workers = _SAMPLE_WORKERS_BY_SOURCE.get(self._hls_source_name, _SAMPLE_WORKERS)
        pool = _futures.ThreadPoolExecutor(max_workers=min(workers, len(picks)))
        verdicts = []
        try:
            # Interleaved, so running out of patience still leaves answers
            # from the whole length of the video.
            futures = [pool.submit(sample, segment)
                       for offset in range(4) for segment in picks[offset::4]]
            for future in _futures.as_completed(futures, timeout=_SAMPLE_PATIENCE):
                verdicts.append(future.result())
                if verdicts[-1]:
                    break
        except _futures.TimeoutError:
            pass
        finally:
            settled.set()
            # Never wait for the stragglers; they time out on their own.
            pool.shutdown(wait=False, cancel_futures=True)
        report.blank = verdicts.count(True)
        if self._range_ignored or report.blank:
            report.sampled = len(verdicts) - verdicts.count(None)
            return report
        # Out of those actually asked: a slow host that answers everything it
        # gets round to is slow, not unreachable.
        report.sampled = len(asked)
        report.failed = verdicts.count(None)
        report.silent = max(0, report.sampled - len(verdicts))
        return report

    def _segment_is_blank(self, url, encrypted):
        """True = blank, False = has data, None = no usable answer."""
        try:
            response = _http_get(
                url, {**self._m3u8_headers(), 'Range': f'bytes=0-{_SAMPLE_BYTES - 1}'},
                timeout=_SAMPLE_PATIENCE)
            body = response.content or b''
            if response.status_code not in (200, 206):
                return None
            span = _content_range(response.headers.get('content-range'))
            if span is None and len(body) > _SAMPLE_BYTES:
                self._range_ignored = True
            if (span[2] if span else len(body)) > _SAMPLE_BYTES:
                return False
        except Exception:
            return None
        # The whole object arrived, so it can be judged outright. Ciphertext
        # cannot be unwrapped here; only "too short to hold a packet" counts.
        if _is_empty_wrapper(body) or (encrypted and 0 < len(body) < 188):
            return True
        if encrypted or _is_valid_ts_segment(_strip_fake_header(body)):
            return False
        return None

    def assess_sources(self):
        """What start_download() would deliver, without downloading anything.

        `listed` is the best quality a mirror advertises; `height` is the best
        one that can really be completed, in the order a download tries them.
        `problem` says what is wrong with the listed one.
        `transient` names mirrors that failed in a way that may pass, so the
        caller knows the answer could still improve.

        Mirrors are judged side by side, and the answer is given as soon as
        nothing still running could change it, or after _ASSESS_PATIENCE.
        """
        result = {'height': None, 'source': '', 'listed': None,
                  'listed_source': '', 'problem': '', 'transient': []}
        for name, exc in getattr(self, '_source_failures', {}).items():
            if not _is_settled_failure(exc):
                result['transient'].append(name)

        def inspect(view):
            """-> (usable, problem, whether the problem may pass)."""
            for attempt in range(2):
                try:
                    report = view._inspect_source()
                except Exception as exc:
                    if _is_settled_failure(exc) or view._is_taken_down(view._m3u8url):
                        return False, 'it is gone', False
                    if not attempt:
                        time.sleep(_SOURCE_RETRY_DELAY)
                    continue
                if report.problem:
                    return False, report.problem, False
                if report.unreachable:
                    return False, 'part of it could not be fetched just now', True
                return True, '', False
            return False, 'it could not be reached just now', True

        def height(view):
            return (view._report.height if view._report else None) or 0

        started = time.monotonic()
        deadline = started + _ASSESS_PATIENCE

        def patience():
            silent = not any(height(view) for view, future in views if future in waiting)
            until = min(deadline, started + _SILENCE_PATIENCE) if silent else deadline
            return max(0, until - time.monotonic())

        pool = _futures.ThreadPoolExecutor(max_workers=len(self._hls_sources) + 1)
        try:
            streamtape = None
            if all(name in _RARELY_COMPLETE for name, _url, _headers in self._hls_sources):
                streamtape = pool.submit(self._assess_streamtape, deadline)
            views = []
            for source in self._hls_sources:
                view = copy.copy(self)  # its own current source and report
                view._hls_source_name, view._m3u8url, view._extra_headers = source
                view._report = None
                views.append((view, pool.submit(inspect, view)))

            best = None
            waiting = {future for _view, future in views}
            while waiting:
                finished, waiting = _futures.wait(
                    waiting, timeout=patience(),
                    return_when=_futures.FIRST_COMPLETED)
                # max() keeps the first of equals: the one a download would use.
                best = max((view for view, future in views
                            if future.done() and future.result()[0]),
                           key=height, default=None)
                if not (finished or patience()) or best and all(
                        (height(view) or 1080) <= height(best)
                        for view, future in views if future in waiting):
                    break
            for view, future in views:
                usable, problem, may_pass = (
                    future.result() if future not in waiting
                    else (False, 'it did not answer in time', True))
                if usable or best and (height(view) or 1080) <= height(best):
                    continue
                if may_pass:
                    result['transient'].append(view._hls_source_name)
                if height(view) > (result['listed'] or 0):
                    result.update(listed=height(view), problem=problem,
                                  listed_source=view._hls_source_name)
            if best:
                result.update(height=height(best) or None, source=best._hls_source_name)
            else:
                exists, result['height'], may_pass = (
                    streamtape.result() if streamtape else self._assess_streamtape(
                        max(deadline, time.monotonic() + 2 * _STREAMTAPE_PAUSE)))
                if exists:
                    result['source'] = 'ST'
                if may_pass:
                    result['transient'].append('ST')
            return result
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _assess_streamtape(self, deadline):
        """-> (whether the file is there, its height, whether either may change)."""
        url, referer = self._direct_url, self._direct_referer or self.direct_default_referer
        link = self._streamtape_link
        known = _direct_height_store(link) if link else None
        while url or link:
            try:
                if not url:
                    with _make_scraper() as scraper:
                        url, headers = self._resolve_server(scraper, 'ST', link)
                    if not url:
                        return False, None, False
                    referer = headers['Referer']
                height = known or _direct_height(url, referer)
                if height and link and not known:
                    _direct_height_store(link, height)
                return True, height, height is None
            except Exception as exc:
                if _is_settled_failure(exc):
                    return False, None, False
                if not link or time.monotonic() + _STREAMTAPE_PAUSE > deadline:
                    # A file seen before is still there as far as anyone knows.
                    return (True, known, False) if known else (False, None, True)
                url = None
                time.sleep(_STREAMTAPE_PAUSE)
        return False, None, False

    def _is_taken_down(self, url):
        """Cloudflare's 403 for a terminated zone looks like a challenge to
        _load_m3u8, but unlike one it is permanent."""
        try:
            response = self._media_get(url, timeout=12)
            return (response.status_code == 403
                    and 'Website Access Blocked' in (response.text or ''))
        except Exception:
            return False

    def _source_problem(self):
        """(height, reason) when the current source is certain to fail."""
        try:
            if self._cancel_job or self.is_target_video_exist():
                return None, ''
            self._progress_unit = 'preparing'
            report = self._inspect_source()
            return report.height, report.problem
        except Exception:
            # Inconclusive. The download itself has far more retries than this
            # check and reports real errors properly, so let it try.
            return None, ''

    def _scrape(self, task):
        if self._blank_segment is not None:
            return False
        for attempt in range(2):
            _blank_seen.hit = False
            if super()._scrape(task):
                return True
            if self._cancel_job or not _blank_seen.hit:
                return False  # ordinary failure: the normal retry rounds apply
            if not attempt:
                time.sleep(_SOURCE_RETRY_DELAY)
        self._blank_segment = task[0]
        return False

    def _run_segment_round(self, tasks):
        super()._run_segment_round(tasks)
        if self._blank_segment is not None and not self._cancel_job:
            # All writers have exited and the output lease is still held. The
            # segments belong to a stream that cannot be finished, so do not
            # leave gigabytes of them behind.
            self._retire_cache()
            raise SourceUnusableError(
                f'is incomplete (segment {self._blank_segment + 1} is blank)')

    def _record_delivery(self, name, skipped, existed):
        try:
            height = _media_height(self._get_video_savename())
        except Exception:
            height = None
        quality = f'{height}p' if height else 'unknown quality'
        if existed:
            self.delivery_note = f'{quality}, already on disk'
            return
        note = f'{quality} from {_SOURCE_LABELS.get(name, name)}'
        for better, better_height, reason in skipped:
            if better_height and height and better_height > height:
                note += f' ⚠ {better_height}p on {better} {reason}'
                break
        self.delivery_note = note
        print(f'\n[SupJav] Delivered {note}', flush=True)

    def start_download(self):
        sources = getattr(self, '_hls_sources', None) or (
            [('HLS', self._m3u8url, getattr(self, '_extra_headers', {}))] if self._m3u8url else [])
        last_error = None
        skipped = []  # (name, height, reason) for every source that fell through
        self.delivery_note = ''
        try:
            existed = self.is_target_video_exist()
        except Exception:
            existed = False
        for name, media_url, source_headers in sources:
            self._hls_source_name = name
            self._m3u8url = media_url
            self._extra_headers = source_headers
            self._blank_segment = None
            height, reason = self._source_problem()
            if reason and not self._cancel_job:
                skipped.append((name, height, reason))
                print(f'\n[SupJav] Skipping {name}: it {reason}.', flush=True)
                continue
            try:
                result = super().start_download()
                if result:
                    self._record_delivery(name, skipped, existed)
                return result
            except StorageWriteError:
                raise
            except Exception as exc:
                if self._cancel_job:
                    raise
                last_error = exc
                skipped.append((name, height, (
                    str(exc) if isinstance(exc, SourceUnusableError)
                    else 'could not be downloaded')))
                print(f'\n[SupJav] {name} failed; trying the next playback source.', flush=True)
                # Each source has its own fingerprinted cache; retain it for retry.
        if getattr(self, '_direct_url', None):
            result = self._download_direct()
            if result:
                self._record_delivery('ST', skipped, existed)
            return result
        if skipped and (last_error is None or isinstance(last_error, SourceUnusableError)):
            raise SourceUnusableError('No complete source for this video: ' + '; '.join(
                f'{name} {reason}' for name, _height, reason in skipped))
        if last_error:
            raise last_error
        return super().start_download()

    @staticmethod
    def _safe_remove(path):
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

    def _download_direct(self):
        self._progress_unit = 'bytes'
        if self._cancel_job:
            return False
        self._create_dest_folder()
        from uav_downloader.core.hls_cache import output_lease
        with output_lease(self._dest_folder, self._targetName):
            return self._download_direct_owned()

    def _download_direct_owned(self):
        if self._cancel_job:
            return False
        if self.is_target_video_exist():
            print("檔案已存在!!", flush=True)
            return True
        out = self._get_video_savename()
        part = out + '.part'
        self._safe_remove(part)
        ref = self._direct_referer or self.direct_default_referer
        start = time.time()
        try:
            try:
                ranged = self._download_direct_ranges(part, ref, start)
            except StorageWriteError:
                raise
            except Exception:
                if self._cancel_job:
                    raise
                print(
                    f'\n[{self.direct_site_name}] Parallel ranges failed; '
                    'retrying with one resumable connection.',
                    flush=True)
                self._safe_remove(part)
                ranged = None
            if ranged is None:
                done, total = self._download_direct_serial(part, ref, start)
            else:
                done, total = ranged
        except StorageWriteError:
            # Preserve the partial file; a failing device must not be
            # subjected to a source fallback or another write attempt.
            raise
        except Exception:
            self._safe_remove(part)
            raise
        if self._cancel_job:
            self._safe_remove(part)
            return False
        if total > 0 and done < int(total * 0.98):
            self._safe_remove(part)
            raise Exception("下載不完整（連線中斷？請重試）")
        self._progress_unit = 'postprocess'
        try:
            os.replace(part, out)
        except OSError as exc:
            if is_destination_fatal(exc):
                raise StorageWriteError(out, exc) from exc
            self._safe_remove(part)
            raise
        except Exception:
            self._safe_remove(part)
            raise
        print(f"\n下載完成: {os.path.basename(out)}", flush=True)
        return True

    def _download_direct_ranges(self, part, ref, start_time):
        """Use up to four HTTP Range connections when the host supports ranges.
        The shared requests session mounts SharedSSLAdapter, which is required for every
        concurrent HTTPS path in this project. Return None to keep the serial fallback."""
        session = _get_session()
        probe = None
        try:
            probe = session.get(
                self._direct_url,
                headers={'Referer': ref, 'Range': 'bytes=0-0'},
                timeout=60,
                stream=True,
                allow_redirects=True,
                **config.proxy_request_kwargs(),
            )
            info = _content_range(getattr(probe, 'headers', {}).get('content-range'))
            if getattr(probe, 'status_code', 0) != 206 or not info or info[:2] != (0, 0):
                return None
            total = info[2]
        except Exception:
            return None
        finally:
            if probe is not None:
                try:
                    probe.close()
                except Exception:
                    pass

        ranges = _split_byte_ranges(
            total,
            min(
                _DIRECT_RANGE_WORKERS,
                getattr(self, '_max_workers', _DIRECT_RANGE_WORKERS)))
        if len(ranges) == 1:
            return None

        with storage_open(part, 'wb') as target:
            target.truncate(total)

        progress_lock = _threading.Lock()
        stop_event = _threading.Event()
        done = 0

        def _fetch_range(bounds):
            nonlocal done
            range_start, range_end = bounds
            expected = range_end - range_start + 1
            written = 0
            retries = 0
            while written < expected and not self._cancel_job and not stop_event.is_set():
                cursor = range_start + written
                response = None
                try:
                    response = session.get(
                        self._direct_url,
                        headers={'Referer': ref, 'Range': f'bytes={cursor}-{range_end}'},
                        timeout=60,
                        stream=True,
                        allow_redirects=True,
                        **config.proxy_request_kwargs(),
                    )
                    response_range = _content_range(
                        getattr(response, 'headers', {}).get('content-range'))
                    if (getattr(response, 'status_code', 0) != 206 or
                            response_range != (cursor, range_end, total)):
                        raise Exception("直接下載來源未正確回應分段請求")

                    received = 0
                    with storage_open(part, 'r+b', buffering=0) as target:
                        target.seek(cursor)
                        for chunk in response.iter_content(chunk_size=262144):
                            if self._cancel_job or stop_event.is_set():
                                break
                            if not chunk:
                                continue
                            if written + len(chunk) > expected:
                                raise Exception("直接下載分段長度超出預期")
                            if (speed_limiter.acquire(len(chunk), cancel_check=lambda: self._cancel_job or stop_event.is_set()) is False
                                    or self._cancel_job or stop_event.is_set()):
                                break
                            if target.write(chunk) != len(chunk):
                                raise Exception("直接下載寫入失敗")
                            written += len(chunk)
                            received += len(chunk)
                            with progress_lock:
                                done += len(chunk)
                                current_done = done
                                elapsed = time.time() - start_time
                                speed = current_done / elapsed if elapsed > 0 else 0
                                if self._progress_callback:
                                    self._progress_callback(current_done, total, speed)

                    if self._cancel_job or stop_event.is_set():
                        break
                    if written < expected:
                        detail = "未收到資料" if received == 0 else "連線提前結束"
                        raise Exception(f"直接下載分段{detail}")
                except StorageWriteError:
                    stop_event.set()
                    raise
                except Exception:
                    if self._cancel_job or stop_event.is_set():
                        break
                    retries += 1
                    if retries > _DIRECT_RANGE_RETRIES:
                        raise
                    stop_event.wait(_DIRECT_RETRY_BASE_DELAY * retries)
                finally:
                    if response is not None:
                        try:
                            response.close()
                        except Exception:
                            pass

            if not self._cancel_job and not stop_event.is_set() and written != expected:
                raise Exception("直接下載分段不完整（連線中斷？請重試）")
            return written

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(ranges))
        self._t2_executor = executor
        futures = [executor.submit(_fetch_range, bounds) for bounds in ranges]
        try:
            for future in concurrent.futures.as_completed(futures):
                future.result()
        except Exception:
            stop_event.set()
            for future in futures:
                future.cancel()
            raise
        finally:
            executor.shutdown(wait=True)
            self._t2_executor = None

        if self._cancel_job:
            return done, total
        if done != total:
            raise Exception("直接下載不完整（連線中斷？請重試）")
        return done, total

    def _download_direct_serial(self, part, ref, start_time):
        done = os.path.getsize(part) if os.path.exists(part) else 0
        total = 0
        retries = 0
        session = _get_session()
        while not self._cancel_job:
            request_headers = {'Referer': ref}
            if done:
                request_headers['Range'] = f'bytes={done}-'
            resp = None
            try:
                resp = session.get(
                    self._direct_url,
                    headers=request_headers,
                    timeout=60,
                    stream=True,
                    allow_redirects=True,
                    **config.proxy_request_kwargs(),
                )
                status = getattr(resp, 'status_code', 0)
                response_range = _content_range(
                    getattr(resp, 'headers', {}).get('content-range'))
                if done:
                    if status != 206 or not response_range or response_range[0] != done:
                        raise Exception(f"直接續傳失敗 (HTTP {status})")
                    total = response_range[2]
                elif status == 206 and response_range:
                    total = response_range[2]
                elif status == 200:
                    try:
                        total = int(resp.headers.get('content-length') or 0)
                    except Exception:
                        total = 0
                else:
                    raise Exception(f"直接下載失敗 (HTTP {status})")

                received = 0
                with storage_open(part, 'ab' if done else 'wb') as target:
                    for chunk in resp.iter_content(chunk_size=262144):
                        if self._cancel_job:
                            break
                        if not chunk:
                            continue
                        if (speed_limiter.acquire(len(chunk), cancel_check=lambda: bool(self._cancel_job)) is False
                                or self._cancel_job):
                            break
                        target.write(chunk)
                        done += len(chunk)
                        received += len(chunk)
                        elapsed = time.time() - start_time
                        speed = done / elapsed if elapsed > 0 else 0
                        if self._progress_callback:
                            self._progress_callback(done, total, speed)

                if self._cancel_job:
                    break
                if total > 0 and done >= total:
                    return done, total
                if total == 0 and received > 0:
                    return done, done
                raise Exception("直接下載連線提前結束")
            except StorageWriteError:
                raise
            except Exception:
                if self._cancel_job:
                    break
                retries += 1
                if retries > _DIRECT_RANGE_RETRIES:
                    raise
                time.sleep(_DIRECT_RETRY_BASE_DELAY * retries)
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        return done, total


class SupJavBrowser:
    _url_root = 'https://supjav.com'
    _scraper = None

    CATEGORIES = [
        ('最近更新', 'https://supjav.com/'),
        ('熱門總榜', 'https://supjav.com/popular'),
        ('本週熱門', 'https://supjav.com/popular?sort=week'),
        ('本月熱門', 'https://supjav.com/popular?sort=month'),
        ('無碼', 'https://supjav.com/category/uncensored-jav'),
        ('有碼', 'https://supjav.com/category/censored-jav'),
        ('素人', 'https://supjav.com/category/amateur'),
        ('中文字幕', 'https://supjav.com/category/chinese-subtitles'),
        ('英文字幕', 'https://supjav.com/category/english-subtitles'),
        ('破壞版', 'https://supjav.com/category/reducing-mosaic'),
    ]

    @classmethod
    def _get_scraper(cls):
        global _browser_scraper
        if _browser_scraper is None:
            with _browser_scraper_lock:
                if _browser_scraper is None:
                    _browser_scraper = _make_scraper()
        cls._scraper = _browser_scraper
        return _browser_scraper

    @classmethod
    def _with_lang(cls, url, lang=''):
        lang = (lang or '').strip().strip('/')
        if not lang:
            return url
        root = cls._url_root
        prefix = root + '/'
        if url == root or url == prefix:
            return f'{prefix}{lang}/'
        if url.startswith(prefix):
            return f'{prefix}{lang}/{url[len(prefix):]}'
        return url

    @classmethod
    def fetch_categories(cls, lang=''):
        return [{'name': site_i18n.loc(site_i18n.CATEGORY_I18N, u, n),
                 'url': cls._with_lang(u, lang), 'count': 0}
                for n, u in cls.CATEGORIES]

    @classmethod
    def fetch_page(cls, url):
        def _is_empty_search(soup):
            # An actual empty search is not the same as an empty response,
            # gateway error, consent page, or a changed listing template.
            return bool(soup.select_one('body.search-no-results, section.no-results'))

        def _validate(resp):
            if not 200 <= resp.status_code < 300:
                return False
            s = BeautifulSoup(resp.content, 'html.parser')
            return bool(s.select('div.post a[href*=".html"]')) or _is_empty_search(s)
        resp, host, reason = fetch_with_mirrors(cls._get_scraper(), url, 'supjav', _validate)
        if reason == 'blocked':
            raise MirrorsBlockedError(url)
        if reason != 'ok':
            raise RuntimeError(
                'SupJav returned an unrecognized listing page. '
                'Check the network/proxy and Cloudflare settings, then retry.')
        soup = BeautifulSoup(resp.content, 'html.parser')
        return _parse_videos(soup)

    @classmethod
    def page_url(cls, base, page):
        if page <= 1:
            return base
        if '?s=' in base or '&s=' in base:
            root, _, qs = base.partition('?')
            return f"{root.rstrip('/')}/page/{page}/?{qs}"
        if '?' in base:
            return f"{base}&page={page}"
        return f"{base.rstrip('/')}/page/{page}"

    @classmethod
    def search_url(cls, query, lang=''):
        return f"{cls._with_lang(cls._url_root + '/', lang)}?s={quote(query, safe='')}"

    @classmethod
    def search(cls, query, lang=''):
        return cls.fetch_page(cls.search_url(query, lang=lang))
