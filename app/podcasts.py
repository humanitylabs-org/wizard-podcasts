"""Podcasts service layer: one implementation shared by the HTTP API, the view and the MCP tools.

Data lives under DATA_DIR (app data, never the owner's media folder):
  podcasts.sqlite3          shows, episodes, positions, settings
  episodes/<show>/<ep>.ext  downloaded audio (paths are stored relative to DATA_DIR)
  art/<show>.img            cached show artwork
  art/ep/<ep>.img           cached episode artwork (the episode's own image or YouTube thumbnail, fetched in the background)
  art/thumb/<key>-<px>.jpg  resized copies of the two above, made once on first request (issue 37)
"""
from __future__ import annotations

import html
import json
import os
import re
import struct
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import feeds
import netfetch
import youtube
from netfetch import FetchError

DATA = Path(os.environ.get('DATA_DIR', Path(__file__).resolve().parent.parent / '.data'))
DB_PATH = DATA / 'podcasts.sqlite3'
EPISODES_DIR = DATA / 'episodes'
ART_DIR = DATA / 'art'
EP_ART_DIR = ART_DIR / 'ep'
THUMB_DIR = ART_DIR / 'thumb'
# Issue 37: pictures are served at the size they are shown, never the feed's 3000 px original. size=160 rows/chips,
# 240 cards, and the plain art URL (Now playing, the phone's lock-screen player) is capped at 720.
ART_SIZES = (160, 240, 720)
ART_DEFAULT_SIZE = 720
EP_ART_PREFETCH_PER_SHOW = 30  # the background worker fetches pictures for each show's newest episodes
EP_ART_RETRY_SECONDS = 24 * 3600  # an episode whose own image could not be fetched falls back to the show art for a day
YT_GUID = re.compile(r'^yt:([A-Za-z0-9_-]{11})$')
MB = 1024 * 1024
# Long-running shows (e.g. 800+ episodes with full show notes) publish 30+ MB feeds.
# Feeds are parsed as a stream (feeds.FeedParser), so this caps transfer, not memory.
MAX_FEED_BYTES = int(os.environ.get('PODCASTS_MAX_FEED_MB', '64')) * MB
MAX_ART_BYTES = 16 * MB  # 3000 px PNG show art runs past 5 MB (The Asa Park Podcast, 5.3 MB; issue 43); screens get thumbs
MAX_OPML_BYTES = 2 * MB
MAX_EPISODE_BYTES = int(os.environ.get('PODCASTS_MAX_EPISODE_MB', '1024')) * MB
DISK_RESERVE_BYTES = int(os.environ.get('PODCASTS_DISK_RESERVE_MB', '512')) * MB
# A skipped episode's finished download is kept this long so Undo is instant; then it is deleted to free space.
YOUTUBE_RETRY_SECONDS = 1.0
SKIP_GRACE_SECONDS = int(os.environ.get('PODCASTS_SKIP_GRACE_SECONDS', '180'))
SEARCH_URL = 'https://itunes.apple.com/search'
DEFAULTS = {
    'storage_cap_mb': 2048,     # all downloads together
    'refresh_minutes': 60,      # background feed refresh
    'auto_download': True,      # default for new subscriptions
    'speed': 1.0,               # 0.8 - 3.0
    'skip_back': 15,
    'skip_forward': 30,
}
LIMITS = {'storage_cap_mb': (256, 512000), 'refresh_minutes': (15, 1440), 'speed': (0.8, 3.0),
          'skip_back': (5, 60), 'skip_forward': (5, 120)}
EXT = {'audio/mpeg': 'mp3', 'audio/mp3': 'mp3', 'audio/mp4': 'm4a', 'audio/x-m4a': 'm4a', 'audio/m4a': 'm4a',
       'audio/aac': 'aac', 'audio/ogg': 'ogg', 'audio/opus': 'opus', 'audio/wav': 'wav', 'audio/x-wav': 'wav',
       'audio/flac': 'flac', 'audio/webm': 'webm', 'video/mp4': 'mp4', 'video/x-m4v': 'm4v', 'video/webm': 'webm'}
MIME = {v: k for k, v in reversed(list(EXT.items()))}
MIME.update({'mp3': 'audio/mpeg', 'm4a': 'audio/mp4', 'm4b': 'audio/mp4', 'oga': 'audio/ogg', 'mp4': 'video/mp4'})

wake_refresh = threading.Event()
wake_download = threading.Event()
wake_art = threading.Event()
_db_lock = threading.RLock()
_started = False
_state = {'last_refresh': 0, 'refreshing': False, 'downloading': None}


class Problem(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def now():
    return int(time.time())


# ------------------------------------------------------------------ database

SCHEMA = """
CREATE TABLE IF NOT EXISTS shows (
  id INTEGER PRIMARY KEY, feed_url TEXT NOT NULL UNIQUE, title TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '', image_url TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '',
  art_file TEXT NOT NULL DEFAULT '', auto_download INTEGER NOT NULL DEFAULT 1, added_at INTEGER NOT NULL,
  last_checked INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', etag TEXT NOT NULL DEFAULT '',
  last_modified TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS episodes (
  id INTEGER PRIMARY KEY, show_id INTEGER NOT NULL REFERENCES shows(id) ON DELETE CASCADE, guid TEXT NOT NULL,
  title TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 0, duration INTEGER NOT NULL DEFAULT 0,
  enclosure_url TEXT NOT NULL, mime TEXT NOT NULL DEFAULT '', length INTEGER NOT NULL DEFAULT 0,
  notes TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '', image_url TEXT NOT NULL DEFAULT '',
  transcript_url TEXT NOT NULL DEFAULT '', first_seen INTEGER NOT NULL,
  inbox INTEGER NOT NULL DEFAULT 0, played INTEGER NOT NULL DEFAULT 0, played_at INTEGER NOT NULL DEFAULT 0,
  position REAL NOT NULL DEFAULT 0, position_at INTEGER NOT NULL DEFAULT 0,
  download TEXT NOT NULL DEFAULT '', download_error TEXT NOT NULL DEFAULT '', queued_at INTEGER NOT NULL DEFAULT 0,
  progress INTEGER NOT NULL DEFAULT 0, file TEXT NOT NULL DEFAULT '', file_size INTEGER NOT NULL DEFAULT 0,
  downloaded_at INTEGER NOT NULL DEFAULT 0,
  UNIQUE(show_id, guid));
CREATE INDEX IF NOT EXISTS episodes_show ON episodes(show_id, published DESC);
CREATE INDEX IF NOT EXISTS episodes_download ON episodes(download, queued_at);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- 0.5.0 Discover: explicit thumbs (1 up, -1 down) per show, by feed address; never sent anywhere
CREATE TABLE IF NOT EXISTS taste (feed_url TEXT PRIMARY KEY, value INTEGER NOT NULL, title TEXT NOT NULL DEFAULT '',
  author TEXT NOT NULL DEFAULT '', artwork TEXT NOT NULL DEFAULT '', genres TEXT NOT NULL DEFAULT '[]',
  itunes_id INTEGER NOT NULL DEFAULT 0, channel_id TEXT NOT NULL DEFAULT '', at INTEGER NOT NULL);
-- shows he stopped following (a mild 'less like this'); following again removes the row
CREATE TABLE IF NOT EXISTS unfollows (feed_url TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', genres TEXT NOT NULL DEFAULT '[]',
  itunes_id INTEGER NOT NULL DEFAULT 0, at INTEGER NOT NULL);
-- what each followed show is in the public directories (Apple id, genres), looked up once a month
CREATE TABLE IF NOT EXISTS show_meta (feed_url TEXT PRIMARY KEY, itunes_id INTEGER NOT NULL DEFAULT 0, genres TEXT NOT NULL DEFAULT '[]',
  genre_ids TEXT NOT NULL DEFAULT '{}', at INTEGER NOT NULL);
-- chart / similar-show / lookup answers (12 h) and the built recommendation pool
CREATE TABLE IF NOT EXISTS discover_cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, at INTEGER NOT NULL);
"""
# Columns added after 0.3.0, applied to existing databases in place (never a rebuild).
MIGRATIONS = [
    ('episodes', 'skipped', 'INTEGER NOT NULL DEFAULT 0'),        # 0.3.1: hidden from the feed, not played
    ('episodes', 'skipped_at', 'INTEGER NOT NULL DEFAULT 0'),
    ('episodes', 'skip_download', "TEXT NOT NULL DEFAULT ''"),    # download state before the skip, for Undo
]


def connect():
    DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.create_function('pc_fold', 1, lambda s: (s or '').casefold(), deterministic=True)
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('PRAGMA journal_mode=WAL')
    return c


def init():
    DATA.mkdir(parents=True, exist_ok=True)
    EPISODES_DIR.mkdir(exist_ok=True)
    ART_DIR.mkdir(exist_ok=True)
    EP_ART_DIR.mkdir(exist_ok=True)
    THUMB_DIR.mkdir(exist_ok=True)
    c = connect()
    try:
        c.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            if col not in {r['name'] for r in c.execute(f'PRAGMA table_info({table})')}:
                c.execute(f'ALTER TABLE {table} ADD COLUMN {col} {decl}')
        # A download that was running when the app stopped resumes from the queue.
        c.execute("UPDATE episodes SET download='queued', progress=0 WHERE download='downloading'")
        c.commit()
    finally:
        c.close()
    for part in EPISODES_DIR.rglob('*.part'):
        part.unlink(missing_ok=True)


def q(sql, args=(), one=False):
    c = connect()
    try:
        rows = c.execute(sql, args).fetchall()
        return (rows[0] if rows else None) if one else rows
    finally:
        c.close()


def write(fn):
    with _db_lock:
        c = connect()
        try:
            with c:
                return fn(c)
        finally:
            c.close()


# ------------------------------------------------------------------ settings

def get_settings():
    out = dict(DEFAULTS)
    for r in q('SELECT key, value FROM settings'):
        if r['key'] in DEFAULTS:
            try:
                out[r['key']] = json.loads(r['value'])
            except ValueError:
                pass
    return out


def set_settings(patch):
    if not isinstance(patch, dict):
        raise Problem(400, 'Send settings as a JSON object.')
    clean = {}
    for k, v in patch.items():
        if k not in DEFAULTS:
            raise Problem(400, f'Unknown setting {k}.')
        if isinstance(DEFAULTS[k], bool):
            if not isinstance(v, bool):
                raise Problem(400, f'{k} must be true or false.')
        else:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise Problem(400, f'{k} must be a number.')
            lo, hi = LIMITS[k]
            if not lo <= v <= hi:
                raise Problem(400, f'{k} must be between {lo} and {hi}.')
            v = round(float(v), 2) if k == 'speed' else int(v)
        clean[k] = v
    write(lambda c: [c.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                               (k, json.dumps(v))) for k, v in clean.items()])
    if 'storage_cap_mb' in clean:
        make_room(0)
    if 'refresh_minutes' in clean:
        wake_refresh.set()
    return get_settings()


# ------------------------------------------------------------------ serialisation

def _rel(path: Path) -> str:
    return path.resolve().relative_to(DATA.resolve()).as_posix()


def show_dict(r, counts=None):
    d = {'id': r['id'], 'title': r['title'] or urlsplit(r['feed_url']).hostname, 'author': r['author'],
         'feed_url': r['feed_url'], 'link': r['link'], 'auto_download': bool(r['auto_download']),
         'artwork': f'api/shows/{r["id"]}/art' if r['art_file'] else '', 'added_at': r['added_at'],
         'last_checked': r['last_checked'], 'last_error': r['last_error'] or None,
         'pending': r['last_checked'] == 0 and not r['last_error'],
         'source': 'youtube' if youtube.is_feed(r['feed_url']) else 'rss'}
    if counts is not None:
        d.update(counts)
    return d


def episode_dict(r, detail=False):
    d = {'id': r['id'], 'show_id': r['show_id'], 'show_title': r['show_title'] if 'show_title' in r.keys() else None,
         'title': r['title'], 'published': r['published'], 'duration': r['duration'],
         'position': round(r['position'], 1), 'position_at': r['position_at'], 'played': bool(r['played']),
         'in_inbox': bool(r['inbox']), 'skipped': bool(r['skipped']),
         'download': {'state': r['download'] or 'none', 'progress_bytes': r['progress'], 'size_bytes': r['file_size'] or r['length'],
                      'error': r['download_error'] or None},
         'file': r['file'] or None, 'audio': f'api/episodes/{r["id"]}/audio',
         'artwork': f'api/shows/{r["show_id"]}/art' if ('art_file' in r.keys() and r['art_file']) else ''}
    # Issue 27: the episode's own picture (falls back to the show art on the server) and its video when there is one.
    keys = r.keys()
    vid = _youtube_id(r['guid']) if 'guid' in keys else ''
    has_own = vid or ('image_url' in keys and r['image_url'])
    d['episode_art'] = f'api/episodes/{r["id"]}/art' if has_own else d['artwork']
    d['episode_art_wide'] = bool(vid)
    mime = (r['mime'] if 'mime' in keys else '') or ''
    d['video'] = ({'kind': 'youtube', 'id': vid} if vid else
                  {'kind': 'file', 'src': d['audio']} if mime.lower().startswith('video/') else None)
    if detail:
        d.update({
            'enclosure_url': r['enclosure_url'], 'mime': r['mime'], 'link': r['link'],
            'notes_html': r['notes'], 'notes_text': feeds.notes_text(r['notes']),
            'file_note': 'file is relative to the Podcasts app data folder (DATA_DIR, /data in the container).' if r['file'] else None,
            # v2 hook: transcripts will come from the installed Transcriber app (see README "Transcripts (v2)").
            'transcript': {'status': 'not_available', 'text': None, 'source': None,
                           'feed_transcript_url': r['transcript_url'] or None,
                           'planned': 'v2: transcribe the downloaded file with the Transcriber app'},
        })
    return d


EP_SELECT = ('SELECT e.*, s.title AS show_title, s.art_file AS art_file FROM episodes e JOIN shows s ON s.id=e.show_id ')


# ------------------------------------------------------------------ directory search

def _youtube_result(c, subscribed):
    cid = c['channel_id']
    return {'title': c['title'], 'author': c.get('handle') or 'YouTube', 'feed_url': youtube.channel_url(cid),
            'artwork': c.get('artwork') or '', 'genre': 'YouTube channel', 'subscribers': c.get('subscribers') or None,
            'source': 'youtube', 'channel_id': cid,
            'subscribed': youtube.feed_url(cid) in subscribed or youtube.channel_feed_url(cid) in subscribed,
            'show_id': subscribed.get(youtube.feed_url(cid)) or subscribed.get(youtube.channel_feed_url(cid))}


def _search_youtube(term, out):
    try:
        out.extend(youtube.search_channels(term, 6))
    except Exception:  # YouTube search is a bonus; Apple results never depend on it
        pass


def search_directory(term, limit=20):
    term = (term or '').strip() if isinstance(term, str) else ''
    if not term:
        raise Problem(400, 'Type a podcast name to search.')
    if len(term) > 200:
        raise Problem(400, 'That search is too long.')
    limit = max(1, min(int(limit or 20), 50))
    subscribed = {r['feed_url']: r['id'] for r in q('SELECT id, feed_url FROM shows')}
    if youtube.parse_ref(term) is not None:  # a channel URL or @handle: look that one channel up
        try:
            info = youtube.resolve(term)
        except FetchError as e:
            raise Problem(422, str(e)) from None
        c = {'channel_id': info['channel_id'], 'title': info['title'], 'artwork': info['image'],
             'handle': term if term.startswith('@') else ''}
        return {'query': term, 'results': [], 'youtube': [_youtube_result(c, subscribed)], 'source': 'YouTube'}
    if urlsplit(term).scheme in ('http', 'https'):
        return {'query': term, 'results': [], 'youtube': [], 'is_url': True}
    yt = []
    worker = threading.Thread(target=_search_youtube, args=(term, yt), daemon=True)
    worker.start()
    url = f'{SEARCH_URL}?media=podcast&entity=podcast&limit={limit}&term={quote(term)}'
    problem = None
    data = {}
    try:
        _status, body, _r = netfetch.get_bytes(url, 2 * MB, 'search')
        data = json.loads(body)
    except FetchError as e:
        problem = Problem(502, f'Podcast search is unavailable right now ({e}).')
    except ValueError:
        problem = Problem(502, 'Podcast search returned an unreadable answer.')
    worker.join(20)
    youtube_results = [_youtube_result(c, subscribed) for c in list(yt)]
    if problem and not youtube_results:
        raise problem
    results = []
    for item in data.get('results', []):
        feed = item.get('feedUrl')
        if not isinstance(feed, str) or urlsplit(feed).scheme not in ('http', 'https'):
            continue
        art = item.get('artworkUrl600') or item.get('artworkUrl100') or ''
        results.append({'title': str(item.get('collectionName') or item.get('trackName') or '')[:300],
                        'author': str(item.get('artistName') or '')[:300], 'feed_url': feed,
                        'artwork': art if isinstance(art, str) and art.startswith('https://') else '',
                        'genre': str(item.get('primaryGenreName') or '')[:80], 'episodes': item.get('trackCount'),
                        'itunes_id': item.get('collectionId'), 'subscribed': feed in subscribed,
                        'show_id': subscribed.get(feed), 'source': 'rss'})
    return {'query': term, 'results': results, 'youtube': youtube_results,
            'source': 'Apple Podcasts directory (iTunes Search API); YouTube channel search'}


# ------------------------------------------------------------------ subscribe / refresh

def _fetch_feed(url, etag='', last_modified=''):
    headers = {'Accept': 'application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5'}
    if etag:
        headers['If-None-Match'] = etag
    if last_modified:
        headers['If-Modified-Since'] = last_modified
    if youtube.is_feed(url):
        r = netfetch.open_url(url, headers=headers, timeout=25, allow=youtube.host_allowed)
    else:
        r = netfetch.open_url(url, headers=headers, timeout=25)
    try:
        if r.status == 304:
            return None, r
        if r.status >= 400:
            raise FetchError(f'The server answered {r.status} for that feed.')
        too_big = f'The feed is larger than {MAX_FEED_BYTES // MB} MB.'
        length = r.header('Content-Length')
        if length and length.isdigit() and int(length) > MAX_FEED_BYTES:
            raise FetchError(too_big)
        parser = feeds.FeedParser(r.url)
        total = 0
        while True:
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FEED_BYTES:
                raise FetchError(too_big)
            parser.feed(chunk)
        return parser.close(), r
    finally:
        r.close()


def _existing(*urls):
    for u in urls:
        row = q('SELECT * FROM shows WHERE feed_url=?', (u,), one=True)
        if row:
            return {'already_subscribed': True, 'show': show_dict(row, _counts(row['id']))}
    return None


def _subscribe_youtube(text):
    """A YouTube channel reference -> (feed url, parsed feed, response), or an 'already' answer."""
    try:
        info = youtube.resolve(text)
    except FetchError as e:
        raise Problem(422, str(e)) from None
    cid = info['channel_id']
    long_form, every = youtube.feed_url(cid), youtube.channel_feed_url(cid)
    already = _existing(long_form, every)
    if already:
        return already, None, None, None
    # YouTube's feed endpoints answer 404/500 intermittently: retry each once; with no long-form uploads list, the
    # channel feed is used (the parser skips Shorts).
    parsed = r = None
    last = None
    for url in (long_form, long_form, every, every):
        try:
            parsed, r = _fetch_feed(url)
            break
        except FetchError as e:
            last = e
            if not re.search(r'\b(404|5\d\d)\b', str(e)):
                raise Problem(422, str(e)) from None
            time.sleep(YOUTUBE_RETRY_SECONDS)
        except feeds.FeedError as e:
            raise Problem(422, str(e)) from None
    else:
        raise Problem(422, str(last)) from None
    if parsed is not None:
        parsed['title'] = info['title'] or parsed['title']
        parsed['author'] = parsed['author'] or info['title']
        parsed['image'] = info['image'] or parsed['image']
        parsed['link'] = info['url']
        parsed['description'] = parsed['description'] or feeds.sanitize_html(html.escape(info['description']))[:20000]
    return None, url, parsed, r


def subscribe(url, auto_download=None):
    if isinstance(url, str) and youtube.parse_ref(url) is not None:
        already, url, parsed, r = _subscribe_youtube(url)
        if already:
            return already
    else:
        try:
            url = netfetch.check_url(url)
        except FetchError as e:
            raise Problem(400, str(e)) from None
        already = _existing(url)
        if already:
            return already
        try:
            parsed, r = _fetch_feed(url)
        except FetchError as e:
            raise Problem(422, str(e)) from None
        except feeds.FeedError as e:
            raise Problem(422, str(e)) from None
    if parsed is None:
        raise Problem(422, 'The feed answered "not modified" to a first request.')
    if auto_download is None:
        auto_download = get_settings()['auto_download']

    def add(c):
        cur = c.execute('INSERT OR IGNORE INTO shows(feed_url, added_at, auto_download) VALUES(?,?,?)', (url, now(), int(bool(auto_download))))
        sid = cur.lastrowid if cur.rowcount else c.execute('SELECT id FROM shows WHERE feed_url=?', (url,)).fetchone()['id']
        _apply_feed(c, sid, parsed, r, first=True)
        c.execute('DELETE FROM unfollows WHERE feed_url=?', (url,))  # following again takes back the old 'less like this'
        return sid
    sid = write(add)
    threading.Thread(target=_cache_art, args=(sid,), daemon=True).start()
    wake_download.set()
    wake_art.set()
    row = q('SELECT * FROM shows WHERE id=?', (sid,), one=True)
    return {'already_subscribed': False, 'show': show_dict(row, _counts(sid))}


def _apply_feed(c, sid, parsed, r, first):
    # A feed that omits artwork/description/link (YouTube uploads feeds do) keeps what the show already has.
    c.execute("UPDATE shows SET title=?, author=?, description=CASE WHEN ?<>'' THEN ? ELSE description END, "
              "image_url=CASE WHEN ?<>'' THEN ? ELSE image_url END, link=CASE WHEN ?<>'' THEN ? ELSE link END, "
              'last_checked=?, last_error=?, etag=?, last_modified=? WHERE id=?',
              (parsed['title'], parsed['author'], parsed['description'], parsed['description'], parsed['image'], parsed['image'],
               parsed['link'], parsed['link'], now(), '',
               (r.header('ETag') or '')[:300], (r.header('Last-Modified') or '')[:100], sid))
    auto = c.execute('SELECT auto_download FROM shows WHERE id=?', (sid,)).fetchone()['auto_download']
    eps = sorted(parsed['episodes'], key=lambda e: e['published'], reverse=True)
    t = now()
    new_ids = []
    for e in eps:
        cur = c.execute('INSERT OR IGNORE INTO episodes(show_id, guid, title, published, duration, enclosure_url, mime, length, notes, link, image_url, transcript_url, first_seen) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (sid, e['guid'], e['title'], e['published'], e['duration'], e['url'], e['mime'], e['length'], e['notes'], e['link'], e['image'], e['transcript_url'], t))
        if cur.rowcount:
            new_ids.append(cur.lastrowid)
        else:
            # image_url: backfills episodes stored before their own picture was used (issue 27); a feed that drops it keeps the old one
            c.execute('UPDATE episodes SET title=?, published=?, duration=CASE WHEN ?>0 THEN ? ELSE duration END, enclosure_url=?, mime=?, length=?, notes=?, link=?, transcript_url=?, '
                      "image_url=CASE WHEN ?<>'' THEN ? ELSE image_url END WHERE show_id=? AND guid=?",
                      (e['title'], e['published'], e['duration'], e['duration'], e['url'], e['mime'], e['length'], e['notes'], e['link'], e['transcript_url'],
                       e['image'], e['image'], sid, e['guid']))
    # First fetch: only the newest episode goes to Up next (and downloads); older ones are the back catalogue.
    inbox_ids = new_ids[:1] if first else new_ids
    for eid in inbox_ids:
        c.execute('UPDATE episodes SET inbox=1 WHERE id=?', (eid,))
        if auto:
            c.execute("UPDATE episodes SET download='queued', queued_at=? WHERE id=? AND download IN ('', 'failed')", (t, eid))
    return new_ids


def refresh_show(sid):
    row = q('SELECT * FROM shows WHERE id=?', (sid,), one=True)
    if not row:
        raise Problem(404, 'Show not found.')
    first = row['last_checked'] == 0 and not q('SELECT 1 FROM episodes WHERE show_id=? LIMIT 1', (sid,), one=True)
    try:
        parsed, r = _fetch_feed(row['feed_url'], row['etag'], row['last_modified'])
    except (FetchError, feeds.FeedError) as e:
        write(lambda c: c.execute('UPDATE shows SET last_checked=?, last_error=? WHERE id=?', (now(), str(e)[:300], sid)))
        return {'show_id': sid, 'ok': False, 'error': str(e), 'new_episodes': 0}
    if parsed is None:
        write(lambda c: c.execute("UPDATE shows SET last_checked=?, last_error='' WHERE id=?", (now(), sid)))
        if not row['art_file'] and row['image_url']:  # an unchanged feed still gets its missing artwork (issue 43)
            threading.Thread(target=_cache_art, args=(sid,), daemon=True).start()
        return {'show_id': sid, 'ok': True, 'new_episodes': 0, 'not_modified': True}
    new = write(lambda c: _apply_feed(c, sid, parsed, r, first))
    if not row['art_file'] or (parsed['image'] and row['image_url'] != parsed['image']):
        threading.Thread(target=_cache_art, args=(sid,), daemon=True).start()
    if new:
        wake_download.set()
        wake_art.set()  # new episodes' pictures are fetched now, in the background (issue 37)
    return {'show_id': sid, 'ok': True, 'new_episodes': len(new)}


def refresh_all(force=False):
    every = get_settings()['refresh_minutes'] * 60
    out = []
    _state['refreshing'] = True
    try:
        for row in q('SELECT id, last_checked FROM shows ORDER BY last_checked'):
            if force or now() - row['last_checked'] >= every:
                out.append(refresh_show(row['id']))
    finally:
        _state['refreshing'] = False
        _state['last_refresh'] = now()
    return {'refreshed': len(out), 'new_episodes': sum(r.get('new_episodes', 0) for r in out),
            'errors': [r for r in out if not r.get('ok')]}


def _cache_art(sid):
    row = q('SELECT image_url, feed_url FROM shows WHERE id=?', (sid,), one=True)
    if not row or not row['image_url']:
        return
    got = _fetch_image(row['image_url'], youtube.is_feed(row['feed_url']))
    if not got:
        return
    body, ctype = got
    path = ART_DIR / f'{sid}.img'
    tmp = ART_DIR / f'.{sid}.tmp'
    tmp.write_bytes(body)
    os.replace(tmp, path)
    (ART_DIR / f'{sid}.type').write_text(ctype)
    _drop_thumbs(f's{sid}')
    write(lambda c: c.execute('UPDATE shows SET art_file=? WHERE id=?', (_rel(path), sid)))
    for px in (160, ART_DEFAULT_SIZE):
        _thumb(path, f's{sid}', px)


def art_size(raw):
    """The served size for a ?size= value: one of ART_SIZES, the default for anything else."""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return ART_DEFAULT_SIZE
    return n if n in ART_SIZES else ART_DEFAULT_SIZE


_thumb_gate = threading.BoundedSemaphore(2)  # resizing a 3000 px JPEG is cheap, but never more than two at once


def _drop_thumbs(key):
    for px in ART_SIZES:
        (THUMB_DIR / f'{key}-{px}.jpg').unlink(missing_ok=True)


def _thumb(src, key, px):
    """-> bytes of a JPEG whose short side is px, made once and cached under art/thumb/; None when the original is
    already that small or cannot be resized (no Pillow, unreadable file): the caller serves the original then."""
    dst = THUMB_DIR / f'{key}-{px}.jpg'
    try:
        if dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
            return dst.read_bytes()
    except OSError:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    Image.MAX_IMAGE_PIXELS = 64_000_000  # bigger is a broken or hostile file: serve the (16 MB capped) original
    with _thumb_gate:
        try:
            with Image.open(src) as im:
                w, h = im.size
                scale = px / min(w, h)
                if scale >= 1:
                    return None
                size = (max(1, round(w * scale)), max(1, round(h * scale)))
                im.draft('RGB', size)  # JPEG: decode at 1/2, 1/4 or 1/8 scale, so a 3000 px picture costs little
                if im.mode in ('RGBA', 'LA', 'P', 'PA'):
                    rgba = im.convert('RGBA')
                    flat = Image.new('RGB', rgba.size, (255, 255, 255))
                    flat.paste(rgba, mask=rgba.getchannel('A'))
                    im2 = flat
                else:
                    im2 = im.convert('RGB')
                im2 = im2.resize(size, Image.LANCZOS)
                THUMB_DIR.mkdir(parents=True, exist_ok=True)
                tmp = THUMB_DIR / f'.{key}-{px}.{threading.get_ident()}.tmp'
                im2.save(tmp, 'JPEG', quality=82, optimize=True, progressive=True)
                os.replace(tmp, dst)
                return dst.read_bytes()
        except Exception:  # a picture the resizer can't read is still served as it came
            return None


def _serve(path, tfile, key, px):
    data = _thumb(path, key, px)
    if data is not None:
        return data, 'image/jpeg'
    return path.read_bytes(), (tfile.read_text() if tfile.is_file() else 'image/jpeg')


def art(sid, px=ART_DEFAULT_SIZE):
    row = q('SELECT art_file FROM shows WHERE id=?', (sid,), one=True)
    if not row or not row['art_file']:
        raise Problem(404, 'No artwork.')
    path = (DATA / row['art_file']).resolve()
    if ART_DIR.resolve() not in path.parents or not path.is_file():
        raise Problem(404, 'No artwork.')
    return _serve(path, ART_DIR / f'{sid}.type', f's{sid}', px)


def _youtube_id(guid):
    m = YT_GUID.match(guid or '')
    return m.group(1) if m else ''


IMAGE_TYPES = ('image/jpeg', 'image/png', 'image/webp', 'image/gif')
UNTYPED = ('', 'application/octet-stream', 'binary/octet-stream')  # some hosts (Anchor's CloudFront) serve art like this


def sniff_image(body):
    """-> the image type its first bytes show (JPEG, PNG, GIF, WebP), else None."""
    if body[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if body[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if body[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if body[:4] == b'RIFF' and body[8:12] == b'WEBP':
        return 'image/webp'
    return None


def _fetch_image(url, youtube_only):
    """-> (bytes, content type) or None. YouTube pictures only from YouTube's image hosts. A picture served without an
    image type (application/octet-stream) is kept when its bytes are a JPEG/PNG/WebP/GIF, under that type (issue 43)."""
    try:
        r = netfetch.open_url(url, timeout=20, allow=youtube.host_allowed) if youtube_only else netfetch.open_url(url, timeout=20)
        try:
            ctype = (r.header('Content-Type') or '').split(';')[0].strip().lower()
            if r.status != 200 or (ctype not in IMAGE_TYPES and ctype not in UNTYPED):
                return None
            body = r.read_capped(MAX_ART_BYTES, 'artwork')
        finally:
            r.close()
    except FetchError:
        return None
    if ctype not in IMAGE_TYPES:
        ctype = sniff_image(body)
        if not ctype:
            return None
    return body, ctype


_ep_art_locks = {}
_ep_art_guard = threading.Lock()


def _ep_art_lock(eid):
    # one fetch per episode at a time; different episodes fetch side by side
    with _ep_art_guard:
        if len(_ep_art_locks) > 512:
            _ep_art_locks.clear()
        return _ep_art_locks.setdefault(eid, threading.Lock())


def _ep_art_paths(eid):
    return EP_ART_DIR / f'{eid}.img', EP_ART_DIR / f'{eid}.type', EP_ART_DIR / f'{eid}.none'


def _ep_art_due(eid):
    path, _, none = _ep_art_paths(eid)
    return not path.is_file() and not (none.is_file() and time.time() - none.stat().st_mtime < EP_ART_RETRY_SECONDS)


def fetch_episode_art(eid):
    """Fetch and cache one episode's own picture (issue 27): its feed image, or for a YouTube video the 16:9 thumbnail
    (maxresdefault, else hqdefault). Runs in the art worker (issue 37), never while a screen waits."""
    r = q('SELECT e.id, e.guid, e.image_url, s.feed_url FROM episodes e JOIN shows s ON s.id=e.show_id WHERE e.id=?', (eid,), one=True)
    if not r:
        return
    path, tfile, none = _ep_art_paths(eid)
    vid = _youtube_id(r['guid'])
    with _ep_art_lock(eid):
        if not _ep_art_due(eid):
            return
        urls = []
        if vid:
            urls = [f'https://i.ytimg.com/vi/{vid}/maxresdefault.jpg', f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg']
        if r['image_url'] and r['image_url'] not in urls:
            urls.append(r['image_url'])
        got = None
        for url in urls:
            got = _fetch_image(url, bool(vid) or youtube.is_feed(r['feed_url']))
            if got:
                break
        EP_ART_DIR.mkdir(parents=True, exist_ok=True)
        if got:
            tmp = EP_ART_DIR / f'.{eid}.tmp'
            tmp.write_bytes(got[0])
            os.replace(tmp, path)
            tfile.write_text(got[1])
            none.unlink(missing_ok=True)
            _drop_thumbs(f'e{eid}')
        else:
            none.write_text('')
    if path.is_file():
        _thumb(path, f'e{eid}', 160)  # the row size, so the first screen reads it straight from disk


def episode_art(eid, px=ART_DEFAULT_SIZE):
    """-> (bytes, content type, final). The episode's cached picture at px; the show artwork when it has none. A picture
    not fetched yet is queued for the art worker and the show artwork is served meanwhile (final=False: short cache)."""
    r = q('SELECT id, show_id FROM episodes WHERE id=?', (eid,), one=True)
    if not r:
        raise Problem(404, 'Episode not found.')
    path, tfile, _ = _ep_art_paths(eid)
    if path.is_file():
        return (*_serve(path, tfile, f'e{eid}', px), True)
    final = not _ep_art_due(eid)
    if not final:
        want_episode_art(eid)
    return (*art(r['show_id'], px), final)


_art_queue = []  # episode ids a screen asked for before their picture was fetched; served before the backfill
_art_queue_lock = threading.Lock()


def want_episode_art(eid):
    with _art_queue_lock:
        if eid not in _art_queue:
            _art_queue.append(eid)
            del _art_queue[:-500]
    wake_art.set()


def _art_backlog():
    """Episodes whose own picture should be on disk before anyone looks: each show's newest episodes, Up next and
    anything started, newest first."""
    rows = q("SELECT id, guid, image_url, inbox, position, played, rn FROM (SELECT id, guid, image_url, inbox, position, played, "
             'published, ROW_NUMBER() OVER (PARTITION BY show_id ORDER BY published DESC) rn FROM episodes WHERE skipped=0) '
             'ORDER BY published DESC')
    out = []
    for r in rows:
        if not (r['image_url'] or _youtube_id(r['guid'])):
            continue
        if r['rn'] <= EP_ART_PREFETCH_PER_SHOW or r['inbox'] or (r['position'] and not r['played']):
            if _ep_art_due(r['id']):
                out.append(r['id'])
    return out


def _next_wanted():
    with _art_queue_lock:
        return _art_queue.pop(0) if _art_queue else None


def _fetch_art_safely(eid):
    try:
        fetch_episode_art(eid)
    except Exception:  # never retry a broken one in a tight loop: it falls back to the show art for a day
        try:
            EP_ART_DIR.mkdir(parents=True, exist_ok=True)
            _ep_art_paths(eid)[2].write_text('')
        except OSError:
            pass


def _art_loop():
    time.sleep(2)
    last = None
    while True:
        try:
            eid = _next_wanted()
            if eid is not None:
                _fetch_art_safely(eid)
                continue
            backlog = _art_backlog()
            if backlog and backlog == last:  # nothing could be saved (disk full?): try again later
                backlog = []
            last = backlog
            for eid in backlog:
                while (wanted := _next_wanted()) is not None:  # a screen waiting on a picture goes first
                    _fetch_art_safely(wanted)
                _fetch_art_safely(eid)
            if not backlog:
                wake_art.wait(300)
                wake_art.clear()
        except Exception:  # never let the worker die
            time.sleep(5)


def _drop_episode_art(ids):
    for eid in ids:
        for ext in ('img', 'type', 'none'):
            (EP_ART_DIR / f'{eid}.{ext}').unlink(missing_ok=True)
        _drop_thumbs(f'e{eid}')


def unsubscribe(sid, undo=False):
    """Stop following a show. Unless this only undoes a follow made a moment ago (undo=true: Discover's Follow toggle
    or a toast's Undo), it is remembered as a mild 'less like this' for Discover."""
    row = q('SELECT * FROM shows WHERE id=?', (sid,), one=True)
    if not row:
        raise Problem(404, 'Show not found.')

    def go(c):
        if not undo:
            m = c.execute('SELECT itunes_id, genres FROM show_meta WHERE feed_url=?', (row['feed_url'],)).fetchone()
            c.execute('INSERT INTO unfollows(feed_url, title, genres, itunes_id, at) VALUES(?,?,?,?,?) ON CONFLICT(feed_url) DO UPDATE SET '
                      'title=excluded.title, genres=excluded.genres, itunes_id=excluded.itunes_id, at=excluded.at',
                      (row['feed_url'], row['title'], m['genres'] if m else '[]', m['itunes_id'] if m else 0, now()))
        c.execute('DELETE FROM shows WHERE id=?', (sid,))
    ep_ids = [x['id'] for x in q('SELECT id FROM episodes WHERE show_id=?', (sid,))]
    write(go)
    _drop_episode_art(ep_ids)
    shutil.rmtree(EPISODES_DIR / str(sid), ignore_errors=True)
    for name in (f'{sid}.img', f'{sid}.type'):
        (ART_DIR / name).unlink(missing_ok=True)
    _drop_thumbs(f's{sid}')
    return {'unsubscribed': sid, 'title': row['title']}


def update_show(sid, args):
    if not q('SELECT 1 FROM shows WHERE id=?', (sid,), one=True):
        raise Problem(404, 'Show not found.')
    if 'auto_download' in args:
        if not isinstance(args['auto_download'], bool):
            raise Problem(400, 'auto_download must be true or false.')
        write(lambda c: c.execute('UPDATE shows SET auto_download=? WHERE id=?', (int(args['auto_download']), sid)))
    return show_detail(sid, limit=0)


def import_opml(text):
    if not isinstance(text, str) or not text.strip():
        raise Problem(400, 'Choose an OPML file exported from another podcast app.')
    data = text.encode('utf-8', 'replace')
    if len(data) > MAX_OPML_BYTES:
        raise Problem(413, 'That OPML file is larger than 2 MB.')
    try:
        items = feeds.parse_opml(data)
    except feeds.FeedError as e:
        raise Problem(422, str(e)) from None
    auto = int(bool(get_settings()['auto_download']))
    added, skipped = 0, 0
    for it in items:
        try:
            url = netfetch.check_url(it['url'])
        except FetchError:
            skipped += 1
            continue
        def ins(c, url=url, title=it['title']):
            return c.execute('INSERT OR IGNORE INTO shows(feed_url, title, added_at, auto_download) VALUES(?,?,?,?)', (url, title, now(), auto)).rowcount
        if write(ins):
            added += 1
        else:
            skipped += 1
    wake_refresh.set()
    return {'found': len(items), 'added': added, 'skipped': skipped,
            'note': 'New shows load in the background over the next minute or two.'}


def export_opml():
    return feeds.build_opml([dict(r) for r in q('SELECT title, feed_url FROM shows ORDER BY title COLLATE NOCASE')])


# ------------------------------------------------------------------ reading

def _counts(sid):
    r = q("SELECT COUNT(*) n, SUM(played=0) unplayed, SUM(inbox=1 AND played=0 AND skipped=0) new, SUM(download='done') downloaded, "
          'SUM(skipped=1 AND played=0) skipped, MAX(published) latest FROM episodes WHERE show_id=?', (sid,), one=True)
    return {'episodes': r['n'] or 0, 'unplayed': r['unplayed'] or 0, 'new': r['new'] or 0,
            'downloaded': r['downloaded'] or 0, 'skipped': r['skipped'] or 0, 'latest': r['latest'] or 0}


def list_shows():
    return {'shows': [show_dict(r, _counts(r['id'])) for r in q('SELECT * FROM shows ORDER BY title COLLATE NOCASE')]}


def show_detail(sid, limit=100, offset=0):
    row = q('SELECT * FROM shows WHERE id=?', (sid,), one=True)
    if not row:
        raise Problem(404, 'Show not found.')
    limit = max(0, min(int(limit), 500))
    offset = max(0, int(offset))
    eps = q(EP_SELECT + 'WHERE e.show_id=? ORDER BY e.published DESC, e.id DESC LIMIT ? OFFSET ?', (sid, limit, offset)) if limit else []
    d = show_dict(row, _counts(sid))
    d['description_html'] = row['description']
    return {'show': d, 'episodes': [episode_dict(e) for e in eps], 'offset': offset}


INBOX_KINDS = ('podcast', 'youtube')
INBOX_STATES = ('started', 'unplayed')
INBOX_SORTS = ('newest', 'oldest')
_SHORT_TAIL = re.compile(r'\s+(?:podcast|show|pod)\s*$', re.I)


def short_title(title):
    """A chip-sized show name: 'The Tucker Carlson Show' -> 'Tucker Carlson', 'Joe Armstrong - AI & X' -> 'Joe Armstrong'."""
    t = ' '.join((title or '').split())
    full = t
    t = re.split(r'\s+[-–—|:]\s+|:\s+|\s+\(', t, maxsplit=1)[0]
    t = re.sub(r'^the\s+', '', t, flags=re.I)
    t = _SHORT_TAIL.sub('', t).strip()
    return t or full


def _show_kind(feed_url):
    return 'youtube' if youtube.is_feed(feed_url) else 'podcast'


def inbox(limit=100, show_id=None, kind=None, state=None, sort=None, since=None, query=None):
    """Up next. Optional filters: show_id (one show), kind ('podcast'|'youtube'), state ('started'|'unplayed'),
    since (unix seconds: only episodes published at or after it). sort ('newest' default | 'oldest') orders `new` by
    publish date; `continue` stays most recently listened first. `filters` always describes the whole, unfiltered
    Up next so a screen can draw its chips from one call."""
    if sort not in (None, '') and sort not in INBOX_SORTS:
        raise Problem(400, "sort must be 'newest' or 'oldest'.")
    sort = sort or 'newest'
    if since not in (None, ''):
        try:
            since = int(float(since))
        except (TypeError, ValueError):
            raise Problem(400, 'since must be a unix time in seconds.') from None
        if since < 0:
            raise Problem(400, 'since must be a unix time in seconds.')
    else:
        since = None
    if kind == 'rss':
        kind = 'podcast'
    if kind not in (None, '') and kind not in INBOX_KINDS:
        raise Problem(400, "kind must be 'podcast' or 'youtube'.")
    if state not in (None, '') and state not in INBOX_STATES:
        raise Problem(400, "state must be 'started' or 'unplayed'.")
    if show_id not in (None, ''):
        try:
            show_id = int(show_id)
        except (TypeError, ValueError):
            raise Problem(400, 'show_id must be a whole number.') from None
    else:
        show_id = None
    kind, state = kind or None, state or None
    terms = search_terms(query)
    limit = max(1, min(int(limit), 500))
    cont = q(EP_SELECT + 'WHERE e.position>0 AND e.played=0 AND e.skipped=0 ORDER BY e.position_at DESC LIMIT 20')
    seen = {r['id'] for r in cont}
    new = [r for r in q(EP_SELECT + 'WHERE e.inbox=1 AND e.played=0 AND e.skipped=0 ORDER BY e.published DESC, e.id DESC') if r['id'] not in seen]
    shows = {r['id']: r for r in q('SELECT id, title, feed_url, art_file FROM shows')}
    kinds = {sid: _show_kind(r['feed_url']) for sid, r in shows.items()}
    # facets over everything in Up next, before filtering
    facet = {}
    for r in cont + new:
        f = facet.setdefault(r['show_id'], {'count': 0, 'started': 0, 'latest': 0})
        f['count'] += 1
        f['started'] += r['id'] in seen
        f['latest'] = max(f['latest'], r['published'] or 0)
    chips = []
    for sid, f in sorted(facet.items(), key=lambda kv: (-kv[1]['latest'], kv[0])):
        s = shows.get(sid)
        if not s:
            continue
        title = s['title'] or urlsplit(s['feed_url']).hostname
        chips.append({'id': sid, 'title': title, 'short_title': short_title(title), 'kind': kinds[sid],
                      'artwork': f'api/shows/{sid}/art' if s['art_file'] else '',
                      'unplayed': f['count'], 'started': f['started'], 'latest': f['latest']})
    kind_counts = {k: sum(c['unplayed'] for c in chips if c['kind'] == k) for k in INBOX_KINDS}
    filters = {'shows': chips, 'kinds': kind_counts, 'started': len(cont), 'unplayed': len(new), 'total': len(cont) + len(new)}
    if show_id is not None:
        cont = [r for r in cont if r['show_id'] == show_id]
        new = [r for r in new if r['show_id'] == show_id]
    if kind:
        cont = [r for r in cont if kinds.get(r['show_id']) == kind]
        new = [r for r in new if kinds.get(r['show_id']) == kind]
    if state == 'started':
        new = []
    elif state == 'unplayed':
        cont = []
    if since is not None:
        cont = [r for r in cont if (r['published'] or 0) >= since]
        new = [r for r in new if (r['published'] or 0) >= since]
    if terms:
        cont = [r for r in cont if matches_terms(r, terms, r['show_title'])]
        new = [r for r in new if matches_terms(r, terms, r['show_title'])]
    if sort == 'oldest':
        new = sorted(new, key=lambda r: (r['published'] or 0, r['id']))
    np = now_playing()
    return {'continue': [episode_dict(r) for r in cont], 'new': [episode_dict(r) for r in new[:limit]], 'now_playing': np,
            'filter': {'show_id': show_id, 'kind': kind, 'state': state, 'sort': sort, 'since': since, 'q': ' '.join(terms)},
            'filters': filters}


FEED_STATES = ('unplayed', 'started', 'played', 'skipped', 'all')
_FEED_WHERE = {'unplayed': '(e.inbox=1 OR e.position>0) AND e.played=0 AND e.skipped=0',
               'started': 'e.position>0 AND e.played=0 AND e.skipped=0',
               'played': 'e.played=1',
               'skipped': 'e.skipped=1 AND e.played=0',
               'all': '1=1'}
SEARCH_MAX = 200


def search_terms(text):
    """Words of a search (0.4.1), case-folded; every word must appear in the episode title, show name or notes."""
    if text is None:
        return []
    if not isinstance(text, str):
        raise Problem(400, 'q must be text.')
    text = ' '.join(text.split())
    if len(text) > SEARCH_MAX:
        raise Problem(400, f'q is longer than {SEARCH_MAX} characters.')
    return [_Term(w) for w in text.split(' ') if w][:8]


class _Term(str):
    """A case-folded search word that remembers whether the typed word was plain ASCII (then SQLite's LIKE, which is
    case-insensitive for ASCII, can match it; 'Straße' folds to 'strasse' and must go through pc_fold instead)."""
    def __new__(cls, word):
        t = super().__new__(cls, word.casefold())
        t.plain = word.isascii()
        return t


def _search_sql(terms):
    """SQL + args: each term in title, show title or notes (case-insensitive, Unicode-aware via pc_fold)."""
    where, args = '', []
    for t in terms:
        if t.plain:  # LIKE is case-insensitive for ASCII and runs in C
            pat = '%' + t.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            where += " AND (e.title LIKE ? ESCAPE '\\' OR s.title LIKE ? ESCAPE '\\' OR e.notes LIKE ? ESCAPE '\\')"
        else:
            pat = t
            where += ' AND (instr(pc_fold(e.title), ?) OR instr(pc_fold(s.title), ?) OR instr(pc_fold(e.notes), ?))'
        args += [pat, pat, pat]
    return where, args


def matches_terms(row, terms, show_title=''):
    hay = ' '.join([(row['title'] or ''), show_title or '', (row['notes'] or '')]).casefold()
    return all(t in hay for t in terms)


def feed(show_id=None, state=None, sort=None, limit=100, offset=0, query=None):
    """The screen's one list (0.3): episodes from followed shows in publish order, started ones included in place.
    state 'unplayed' (default: new + started, not finished, not skipped), 'started', 'played', 'skipped' or 'all'; optional show_id;
    optional query (API/MCP `q`, 0.4.1: words searched case-insensitively in episode titles, show names and show notes, across every episode of
    the followed shows that the other filters allow); sort 'newest' (default) | 'oldest'; paged with limit/offset.
    'shows' lists every followed show, newest episode first."""
    state = state or 'unplayed'
    if state not in FEED_STATES:
        raise Problem(400, "state must be 'unplayed', 'started', 'played', 'skipped' or 'all'.")
    terms = search_terms(query)
    sort = sort or 'newest'
    if sort not in INBOX_SORTS:
        raise Problem(400, "sort must be 'newest' or 'oldest'.")
    if show_id not in (None, ''):
        try:
            show_id = int(show_id)
        except (TypeError, ValueError):
            raise Problem(400, 'show_id must be a whole number.') from None
    else:
        show_id = None
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    where, args = _FEED_WHERE[state], []
    if show_id is not None:
        where += ' AND e.show_id=?'
        args.append(show_id)
    if terms:
        extra, more = _search_sql(terms)
        where += extra
        args += more
    order = 'e.published ASC, e.id ASC' if sort == 'oldest' else 'e.published DESC, e.id DESC'
    total = q('SELECT COUNT(*) n FROM episodes e JOIN shows s ON s.id=e.show_id WHERE ' + where, args, one=True)['n']
    rows = q(EP_SELECT + 'WHERE ' + where + ' ORDER BY ' + order + ' LIMIT ? OFFSET ?', args + [limit, offset])
    waiting = {r['show_id']: r['n'] for r in q('SELECT show_id, COUNT(*) n FROM episodes e WHERE ' + _FEED_WHERE['unplayed'] + ' GROUP BY show_id')}
    shows = []
    tastes = {r['feed_url']: r['value'] for r in q('SELECT feed_url, value FROM taste')}
    for s in q('SELECT s.*, (SELECT MAX(published) FROM episodes WHERE show_id=s.id) latest FROM shows s '
               'ORDER BY latest IS NULL, latest DESC, s.id'):
        d = show_dict(s)
        d.update({'short_title': short_title(d['title']), 'latest': s['latest'] or 0, 'unplayed': waiting.get(s['id'], 0),
                  'taste': tastes.get(s['feed_url'], 0)})
        shows.append(d)
    return {'episodes': [episode_dict(r) for r in rows], 'total': total, 'offset': offset,
            'filter': {'show_id': show_id, 'state': state, 'sort': sort, 'q': ' '.join(terms)}, 'shows': shows, 'now_playing': now_playing()}


def now_playing():
    r = q(EP_SELECT + 'WHERE e.position_at>0 ORDER BY e.position_at DESC LIMIT 1', one=True)
    return episode_dict(r) if r else None


def episode(eid):
    r = q(EP_SELECT + 'WHERE e.id=?', (eid,), one=True)
    if not r:
        raise Problem(404, 'Episode not found.')
    return episode_dict(r, detail=True)


def _ep_row(eid):
    r = q('SELECT * FROM episodes WHERE id=?', (eid,), one=True)
    if not r:
        raise Problem(404, 'Episode not found.')
    return r


# ------------------------------------------------------------------ playback state

def set_progress(eid, args):
    _ep_row(eid)
    pos = args.get('position')
    if isinstance(pos, bool) or not isinstance(pos, (int, float)) or pos < 0 or pos > 200000:
        raise Problem(400, 'position must be seconds (a number).')
    dur = args.get('duration')
    completed = args.get('completed') is True
    t = now()

    def go(c):
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and 0 < dur < 200000:
            c.execute('UPDATE episodes SET duration=? WHERE id=? AND (duration=0 OR ABS(duration-?)>5)', (int(dur), eid, dur))
        if completed:
            c.execute('UPDATE episodes SET played=1, played_at=?, inbox=0, position=0, position_at=?, skipped=0 WHERE id=?', (t, t, eid))
        else:
            # Listening to a skipped episode is choosing it after all: it returns to the feed.
            c.execute('UPDATE episodes SET position=?, position_at=?, skipped=CASE WHEN ?>0 THEN 0 ELSE skipped END WHERE id=?',
                      (float(pos), t, float(pos), eid))
    write(go)
    return episode(eid)


def mark(eid, played, inbox_flag=None, skipped=None):
    if not isinstance(played, bool) and played is not None:
        raise Problem(400, 'played must be true or false.')
    if not isinstance(skipped, bool) and skipped is not None:
        raise Problem(400, 'skipped must be true or false.')
    if played is None and skipped is None and inbox_flag is None:
        raise Problem(400, 'Send played and/or skipped (true or false).')
    _ep_row(eid)
    t = now()
    if skipped is not None:
        skip(eid, skipped)

    def go(c):
        if played is True:
            c.execute('UPDATE episodes SET played=1, played_at=?, inbox=0, position=0, skipped=0 WHERE id=?', (t, eid))
        elif played is False:
            c.execute('UPDATE episodes SET played=0, played_at=0, position=0 WHERE id=?', (eid,))
        if isinstance(inbox_flag, bool):
            c.execute('UPDATE episodes SET inbox=? WHERE id=?', (int(inbox_flag), eid))
    write(go)
    return episode(eid)


# ------------------------------------------------------------------ skip (dismiss from the feed without playing)

def _skip_rows(c, rows, t):
    for r in rows:
        if r['skipped'] or r['played']:
            continue
        dl = r['download'] or ''
        started = r['position'] > 0
        # A queued or running download stops now; a finished file stays through the Undo window, then goes.
        if not started and dl in ('queued', 'downloading', 'failed'):
            c.execute("UPDATE episodes SET download='', progress=0, download_error='' WHERE id=?", (r['id'],))
        c.execute('UPDATE episodes SET skipped=1, skipped_at=?, skip_download=? WHERE id=?',
                  (t, '' if started else ('' if dl == 'failed' else dl), r['id']))


def _unskip_rows(c, rows):
    t = now()
    requeue = False
    for r in rows:
        if not r['skipped']:
            continue
        c.execute("UPDATE episodes SET skipped=0, skipped_at=0, skip_download='' WHERE id=?", (r['id'],))
        # Undo puts back a download the skip cancelled (a finished file still on disk needs nothing).
        if r['skip_download'] in ('queued', 'downloading', 'done') and (r['download'] or '') == '':
            c.execute("UPDATE episodes SET download='queued', download_error='', queued_at=? WHERE id=?", (t, r['id']))
            requeue = True
    return requeue


def skip(eid, skipped=True):
    """Skip (or un-skip) one episode: hidden from the feed and Up next, not marked played. Idempotent."""
    if not isinstance(skipped, bool):
        raise Problem(400, 'skipped must be true or false.')
    r = _ep_row(eid)
    if skipped:
        write(lambda c: _skip_rows(c, [r], now()))
    elif write(lambda c: _unskip_rows(c, [r])):
        wake_download.set()
    return episode(eid)


def skip_all(sid, skipped=True, episode_ids=None):
    """Skip every episode of a show that is waiting in the feed; skipped=false with episode_ids (from the skip
    answer) undoes exactly that batch, without episode_ids it brings back every skipped episode of the show."""
    if not isinstance(skipped, bool):
        raise Problem(400, 'skipped must be true or false.')
    if not q('SELECT 1 FROM shows WHERE id=?', (sid,), one=True):
        raise Problem(404, 'Show not found.')
    if episode_ids is not None:
        if not isinstance(episode_ids, list) or len(episode_ids) > 5000 or any(isinstance(i, bool) or not isinstance(i, int) for i in episode_ids):
            raise Problem(400, 'episode_ids must be a list of episode ids.')
    if skipped:
        rows = q('SELECT * FROM episodes e WHERE e.show_id=? AND ' + _FEED_WHERE['unplayed'], (sid,))
        write(lambda c: _skip_rows(c, rows, now()))
    else:
        rows = q('SELECT * FROM episodes WHERE show_id=? AND skipped=1', (sid,))
        if episode_ids is not None:
            want = set(episode_ids)
            rows = [r for r in rows if r['id'] in want]
        if write(lambda c: _unskip_rows(c, rows)):
            wake_download.set()
    return {'show_id': sid, 'skipped': skipped, 'count': len(rows), 'episode_ids': [r['id'] for r in rows]}


def sweep_skipped(grace=None):
    """Delete finished downloads of skipped, unstarted episodes once the Undo window has passed."""
    grace = SKIP_GRACE_SECONDS if grace is None else grace
    rows = q("SELECT * FROM episodes WHERE skipped=1 AND played=0 AND position=0 AND download='done' AND skipped_at<=?", (now() - grace,))
    for r in rows:
        write(lambda c, r=r: _remove_file(c, r))
    return len(rows)


# ------------------------------------------------------------------ downloads

def storage_used():
    r = q("SELECT COALESCE(SUM(file_size),0) s FROM episodes WHERE download='done'", one=True)
    return r['s']


def queue_download(eid):
    r = _ep_row(eid)
    if r['download'] != 'done':
        write(lambda c: c.execute("UPDATE episodes SET download='queued', download_error='', queued_at=? WHERE id=?", (now(), eid)))
        wake_download.set()
    return episode(eid)


def _remove_file(c, r):
    if r['file']:
        path = (DATA / r['file']).resolve()
        if EPISODES_DIR.resolve() in path.parents:
            path.unlink(missing_ok=True)
    c.execute("UPDATE episodes SET download='', file='', file_size=0, progress=0, download_error='' WHERE id=?", (r['id'],))


def delete_download(eid):
    r = _ep_row(eid)
    write(lambda c: _remove_file(c, r))
    return episode(eid)


def make_room(need, for_episode=None):
    """Free space for `need` bytes under the storage cap. Played downloads go first (oldest
    played first), then unplayed, not-started episodes older than the one being fetched."""
    cap = get_settings()['storage_cap_mb'] * MB
    used = storage_used()
    if used + need <= cap:
        return True
    exclude = for_episode['id'] if for_episode else -1
    newer_than = for_episode['published'] if for_episode else 1 << 62
    victims = list(q("SELECT * FROM episodes WHERE download='done' AND skipped=1 AND played=0 AND position=0 AND id<>? ORDER BY skipped_at", (exclude,)))
    victims += list(q("SELECT * FROM episodes WHERE download='done' AND played=1 AND id<>? ORDER BY played_at", (exclude,)))
    victims += list(q("SELECT * FROM episodes WHERE download='done' AND played=0 AND position=0 AND skipped=0 AND id<>? AND published<? ORDER BY published",
                      (exclude, newer_than)))
    for v in victims:
        if used + need <= cap:
            break
        write(lambda c, v=v: _remove_file(c, v))
        used -= v['file_size']
    return used + need <= cap


def _pick_ext(ctype, url, mime):
    for m in (ctype, mime):
        m = (m or '').split(';')[0].strip().lower()
        if m in EXT:
            return EXT[m]
    m = feeds.MEDIA_EXT.search(urlsplit(url).path + '?')
    return m.group(1).lower() if m else 'mp3'


def mp4_duration(path) -> int:
    """Seconds from an MP4/M4A file's mvhd box (YouTube feeds carry no duration). 0 if unknown."""
    try:
        with open(path, 'rb') as f:
            size_total = os.fstat(f.fileno()).st_size

            def boxes(start, end):
                pos = start
                while pos + 8 <= end:
                    f.seek(pos)
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        return
                    size, kind = struct.unpack('>I4s', hdr)
                    head = 8
                    if size == 1:
                        size = struct.unpack('>Q', f.read(8))[0]
                        head = 16
                    elif size == 0:
                        size = end - pos
                    if size < head:
                        return
                    yield kind, pos + head, pos + size
                    pos += size
            for kind, a, b in boxes(0, size_total):
                if kind != b'moov':
                    continue
                for k2, a2, _b2 in boxes(a, b):
                    if k2 == b'mvhd':
                        f.seek(a2)
                        ver = f.read(1)[0]
                        f.read(3)
                        if ver == 1:
                            _c, _m, scale, dur = struct.unpack('>QQIQ', f.read(28))
                        else:
                            _c, _m, scale, dur = struct.unpack('>IIII', f.read(16))
                        return int(dur / scale) if scale else 0
    except (OSError, struct.error, IndexError):
        return 0
    return 0


def _fail(eid, msg):
    write(lambda c: c.execute("UPDATE episodes SET download='failed', download_error=?, progress=0 WHERE id=?", (msg[:300], eid)))


def _download(r):
    eid = r['id']
    write(lambda c: c.execute("UPDATE episodes SET download='downloading', progress=0, download_error='' WHERE id=?", (eid,)))
    tmp = None
    vid = youtube.video_id(r['enclosure_url'])
    try:
        resp = youtube.open_audio(vid) if vid else netfetch.open_url(r['enclosure_url'], timeout=30)
    except FetchError as e:
        return _fail(eid, str(e))
    _state['downloading'] = eid
    try:
        if resp.status != 200:
            return _fail(eid, f'The podcast host answered {resp.status}.')
        length = resp.header('Content-Length')
        length = int(length) if length and length.isdigit() else 0
        if length > MAX_EPISODE_BYTES:
            return _fail(eid, f'This episode is larger than the {MAX_EPISODE_BYTES // MB} MB per-episode limit.')
        need = length or r['length'] or 0
        if not make_room(need, r):
            return _fail(eid, 'Storage cap reached. Raise it in Settings or delete played downloads.')
        if shutil.disk_usage(DATA).free - need < DISK_RESERVE_BYTES:
            return _fail(eid, 'The Wizard is low on disk space.')
        ext = _pick_ext(resp.header('Content-Type'), resp.url, r['mime'])
        folder = EPISODES_DIR / str(r['show_id'])
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f'{eid}.part'
        final = folder / f'{eid}.{ext}'
        cap = get_settings()['storage_cap_mb'] * MB
        total, last_mark = 0, 0
        with open(tmp, 'wb') as out:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_EPISODE_BYTES:
                    return _fail(eid, f'This episode is larger than the {MAX_EPISODE_BYTES // MB} MB per-episode limit.')
                out.write(chunk)
                if total - last_mark >= 2 * MB:
                    last_mark = total
                    cur = q('SELECT download FROM episodes WHERE id=?', (eid,), one=True)
                    if not cur or cur['download'] != 'downloading':
                        return None  # cancelled or unsubscribed
                    if storage_used() + total > cap and not make_room(total, r):
                        return _fail(eid, 'Storage cap reached. Raise it in Settings or delete played downloads.')
                    write(lambda c, t=total: c.execute('UPDATE episodes SET progress=? WHERE id=?', (t, eid)))
        if total == 0:
            return _fail(eid, 'The podcast host sent an empty file.')
        if length and total < length:
            return _fail(eid, 'The download stopped early. It will retry on the next tap.')
        os.replace(tmp, final)
        tmp = None
        rel = _rel(final)

        secs = r['duration'] or (mp4_duration(final) if ext in ('m4a', 'mp4', 'm4b', 'm4v') else 0)

        def done(c):
            cur = c.execute("UPDATE episodes SET download='done', file=?, file_size=?, progress=?, downloaded_at=?, mime=CASE WHEN mime='' THEN ? ELSE mime END, "
                            "duration=CASE WHEN duration=0 THEN ? ELSE duration END "
                            "WHERE id=? AND download='downloading'", (rel, total, total, now(), MIME.get(ext, ''), secs, eid))
            return cur.rowcount
        if not write(done):
            final.unlink(missing_ok=True)
    except (OSError, FetchError) as e:
        _fail(eid, f'Download failed: {e}')
    finally:
        resp.close()
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        _state['downloading'] = None


def _download_loop():
    while True:
        try:
            sweep_skipped()
        except Exception:
            pass
        r = q("SELECT * FROM episodes WHERE download='queued' ORDER BY queued_at DESC LIMIT 1", one=True)
        if r is None:
            wake_download.wait(60)
            wake_download.clear()
            continue
        try:
            _download(r)
        except Exception as e:  # never let the worker die
            _fail(r['id'], f'Download failed: {e.__class__.__name__}')


def _refresh_loop():
    time.sleep(3)
    while True:
        try:
            refresh_all()
        except Exception:
            pass
        wake_refresh.wait(60)
        wake_refresh.clear()


def start_workers():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_download_loop, name='downloads', daemon=True).start()
    threading.Thread(target=_refresh_loop, name='refresh', daemon=True).start()
    threading.Thread(target=_art_loop, name='art', daemon=True).start()


# ------------------------------------------------------------------ status

_yt_status = {'at': 0, 'value': None}


def youtube_status():
    """Whether YouTube shows can download: the music-source connector's own status (cached 30 s)."""
    n = sum(1 for r in q('SELECT feed_url FROM shows') if youtube.is_feed(r['feed_url']))
    if time.time() - _yt_status['at'] > 30 or _yt_status['value'] is None:
        _yt_status['value'] = youtube.source_status()
        _yt_status['at'] = time.time()
    return {'shows': n, **_yt_status['value']}


def status():
    s = get_settings()
    r = q("SELECT COUNT(*) n, SUM(download='done') d, SUM(download IN ('queued','downloading')) qd, SUM(download='failed') f, "
          'SUM(inbox=1 AND played=0 AND position=0 AND skipped=0) new, SUM(position>0 AND played=0 AND skipped=0) started, '
          'SUM(skipped=1 AND played=0) skipped FROM episodes', one=True)
    shows = q('SELECT COUNT(*) n, SUM(last_error<>\'\') bad FROM shows', one=True)
    used = storage_used()
    return {'app': 'wizard-podcasts', 'ok': True, 'shows': shows['n'] or 0, 'shows_with_errors': shows['bad'] or 0,
            'episodes': r['n'] or 0, 'new_episodes': r['new'] or 0, 'in_progress': r['started'] or 0, 'skipped': r['skipped'] or 0,
            'downloaded': r['d'] or 0,
            'download_queue': r['qd'] or 0, 'download_failures': r['f'] or 0, 'downloading_episode': _state['downloading'],
            'storage_used_mb': round(used / MB, 1), 'storage_cap_mb': s['storage_cap_mb'],
            'refresh_minutes': s['refresh_minutes'], 'last_refresh': _state['last_refresh'], 'refreshing': _state['refreshing'],
            'now_playing': now_playing(), 'settings': s, 'youtube': youtube_status(),
            'data_dir_note': 'Episode files are under the app data folder; podcasts_episode returns each file path relative to it.'}
