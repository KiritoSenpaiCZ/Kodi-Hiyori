# -*- coding: utf-8 -*-
"""
Hiyori.cz Subtitles - Kodi subtitle service addon, using the official
Hiyori API (https://api.hiyori.cz/scalar/v2/).

API notes:
- The account needs API access enabled on hiyori.cz, with the scopes
  anime.read, subtitles.read and subtitles.download.
- Login: username + password -> API key (valid 3 months) -> access token
  (valid 30 minutes). Both are kept in the addon's profile folder and
  renewed when they stop working.
- Rate limit: 30 requests a minute (429 with Retry-After when exceeded);
  short waits are waited out automatically, see api_call().
- The show is looked up by its MyAnimeList ID when the playing item has
  one (Otaku sets it), otherwise by name.
- Hiyori also lists other fansubs' subtitles that are only available on
  their own website ("external"); those can't be downloaded through the
  API, so choosing one opens that page in the web browser.

Debugging: enable Kodi's debug log (Settings -> System -> Logging),
reproduce, then look for "[Hiyori]" lines in kodi.log.
"""

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from urllib.parse import parse_qs, unquote, urlparse

import requests
import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')
ADDON_NAME = ADDON.getAddonInfo('name')
ADDON_VERSION = ADDON.getAddonInfo('version')

PROFILE = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
TEMP_DIR = xbmcvfs.translatePath(os.path.join(PROFILE, 'temp', ''))
if not xbmcvfs.exists(TEMP_DIR):
    xbmcvfs.mkdirs(TEMP_DIR)
ROWS_FILE = os.path.join(TEMP_DIR, 'hiyori_rows.json')
OWNERS_FILE = os.path.join(TEMP_DIR, 'hiyori_owners.json')
AUTH_FILE = os.path.join(PROFILE, 'hiyori_auth.json')

HANDLE = int(sys.argv[1])

API_BASE = "https://api.hiyori.cz/v2"
HEADERS = {
    "User-Agent": "HiyoriSubtitles-Kodi/{0}".format(ADDON_VERSION),
    "Accept": "application/json",
}
# the access token is valid for 30 minutes; renew it a bit earlier
TOKEN_LIFETIME_SECONDS = 25 * 60
PAGE_SIZE = 50
MAX_PAGES = 10

LANG_NAMES = {"CZ": "Czech", "SK": "Slovak"}
LANG_FLAGS = {"CZ": "cs", "SK": "sk"}  # ISO 639-1 codes Kodi's flag art expects

# Anything left behind in TEMP_DIR older than this gets swept on the next
# run - a search+download round trip finishes in well under a minute, so
# anything still there an hour later is leftover, not in-use.
TEMP_MAX_AGE_SECONDS = 3600
# temp-folder entries this addon creates start with TEMP_FILE_PREFIX;
# KEEP_FILES are never swept
TEMP_FILE_PREFIX = 'hiyori_'
KEEP_FILES = {os.path.basename(ROWS_FILE), os.path.basename(OWNERS_FILE)}

# Refuse an implausibly large download - subtitle files are small, so
# hitting this means something's wrong (a huge unexpected response).
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

# A rate-limit wait up to this long (seconds) is waited out automatically,
# then the request is tried once more; longer waits are reported instead.
MAX_RATE_LIMIT_WAIT = 60

# >>> shared block "kodi_lang" - edit dev/shared/kodi_lang.py in KiritoSenpaiCZ.github.io, then run dev/sync.py
# The addon's messages are in Czech when Kodi's language is Czech or Slovak,
# English otherwise. L("english", "czech", *args) picks one and fills in
# {0}-style placeholders like str.format.
try:
    _UI_LANG = xbmc.getLanguage(xbmc.ISO_639_1)
except Exception:
    _UI_LANG = ''


def L(en, cs, *args):
    text = cs if _UI_LANG in ('cs', 'sk') else en
    return text.format(*args) if args else text
# <<< shared block "kodi_lang"

# ---------------- small helpers ----------------

def log(msg):
    xbmc.log("[Hiyori] {0}".format(msg), level=xbmc.LOGDEBUG)

def notify(msg):
    xbmcgui.Dialog().notification(ADDON_NAME, msg, xbmcgui.NOTIFICATION_INFO, 5000)

def get_params():
    raw = sys.argv[2] if len(sys.argv) > 2 else ""
    return parse_qs(raw.lstrip('?'))

def save_json(path, data):
    try:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f)
    except Exception as e:
        log("failed to save {0}: {1}".format(path, e))

def load_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

# >>> shared block "kodi_temp" - edit dev/shared/kodi_temp.py in KiritoSenpaiCZ.github.io, then run dev/sync.py
def current_video():
    """Path of the video Kodi has loaded - playing OR paused - else None.
    (Player.Playing alone isn't enough: it's false while paused.)"""
    try:
        if xbmc.getCondVisibility('Player.HasVideo') or xbmc.getCondVisibility('Player.Paused'):
            return xbmc.getInfoLabel('Player.Filenameandpath') or None
    except Exception:
        pass
    return None


def _read_owners():
    try:
        with open(OWNERS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_owners(owners):
    try:
        with open(OWNERS_FILE, 'w', encoding='utf-8') as f:
            json.dump(owners, f)
    except Exception as e:
        log("couldn't save {0}: {1}".format(OWNERS_FILE, e))


def remember_owner(path):
    """Record which video a delivered subtitle belongs to, so
    cleanup_temp_dir() never deletes it while that video is still loaded
    (e.g. paused for more than an hour)."""
    video = current_video()
    if not video:
        return
    try:
        top = os.path.relpath(path, TEMP_DIR).split(os.sep)[0]
    except ValueError:
        return
    if not top or top.startswith('..'):
        return
    owners = _read_owners()
    owners[top] = video
    _write_owners(owners)


def cleanup_temp_dir():
    """Sweep old downloads out of TEMP_DIR. Kept: KEEP_FILES (small caches
    managed by their own logic), and every subtitle belonging to the video
    Kodi currently has loaded - playing or paused - however old it is, so a
    long pause can't delete a subtitle that's still in use."""
    keep = KEEP_FILES
    owners = _read_owners()
    video = current_video()
    try:
        now = time.time()
        for name in os.listdir(TEMP_DIR):
            if name in keep or not name.startswith(TEMP_FILE_PREFIX):
                continue
            if video and owners.get(name) == video:
                continue
            path = os.path.join(TEMP_DIR, name)
            try:
                age = now - os.path.getmtime(path)
            except OSError:
                continue
            if age < TEMP_MAX_AGE_SECONDS:
                continue
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.remove(path)
            except OSError as e:
                log("cleanup: couldn't remove {0}: {1}".format(path, e))
        existing = set(os.listdir(TEMP_DIR))
        still_there = dict((k, v) for k, v in owners.items() if k in existing)
        if still_there != owners:
            _write_owners(still_there)
    except Exception as e:
        log("cleanup_temp_dir failed: {0}".format(e))
# <<< shared block "kodi_temp"

# >>> shared block "kodi_titles" - edit dev/shared/kodi_titles.py in KiritoSenpaiCZ.github.io, then run dev/sync.py
def split_season_title(title):
    """Strips a season / cour ending from a show title and returns
    (base title, season or None). Players and anime addons often pass the
    full season name, e.g. "Tensei Shitara Slime Datta Ken 4th Season
    Part 1 & 2"; the site searches need every word to match, so they would
    find nothing. "Part N" (a cour split) is dropped without a season."""
    if not title:
        return title, None
    part = r'[\s:\-–]*\bpart\s*\d+(?:\s*(?:&|and|\+)\s*\d+)?\s*$'
    base = re.sub(part, '', title.strip(), flags=re.I)
    season = None
    for pattern in (r'\b(\d{1,2})(?:st|nd|rd|th)\s+season$',
                    r'\bseason\s*(\d{1,2})$',
                    r'\bs(\d{1,2})$'):
        m = re.search(r'[\s:\-–]*' + pattern, base, re.I)
        if m:
            season = int(m.group(1))
            base = base[:m.start()]
            break
    base = re.sub(part, '', base, flags=re.I)
    base = re.sub(r'[\s:\-–]+$', '', base).strip()
    return (base or title), season
# <<< shared block "kodi_titles"

# >>> shared block "kodi_season_pick" - edit dev/shared/kodi_season_pick.py in KiritoSenpaiCZ.github.io, then run dev/sync.py
def keep_wanted_season(items, season, titles_of):
    """Keeps the site entries whose own title names the wanted season (a
    title without one counts as season 1), for sites that list every
    season as a separate show. titles_of(item) returns that entry's
    title(s). Returns all items when no season is wanted or none match."""
    if not season or not items:
        return items
    kept = [item for item in items
            if any((split_season_title(t)[1] or 1) == season
                   for t in titles_of(item) if t)]
    return kept or items
# <<< shared block "kodi_season_pick"

# ---------------- title/query cleanup ----------------

def clean_release_title(name):
    """Strip season/episode markers and release-scene tags from a raw
    filename/title, so a search query like '... S02E01 1080p BluRay
    Dual-Audio Opus 2 0 x265-GROUP' doesn't get zero search hits."""
    if not name:
        return name
    name = re.sub(r'\.\w+$', '', name)  # extension
    name = re.sub(r'\[[^\]]*\]', ' ', name)  # [tags]
    name = re.sub(r'\([^)]*\)', ' ', name)  # (tags)
    name = re.sub(r'[._]', ' ', name)  # dots/underscores -> spaces

    lower = name.lower()
    cut_at = None
    m = re.search(r's\d{1,2}e\d{1,2}', lower)
    if m:
        cut_at = m.start()
    keywords = [
        "2160p", "1080p", "720p", "480p", "4k",
        "blu-ray", "bluray", "bdrip", "webrip", "web-dl", "web dl",
        "hdtv", "dvdrip", "hdrip",
        "x264", "x265", "h264", "h265", "hevc", "avc",
        "dual audio", "dual-audio", "multi audio", "multi-audio",
        "aac", "flac", "dts", "opus",
    ]
    for kw in keywords:
        idx = lower.find(kw)
        if idx != -1 and (cut_at is None or idx < cut_at):
            cut_at = idx
    if cut_at is not None:
        name = name[:cut_at]

    name = re.sub(r'\s-\s*\d+.*$', '', name)  # trailing "- 05..." marker
    name = re.sub(r'[-–—]+\s*$', '', name)  # leftover trailing dash
    name = re.sub(r'\s+', ' ', name).strip()
    return name

def extract_season_episode(text):
    """Pull a leading/embedded 'S01E02' style marker out of a string
    (mainly for Kodi's manual-search box), returning (cleaned_text,
    season, episode)."""
    if not text:
        return text, None, None
    m = re.search(r'[sS](\d{1,2})[eE](\d{1,3})', text)
    if not m:
        return text, None, None
    season = int(m.group(1))
    episode = int(m.group(2))
    cleaned = (text[:m.start()] + text[m.end():]).strip()
    cleaned = clean_release_title(cleaned) or cleaned
    return cleaned, season, episode

def get_allowed_languages(params):
    raw = params.get('languages', [''])[0]
    if not raw:
        return None
    return set(unquote(n) for n in raw.split(','))

def anime_names(anime):
    names = anime.get('names') or {}
    return [n for n in (names.get('romaji'), names.get('english'), names.get('czech'),
                        names.get('slovak')) if n]

def anime_title(anime):
    names = anime_names(anime)
    return names[0] if names else "#{0}".format(anime.get('id'))

def pick_best_anime(query, animes):
    """Closest name match (case-insensitive) over every name the anime has."""
    if not animes:
        return None
    best, best_ratio = animes[0], -1.0
    q = query.lower()
    for a in animes:
        for name in anime_names(a):
            ratio = difflib.SequenceMatcher(None, q, name.lower()).ratio()
            if ratio > best_ratio:
                best, best_ratio = a, ratio
    return best

def playing_mal_id():
    """MyAnimeList ID of the playing item, if the addon that started it set
    one (Otaku does)."""
    try:
        tag = xbmc.Player().getVideoInfoTag()
        value = tag.getUniqueID('mal_id')
        if value and str(value).isdigit():
            return int(value)
    except Exception as e:
        log("no unique ID from the info tag: {0}".format(e))
    try:
        value = xbmc.getInfoLabel('VideoPlayer.UniqueID(mal_id)')
        if value and value.isdigit():
            return int(value)
    except Exception:
        pass
    return None

# ---------------- Hiyori API ----------------

class HiyoriError(Exception):
    """An API failure with a message meant for the user."""


def api_request(method, path, token=None, params=None, body=None, raw=False):
    """One API call. Returns (status, json or bytes, response headers);
    status 0 means the request itself failed."""
    headers = dict(HEADERS)
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        resp = requests.request(method, API_BASE + path, headers=headers, params=params,
                                json=body, timeout=20)
    except Exception as e:
        log("{0} {1} failed: {2}".format(method, path, e))
        return 0, None, {}
    if raw and resp.status_code == 200:
        return resp.status_code, resp.content, resp.headers
    try:
        data = resp.json()
    except Exception:
        data = None
    if resp.status_code != 200:
        log("{0} {1} -> {2} {3}".format(method, path, resp.status_code, (resp.text or '')[:300]))
    return resp.status_code, data, resp.headers


def retry_after(headers):
    """Seconds to wait from a Retry-After header (60 when missing or unreadable)."""
    try:
        return max(1, int(float((headers or {}).get('Retry-After'))))
    except (TypeError, ValueError):
        return 60


def api_call(method, path, **kwargs):
    """api_request() that waits out a short rate limit (Retry-After up to
    MAX_RATE_LIMIT_WAIT) and tries once more; a longer or repeated limit
    becomes a HiyoriError telling the user how long to wait."""
    status, data, headers = api_request(method, path, **kwargs)
    if status == 429:
        wait = retry_after(headers)
        if wait <= MAX_RATE_LIMIT_WAIT:
            notify(L('Hiyori request limit reached - waiting {0} s...',
                     'Dosažen limit dotazů na Hiyori - čekám {0} s...', wait))
            log("HTTP 429 on {0}, waiting {1}s, then retrying once".format(path, wait))
            xbmc.sleep(wait * 1000)
            status, data, headers = api_request(method, path, **kwargs)
        if status == 429:
            raise HiyoriError(L('Hiyori request limit reached - try again in {0} s.',
                                'Dosažen limit dotazů na Hiyori - zkuste to znovu za {0} s.', retry_after(headers)))
    return status, data, headers


class Hiyori(object):
    """API session: keeps the API key and access token in AUTH_FILE."""

    def __init__(self, username, password):
        self.username = username
        self.password = password
        auth = load_json(AUTH_FILE)
        if auth.get('username') != username:
            auth = {}
        self.auth = auth
        self.last_headers = {}

    def _save(self):
        self.auth['username'] = self.username
        save_json(AUTH_FILE, self.auth)

    def _new_api_key(self):
        status, data, headers = api_call('POST', '/login/get-api-key',
                                         body={"username": self.username, "password": self.password})
        if status == 0:
            raise HiyoriError(L("Couldn't reach Hiyori (see debug log).", 'Nepodařilo se spojit s Hiyori (podrobnosti v logu).'))
        if status != 200 or not data or not data.get('success'):
            raise HiyoriError(L('Hiyori login failed - check your username/password, and that API access is enabled in your Hiyori profile.',
                                'Přihlášení k Hiyori selhalo - zkontrolujte jméno a heslo a že máte v profilu na Hiyori povolený přístup k API.'))
        key = (data.get('data') or {}).get('api_key')
        if not key:
            raise HiyoriError(L('Hiyori returned no API key (see debug log).', 'Hiyori nevrátilo API klíč (podrobnosti v logu).'))
        self.auth = {'api_key': key}
        self._save()
        log("got a new API key (expires {0})".format((data.get('data') or {}).get('expiration_date')))
        return key

    def _new_token(self):
        for attempt in (1, 2):
            key = self.auth.get('api_key') or self._new_api_key()
            status, data, headers = api_call('POST', '/login/token', body={"api_key": key})
            if status == 200 and data and data.get('success') and (data.get('data') or {}).get('token'):
                info = data['data']
                self.auth['token'] = info['token']
                self.auth['token_until'] = time.time() + TOKEN_LIFETIME_SECONDS
                self._save()
                log("new access token, scopes: {0}".format(info.get('scopes')))
                return info['token']
            if status == 0:
                raise HiyoriError(L("Couldn't reach Hiyori (see debug log).", 'Nepodařilo se spojit s Hiyori (podrobnosti v logu).'))
            # the stored key may have expired or been replaced - get a fresh one once
            self.auth.pop('api_key', None)
        raise HiyoriError(L('Hiyori refused the API key - check that API access is enabled in your Hiyori profile.',
                            'Hiyori odmítlo API klíč - zkontrolujte, že máte v profilu na Hiyori povolený přístup k API.'))

    def token(self):
        if self.auth.get('token') and self.auth.get('token_until', 0) > time.time():
            return self.auth['token']
        return self._new_token()

    def get(self, path, params=None, raw=False):
        """GET with the access token. Returns (status, json or bytes);
        a 401 renews the token once, 403 becomes HiyoriError."""
        status, data, headers = api_call('GET', path, token=self.token(), params=params, raw=raw)
        if status == 401:
            self.auth.pop('token', None)
            status, data, headers = api_call('GET', path, token=self.token(), params=params, raw=raw)
        self.last_headers = headers or {}
        if status == 403:
            raise HiyoriError(L('Hiyori denied access - your account is missing an API permission (anime.read, subtitles.read, subtitles.download).',
                                'Hiyori odmítlo přístup - vašemu účtu chybí oprávnění k API (anime.read, subtitles.read, subtitles.download).'))
        if status == 0:
            raise HiyoriError(L("Couldn't reach Hiyori (see debug log).", 'Nepodařilo se spojit s Hiyori (podrobnosti v logu).'))
        return status, data

    def get_pages(self, path, params=None):
        """All items of a paged list (up to MAX_PAGES pages)."""
        items = []
        params = dict(params or {})
        params['page_size'] = PAGE_SIZE
        for page in range(1, MAX_PAGES + 1):
            params['page'] = page
            status, data = self.get(path, params=params)
            if status != 200 or not data:
                break
            items.extend(data.get('data') or [])
            if not (data.get('pagination') or {}).get('has_next'):
                break
        return items

    def anime_by_mal(self, mal_id):
        status, data = self.get('/anime/mal/{0}'.format(mal_id))
        if status == 200 and data and data.get('data'):
            return data['data']
        return None

    def search_anime(self, name):
        return self.get_pages('/anime/search', {'name': name})

    def subtitles(self, anime_id, episode=None):
        params = {'episode': episode} if episode is not None else {}
        return self.get_pages('/subtitles/anime/{0}'.format(anime_id), params)

    def download(self, subtitle_id):
        """(status, bytes or error json); the response headers are in last_headers"""
        return self.get('/subtitles/{0}/download'.format(subtitle_id), raw=True)

# ---------------- external subtitles ----------------

def is_external(sub):
    url = sub.get('url') or ''
    host = (urlparse(url).netloc or '').lower()
    return bool(url) and not (host == 'hiyori.cz' or host.endswith('.hiyori.cz'))

def source_name(sub):
    name = (sub.get('fansub') or {}).get('name')
    if name:
        return name
    host = (urlparse(sub.get('url') or '').netloc or '').lower()
    if host.startswith('www.'):
        host = host[4:]
    return host

def open_in_browser(url):
    """Opens url in the system's web browser. Returns False where Kodi has
    no way to start one (e.g. Xbox)."""
    try:
        if xbmc.getCondVisibility('System.Platform.Android'):
            xbmc.executebuiltin('StartAndroidActivity("","android.intent.action.VIEW","","{0}")'.format(url))
            return True
        if xbmc.getCondVisibility('System.Platform.UWP') or xbmc.getCondVisibility('System.Platform.IOS') \
                or xbmc.getCondVisibility('System.Platform.TVOS'):
            return False
        if xbmc.getCondVisibility('System.Platform.Windows'):
            os.startfile(url)
            return True
        if xbmc.getCondVisibility('System.Platform.OSX'):
            subprocess.Popen(['open', url])
            return True
        if xbmc.getCondVisibility('System.Platform.Linux'):
            subprocess.Popen(['xdg-open', url])
            return True
    except Exception as e:
        log("couldn't open a browser: {0}".format(e))
    return False

def show_external(sub):
    url = sub.get('url') or ''
    name = source_name(sub)
    log("external subtitle ({0}): {1}".format(name, url))
    if url and open_in_browser(url):
        notify(L('Opening {0} in your web browser.', 'Otevírám {0} ve webovém prohlížeči.', name))
        return
    xbmcgui.Dialog().textviewer(L('External subtitles - {0}', 'Externí titulky - {0}', name),
                                L('These subtitles are only available on the website of {0}:\n\n{1}',
                                  'Tyto titulky jsou dostupné jen na webu {0}:\n\n{1}', name, url))

# ---------------- Kodi-facing actions ----------------

def append_subtitle(lang_name, flag_code, label2, url_params):
    listitem = xbmcgui.ListItem(label=lang_name, label2=label2)
    if flag_code:
        listitem.setArt({"thumb": flag_code})
    listitem.setProperty("sync", "false")
    listitem.setProperty("hearing_imp", "false")
    url = "plugin://{0}/?{1}".format(
        ADDON_ID,
        "&".join("{0}={1}".format(k, requests.utils.quote(str(v))) for k, v in url_params.items())
    )
    xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=listitem, isFolder=False)

def subtitle_label(sub):
    parts = [L("Ep {0}", "Ep {0}", sub.get('episode'))]
    if sub.get('title'):
        parts.append(sub['title'])
    extra = ", ".join(x for x in (sub.get('release'), sub.get('version') and "v" + str(sub['version'])) if x)
    text = " - ".join(parts) + (" ({0})".format(extra) if extra else "")
    if is_external(sub):
        return L("External - {0} - {1}", "Externí - {0} - {1}", source_name(sub), text)
    name = source_name(sub)
    return "{0} - {1}".format(name, text) if name else text

def find_anime(api, query, season, mal_id):
    if mal_id:
        anime = api.anime_by_mal(mal_id)
        if anime:
            log("found by MAL ID {0}: '{1}' (id={2})".format(mal_id, anime_title(anime), anime.get('id')))
            return anime
        log("MAL ID {0} not on Hiyori, searching by name".format(mal_id))
    if not query:
        return None
    animes = api.search_anime(query)
    log("{0} anime match(es) for '{1}'".format(len(animes), query))
    candidates = keep_wanted_season(animes, season, anime_names)
    return pick_best_anime(query, candidates)

def handle_search(params, is_manual):
    username = ADDON.getSetting('username')
    password = ADDON.getSetting('password')
    if not username or not password:
        notify(L('Set your hiyori.cz username/password in the addon settings.', 'Nastavte své jméno a heslo k hiyori.cz v nastavení doplňku.'))
        ADDON.openSettings()
        return

    season = episode = mal_id = None
    if is_manual:
        query_raw = params.get('searchstring', [''])[0]
        query, season, episode = extract_season_episode(query_raw)
        if not query:
            query = clean_release_title(query_raw)
    else:
        mal_id = playing_mal_id()
        tvshow = xbmc.getInfoLabel("VideoPlayer.TVshowtitle")
        title = tvshow or xbmc.getInfoLabel("VideoPlayer.OriginalTitle") or xbmc.getInfoLabel("VideoPlayer.Title")
        season_label = xbmc.getInfoLabel("VideoPlayer.Season")
        episode_label = xbmc.getInfoLabel("VideoPlayer.Episode")
        if season_label.isdigit():
            season = int(season_label)
        if episode_label.isdigit():
            episode = int(episode_label)

        if title:
            query = clean_release_title(title)
        else:
            # fallback for unscraped local files: clean up the raw filename
            try:
                filename = os.path.basename(unquote(xbmc.Player().getPlayingFile()))
            except Exception:
                filename = ""
            query, s2, e2 = extract_season_episode(filename)
            query = clean_release_title(query)
            if season is None:
                season = s2
            if episode is None:
                episode = e2

    query, title_season = split_season_title((query or "").strip())
    if season is None:
        season = title_season
    if not query and not mal_id:
        log("no usable search query, aborting")
        return

    log("query='{0}' season={1} episode={2} mal_id={3} manual={4}".format(query, season, episode, mal_id, is_manual))

    api = Hiyori(username, password)
    try:
        anime = find_anime(api, query, season, mal_id)
        if not anime:
            return
        log("picked anime: '{0}' (id={1}, mal={2})".format(anime_title(anime), anime.get('id'), anime.get('mal_id')))

        subs = api.subtitles(anime['id'], episode) if episode is not None else []
        if episode is not None and not subs:
            log("no subtitles for episode {0}, showing the full list instead".format(episode))
        if not subs:
            subs = api.subtitles(anime['id'])
    except HiyoriError as e:
        notify(str(e))
        return

    wanted_langs = get_allowed_languages(params)
    log("{0} subtitle(s) from Hiyori, languages {1}, Kodi wants {2}".format(
        len(subs), sorted(set(str(s.get('language')) for s in subs)), sorted(wanted_langs or [])))
    # Czech and Slovak readers understand each other's subtitles, so asking
    # for either one shows both; the wanted language is listed first.
    allowed_langs = set(wanted_langs) if wanted_langs else None
    if allowed_langs and allowed_langs & set(LANG_NAMES.values()):
        allowed_langs |= set(LANG_NAMES.values())

    def lang_of(sub):
        code = (sub.get('language') or '').upper()
        return code, LANG_NAMES.get(code, code or 'Czech')

    subs = sorted(subs, key=lambda sub: not wanted_langs or lang_of(sub)[1] not in wanted_langs)
    saved = {}
    shown = 0
    for i, sub in enumerate(subs):
        code, lang_name = lang_of(sub)
        if allowed_langs and lang_name not in allowed_langs:
            continue
        rid = str(i)
        saved[rid] = sub
        append_subtitle(lang_name, LANG_FLAGS.get(code, ''), subtitle_label(sub), {"action": "download", "rid": rid})
        shown += 1

    save_json(ROWS_FILE, saved)
    log("listed {0} subtitle(s) for '{1}'".format(shown, anime_title(anime)))

def guess_extension(content_disposition, fmt, body_sample):
    m = re.search(r'filename\*?=[^\'"]*[\'"]?([^\'";\r\n]+)', content_disposition or "")
    if m:
        ext_m = re.search(r'\.([A-Za-z0-9]+)$', m.group(1))
        if ext_m:
            return "." + ext_m.group(1).lower()
    if fmt and re.match(r'^[A-Za-z0-9]{2,4}$', fmt):
        return "." + fmt.lower()
    try:
        sample_text = body_sample.decode('utf-8', 'ignore')
    except Exception:
        sample_text = ""
    if sample_text.lstrip('\ufeff').strip().startswith("[Script Info]"):
        return ".ass"
    return ".srt"

def handle_download(params):
    rid = params.get('rid', [None])[0]
    sub = load_json(ROWS_FILE).get(rid) if rid is not None else None
    if not sub:
        notify(L('Subtitle info expired - please search again.', 'Údaje o titulcích vypršely - vyhledejte prosím znovu.'))
        return

    if is_external(sub):
        show_external(sub)
        return

    api = Hiyori(ADDON.getSetting('username'), ADDON.getSetting('password'))
    try:
        status, content = api.download(sub['id'])
    except HiyoriError as e:
        notify(str(e))
        return

    if status == 400 and sub.get('url'):
        # Hiyori only links to it after all
        show_external(sub)
        return
    if status != 200 or not isinstance(content, bytes) or not content:
        notify(L('Download failed (see debug log).', 'Stažení selhalo (podrobnosti v logu).'))
        return
    if content.lstrip()[:1] in (b'<', b'{'):
        notify(L('Download failed - unexpected response (see debug log).', 'Stažení selhalo - neočekávaná odpověď (podrobnosti v logu).'))
        log("download got an HTML/JSON body instead of a subtitle for id {0}".format(sub.get('id')))
        return
    if len(content) > MAX_DOWNLOAD_BYTES:
        notify(L('Download refused - file is larger than expected (see debug log).', 'Stažení odmítnuto - soubor je větší, než by měl být (podrobnosti v logu).'))
        log("download refused: {0} bytes exceeds MAX_DOWNLOAD_BYTES {1}".format(len(content), MAX_DOWNLOAD_BYTES))
        return

    ext = guess_extension(api.last_headers.get('Content-Disposition', ''), sub.get('format'), content[:200])
    filename = "hiyori_ep{0}_{1}_{2}{3}".format(sub.get('episode'), (sub.get('language') or 'CZ').upper(), int(time.time()), ext)
    filepath = os.path.join(TEMP_DIR, filename)
    try:
        with open(filepath, 'wb') as f:
            f.write(content)
    except Exception as e:
        log("failed to write subtitle file: {0}".format(e))
        notify(L("Downloaded but couldn't save the file (see debug log).", 'Staženo, ale soubor se nepodařilo uložit (podrobnosti v logu).'))
        return

    remember_owner(filepath)

    log("saved subtitle to {0}".format(filepath))
    listitem = xbmcgui.ListItem(label=filename)
    xbmcplugin.addDirectoryItem(handle=HANDLE, url=filepath, listitem=listitem, isFolder=False)

def run():
    try:
        cleanup_temp_dir()
        params = get_params()
        action = params.get('action', [''])[0]
        log("action={0} params={1}".format(action, params))
        if action == 'search':
            handle_search(params, is_manual=False)
        elif action == 'manualsearch':
            handle_search(params, is_manual=True)
        elif action == 'download':
            handle_download(params)
        else:
            log("unknown/missing action, nothing to do")
    except Exception as e:
        log("unhandled exception: {0}\n{1}".format(e, traceback.format_exc()))
    finally:
        xbmcplugin.endOfDirectory(HANDLE)

if __name__ == '__main__':
    run()
