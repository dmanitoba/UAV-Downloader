"""Local-fork regression tests for SupJav mirrors that cannot be completed.

Observed on MIDA-732 (2026-12-10): FST listed 1080p, but 80 of its 1000
segments were permanently a bare 70-byte PNG. The download reached 92%,
exhausted its retries, burned six more rounds on VOE (fragmented MP4, which
the assembler cannot use) and silently finished as Streamtape's 720p.
"""
import os
import sys
import threading
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_persistence as _bootstrap  # noqa: F401  (stubs runtime deps)

from uav_downloader.apps.browse import DownloadManager
from uav_downloader.sites import base as base_mod
from uav_downloader.sites import supjav as supjav_mod
from uav_downloader.sites.supjav import SiteSupJav, SourceUnusableError

PNG = (b'\x89PNG\r\n\x1a\n' + bytes(range(62)))[:70]
TS = (b'\x47' + b'\x11' * 187) * 40          # 7520 bytes: larger than one sample
SHORT_TS = (b'\x47' + b'\x11' * 187) * 5     # 940 bytes: a legitimate short tail

MASTER = ('#EXTM3U\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\nlow.m3u8\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=2000,RESOLUTION=1920x1080\nhigh.m3u8\n')


class Resp:
    def __init__(self, body=b'', status=200, headers=None, url=''):
        self.content = body if isinstance(body, bytes) else body.encode()
        self.text = body if isinstance(body, str) else ''
        self.status_code, self.headers, self.url = status, headers or {}, url

    def close(self):
        pass


def media_playlist(count, extra=''):
    return '#EXTM3U\n#EXT-X-TARGETDURATION:10\n' + extra + ''.join(
        f'#EXTINF:10,\nseg{i}.ts\n' for i in range(count)) + '#EXT-X-ENDLIST\n'


class Host:
    """Serves one mirror; `segment(i)` returns that segment's full body."""

    def __init__(self, count=100, segment=lambda i: PNG + TS, extra='', ranges=True):
        self.media = media_playlist(count, extra)
        self.segment, self.ranges = segment, ranges
        self.requests = []

    def __call__(self, url, headers=None, timeout=None, **_kwargs):
        name = url.rsplit('/', 1)[-1]
        if name == 'master.m3u8':
            return Resp(MASTER, url=url)
        if name.endswith('.m3u8'):
            return Resp(self.media, url=url)
        body = self.segment(int(name[3:-3]))
        if isinstance(body, Resp):
            return body
        requested = (headers or {}).get('Range')
        self.requests.append((name, requested))
        if requested and self.ranges:
            end = min(int(requested.split('-')[1]) + 1, len(body))
            return Resp(body[:end], 206, {
                'content-range': f'bytes 0-{end - 1}/{len(body)}'})
        return Resp(body)


def make_site(monkeypatch, tmp_path, hosts, direct=None):
    def get(url, headers=None, timeout=20, **kwargs):
        return hosts[url.split('/')[2].split('.')[0].upper()](
            url, headers=headers, timeout=timeout, **kwargs)

    monkeypatch.setattr(base_mod, '_http_get', get)
    monkeypatch.setattr(supjav_mod, '_http_get', get)
    monkeypatch.setattr(supjav_mod, '_SOURCE_RETRY_DELAY', 0)
    monkeypatch.setattr(supjav_mod, '_media_height', lambda *a, **k: 720)
    monkeypatch.setattr(supjav_mod, '_direct_height', lambda *a, **k: 720)

    def get_url_infos(self):
        self._hls_sources = [
            (name, f'https://{name.lower()}.example/master.m3u8', {}) for name in hosts]
        self._source_failures = {}
        self._direct_url, self._direct_referer = direct, None
        self._targetName = 'video'
        self._m3u8url = self._hls_sources[0][1] if self._hls_sources else None

    monkeypatch.setattr(SiteSupJav, 'get_url_infos', get_url_infos)
    site = SiteSupJav('https://supjav.com/446951.html', str(tmp_path), silence=True)
    site._hls_source_name = next(iter(hosts), '')
    site._segment_retry_base_delay = site._segment_retry_max_delay = 0
    site._download_direct = lambda: True
    site._mergeMp4Chunks = lambda: True
    return site


def every_tenth_blank(i):
    return PNG if i % 10 == 3 else PNG + TS


def test_complete_source_is_usable_and_reports_selected_variant(monkeypatch, tmp_path):
    report = make_site(monkeypatch, tmp_path, {'FST': Host()})._inspect_source()
    assert (report.height, report.sampled, report.blank, report.problem) == (1080, 60, 0, '')


def test_blank_segments_make_a_source_incomplete(monkeypatch, tmp_path):
    report = make_site(
        monkeypatch, tmp_path, {'FST': Host(1000, every_tenth_blank)})._inspect_source()
    assert report.blank > 0 and 'incomplete' in report.problem


def test_short_final_segment_is_not_blank(monkeypatch, tmp_path):
    host = Host(5, lambda i: PNG + (SHORT_TS if i == 4 else TS))
    assert make_site(monkeypatch, tmp_path, {'FST': host})._inspect_source().blank == 0


def test_one_odd_blank_answer_does_not_condemn_a_stream(monkeypatch, tmp_path):
    seen = set()

    def flaky(i):
        if i == 7 and i not in seen:
            seen.add(i)
            return PNG
        return PNG + TS

    assert make_site(monkeypatch, tmp_path, {'FST': Host(20, flaky)})._inspect_source().blank == 0


@pytest.mark.parametrize('answer', [
    Resp(b'denied', 403), Resp(b'<html>try later</html>', 200)])
def test_errors_are_inconclusive_not_blank(monkeypatch, tmp_path, answer):
    report = make_site(
        monkeypatch, tmp_path, {'LUC': Host(20, lambda i: answer)})._inspect_source()
    assert report.blank == 0 and report.problem == '' and report.unreachable


def test_fragmented_mp4_is_rejected_without_fetching_segments(monkeypatch, tmp_path):
    host = Host(extra='#EXT-X-MAP:URI="init.mp4"\n')
    report = make_site(monkeypatch, tmp_path, {'VOE': host})._inspect_source()
    assert 'fragmented MP4' in report.problem and host.requests == []


def test_host_ignoring_range_is_not_sampled_with_whole_segments(monkeypatch, tmp_path):
    host = Host(100, ranges=False)
    report = make_site(monkeypatch, tmp_path, {'TV': host})._inspect_source()
    assert 1 <= len(host.requests) <= supjav_mod._SAMPLE_WORKERS
    assert report.problem == '' and not report.unreachable


def test_first_blank_answers_without_waiting_for_hanging_segments(monkeypatch, tmp_path):
    release = threading.Event()

    def segment(i):
        if i == 500:  # the 31st of 60 picks
            return PNG
        release.wait(10)
        return PNG + TS

    site = make_site(monkeypatch, tmp_path, {'FST': Host(1000, segment)})
    started = time.monotonic()
    try:
        assert 'incomplete' in site._inspect_source().problem
        assert time.monotonic() - started < 3
    finally:
        release.set()


@pytest.mark.parametrize('hanging,unreachable', [(10, False), (40, True)])
def test_sampling_gives_up_on_hanging_segments(monkeypatch, tmp_path, hanging, unreachable):
    release = threading.Event()

    def segment(i):
        if i < hanging:
            release.wait(10)
        return PNG + TS

    monkeypatch.setattr(supjav_mod, '_SAMPLE_PATIENCE', 0.5)
    site = make_site(monkeypatch, tmp_path, {'FST': Host(60, segment)})
    try:
        report = site._inspect_source()
    finally:
        release.set()
    assert (report.sampled, report.silent, report.failed) == (60, hanging, 0)
    assert report.problem == '' and report.unreachable is unreachable


def test_stream_with_many_erroring_segments_is_not_called_complete(monkeypatch, tmp_path):
    # supjav.com/445322: HTTP 502 for the same 339 of 714 segments, every time.
    host = Host(714, lambda i: Resp(b'bad gateway', 502) if 134 <= i < 400 else TS)
    found = make_site(monkeypatch, tmp_path, {'FST': host},
                      direct='https://st.example/v').assess_sources()
    assert (found['height'], found['listed'], found['transient']) == (720, 1080, ['FST'])
    assert 'could not be fetched' in found['problem']


def test_slow_host_that_answers_is_not_called_unreachable(monkeypatch, tmp_path):
    # EVS on an uncached video: 3 good answers, the next 4 still on their way.
    release = threading.Event()

    def segment(i):
        if i not in (0, 25, 50):  # the first of each interleaved run
            release.wait(10)
        return TS

    monkeypatch.setattr(supjav_mod, '_SAMPLE_PATIENCE', 0.5)
    report = make_site(monkeypatch, tmp_path, {'EVS': Host(100, segment)})._inspect_source()
    assert report.sampled < supjav_mod._SEGMENT_SAMPLES and not report.unreachable


def _hanging_host(release, height_known):
    host = Host(20)

    def answer(url, **kwargs):
        if height_known and url.endswith('master.m3u8'):
            return host(url, **kwargs)
        release.wait(10)
        return host(url, **kwargs)

    return answer


@pytest.mark.parametrize('height_known', [True, False])
def test_assess_does_not_wait_for_a_mirror_that_cannot_win(monkeypatch, tmp_path, height_known):
    release = threading.Event()
    site = make_site(monkeypatch, tmp_path, {
        'LUC': _hanging_host(release, height_known), 'EVS': Host(20)})
    started = time.monotonic()
    try:
        found = site.assess_sources()
    finally:
        release.set()
    assert (found['height'], found['source'], found['transient']) == (1080, 'EVS', [])
    assert time.monotonic() - started < 2


def test_assess_runs_out_of_patience_and_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(supjav_mod, '_ASSESS_PATIENCE', 0.5)
    release = threading.Event()
    site = make_site(monkeypatch, tmp_path, {'EVS': _hanging_host(release, True)},
                     direct='https://st.example/v')
    try:
        found = site.assess_sources()
    finally:
        release.set()
    assert (found['height'], found['source']) == (720, 'ST')
    assert (found['listed'], found['listed_source'], found['transient']) == (1080, 'EVS', ['EVS'])
    assert 'in time' in found['problem']


def test_assess_gives_up_sooner_on_a_mirror_without_a_playlist(monkeypatch, tmp_path):
    monkeypatch.setattr(supjav_mod, '_SILENCE_PATIENCE', 0.3)
    release = threading.Event()
    site = make_site(monkeypatch, tmp_path, {'FST': _hanging_host(release, False)},
                     direct='https://st.example/v')
    started = time.monotonic()
    try:
        found = site.assess_sources()
    finally:
        release.set()
    assert (found['source'], found['transient']) == ('ST', ['FST'])
    assert time.monotonic() - started < 2


def test_quick_look_gives_up_on_a_mirror_that_does_not_resolve(monkeypatch):
    release = threading.Event()

    def resolve(self, scraper, name, link):
        release.wait(10)

    site = _resolving_site(monkeypatch, resolve)
    site.quick_look = True
    monkeypatch.setattr(supjav_mod, '_RESOLVE_PATIENCE', 0.3)
    try:
        site.get_url_infos()
    finally:
        release.set()
    assert isinstance(site._source_failures['FST'], TimeoutError)
    assert site._streamtape_link == 'b' and site.is_url_vaildate()  # still to be asked


class Streamtape:
    """A quick look's last resort: `answers` are what resolving it gives, in turn."""

    def __init__(self, monkeypatch, tmp_path, hosts, *answers):
        self.answers, self.opened = list(answers), 0
        self.site = make_site(monkeypatch, tmp_path, hosts)
        self.site._streamtape_link = 'link'
        monkeypatch.setattr(supjav_mod.config, 'queue_csv_path', lambda: str(tmp_path / 'q.csv'))
        monkeypatch.setattr(supjav_mod, '_STREAMTAPE_PAUSE', 0.01)
        monkeypatch.setattr(supjav_mod, '_direct_height', self.height)
        monkeypatch.setattr(SiteSupJav, '_resolve_server', lambda *a: self.resolve())

    def resolve(self):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer, {'Referer': 'https://streamtape.com/e/1'}

    def height(self, *_args):
        self.opened += 1
        return 1080


BUSY = RuntimeError('Streamtape is temporarily unavailable')
INCOMPLETE = {'FST': Host(1000, every_tenth_blank)}


def test_streamtape_is_retried_while_busy_and_its_file_opened_only_once(monkeypatch, tmp_path):
    tape = Streamtape(monkeypatch, tmp_path, INCOMPLETE, BUSY, BUSY, 'https://st/v', 'https://st/v')
    for _scan in range(2):
        found = tape.site.assess_sources()
        assert (found['height'], found['source'], found['transient']) == (1080, 'ST', [])
    assert tape.opened == 1 and tape.answers == []


def test_streamtape_is_left_alone_when_another_mirror_delivers(monkeypatch, tmp_path):
    tape = Streamtape(monkeypatch, tmp_path, {'EVS': Host(20), **INCOMPLETE})
    assert tape.site.assess_sources()['source'] == 'EVS'  # resolving would raise IndexError


@pytest.mark.parametrize('answer,transient', [(None, []), (BUSY, ['ST'])])
def test_busy_streamtape_is_not_reported_as_a_missing_video(monkeypatch, tmp_path, answer, transient):
    tape = Streamtape(monkeypatch, tmp_path, INCOMPLETE, answer)
    monkeypatch.setattr(supjav_mod, '_STREAMTAPE_PAUSE', 60)  # no time for a second try
    found = tape.site.assess_sources()
    assert (found['height'], found['source'], found['transient']) == (None, '', transient)


def _tkhd(version, height):
    times = 32 if version else 20
    return (b'\0\0\0\x5ctkhd' + bytes([version]) + bytes(3 + times + 52)
            + (height * 16 // 9 << 16).to_bytes(4, 'big') + (height << 16).to_bytes(4, 'big'))


@pytest.mark.parametrize('data,height', [
    (_tkhd(0, 720), 720), (_tkhd(1, 1080), 1080), (_tkhd(0, 0) + _tkhd(0, 480), 480),
    (b'\0\0\0 ftypisom' + b'mdat' * 50, None), (_tkhd(0, 720)[:40], None)])
def test_height_is_read_from_the_start_of_an_mp4(data, height):
    assert supjav_mod._mp4_header_height(data) == height


def test_sampling_never_exceeds_download_pace_except_for_fst():
    assert supjav_mod._SAMPLE_WORKERS <= 4
    assert set(supjav_mod._SAMPLE_WORKERS_BY_SOURCE) == {'FST'}


def test_incomplete_and_fragmented_sources_go_straight_to_streamtape(monkeypatch, tmp_path):
    fst = Host(1000, every_tenth_blank)
    voe = Host(extra='#EXT-X-MAP:URI="init.mp4"\n')
    site = make_site(monkeypatch, tmp_path, {'FST': fst, 'VOE': voe}, direct='https://st.example/v')
    assert site.start_download() is True
    assert all(requested for _name, requested in fst.requests + voe.requests)  # no full segments
    assert site.delivery_note.startswith('720p from Streamtape ⚠ 1080p on FST is incomplete')
    assert not [name for name in os.listdir(tmp_path) if name.startswith('.uav-hls-')]


def test_blank_missed_by_sampling_aborts_the_source_and_drops_its_cache(monkeypatch, tmp_path):
    host = Host(200, lambda i: PNG if i == 1 else PNG + TS)  # index 1 is never sampled
    site = make_site(monkeypatch, tmp_path, {'FST': host}, direct='https://st.example/v')
    assert site._inspect_source().problem == ''
    assert site.start_download() is True
    # Confirmed once, then no further rounds. (How many OTHER segments were
    # fetched first is arbitrary: the pending set is unordered.)
    full = [name for name, requested in host.requests if not requested]
    assert full.count('seg1.ts') == 2 and max(map(full.count, full)) == 2
    assert 'segment 2 is blank' in site.delivery_note
    assert not [name for name in os.listdir(tmp_path) if name.startswith('.uav-hls-')]


def test_next_hls_source_is_downloaded_when_the_first_is_incomplete(monkeypatch, tmp_path):
    good = Host(12)
    site = make_site(monkeypatch, tmp_path, {'FST': Host(1000, every_tenth_blank), 'EVS': good})
    assert site.start_download() is True
    assert len({name for name, requested in good.requests if not requested}) == 12
    assert site.delivery_note.startswith('720p from EVS')


def test_no_complete_source_explains_itself(monkeypatch, tmp_path):
    site = make_site(monkeypatch, tmp_path, {'FST': Host(1000, every_tenth_blank)})
    with pytest.raises(SourceUnusableError, match='No complete source.*FST is incomplete'):
        site.start_download()


def test_inconclusive_check_still_lets_the_download_try(monkeypatch, tmp_path):
    site = make_site(monkeypatch, tmp_path, {'FST': Host(12)})
    monkeypatch.setattr(site, '_inspect_source', lambda: (_ for _ in ()).throw(OSError('reset')))
    assert site.start_download() is True
    assert site.delivery_note == '720p from FST'


def test_existing_file_is_not_credited_to_a_source(monkeypatch, tmp_path):
    (tmp_path / 'video.mp4').write_bytes(b'x')
    host = Host(1000, every_tenth_blank)
    site = make_site(monkeypatch, tmp_path, {'FST': host})
    assert site.start_download() is True
    assert host.requests == [] and site.delivery_note == '720p, already on disk'


def test_assess_reports_deliverable_height_and_what_was_only_listed(monkeypatch, tmp_path):
    site = make_site(monkeypatch, tmp_path, {
        'FST': Host(1000, every_tenth_blank), 'VOE': Host(extra='#EXT-X-MAP:URI="i.mp4"\n'),
    }, direct='https://st.example/v')
    found = site.assess_sources()
    assert (found['height'], found['source']) == (720, 'ST')
    assert (found['listed'], found['listed_source']) == (1080, 'FST')
    assert 'incomplete' in found['problem'] and found['transient'] == []


def test_assess_separates_passing_failures_from_settled_ones(monkeypatch, tmp_path):
    site = make_site(monkeypatch, tmp_path, {}, direct='https://st.example/v')
    site._source_failures = {
        'FST': TimeoutError('timed out'), 'VOE': RuntimeError('VOE returned HTTP 404')}
    assert site.assess_sources()['transient'] == ['FST']


def test_terminated_cloudflare_zone_is_settled_not_transient(monkeypatch, tmp_path):
    page = '<title>Website Access Blocked</title> cloudflare'
    blocked = Resp(page, 403, {'server': 'cloudflare'})
    site = make_site(monkeypatch, tmp_path, {'FST': lambda url, **k: blocked},
                     direct='https://st.example/v')
    found = site.assess_sources()
    assert (found['height'], found['transient']) == (720, [])


def _resolving_site(monkeypatch, resolve):
    page = types.SimpleNamespace(text=(
        '<h1>T</h1><a class="btn-server" data-link="a">FST</a>'
        '<a class="btn-server" data-link="b">ST</a>'))

    class Scraper:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    monkeypatch.setattr(supjav_mod, '_make_scraper', Scraper)
    monkeypatch.setattr(supjav_mod, 'fetch_with_mirrors', lambda *a, **k: (page, 'supjav.com', 'ok'))
    monkeypatch.setattr(supjav_mod, '_SOURCE_RETRY_DELAY', 0)
    monkeypatch.setattr(SiteSupJav, '_resolve_server', resolve)
    site = SiteSupJav.__new__(SiteSupJav)
    site._url = 'https://supjav.com/1.html'
    return site


@pytest.mark.parametrize('error,attempts', [
    (TimeoutError('timed out'), 2), (RuntimeError('FST returned HTTP 503'), 2),
    (RuntimeError('FST returned HTTP 404'), 1), (ValueError('Unsafe playback source URL'), 1)])
def test_only_passing_resolve_failures_are_retried_and_all_are_recorded(monkeypatch, error, attempts):
    calls = []

    def resolve(self, scraper, name, link):
        if name == 'ST':
            return 'https://streamtape.com/get_video?id=1', {'Referer': 'https://streamtape.com/e/1'}
        calls.append(name)
        raise error

    site = _resolving_site(monkeypatch, resolve)
    site.get_url_infos()
    assert len(calls) == attempts and site._source_failures == {'FST': error}


@pytest.mark.parametrize('page,transient', [
    ('<title>oopps</title> Please wait or try reloading!', True),
    ('<h1>Video not found!</h1> Maybe it got deleted by the creator.', False)])
def test_streamtape_error_page_is_not_a_missing_video(monkeypatch, page, transient):
    monkeypatch.setattr(supjav_mod, '_fetch_embed', lambda *a: Resp(page, url='https://streamtape.com/e/1'))
    site = SiteSupJav.__new__(SiteSupJav)
    if transient:
        with pytest.raises(RuntimeError) as error:
            site._resolve_server(None, 'ST', 'abc')
        assert not supjav_mod._is_settled_failure(error.value)
    else:
        assert site._resolve_server(None, 'ST', 'abc')[0] is None


def test_one_bad_response_no_longer_drops_the_best_mirror(monkeypatch):
    calls = []

    def resolve(self, scraper, name, link):
        if name == 'ST':
            return None, {}
        calls.append(name)
        if len(calls) == 1:
            raise TimeoutError('timed out')
        return 'https://fst.example/master.m3u8', {}

    site = _resolving_site(monkeypatch, resolve)
    site.get_url_infos()
    assert [name for name, _url, _headers in site._hls_sources] == ['FST']
    assert site._source_failures == {}


def test_delivered_quality_survives_a_queue_round_trip(tmp_path):
    manager = DownloadManager()
    item = manager.add_item('https://supjav.com/446951.html', state='已下載')
    item.delivered = '720p from Streamtape ⚠ 1080p on FST is incomplete'
    manager.save_csv(str(tmp_path / 'q.csv'))
    loaded = DownloadManager()
    loaded.load_csv(str(tmp_path / 'q.csv'))
    restored = loaded.get_items()[0]
    assert restored.delivered == item.delivered and restored.error == ''
