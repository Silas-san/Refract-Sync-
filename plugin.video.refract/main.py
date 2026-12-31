# -*- coding: utf-8 -*-
"""Refract Sync - Kodi-Video-Plugin."""
import json
import math
import os
import sys
import time
import threading
import store
import traceback
import urllib.error
import urllib.parse
import urllib.request
import datetime
import aniworld_news
import descriptions
import extras
import unicodedata
import refract_queue
import state_merge
import re as _re

import xbmc
import xbmcaddon
import secrets_store
import xbmcgui
import xbmcplugin
from xbmcvfs import translatePath
import xbmcvfs

from refract_api import RefractAPI, RefractError
from sync_engine import SyncEngine

ADDON = xbmcaddon.Addon()
def _handle_from_argv():
    """Plugin-Handle aus den Argumenten. Im Hintergrunddienst (kein Handle) -1."""
    try:
        return int(sys.argv[1])
    except (IndexError, ValueError):
        return -1

HANDLE = _handle_from_argv()

STATUS_LABELS = [
    ("in_progress", "Am Schauen"),
    ("up_to_date", "Auf dem Laufenden"),
    ("completed", "Abgeschlossen"),
    ("planned", "Geplant"),
    ("on_hold", "Pausiert"),
    ("dropped", "Abgebrochen"),
]

_PROFILE_DIR = translatePath(ADDON.getAddonInfo("profile"))
_TMDB_CACHE_PATH = os.path.join(_PROFILE_DIR, "tmdb_meta.json")
_WATCHED_CACHE_PATH = os.path.join(_PROFILE_DIR, "watched_cache.json")
_TMDB_CACHE = None
_TMDB_FETCHED = 0
_TMDB_MAX_PER_LOAD = 35
_TMDB_DIRTY = False
_TMDB_MAX_PER_LOAD = 60        # so viele neue Titel pro Seitenaufruf nachladen
_TMDB_WORKERS = 8              # parallele Abrufe
_TMDB_TIMEOUT = 6              # Sekunden pro Abruf
_TMDB_MISS_TTL = 6 * 3600      # Fehlschlaege so lange nicht erneut versuchen
_TMDB_KEY_CACHE = {"t": 0.0, "v": ""}

def _tmdb_api_key():
    """TMDB-API-Key aus den Add-on-Einstellungen (steht bewusst nicht im Quelltext)."""
    now = time.time()
    if now - _TMDB_KEY_CACHE["t"] > 30:
        try:
            _TMDB_KEY_CACHE["v"] = secrets_store.get("tmdb_api_key")
        except Exception:
            _TMDB_KEY_CACHE["v"] = ""
        _TMDB_KEY_CACHE["t"] = now
    return _TMDB_KEY_CACHE["v"]
_TMDB_LANG = None

def log(msg):
    try:
        extras.note_error(_PROFILE_DIR, str(msg))
    except Exception:
        pass
    xbmc.log("[plugin.video.refract] %s" % msg, xbmc.LOGINFO)

def _load_tmdb_cache():
    global _TMDB_CACHE
    if _TMDB_CACHE is None:
        try:
            with open(_TMDB_CACHE_PATH, "r", encoding="utf-8") as f:
                _TMDB_CACHE = json.load(f)
        except Exception:
            _TMDB_CACHE = {}
    return _TMDB_CACHE

def _save_tmdb_cache():
    """Speichert nur bei Aenderungen und mischt den Stand auf der Platte dazu.
    Dienst, Widgets und Listen schreiben in dieselbe Datei: ohne Mischen loescht
    ein aelterer Stand die Cover, die ein anderer gerade geladen hat."""
    global _TMDB_DIRTY
    if not _TMDB_CACHE or not _TMDB_DIRTY:
        return
    lock = _TMDB_CACHE_PATH + ".lock"
    tmp = "%s.%d.%d.tmp" % (_TMDB_CACHE_PATH, os.getpid(), threading.get_ident())
    locked = False
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        for _ in range(100):                      # hoechstens 5 Sekunden warten
            try:
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                locked = True
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(lock) > 30:
                        os.remove(lock)           # Rest eines abgebrochenen Laufs
                        continue
                except OSError:
                    pass
                time.sleep(0.05)
        if not locked:
            return                                # beim naechsten Mal erneut
        try:
            with open(_TMDB_CACHE_PATH, "r", encoding="utf-8") as f:
                disk = json.load(f)
        except Exception:
            disk = {}
        for key, entry in list(_TMDB_CACHE.items()):
            old = disk.get(key)
            # Platte gewinnt, ausser dort steht nichts oder nur ein Fehlschlag/unvollstaendiger Eintrag
            if (old is None or "_miss" in old or ("is_anime" not in old and "is_anime" in entry)
                    or ("date" not in old and "date" in entry)):
                disk[key] = entry
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(disk, f)
        os.replace(tmp, _TMDB_CACHE_PATH)
        _TMDB_CACHE.update(disk)
        _TMDB_DIRTY = False
    except Exception as error:
        log("Cover-Speicher nicht geschrieben: %s" % error)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            if locked:
                os.remove(lock)
        except OSError:
            pass

def _tmdb_language():
    """Sprache aus den Kodi-Einstellungen (z. B. 'de-DE'), Fallback de-DE."""
    global _TMDB_LANG
    if _TMDB_LANG is None:
        lang = ""
        try:
            lang = xbmc.getLanguage(xbmc.ISO_639_1, True) or ""
        except Exception:
            pass
        _TMDB_LANG = lang.replace("_", "-") if lang else "de-DE"
    return _TMDB_LANG

def fetch_tmdb_json(path, lang=None):
    api_base = "https://" + "api." + "themoviedb.org" + "/3/"
    sep = "&" if "?" in path else "?"
    key = _tmdb_api_key()
    if not key:
        raise RuntimeError("Kein TMDB-API-Key eingetragen (Add-on-Einstellungen oder QR-Eingabe)")
    url = "%s%s%sapi_key=%s&language=%s" % (api_base, path, sep, key, lang or _tmdb_language())
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=_TMDB_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))

def _tmdb_key(title_type, tmdb_id):
    return "%s_%s" % ("movie" if title_type == "movie" else "tv", tmdb_id)

def _tmdb_is_miss(entry):
    """True, wenn der Eintrag ein frischer Negativ-Eintrag ist."""
    return isinstance(entry, dict) and "_miss" in entry and \
        (time.time() - float(entry.get("_miss") or 0)) < _TMDB_MISS_TTL

def _tmdb_meta_from_data(data, img_base):
    """Gemeinsame Aufbereitung fuer Prefetch und get_tmdb_meta (inkl. Anime-Erkennung)."""
    genres = [g.get("id") for g in (data.get("genres") or [])]
    countries = set(data.get("origin_country") or [])
    for c in (data.get("production_countries") or []):
        if c.get("iso_3166_1"):
            countries.add(c["iso_3166_1"])
    orig_lang = (data.get("original_language") or "").lower()
    is_asian = bool(countries & {"JP", "CN", "KR", "TW"}) or (orig_lang in ("ja", "zh", "ko"))
    return {
        "poster": (img_base + "w500" + data["poster_path"]) if data.get("poster_path") else "",
        "fanart": (img_base + "w1280" + data["backdrop_path"]) if data.get("backdrop_path") else "",
        "plot": data.get("overview") or "",
        "rating": float(data.get("vote_average") or 0),
        "is_anime": (16 in genres) and is_asian,
        "runtime": int(data.get("runtime") or 0),     # Minuten (nur Filme), fuer 'Endet um'
        "date": data.get("first_air_date") or data.get("release_date") or "",  # Erstauffuehrung
    }

def _fetch_tmdb_meta(kind, tmdb_id):
    """Holt die Metadaten EINES Titels (laeuft in einem Worker-Thread)."""
    img_base = "https://" + "image." + "tmdb.org" + "/t/p/"
    data = fetch_tmdb_json("%s/%s" % (kind, tmdb_id))
    return _tmdb_meta_from_data(data, img_base)

def prefetch_tmdb(items, default_type="show"):
    """Laedt fehlende TMDB-Metadaten parallel vor und fuellt den Cache.

    Fehlschlaege werden kurz als Negativ-Eintrag gemerkt, damit kaputte Ids
    nicht bei jedem Seitenaufruf erneut angefragt werden.
    """
    global _TMDB_DIRTY
    cache = _load_tmdb_cache()
    wanted = {}
    for item in items:
        ids = item.get("ids") or {}
        tmdb_id = ids.get("tmdb")
        if not tmdb_id:
            continue
        title_type = item.get("type") or default_type
        key = _tmdb_key(title_type, tmdb_id)
        entry = cache.get(key)
        is_miss = isinstance(entry, dict) and "_miss" in entry
        usable = (isinstance(entry, dict) and not is_miss and "is_anime" in entry
                  and "date" in entry)
        fresh_miss = is_miss and _tmdb_is_miss(entry)
        if key in wanted or usable or fresh_miss:
            continue
        wanted[key] = ("movie" if title_type == "movie" else "tv", tmdb_id)
        if len(wanted) >= _TMDB_MAX_PER_LOAD:
            break
    if not wanted:
        return

    from concurrent.futures import ThreadPoolExecutor
    started = time.time()
    with ThreadPoolExecutor(max_workers=min(_TMDB_WORKERS, len(wanted))) as pool:
        futures = {key: pool.submit(_fetch_tmdb_meta, kind, tmdb_id)
                   for key, (kind, tmdb_id) in wanted.items()}
        for key, future in futures.items():
            try:
                cache[key] = future.result()
            except Exception as error:
                code = getattr(error, "code", None)
                log("TMDB-Abruf %s fehlgeschlagen: %s" % (key, error))
                if "is_anime" in (cache.get(key) or {}):
                    continue                         # vorhandenes Cover behalten
                cache[key] = {"_miss": time.time(), "code": code}
            _TMDB_DIRTY = True
    log("TMDB: %d Titel in %.1f s nachgeladen" % (len(wanted), time.time() - started))

def get_tmdb_meta(title_type, tmdb_id):
    """Metadaten aus dem Cache; fehlt ein Eintrag (oder is_anime), wird er einzeln nachgeladen.

    Im Normalfall sorgt prefetch_tmdb() vorher parallel dafuer, dass hier kein Netzwerk noetig ist.
    """
    global _TMDB_FETCHED, _TMDB_DIRTY
    if not tmdb_id:
        return {}
    kind = "movie" if title_type == "movie" else "tv"
    key = "%s_%s" % (kind, tmdb_id)
    cache = _load_tmdb_cache()
    entry = cache.get(key)
    if (isinstance(entry, dict) and "_miss" not in entry and "is_anime" in entry
            and "date" in entry):
        return entry
    if isinstance(entry, dict) and "_miss" in entry and _tmdb_is_miss(entry):
        return {}
    if _TMDB_FETCHED >= _TMDB_MAX_PER_LOAD:
        return entry if isinstance(entry, dict) and "_miss" not in entry else {}
    _TMDB_FETCHED += 1
    img_base = "https://" + "image." + "tmdb.org" + "/t/p/"
    try:
        meta = _tmdb_meta_from_data(fetch_tmdb_json("%s/%s" % (kind, tmdb_id)), img_base)
        cache[key] = meta
        _TMDB_DIRTY = True
        return meta
    except Exception:
        return entry if isinstance(entry, dict) and "_miss" not in entry else {}

def get_api():
    key = secrets_store.get("api_key")
    if not key:
        raise RuntimeError("Kein Refract API-Key gesetzt (Add-on-Einstellungen, rfk_...)")
    return RefractAPI(key, log, max_wait=8)

def build_url(params):
    return sys.argv[0] + "?" + urllib.parse.urlencode(params)

def _added_timestamp(item):
    for key in ("added_at", "updated_at", "created_at", "watched_at"):
        val = item.get(key)
        if val:
            return str(val)
    return ""

def finish_dir(content="videos", sort=True):
    _save_tmdb_cache()
    descriptions.flush(_PROFILE_DIR)
    xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    if sort:
        xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_DATEADDED)
        xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_LABEL_IGNORE_THE)
        xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_VIDEO_YEAR)
        xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_VIDEO_RATING)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def apply_video_info(listitem, info, unique_ids=None):
    """Setzt Metadaten ueber InfoTagVideo (Kodi 20+), sonst ueber das alte setInfo."""
    try:
        tag = listitem.getVideoInfoTag()
        if not hasattr(tag, "setTitle"):
            raise AttributeError("InfoTagVideo ohne Setter")
        text_setters = {
            "mediatype": tag.setMediaType, "title": tag.setTitle, "plot": tag.setPlot,
            "tvshowtitle": tag.setTvShowTitle, "aired": tag.setFirstAired,
            "premiered": tag.setPremiered,
            "tagline": tag.setTagLine, "mpaa": tag.setMpaa,
        }
        for key, value in info.items():
            if key in text_setters:
                if value:
                    text_setters[key](str(value))
            elif key == "rating":
                tag.setRating(float(value))
            elif key == "year":
                tag.setYear(int(value))
            elif key == "playcount":
                tag.setPlaycount(int(value))
            elif key == "duration":
                tag.setDuration(int(value))
            elif key == "genre":
                tag.setGenres(list(value))
            elif key == "studio":
                tag.setStudios(list(value))
            elif key == "country":
                tag.setCountries(list(value))
            elif key == "season":
                tag.setSeason(int(value))
            elif key == "episode":
                tag.setEpisode(int(value))
        if unique_ids:
            tag.setUniqueIDs(unique_ids, "tmdb")
    except Exception:
        listitem.setInfo("video", info)
        if unique_ids:
            listitem.setUniqueIDs(unique_ids, "tmdb")

# Selten gebraucht: wandert in "Refract: Mehr ..."
_RARE_MODES = {"syncshow", "localfix", "season2refract", "refreshseason", "confirmdub", "nodub", "why", "notdub",
               "resetauto", "localdel", "listdubno", "listdubpush", "setslug"}
QUEUE_LABEL = "Als N\u00e4chstes abspielen (Reihenfolge)"

def _tint(label):
    return label if label.startswith("[COLOR") else "[COLOR lime]%s[/COLOR]" % label

def _queue_params(params, label):
    """Kontext-Aufruf 'Als Naechstes' passend zum Eintrag (Folge, Serie oder Film), sonst None."""
    mode, tid = params.get("mode"), str(params.get("tmdb_id") or "")
    if not tid.isdigit():
        return None
    plain = _re.sub(r"\[/?(?:COLOR|B|I)[^\]]*\]", "", params.get("title") or label or "").strip()
    if mode == "play" and params.get("type") == "movie":
        return {"mode": "qadd", "kind": "movie", "tmdb": tid, "title": plain}
    if mode == "play":
        return {"mode": "qadd", "kind": "episode", "tmdb": tid, "title": plain,
                "season": params.get("season") or "", "number": params.get("number") or ""}
    if mode == "seasons":
        return {"mode": "qadd", "kind": "episode", "tmdb": tid, "title": plain}
    return None

def _menu_context(params, context, label):
    """Eintraege des Add-ons farbig (damit man sie von Kodis eigenen unterscheidet), Seltenes gebuendelt."""
    entries = list(context or [])
    queue = _queue_params(params or {}, label)
    if queue:
        entries.append((QUEUE_LABEL, "RunPlugin(%s)" % build_url(queue)))
    if not entries:
        return entries
    def mode_of(command):
        found = _re.search(r"[?&]mode=([a-z0-9_]+)", command)
        return found.group(1) if found else ""
    rare = [e for e in entries if mode_of(e[1]) in _RARE_MODES]
    main_entries = [e for e in entries if e not in rare]
    if len(rare) < 2:
        main_entries, rare = entries, []
    out = [(_tint(l), c) for l, c in main_entries]
    if rare:
        out.append((_tint("Refract: Mehr ..."), "RunPlugin(%s)" % build_url(
            {"mode": "ctxmore", "items": json.dumps([[l, c] for l, c in rare])})))
    return out

def route_ctx_more(params):
    entries = json.loads(params.get("items") or "[]")
    if not entries:
        return
    pick = xbmcgui.Dialog().select("Refract", [l for l, _c in entries])
    if pick >= 0:
        xbmc.executebuiltin(entries[pick][1])

# ---------- Eigene Reihenfolge ----------
def tmdb_id_by_title(path, title, year=""):
    if not title or not _tmdb_api_key():
        return ""
    res = fetch_tmdb_json("search/%s?query=%s" % (path, urllib.parse.quote(title)), lang="en-US").get("results") or []
    date_key = "release_date" if path == "movie" else "first_air_date"
    hits = [x for x in res if not year or str(x.get(date_key) or "")[:4] == str(year)]
    return str((hits or res)[0]["id"]) if res else ""

def _queue_start_episode(tmdb_id):
    """Naechste ungesehene Folge einer Serie: aus Up Next, sonst nach der letzten gesehenen, sonst S1E1."""
    for item in (_load_json_file(_upnext_cache_path(), {}) or {}).get("entries") or []:
        ids = (item.get("show") or item).get("ids") or {}
        nxt = item.get("next_episode") or item.get("episode") or item
        number = nxt.get("number") or nxt.get("episode")
        if str(ids.get("tmdb")) == str(tmdb_id) and number:
            return int(nxt.get("season") or 1), int(number)
    data = _load_json_file(_WATCHED_CACHE_PATH, {})
    sets = data.get("sets") if isinstance(data, dict) and "sets" in data else data
    seen = [(int(s), int(n)) for s, n in (sets or {}).get("tmdb:%s" % tmdb_id) or [] if int(s) > 0]
    if seen:
        season, number = max(seen)
        return next_episode_after(tmdb_id, season, number) or (season, number + 1)
    return 1, 1

def queue_add(kind, tmdb_id, title, season="", number="", front=False, asap=False):
    entries = refract_queue.load(_PROFILE_DIR)
    entry = {"kind": kind, "tmdb": str(tmdb_id), "title": title or "?"}
    meta = get_tmdb_meta("movie" if kind == "movie" else "show", int(tmdb_id)) or {}
    entry["title"] = meta.get("title") or entry["title"]
    if kind == "episode":
        if str(number or "").isdigit() and str(season or "").isdigit():
            s, n = int(season), int(number)
        else:
            queued = [e for e in entries if e.get("kind") == "episode" and e.get("tmdb") == str(tmdb_id)]
            if queued:           # Serie steht schon drin: die Folge danach
                last = queued[-1]
                after = next_episode_after(tmdb_id, last["season"], last["episode"])
                s, n = after or (int(last["season"]), int(last["episode"]) + 1)
            else:
                s, n = _queue_start_episode(tmdb_id)
        pick = xbmcgui.Dialog().select("%s ab S%02dE%02d" % (entry["title"], s, n),
                                       ["Nur diese eine Folge", "Ab hier den Rest der Staffel"])
        if pick < 0:
            return False
        entry.update({"season": s, "episode": n, "mode": "season" if pick == 1 else "one"})
    if asap:
        entry["asap"] = True          # kommt ohne Rueckfrage, auch wenn gerade eine Staffel laeuft
    position = 0 if front else len(entries)
    entries.insert(position, entry)
    refract_queue.save(_PROFILE_DIR, entries)
    xbmcgui.Dialog().notification("Refract", "Eingereiht als Nr. %d: %s" % (position + 1, refract_queue.label(entry)),
                                  xbmcgui.NOTIFICATION_INFO, 4000)
    return True

def queue_play(index=0):
    """Startet einen Eintrag der Reihenfolge; er faellt erst raus, wenn wirklich ein Video laeuft."""
    entries = refract_queue.load(_PROFILE_DIR)
    if not 0 <= index < len(entries):
        return False
    entry = entries[index]
    clear_chain()
    log("Reihenfolge: starte %s" % refract_queue.label(entry))
    if entry.get("kind") == "movie":
        start_movie(entry["tmdb"], entry.get("title") or "")
        started = True
    else:
        started = start_episode(entry["tmdb"], entry["season"], entry["episode"], entry.get("title") or "")
    try:
        playing = bool(xbmc.Player().isPlayingVideo())
    except Exception:
        playing = False
    if not playing:
        playing = _wait_for_video(90 if started else 10, dialog_max=300)
    if not playing:
        xbmcgui.Dialog().notification("Refract", "%s startet nicht - bleibt in deiner Reihenfolge" % entry.get("title"),
                                      xbmcgui.NOTIFICATION_WARNING, 6000)
        return False
    entries = refract_queue.load(_PROFILE_DIR)
    if entry in entries:
        entries.remove(entry)
        refract_queue.save(_PROFILE_DIR, entries)
    if entry.get("mode") == "season":
        set_chain(entry["tmdb"], entry["season"], entry["episode"], entry.get("title") or "")
        win = xbmcgui.Window(10000)
        chain = json.loads(win.getProperty("refract.chain") or "{}")
        if chain:
            chain.update({"only_season": True, "hold": True})
            win.setProperty("refract.chain", json.dumps(chain))
    return True

def _current_episode():
    """Die gerade laufende Folge, soweit das Add-on sie kennt: {tmdb, season, number, title} oder None."""
    win = xbmcgui.Window(10000)
    for key in ("refract.chain", "refract.now"):
        try:
            data = json.loads(win.getProperty(key) or "{}")
        except Exception:
            continue
        if (data.get("tmdb") and data.get("number") and data.get("kind", "episode") == "episode"
                and time.time() - float(data.get("ts") or 0) < 6 * 3600):
            return data
    return None

def ask_while_playing(params):
    """Es laeuft schon ein Video und etwas anderes wird angeklickt: jetzt, direkt danach oder nach der Staffel?
    True = erledigt (eingereiht oder abgebrochen), False = normal starten."""
    movie = params.get("type") == "movie"
    tid = str(params.get("tmdb_id") or "")
    if not tid.isdigit() or (not movie and not (params.get("season") and params.get("number"))):
        return False
    try:
        player = xbmc.Player()
        # kurze Videos (Trailer, Vorschau im Skin) zaehlen nicht
        if not player.isPlayingVideo() or float(player.getTotalTime() or 0) < 600:
            return False
    except Exception:
        return False
    current = _current_episode()
    if current and not movie and (str(current["tmdb"]), int(current["season"]), int(current["number"])) == (
            tid, int(params["season"]), int(params["number"])):
        return False
    choices = ["Jetzt abspielen", "Gleich danach"] + (["Nach der Staffel"] if current else [])
    pick = xbmcgui.Dialog().select("Es l\u00e4uft schon etwas", choices)
    if pick < 0:
        return True
    if pick == 0:
        return False
    kind = "movie" if movie else "episode"
    title = params.get("title") or ""
    after_season = pick == 2
    added = queue_add(kind, tid, title, params.get("season") or "", params.get("number") or "",
                      front=not after_season, asap=not after_season)
    if added and after_season:
        chain = {"tmdb": str(current["tmdb"]), "season": int(current["season"]), "number": int(current["number"]),
                 "title": current.get("title") or "", "ts": time.time(), "only_season": True, "hold": True}
        xbmcgui.Window(10000).setProperty("refract.chain", json.dumps(chain))
    return True

def route_queue(_params):
    art = _default_addon_art()
    entries = refract_queue.load(_PROFILE_DIR)
    if not entries:
        add_item("Noch leer - Rechtsklick auf Folge, Serie oder Film: %s" % QUEUE_LABEL, {"mode": "noop"}, art=art)
    else:
        add_item("[COLOR lime]Jetzt starten[/COLOR]", {"mode": "qstart"}, art=art)
        for index, entry in enumerate(entries):
            add_item("%d. %s" % (index + 1, refract_queue.label(entry)), {"mode": "qitem", "i": str(index)}, art=art)
        add_item("[COLOR gray]Reihenfolge leeren[/COLOR]", {"mode": "qclear"}, art=art)
    finish_dir(content="files", sort=False)

def route_qadd(params):
    queue_add(params.get("kind") or "episode", params.get("tmdb"), params.get("title"),
              params.get("season"), params.get("number"))

def route_qstart(params):
    queue_play(int(params.get("i") or 0))
    xbmc.executebuiltin("Container.Refresh")

def route_qitem(params):
    entries = refract_queue.load(_PROFILE_DIR)
    index = int(params.get("i") or 0)
    if not 0 <= index < len(entries):
        return
    pick = xbmcgui.Dialog().select(refract_queue.label(entries[index]),
                                   ["Jetzt abspielen", "Nach oben", "Nach unten", "Entfernen"])
    if pick == 0:
        xbmc.executebuiltin("RunPlugin(%s)" % build_url({"mode": "qstart", "i": str(index)}))
        return
    if pick in (1, 2):
        entries = refract_queue.move(entries, index, -1 if pick == 1 else 1)
    elif pick == 3:
        entries.pop(index)
    else:
        return
    refract_queue.save(_PROFILE_DIR, entries)
    xbmc.executebuiltin("Container.Refresh")

def route_qclear(_params):
    if xbmcgui.Dialog().yesno("Refract", "Deine Reihenfolge leeren?"):
        refract_queue.save(_PROFILE_DIR, [])
        xbmc.executebuiltin("Container.Refresh")

def add_item(label, params, art=None, is_folder=False, info=None, context=None, url=None, playable=False, unique_ids=None):
    listitem = xbmcgui.ListItem(label)
    if art:
        listitem.setArt(art)
    if info or unique_ids:
        apply_video_info(listitem, info or {}, unique_ids)
    if playable:
        listitem.setProperty("IsPlayable", "true")
    elif not is_folder:
        # Alle Nicht-Ordner sind Aktionen (play/sync/mark/noop), nichts, was Kodi
        # selbst abspielt. Explizit "false", sonst packt Kodi den Eintrag in die
        # Playlist ("Playlist Player: skipping unplayable item").
        listitem.setProperty("IsPlayable", "false")
    context = _menu_context(params, context, label)
    if context:
        listitem.addContextMenuItems(context)
    xbmcplugin.addDirectoryItem(HANDLE, url or build_url(params), listitem, is_folder)

def title_of(item):
    for key in ("title", "name", "display_name"):
        value = item.get(key)
        if value:
            return value
    return "Unbekannter Titel (%s)" % ((item.get("ids") or {}).get("refract") or "?")

def syncshow_params(item):
    ids = item.get("ids") or {}
    params = {"mode": "syncshow", "refract": ids.get("refract") or "",
              "type": item.get("type") or "show"}
    for key in ("tmdb", "tvdb", "imdb"):
        if ids.get(key) is not None:
            params[key] = ids[key]
    return params

SYNC_LABEL = "Gesehen-Status in Kodi abgleichen (Refract \u2192 Kodi)"

def _tmdbhelper_player():
    try:
        return (ADDON.getSetting("tmdbhelper_player") or "").strip()
    except Exception:
        return ""

def tmdbhelper_url(title_type, tmdb_id, season=None, number=None):
    base = "plugin://plugin.video.themoviedb.helper/?"
    extra = {"player": _tmdbhelper_player()} if _tmdbhelper_player() else {}
    if title_type == "movie":
        return base + urllib.parse.urlencode(
            dict({"info": "play", "type": "movie", "tmdb_id": tmdb_id}, **extra))
    if season is not None and number is not None:
        return base + urllib.parse.urlencode(
            dict({"info": "play", "type": "tv", "tmdb_id": tmdb_id,
                  "season": int(season), "episode": int(number)}, **extra))
    return base + urllib.parse.urlencode(
        {"info": "seasons", "type": "tv", "tmdb_id": tmdb_id})

def _source_line(x):
    """'Quelle und Sicherheit' der DUB/SUB-Angabe eines Season-Titels in einem Satz (fuer den Plot)."""
    lang, conf = x.get("_lang") or "other", x.get("_conf")
    if lang == "other":
        return ""
    w = x.get("_why") or {}
    src = w.get("src")
    sure = "sicher" if conf == "ok" else "vermutet"
    if x.get("_manual") or src == "manual":
        return "Quelle: von dir festgelegt (sicher)"
    if src == "aniworld":
        return "Quelle: AniWorld, %s von %s Folgen auf Deutsch (sicher)" % (w.get("dub", "?"), w.get("total", "?"))
    if src == "news":
        return "Quelle: Anime2You-News (%s)" % sure
    if src == "a2y":
        return "Quelle: Anime2You-Suche (%s)" % sure
    if src == "liste":
        return "Quelle: deine Refract-Liste %s (sicher)" % (w.get("list") or "")
    if src == "restored":
        return "Quelle: frueherer Stand (%s)" % sure
    if conf != "ok":
        return "Quelle: Vermutung ohne News-Beleg"
    return "Quelle: nicht belegt (%s)" % sure

def _in_kodi_library(ids, title_type):
    """Abgleich Refract -> Kodi nur anbieten, wenn die Serie wirklich in der Kodi-Bibliothek steht."""
    if title_type == "movie":
        return False
    try:
        index = kodi_show_index()
        return any((k, str(ids[k])) in index for k in ("tvdb", "tmdb", "imdb") if ids.get(k) is not None)
    except Exception:
        return True

def _known_not_anime(item, title_type, tmdb_id):
    if item.get("is_anime"):
        return False
    if item.get("is_anime") is False:
        return True
    try:
        meta = get_tmdb_meta(title_type, int(tmdb_id)) or {}
        return meta.get("is_anime") is False
    except Exception:
        return False

def add_title(item, dub_ids=None):
    ids = item.get("ids") or {}
    title_type = item.get("type") or "show"
    mediatype = "movie" if title_type == "movie" else "tvshow"
    sync_url = build_url(syncshow_params(item))
    tmdb_id = ids.get("tmdb")

    raw_name = item.get("_season_title") or title_of(item)
    prefix = ""
    if item.get("_lang"):
        kind_tag = "[COLOR orange][F][/COLOR]" if title_type == "movie" else "[COLOR silver][S][/COLOR]"
        lang_val = item.get("_lang")
        hint = _as_hint(item)
        if lang_val == "dub":
            prefix = "[COLOR lime][B][DUB][/B][/COLOR] %s " % kind_tag
        elif hint == "dubbed":
            prefix = "[COLOR lime][DUB?][/COLOR] %s " % kind_tag
        elif lang_val == "sub" and item.get("_conf") == "guess":
            prefix = "[COLOR cyan][SUB?][/COLOR] %s " % kind_tag
        elif lang_val == "sub":
            prefix = "[COLOR cyan][B][SUB][/B][/COLOR] %s " % kind_tag
        elif hint == "planned":
            prefix = "[COLOR khaki][DUB geplant][/COLOR] %s " % kind_tag
        elif hint == "extras":
            prefix = "[COLOR khaki][nur Filme/OVA][/COLOR] %s " % kind_tag
        else:
            prefix = "[COLOR khaki][OFFEN][/COLOR] %s " % kind_tag
    elif dub_ids:
        dub_set, sub_set = dub_ids
        item_keys = {(k, str(ids[k])) for k in ("refract", "tmdb", "tvdb") if ids.get(k) is not None}
        if item_keys & dub_set:
            prefix = "[COLOR lime][B][DUB][/B][/COLOR] "
        elif item_keys & sub_set:
            prefix = "[COLOR cyan][B][SUB][/B][/COLOR] "

    if item.get("_lang"):
        if item.get("_owned"):
            prefix += "[COLOR lightgreen][IN BIB][/COLOR] "
        if item.get("_sequel"):
            prefix += "[COLOR orchid][NEUE STAFFEL][/COLOR] "
    if item.get("_event_new"):
        prefix = "[COLOR red][B]NEU[/B][/COLOR] " + prefix
    if item.get("_cal_prefix"):
        prefix = item["_cal_prefix"] + " " + prefix
    display_name = prefix + raw_name
    if item.get("_lang") and item.get("_air"):
        display_name += " [COLOR gray]- %s[/COLOR]" % item["_air"]
    if item.get("_event_short"):
        display_name += " [COLOR gold]· %s[/COLOR]" % item["_event_short"]
    aw_e = _aw_info(tmdb_id) if (title_type != "movie" and tmdb_id) else None
    aw_short = _aw_summary(aw_e.get("seasons"), long=False) if aw_e else ""
    aw_long = _aw_summary(aw_e.get("seasons")) if aw_e and aw_e.get("dub") else ""
    if aw_short:
        display_name += " [COLOR lime]\u00b7 Dub %s[/COLOR]" % aw_short

    meta = get_tmdb_meta(title_type, tmdb_id)
    if not item.get("_lang") and meta.get("is_anime") is False:
        dub_ids = None                              # Realfilm/-serie: kein DUB/SUB-Zeichen
        for tag in ("[COLOR lime][B][DUB][/B][/COLOR] ", "[COLOR cyan][B][SUB][/B][/COLOR] "):
            display_name = display_name.replace(tag, "")
    art = {}
    if meta.get("poster"):
        art["poster"] = art["thumb"] = art["icon"] = meta["poster"]
    if meta.get("fanart"):
        art["fanart"] = meta["fanart"]

    info = {
        "mediatype": mediatype,
        "title": display_name,
        "plot": _plot_fallback(meta.get("plot") or "", title_type, tmdb_id),
    }
    if item.get("_lang"):
        notes = []
        # Klartext-Status (Skins zeigen oft keinen Titel, aber Plot/Tagline/Altersfreigabe)
        if lang_val == "dub":
            status = "GER DUB"
        elif hint == "dubbed":
            status = "DUB vermutet"
        elif lang_val == "sub" and item.get("_conf") == "guess":
            status = "SUB (unbestaetigt)"
        elif lang_val == "sub":
            status = "GER SUB"
        elif hint == "planned":
            status = "DUB geplant"
        else:
            status = "OFFEN"
        color = {"GER DUB": "lime", "GER SUB": "cyan", "DUB vermutet": "lime"}.get(status, "khaki")
        info["mpaa"] = "[COLOR %s]%s[/COLOR]" % (color, status)
        extra = item.get("_air") or ""
        if item.get("_gone") or item.get("_end"):
            extra = " \u00b7 ".join(x for x in (extra, _grace_text(item) or item.get("_end")) if x)
        info["tagline"] = "%s%s" % (raw_name, "  [COLOR gray]\u00b7 %s[/COLOR]" % extra if extra else "")
        if item.get("_event_text"):
            notes.append(item["_event_text"] + (" (" + item["_event_short_age"] + ")" if item.get("_event_short_age") else ""))
        if item.get("_manual"):
            notes.append("Von dir festgelegt (Menue: Zuruecksetzen)")
        if item.get("_owned"):
            notes.append("In deiner Bibliothek/Refract-Liste")
        if item.get("_sequel"):
            notes.append("Neue Staffel/Fortsetzung")
        if item.get("_gone") and _keep_until_handled(item):
            notes.append("Season beendet, bleibt aber in der Liste, bis du den Titel speicherst oder aussortierst")
        elif item.get("_gone"):
            notes.append("Season beendet: bleibt noch %s, danach faellt der Titel aus 'Neue Season'" % _grace_text(item).replace("beendet, noch ", ""))
        elif item.get("_end"):
            notes.append("Bleibt in 'Neue Season' %s (danach faellt der Titel automatisch raus)" % item["_end"])
        if _as_note(item) and not item.get("_list_hint"):
            notes.append(_as_note(item))
        if item.get("_via") == "a2y":
            notes.append("Synchro durch Anime2You-News belegt")
        try:
            if ADDON.getSettingBool("plot_source") and _source_line(item):
                notes.append(_source_line(item))
        except Exception:
            pass
        if notes:
            info["plot"] = " | ".join(notes) + "\n\n" + info["plot"]
    if not item.get("_lang") and dub_ids:        # Skins mit Clearlogo zeigen den Titel nicht: Status auch in Tagline/Plot
        d_set, s_set = dub_ids
        k_set = {(k, str(ids[k])) for k in ("refract", "tmdb", "tvdb") if ids.get(k) is not None}
        word = "GER DUB" if (k_set & d_set) else "GER SUB" if (k_set & s_set) else ""
        if word:
            info["mpaa"] = "[COLOR %s]%s[/COLOR]" % ("lime" if word.endswith("DUB") else "cyan", word)
            try:
                if ADDON.getSettingBool("plot_source"):
                    info["plot"] = ("%s\n\nQuelle: deine Refract-Liste" % (info.get("plot") or "")).strip()
            except Exception:
                pass
    info.setdefault("tagline", raw_name)               # laufende Zeile: immer der volle Titel
    if meta.get("date"):
        info["aired"] = info["premiered"] = meta["date"]
    if title_type == "movie" and tmdb_id:
        state = (_load_json_file(_MOVIE_DUB_PATH, {}).get(str(tmdb_id)) or {}).get("state")
        if state in _MOVIE_DUB_WORDS:
            info["plot"] = "%s\n%s" % (_MOVIE_DUB_WORDS[state], info.get("plot") or "")
    if aw_long:
        info["plot"] = "AniWorld Dub: %s\n\n%s" % (aw_long, info.get("plot") or "")
    if title_type == "movie" and meta.get("runtime"):
        info["duration"] = int(meta["runtime"]) * 60        # sonst zeigt 'Endet um' die aktuelle Uhrzeit
    if item.get("year"):
        info["year"] = int(item["year"])
    if meta.get("rating"):
        info["rating"] = float(meta["rating"])
    if item.get("_watched"):
        info["playcount"] = 1

    unique_ids = {}
    for key in ("tmdb", "tvdb", "imdb"):
        if ids.get(key) is not None:
            unique_ids[key] = str(ids[key])

    target_params = {"mode": "noop"}
    target_url = None
    is_folder = False
    if ADDON.getSettingBool("play_via_tmdbhelper") and tmdb_id:
        if title_type == "movie":
            target_params = {"mode": "play", "type": "movie", "tmdb_id": str(tmdb_id)}
        else:
            target_params = {
                "mode": "seasons",
                "tmdb_id": str(tmdb_id),
                "refract": str(ids.get("refract") or ""),
                "tvdb": str(ids.get("tvdb") or ""),
                "title": raw_name,
            }
            is_folder = True
    elif ADDON.getSettingBool("play_via_tmdbhelper") and title_type != "movie" and raw_name:
        target_params, is_folder = {"mode": "awopen", "title": raw_name}, True

    ctx = [(SYNC_LABEL, "RunPlugin(%s)" % sync_url)] if _in_kodi_library(ids, title_type) else []
    if tmdb_id:
        if str(tmdb_id) in _waiting_ids():
            ctx.append(("Nicht mehr auf DUB warten", "RunPlugin(%s)" % build_url({"mode": "waitdel", "tmdb": str(tmdb_id)})))
        elif (item.get("_lang") != "dub" and ADDON.getSettingBool("anime_features")
              and not _known_not_anime(item, title_type, tmdb_id)):
            ctx.append(("Auf DUB warten", "RunPlugin(%s)" % build_url(
                {"mode": "waitadd", "tmdb": str(tmdb_id), "title": raw_name, "type": title_type})))
    if item.get("_list_hint") and tmdb_id:
        ctx.append(("Auf Refract-Liste GER-DUB setzen", "RunPlugin(%s)" % build_url({"mode": "listdubpush", "tmdb": str(tmdb_id)})))
        ctx.append(("Kein DUB (Hinweis ausblenden)", "RunPlugin(%s)" % build_url({"mode": "listdubno", "tmdb": str(tmdb_id)})))
    elif item.get("_lang") and tmdb_id:
        ctx.append(("Nicht interessiert (dauerhaft ausblenden)", "RunPlugin(%s)" % build_url({"mode": "localdel", "tmdb": str(tmdb_id)})))
        ctx.append(("Falsch erkannt? Neu zuordnen", "RunPlugin(%s)" % build_url({"mode": "localfix", "key": _season_key(item)})))
        ctx.append(("Auf Refract-Liste setzen (GER-DUB/SUB)", "RunPlugin(%s)" % build_url({"mode": "season2refract", "key": _season_key(item)})))
        ctx.append(("Season jetzt aktualisieren", "RunPlugin(%s)" % build_url({"mode": "refreshseason"})))
        if not (item.get("_lang") == "dub" and item.get("_conf") == "ok"):
            ctx.append(("Als DUB bestaetigen", "RunPlugin(%s)" % build_url({"mode": "confirmdub", "tmdb": str(tmdb_id)})))
        if item.get("_as") in ("dubbed", "planned") and not item.get("_as_no"):
            ctx.append(("Kein DUB (AniSearch-Hinweis ausblenden)", "RunPlugin(%s)" % build_url({"mode": "nodub", "tmdb": str(tmdb_id)})))
        ctx.append(("Warum? (Status erklaeren)", "RunPlugin(%s)" % build_url({"mode": "why", "tmdb": str(tmdb_id)})))
        if item.get("_lang") == "dub":
            ctx.append(("Ist doch SUB (nicht DUB)", "RunPlugin(%s)" % build_url({"mode": "notdub", "tmdb": str(tmdb_id)})))
        if item.get("_manual") or item.get("_as_no") or item.get("_via"):
            ctx.append(("Zuruecksetzen (wieder automatisch)", "RunPlugin(%s)" % build_url({"mode": "resetauto", "tmdb": str(tmdb_id)})))

    add_item(
        display_name, target_params,
        url=target_url, is_folder=is_folder,
        art=art, info=info, unique_ids=unique_ids,
        context=ctx,
    )


_SHOW_INDEX_CACHE = None

def kodi_show_index():
    global _SHOW_INDEX_CACHE
    if _SHOW_INDEX_CACHE is None:
        from sync_engine import KodiLibrary
        lib = KodiLibrary()
        _SHOW_INDEX_CACHE = {}
        for show in lib.shows():
            for kind, value in KodiLibrary.external_ids(show).items():
                _SHOW_INDEX_CACHE.setdefault((kind, str(value)), show)
    return _SHOW_INDEX_CACHE

def _extract_all_ids(item):
    found = set()
    sources = [item]
    for sub in ("show", "movie", "title"):
        if isinstance(item.get(sub), dict):
            sources.append(item[sub])
    for src in sources:
        ids = src.get("ids") or {}
        for kind in ("refract", "tmdb", "tvdb", "imdb"):
            val = ids.get(kind)
            if val is not None:
                found.add((kind, str(val)))
    return found

_COMPLETED_CACHE_PATH = os.path.join(_PROFILE_DIR, "completed_cache.json")
_COMPLETED_TTL = 600

def _read_completed_cache(max_age=None):
    try:
        if max_age is not None and (time.time() - os.path.getmtime(_COMPLETED_CACHE_PATH)) > max_age:
            return None
        with open(_COMPLETED_CACHE_PATH, "r", encoding="utf-8") as f:
            return set(tuple(x) for x in json.load(f))
    except Exception:
        return None

def _completed_refract_ids(api):
    """Alle in Refract als 'completed', 'up_to_date' oder 'dropped' markierten IDs (10 Min. gecacht).

    Spart bei jedem Oeffnen einer Liste komplette Bibliotheks-Abrufe und
    schont damit das Rate-Limit. Bei Fehlern (z. B. 429) wird der alte Stand benutzt.
    """
    cached = _read_completed_cache(_COMPLETED_TTL)
    if cached is not None:
        return cached
    done = set()
    complete = True
    for st in ("completed", "up_to_date", "dropped"):
        try:
            for item in api.library(status=st):
                done |= _extract_all_ids(item)
        except Exception as error:
            complete = False
            log("Status-Abruf (%s) fehlgeschlagen: %s" % (st, error))
    try:
        done |= api.watched_movie_ids()
    except Exception as error:
        complete = False
        log("Watched-Movies-Abruf fehlgeschlagen: %s" % error)
    if complete:
        try:
            os.makedirs(_PROFILE_DIR, exist_ok=True)
            tmp = _COMPLETED_CACHE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump([list(x) for x in done], f)
            os.replace(tmp, _COMPLETED_CACHE_PATH)
        except Exception:
            pass
        return done
    return done | (_read_completed_cache() or set())

def _item_is_completed(item, completed_ids):
    if item.get("status") in ("completed", "up_to_date"):
        return True
    if _extract_all_ids(item) & completed_ids:
        return True
    return is_fully_watched(item)

def is_fully_watched(item):
    if item.get("status") in ("completed", "up_to_date"):
        return True
    ids = item.get("ids") or {}
    show = None
    for kind in ("tmdb", "tvdb"):
        value = ids.get(kind)
        if value is not None:
            show = kodi_show_index().get((kind, str(value)))
            if show:
                break
    if not show:
        return False
    from sync_engine import KodiLibrary
    episodes = KodiLibrary().episodes(show["tvshowid"])
    return bool(episodes) and all((ep.get("playcount") or 0) > 0 for ep in episodes)

def prepare_list_items(items, api, newest_first=True, show_all=False, force_title_sort=False):
    """Blendet Gesehenes aus (wenn aktiv) oder schiebt es ans Ende der Liste."""
    completed_ids = _completed_refract_ids(api)
    hide = ADDON.getSettingBool("hide_watched") and not show_all
    unwatched = []
    watched = []
    for item in items:
        try:
            done = _item_is_completed(item, completed_ids)
        except Exception as error:
            log("Filter-Fehler bei %s: %s" % (title_of(item), error))
            done = False
        if done:
            if not hide:
                item["_watched"] = True
                watched.append(item)
        else:
            unwatched.append(item)

    if newest_first:
        try:
            by_title = force_title_sort or ADDON.getSettingInt("list_sort") == 1
        except Exception:
            by_title = force_title_sort
        if by_title:
            unwatched.sort(key=lambda i: title_of(i).lower())
            watched.sort(key=lambda i: title_of(i).lower())
        else:
            unwatched.sort(key=_added_timestamp, reverse=True)
            watched.sort(key=_added_timestamp, reverse=True)

    if force_title_sort:
        return sorted(unwatched + watched, key=lambda i: title_of(i).lower())
    return unwatched + watched

_WATCHED_REFRESH_FLAG = os.path.join(_PROFILE_DIR, "watched_refresh.flag")
_WATCHED_MAX_AGE = 24 * 3600        # aelter: Plugin baut notfalls selbst (schrittweise) neu auf

def clear_completed_cache():
    """Nach einem Sync nur die 'abgeschlossen'-Liste verwerfen. Der Gesehen-Verlauf bleibt!"""
    try:
        if os.path.exists(_COMPLETED_CACHE_PATH):
            os.remove(_COMPLETED_CACHE_PATH)
    except Exception:
        pass

def request_watched_refresh():
    """Bittet den Hintergrunddienst, den Verlauf bald neu zu laden (alte Haekchen bleiben bis dahin)."""
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        with open(_WATCHED_REFRESH_FLAG, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass

def watched_cache_age():
    """Alter des Verlaufs-Caches in Sekunden, None wenn es keinen gibt."""
    try:
        return time.time() - os.path.getmtime(_WATCHED_CACHE_PATH)
    except OSError:
        return None

def rebuild_watched_cache(api, wait_fn):
    """Laedt den kompletten Gesehen-Verlauf geduldig neu (fuer den Hintergrunddienst).

    Bei Rate-Limit wird mit wait_fn(sekunden) gewartet; wait_fn liefert True, wenn Kodi
    beendet wird. Geschrieben wird erst, wenn alles da ist, und atomar. Waehrenddessen lokal
    gesetzte Haekchen (Scrobble/Markieren) gehen nicht verloren.
    """
    started = time.time()
    sets, cursor = {}, None
    while True:
        sets, cursor, complete, wait = api.watched_sets_resumable(sets, cursor)
        if complete:
            break
        log("Verlauf-Aufbau pausiert (Rate-Limit), weiter in %d s" % int(wait))
        if wait_fn(min(float(wait), 300.0) + 1.0):
            return False
    try:
        if os.path.getmtime(_WATCHED_CACHE_PATH) > started:
            sets = _union_sets(sets, _sets_from_raw(_read_json(_WATCHED_CACHE_PATH)))
    except OSError:
        pass
    _write_json(_WATCHED_CACHE_PATH, _raw_from_sets(sets))
    for path in (_WATCHED_BUILD_PATH, _WATCHED_REFRESH_FLAG):
        try:
            os.remove(path)
        except OSError:
            pass
    log("Gesehen-Verlauf neu aufgebaut: %d Serien" % len(sets))
    return True

def clear_watched_cache():
    for path in (_WATCHED_CACHE_PATH, _WATCHED_BUILD_PATH, _COMPLETED_CACHE_PATH):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

_WATCHED_BUILD_PATH = os.path.join(_PROFILE_DIR, "watched_build.json")

def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None

def _write_json(path, obj):
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except Exception:
        pass

def _sets_from_raw(raw):
    return {tuple(k.split(":", 1)): set(tuple(x) for x in v) for k, v in (raw or {}).items()}

def _raw_from_sets(sets):
    return {"%s:%s" % (k[0], k[1]): [list(x) for x in v] for k, v in sets.items()}

def _union_sets(a, b):
    merged = {k: set(v) for k, v in a.items()}
    for k, v in b.items():
        merged.setdefault(k, set()).update(v)
    return merged

def get_watched_sets_cached(api):
    """Gesehene Episoden aus dem lokalen Cache; holt den Verlauf bei Bedarf nach.

    Ist die API am Limit (429), wird der Abruf abgebrochen, der Teilstand gespeichert
    und beim naechsten Mal dort fortgesetzt. Die Ansicht bekommt solange den
    bisherigen Stand (Cache + Teilstand), statt mit einem Fehler zu scheitern.
    """
    cached_raw = _read_json(_WATCHED_CACHE_PATH)
    build = _read_json(_WATCHED_BUILD_PATH)
    base = _sets_from_raw(cached_raw)
    age = watched_cache_age()
    if cached_raw is not None and age is not None and age < _WATCHED_MAX_AGE:
        return base      # Der Hintergrunddienst haelt ihn aktuell; das Menue wartet nie auf die API

    building = _sets_from_raw(build.get("sets")) if build else {}
    if build and time.time() < float(build.get("retry_at") or 0):
        return _union_sets(base, building)          # Rate-Limit-Pause: nichts anfragen

    try:
        building, cursor, complete, wait = api.watched_sets_resumable(
            building, build.get("cursor") if build else None)
    except Exception as error:
        log("Verlauf konnte nicht geladen werden: %s" % error)
        return _union_sets(base, building)
    if complete:
        _write_json(_WATCHED_CACHE_PATH, _raw_from_sets(building))
        try:
            os.remove(_WATCHED_BUILD_PATH)
        except OSError:
            pass
        return building
    log("Verlauf nur teilweise geladen (Rate-Limit), naechster Versuch in %d s" % int(wait))
    _write_json(_WATCHED_BUILD_PATH, {
        "cursor": cursor, "sets": _raw_from_sets(building), "retry_at": time.time() + float(wait)})
    return _union_sets(base, building)

def watched_for_show_cached(api, refract=None, tmdb=None, tvdb=None):
    try:
        all_sets = get_watched_sets_cached(api)
    except Exception as error:
        log("Gesehen-Status nicht verfuegbar: %s" % error)
        all_sets = {}
    wanted = set()
    for kind, value in (("refract", refract), ("tmdb", tmdb), ("tvdb", tvdb)):
        if value:
            wanted |= all_sets.get((kind, str(value)), set())
    return wanted

def route_seasons(params):
    api = get_api()
    tmdb_id = params.get("tmdb_id")
    refract_id = params.get("refract") or None
    tvdb_id = params.get("tvdb") or None
    show_title = params.get("title") or "Serie"

    data = fetch_tmdb_json("tv/%s" % tmdb_id)
    watched_eps = watched_for_show_cached(api, refract=refract_id, tmdb=str(tmdb_id), tvdb=tvdb_id)
    img_base = "https://" + "image." + "tmdb.org" + "/t/p/"

    fanart = (img_base + "w1280" + data["backdrop_path"]) if data.get("backdrop_path") else ""
    show_poster = (img_base + "w500" + data["poster_path"]) if data.get("poster_path") else ""

    for season in data.get("seasons") or []:
        s_num = season.get("season_number")
        ep_count = season.get("episode_count") or 0
        if s_num is None or ep_count == 0:
            continue
        s_num = int(s_num)
        watched_in_season = sum(1 for (s, _) in watched_eps if s == s_num)
        label = season.get("name") or ("Staffel %d" % s_num)
        if watched_in_season > 0:
            label += "  (%d/%d gesehen)" % (watched_in_season, ep_count)

        poster = (img_base + "w500" + season["poster_path"]) if season.get("poster_path") else show_poster
        art = {}
        if poster:
            art["poster"] = art["thumb"] = art["icon"] = poster
        if fanart:
            art["fanart"] = fanart

        info = {
            "mediatype": "season",
            "tvshowtitle": show_title,
            "season": s_num,
            "plot": _plot_fallback(season.get("overview") or data.get("overview") or "", "show", tmdb_id),
        }
        if watched_in_season >= ep_count and ep_count > 0:
            info["playcount"] = 1

        add_item(
            label,
            {
                "mode": "episodes",
                "tmdb_id": str(tmdb_id),
                "refract": str(refract_id or ""),
                "tvdb": str(tvdb_id or ""),
                "season": str(s_num),
                "title": show_title,
            },
            is_folder=True,
            art=art,
            info=info,
        )
    finish_dir(content="seasons", sort=False)

def update_watched_cache(ids_dict, season, number, watched=True):
    """Aktualisiert eine einzelne Episode direkt im lokalen Cache."""
    try:
        if not os.path.exists(_WATCHED_CACHE_PATH):
            return
        with open(_WATCHED_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        target = data["sets"] if (isinstance(data, dict) and "sets" in data) else data
        ep_pair = [int(season), int(number)]
        for k, v in ids_dict.items():
            if v:
                key = "%s:%s" % (k, v)
                eps = target.setdefault(key, [])
                if watched and ep_pair not in eps:
                    eps.append(ep_pair)
                elif not watched and ep_pair in eps:
                    eps.remove(ep_pair)
        with open(_WATCHED_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass

def route_episodes(params):
    api = get_api()
    tmdb_id = params.get("tmdb_id")
    refract_id = params.get("refract") or None
    tvdb_id = params.get("tvdb") or None
    s_num = int(params.get("season") or 1)
    show_title = params.get("title") or "Serie"

    data = fetch_tmdb_json("tv/%s/season/%d" % (tmdb_id, s_num))
    watched_eps = watched_for_show_cached(api, refract=refract_id, tmdb=str(tmdb_id), tvdb=tvdb_id)
    img_base = "https://" + "image." + "tmdb.org" + "/t/p/"

    if not refract_id:
        try:
            refract_id = api.resolve_refract_id("tmdb", tmdb_id) or ""
        except Exception as error:      # z. B. Rate-Limit: dann eben ohne Kontextmenue
            log("Refract-Id nicht aufloesbar: %s" % error)
            refract_id = ""

    highlighted_next = False

    today_str = datetime.date.today().isoformat()
    highlighted_next = False
    lang_labels = _episode_lang_labels(tmdb_id, show_title, s_num, data.get("episodes") or [])
    lang_line = ""
    try:
        if ADDON.getSettingBool("plot_langline") and ADDON.getSettingBool("anime_features") and _is_anime_show(tmdb_id):
            parts_l = ["Wiedergabe: " + _lang_pref_text(tmdb_id)]
            if _EPLANG_LAST.get("line"):
                parts_l.append(_EPLANG_LAST["line"])
            lang_line = "[COLOR gray]" + " | ".join(parts_l) + "[/COLOR]\n\n"
    except Exception:
        lang_line = ""

    en_plots = _episode_plots_en(tmdb_id, s_num, data.get("episodes") or [])
    for ep in data.get("episodes") or []:
        e_num = int(ep.get("episode_number") or 0)
        ep_title = ep.get("name") or ("Folge %d" % e_num)
        air_date = ep.get("air_date") or ""
        is_watched = (s_num, e_num) in watched_eps

        is_future = bool(air_date and air_date > today_str)
        is_today = bool(air_date and air_date == today_str)

        if is_future:
            parts = air_date.split("-")
            de_date = "%s.%s.%s" % (parts[2], parts[1], parts[0]) if len(parts) == 3 else air_date
            display_title = "[COLOR dimgray]%s [Release: %s][/COLOR]" % (ep_title, de_date)
        elif not is_watched and not highlighted_next and _setting_bool("highlight_next", False):
            prefix = "[HEUTE] " if is_today else ""
            display_title = "[COLOR red][B]>> %s%s[/B][/COLOR]" % (prefix, ep_title)
            highlighted_next = True
        elif is_today:
            display_title = "[COLOR yellow][HEUTE] %s[/COLOR]" % ep_title
        else:
            display_title = ep_title

        if lang_labels.get(e_num):
            display_title = "%s %s" % (lang_labels[e_num], display_title)
        label = "%d. %s" % (e_num, display_title)
        resume_note = _resume_note("episode", tmdb_id, s_num, e_num)
        if resume_note:
            label += "  [COLOR yellow](%s)[/COLOR]" % resume_note
        still = (img_base + "w500" + ep["still_path"]) if ep.get("still_path") else ""
        art = {}
        if still:
            art["thumb"] = art["icon"] = art["fanart"] = still

        info = {
            "mediatype": "episode",
            "tvshowtitle": show_title,
            "title": display_title,

            "season": s_num,
            "episode": e_num,
            "plot": (resume_note[:1].upper() + resume_note[1:] + "\n\n" if resume_note else "") + lang_line + (ep.get("overview") or en_plots.get(e_num, "")),
            "aired": ep.get("air_date") or "",
        }
        if ep.get("vote_average"):
            info["rating"] = float(ep["vote_average"])
        if is_watched:
            info["playcount"] = 1

        context = [("[COLOR lime][B]Ab hier abspielen[/B][/COLOR] (l\u00e4uft automatisch weiter)", "RunPlugin(%s)" % build_url(
            {"mode": "playfrom", "tmdb_id": str(tmdb_id), "season": str(s_num), "number": str(e_num), "title": show_title}))]
        context.append(("AniWorld-Name festlegen (xStream)", "RunPlugin(%s)" % build_url(
            {"mode": "setslug", "tmdb_id": str(tmdb_id)})))
        context.append(("Sprache f\u00fcr diese Serie (Dub/Sub)", "RunPlugin(%s)" % build_url(
            {"mode": "setlang", "tmdb_id": str(tmdb_id)})))
        if refract_id:
            if is_watched:
                mark_p = {
                    "mode": "mark", "refract": refract_id, "tmdb": str(tmdb_id or ""),
                    "tvdb": str(tvdb_id or ""), "season": s_num, "number": e_num, "watched": "0", "title": show_title,
                }
                context.append(("Als ungesehen markieren (Refract)", "RunPlugin(%s)" % build_url(mark_p)))
            else:
                mark_p = {
                    "mode": "mark", "refract": refract_id, "tmdb": str(tmdb_id or ""),
                    "tvdb": str(tvdb_id or ""), "season": s_num, "number": e_num, "watched": "1", "title": show_title,
                }
                context.append(("Als gesehen markieren (Refract)", "RunPlugin(%s)" % build_url(mark_p)))

        add_item(
            label,
            {
                "mode": "play",
                "type": "show",
                "tmdb_id": str(tmdb_id),
                "season": str(s_num),
                "number": str(e_num),
                "title": show_title,
            },
            is_folder=False,
            art=art,
            info=info,
            context=context,
        )

    _save_tmdb_cache()
    xbmcplugin.setContent(HANDLE, "episodes")
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_EPISODE)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_TITLE_IGNORE_THE)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)





# ---------- Anime ueber xStream/AniWorld + "Ab hier abspielen" ----------

def _slug_file():
    return os.path.join(_PROFILE_DIR, "xstream_slugs.json")

def _load_slugs():
    try:
        with open(_slug_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _save_slug(tmdb_id, slug):
    data = _load_slugs()
    if data.get(str(tmdb_id)) == slug:
        return
    data[str(tmdb_id)] = slug
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        with open(_slug_file(), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
    except Exception as error:
        log("xStream-Namen nicht speicherbar: %s" % error)

def _slugify(text):
    import unicodedata
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    t = t.replace("'", "").replace("\u2019", "")
    t = _re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    return t

def _xstream_slugs(tmdb_id, title):
    """Moegliche AniWorld-Namen: gemerkter/handgepflegter zuerst, dann aus englischem/deutschem/Original-Titel."""
    out = []
    def add(s):
        if s and s not in out:
            out.append(s)
    saved = _load_slugs().get(str(tmdb_id))
    if isinstance(saved, list):
        for s in saved:
            add(s)
    elif saved:
        add(saved)
    names = []
    year = None
    try:
        en = fetch_tmdb_json("tv/%s" % tmdb_id, lang="en-US")
        names += [en.get("name"), en.get("original_name")]
        year = int((en.get("first_air_date") or "0000")[:4]) or None
    except Exception:
        pass
    # Alternative Titel (enthalten oft die Romaji-Schreibweise, die AniWorld nutzt)
    try:
        alt = fetch_tmdb_json("tv/%s/alternative_titles" % tmdb_id, lang="en-US")
        results = alt.get("results") or []
        results.sort(key=lambda r: 0 if (r.get("iso_3166_1") in ("JP", "US", "DE")) else 1)
        names += [r.get("title") for r in results[:12]
                  if r.get("iso_3166_1") in ("JP", "US", "DE", "GB", "", None)]
    except Exception:
        pass
    names += _anilist_titles(names[0] if names and names[0] else title)
    names += [title]
    try:
        de = fetch_tmdb_json("tv/%s" % tmdb_id, lang="de-DE")
        names += [de.get("name")]
    except Exception:
        pass
    for n in names:
        s = _slugify(n or "")
        if len(s) < 5:
            continue
        add(s)
        if s.endswith("-the-animation") or s.endswith("-anime"):
            add(s.rsplit("-the-animation", 1)[0].rsplit("-anime", 1)[0])
        for sep in (":", ",", " - ", "\u2013"):
            if n and sep in n:
                short = _slugify(n.split(sep, 1)[0])
                if len(short) >= 5:
                    add(short)
    found = _aniworld_lookup([n for n in names if n], year)
    keep = out[:1] if saved else []
    head = keep + [f for f in found if f not in keep]
    if found and _ANIWORLD_SURE:
        return head[:2] if saved else head[:1]  # sicherer Treffer der AniWorld-Suche: keine Rateversuche mehr
    return head + [o for o in out[1 if saved else 0:] if o not in head][:5]

_AW_BLOCK_CODES = (403, 429, 503)
_ANIWORLD_OFFLINE = False

def _aw_block_path():
    return os.path.join(_PROFILE_DIR, "aniworld_block.json")

def _aw_blocked():
    """Sekunden, die AniWorld nach einer Abfuhr noch in Ruhe gelassen wird (0 = frei)."""
    try:
        return max(0, int(float(_load_json_file(_aw_block_path(), {}).get("until") or 0) - time.time()))
    except Exception:
        return 0

def _aw_block(error):
    """AniWorld bremst (429/503) oder sperrt (403): Massenlaeufe machen solange Pause."""
    retry = str((getattr(error, "headers", None) or {}).get("Retry-After") or "")
    wait = 3600 if error.code == 403 else min(max(int(retry) if retry.isdigit() else 900, 600), 3600)
    if _aw_blocked() < 60:
        log("AniWorld bremst (HTTP %s): %d Minuten Pause fuer Pruefungen im Hintergrund" % (error.code, wait // 60))
    _save_json_file(_aw_block_path(), {"until": time.time() + wait, "code": error.code})

def _http_text(url, timeout=8, xhr=True):
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "*/*"}
    if xhr:
        headers["X-Requested-With"] = "XMLHttpRequest"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8-sig", "replace")
    except urllib.error.HTTPError as error:
        if error.code in _AW_BLOCK_CODES and "aniworld." in url:
            _aw_block(error)
        raise

def _aniworld_rows(payload):
    """Macht aus der Suchantwort eine Liste (titel, name-in-adresse); toleriert verschiedene JSON-Formen."""
    rows = []
    def walk(x):
        if isinstance(x, list):
            for i in x:
                walk(i)
        elif isinstance(x, dict):
            link = ""
            for k in ("link", "url", "slug", "href", "path"):
                v = x.get(k)
                if isinstance(v, str) and v:
                    m = _re.search(r"/anime/([^/?#]+)", v)
                    link = m.group(1) if m else (v.strip("/") if "/" not in v.strip("/") else "")
                    if link:
                        break
            title = x.get("title") or x.get("name") or x.get("label") or ""
            if link:
                rows.append((title, link))
            for v in x.values():
                if isinstance(v, (list, dict)):
                    walk(v)
    walk(payload)
    return rows

_ANIWORLD_SURE = False

def _aniworld_lookup(names, year=None):
    """Fragt die Vorschlags-Suche von aniworld.to (wie die Suchleiste der Seite) und waehlt den aehnlichsten Treffer.

    Gleich gute Treffer: Adresse, die genau dem Namen entspricht, vor Adressen mit Zusaetzen (one-piece vor
    one-piece-log-fish-man-island-saga). Endet eine Adresse auf ein Jahr (fruits-basket-2001), gilt sie nur fuer
    dieses Erscheinungsjahr; mit bekanntem Jahr wird sie dann bevorzugt, sonst nicht gewaehlt."""
    import difflib
    queries = []
    for n in names:
        n = (n or "").strip().replace("\u2019", "'")
        if len(n) < 4 or not n.isascii():
            continue
        for q in (n, " ".join(n.replace(",", " ").split()[:4])):
            if q.lower() not in [x.lower() for x in queries]:
                queries.append(q)
    wanted = [_slugify(n) for n in names if n and _slugify(n)]
    best = {}
    answered = offline = 0
    for i, q in enumerate(queries[:5]):
        if i and xbmc.Monitor().waitForAbort(0.7):        # nicht mehrere Suchen auf einen Schlag
            break
        try:
            url = "https://" + "aniworld." + "to/api/search/suggest?term=" + urllib.parse.quote(q.lower())
            rows = _aniworld_rows(json.loads(_http_text(url)))
        except urllib.error.HTTPError as error:
            log("AniWorld-Suche '%s' fehlgeschlagen: %s" % (q, error))
            if error.code in _AW_BLOCK_CODES:
                break                                     # weitere Schreibweisen wuerden nur auch abgewiesen
            continue
        except Exception as error:
            log("AniWorld-Suche '%s' fehlgeschlagen: %s" % (q, error))
            offline += isinstance(error, OSError)         # Netz weg / Zeitueberschreitung
            continue
        answered += 1
        for title, link in rows:
            ym = _re.search(r"-((?:19|20)\d\d)$", link)
            base = link[:ym.start()] if ym else link
            cand = [_slugify(title), base]
            score = max(difflib.SequenceMatcher(None, c, w).ratio() for c in cand for w in wanted) if wanted else 0
            best[link] = max(best.get(link, 0), score)
        if best and max(best.values()) >= 0.9 and not year:
            break
    ranked = []
    for link, score in best.items():
        if score < 0.75:
            continue
        ym = _re.search(r"-((?:19|20)\d\d)$", link)
        tier = 1
        if ym:
            if year:
                if abs(int(ym.group(1)) - int(year)) > 1:
                    continue                                   # Version aus einem anderen Jahr
                tier = 2
            else:
                tier = 0
        ranked.append((tier, round(score, 2), 1 if link in wanted else 0, -len(link), link, score))
    ranked.sort(reverse=True)
    global _ANIWORLD_SURE, _ANIWORLD_OFFLINE
    _ANIWORLD_SURE = bool(ranked and ranked[0][5] >= 0.9)
    _ANIWORLD_OFFLINE = bool(offline and not answered)
    if ranked:
        log("AniWorld-Suche%s: %s" % (" (Jahr %s)" % year if year else "",
                                      ", ".join("%s (%.2f)" % (r[4], r[5]) for r in ranked[:3])))
    return [r[4] for r in ranked[:2]]

# ---- Staffel-/Folgenzaehlung: TMDB fasst oft Staffeln zusammen, AniWorld teilt sie (S1E25 <-> Staffel 3 Folge 1)

def _counts_file():
    return os.path.join(_PROFILE_DIR, "aniworld_counts2.json")

_TAG_RE = _re.compile(r"<(?:img|i|span|svg|use|div|a)\b[^>]*>", _re.I)
_ATTR_RE = _re.compile(r"(?:src|data-src|data-lazy-src|alt|title|class|data-lang|data-language|data-flag|href|xlink:href|aria-label)\s*=\s*[\"']([^\"']*)[\"']", _re.I)

def _lang_codes(chunk):
    """Sprach-Kennzeichen aus den Flaggen einer Folgenzeile: dub (deutsch), sub (dt. Untertitel), esub (engl. Untertitel).
    Liest Bildnamen, alt/title-Texte und CSS-Klassen, damit auch ein geaendertes Seiten-Layout erkannt wird."""
    found = set()
    for tag in _TAG_RE.findall(chunk):
        text = " ".join(_ATTR_RE.findall(tag)).lower()
        if "episode-" in text and "flag" not in text and "/img/" not in text:
            continue                                                   # normaler Folgen-Link, keine Flagge
        if _re.search(r"japan\w*[-_ /]*engl|engl\w*[-_ ]?(sub|untertitel)|engsub|jp[-_]?en\b|ja[-_]?en\b", text):
            found.add("esub")
        elif _re.search(r"japan\w*[-_ /]*(german|deutsch)|ger(man)?[-_ ]?sub|untertitel|jp[-_]?de\b|ja[-_]?de\b|\bomu\b", text):
            found.add("sub")
        elif _re.search(r"german|deutsch|flag[-_]de\b|/de\.(?:svg|png|gif|webp)|\bger\b", text):
            found.add("dub")
    return found

_AW_SAMPLE_PATH = os.path.join(_PROFILE_DIR, "aniworld_sample.html")

def _log_aniworld_sample(slug, season, page, marks):
    """Zur Fehlersuche (nur wenn keine einzige Sprach-Flagge erkannt wurde): Ausschnitte der Folgenzeilen und Stellen mit Sprachwoertern."""
    parts = []
    for m in marks[1:4]:                                           # die erste Fundstelle ist meist der "Folge 1 ansehen"-Knopf
        parts.append(("Folgenzeile", page[max(0, m.start() - 250):m.start() + 900]))
    seen = 0
    for m in _re.finditer(r"german|deutsch|japan|englis|flag|lang|sub", page, _re.I):
        if seen >= 4:
            break
        seen += 1
        parts.append(("Sprachwort '%s'" % m.group(0), page[max(0, m.start() - 250):m.start() + 450]))
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        with open(_AW_SAMPLE_PATH, "w", encoding="utf-8") as f:
            f.write("<!-- %s staffel-%s -->\n" % (slug, season))
            for title, text in parts:
                f.write("\n<!-- %s -->\n%s\n" % (title, text))
    except Exception:
        pass
    for title, text in parts:
        log("AniWorld-Muster %s S%s [%s]: %s" % (slug, season, title, _re.sub(r"\s+", " ", text)[:1300]))

_EPLANG_PATH = os.path.join(_PROFILE_DIR, "aniworld_eplang.json")
_EP_KEYS = {"de": "dub", "ja+de": "sub", "ja+en": "esub"}

def _episode_codes(slug, season, episode, cache, neg_age=86400):
    """Sprachen einer Folge aus ihrer AniWorld-Seite (de = deutsch vertont, ja+de/ja+en = Untertitel).
    None, wenn die Seite keine Sprachauswahl enthaelt. Ergebnisse stehen in cache (Aufrufer speichert)."""
    key = "%s|%d|%d" % (slug, season, episode)
    hit, now = cache.get(key), time.time()
    if hit and now - hit.get("ts", 0) < (30 * 86400 if "dub" in hit.get("c", []) else neg_age):
        return set(hit["c"])
    base = "https://" + "aniworld." + "to/anime/%s/" % urllib.parse.quote(slug)
    if season == 0:                                     # Specials: staffel-0, aeltere Filme unter /filme/film-N
        try:
            page = _http_text(base + "staffel-0/episode-%d" % episode, 10)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            page = ""
        if "hb-lang-item" not in page:
            page = _http_text(base + "filme/film-%d" % episode, 10)
    else:
        page = _http_text(base + "staffel-%d/episode-%d" % (season, episode), 10)
    tags = _re.findall(r"<button\b[^>]*hb-lang-item[^>]*>", page)
    if not tags:
        return None
    codes = set()
    for tag in tags:
        m = _re.search(r'data-track-key="([^"]+)"', tag)
        if m and m.group(1) in _EP_KEYS:
            codes.add(_EP_KEYS[m.group(1)])
    cache[key] = {"ts": now, "c": sorted(codes)}
    return codes

def _dub_state(slug, counts, known, cache, budget=12, info=None, eps=None):
    """Wie viele Folgen (in AniWorld-Reihenfolge) schon deutsch sind. Nimmt an, dass Synchros der Reihe nach
    erscheinen, und sucht die Grenze mit wenigen Seitenabrufen (ab dem letzten Stand). None bei Fehler.
    Zaehlt nur echte Abrufe. Bei Abruf-Limit: mit info (dict) der bisher sichere Stand, info['exact']=False."""
    seq = [(sn, ep) for sn in sorted(counts) for ep in ((eps or {}).get(sn) or range(1, counts[sn] + 1))]
    total = len(seq)
    used = [0]
    cur = [min(int(known or 0), total)]
    if info is not None:
        info["exact"] = True

    class _Limit(Exception):
        pass

    class _NoLangs(Exception):
        pass

    def dub_at(i):
        sn, ep = seq[i - 1]
        before = len(cache)
        if used[0] >= budget and not _episode_cached(slug, sn, ep, cache):
            raise _Limit()
        try:
            codes = _episode_codes(slug, sn, ep, cache)
        except urllib.error.HTTPError as err:
            if err.code in (404, 410):                  # Seite gibt es nicht: Problem dieser Serie, keine Sperre
                raise _NoLangs()
            raise
        if codes is None:
            raise _NoLangs()
        if len(cache) > before:
            used[0] += 1
        return "dub" in codes
    try:
        if not total:
            return 0, 0
        lo = cur[0]
        if lo < total and total > 1 and dub_at(total):      # letzte Folge deutsch: ganze Staffel deutsch
            cur[0] = total
            return total, total
        if lo == 0:
            if not dub_at(1):
                return 0, total
            lo = cur[0] = 1
        else:
            if lo < total and not dub_at(lo + 1):
                return lo, total
            lo = min(total, lo + 1) if lo < total else lo
            cur[0] = lo
        step, hi = 2, None
        while lo < total:
            p = min(total, lo + step)
            if dub_at(p):
                lo = cur[0] = p
                step *= 2
            else:
                hi = p
                break
        while hi is not None and hi - lo > 1:
            mid = (lo + hi) // 2
            if dub_at(mid):
                lo = cur[0] = mid
            else:
                hi = mid
        return lo, total
    except _Limit:
        log("AniWorld-Dub-Grenze %s: Abruf-Limit (sicher bis Folge %d von %d)" % (slug, cur[0], total))
        if info is not None:
            info["exact"] = False
            return cur[0], total
        return None
    except _NoLangs:
        log("AniWorld-Dub-Grenze %s: Folgenseite ohne Sprachauswahl (noch keine Folgen online?)" % slug)
        if info is not None:
            info["nolangs"] = True
            return cur[0], total
        return None
    except Exception as err:
        log("AniWorld-Dub-Grenze %s: %s" % (slug, err))
        return None

def _episode_cached(slug, season, episode, cache, neg_age=86400):
    hit = cache.get("%s|%d|%d" % (slug, season, episode))
    return bool(hit and time.time() - hit.get("ts", 0) < (30 * 86400 if "dub" in hit.get("c", []) else neg_age))

def _dub_seasons(slug, counts, known, cache, budget=24, films=0, eps=None):
    """Dub-Stand je AniWorld-Staffel: (dub, total, {staffel: [dub, folgen, exakt]}) oder None bei Fehler.
    exakt: 1 = sicher, 0 = nur Untergrenze/noch nicht geprueft (dann zeigt die Anzeige 'mind.' bzw. 'offen').
    Jede Staffel wird fuer sich gesucht. Filme/OVAs (films > 0) stehen unter Schluessel '0' und zaehlen nicht
    in dub/total. Nach 3 Staffeln ohne Dub in Folge oder bei leerem Budget bleibt der Rest ungeprueft (offen)."""
    seasons, dub_sum, total = {}, 0, 0
    zero_run, spent, stop, nolangs = 0, 0, False, 0
    plan = [(sn, counts[sn]) for sn in sorted(counts)]
    if films:
        plan.append((0, films))
    for sn, n in plan:
        if sn:
            total += n
        prev = (known or {}).get(str(sn)) or [0, n, 0]
        if prev[0] >= n:
            seasons[str(sn)] = [n, n, 1]
            dub_sum += n if sn else 0
            if sn:
                zero_run = 0
            continue
        if stop:
            seasons[str(sn)] = [min(prev[0], n), n, 0]
            dub_sum += seasons[str(sn)][0] if sn else 0
            continue
        before = len(cache)
        info = {}
        got = _dub_state(slug, {sn: n}, prev[0], cache, budget=max(3, budget - spent), info=info, eps=eps)
        if got is None:
            return None
        if info.get("nolangs"):                     # Seite ohne Sprachauswahl: kein Fehler, nur keine Angabe
            nolangs += 1
            seasons[str(sn)] = [prev[0], n, 0]
            dub_sum += prev[0] if sn else 0
            if sn and (nolangs >= 2 or not dub_sum):
                stop = True
            continue
        spent += max(0, len(cache) - before)
        seasons[str(sn)] = [got[0], n, 1 if info.get("exact", True) else 0]
        if sn:
            dub_sum += got[0]
            zero_run = zero_run + 1 if got[0] == 0 else 0
        if (sn and zero_run >= 3) or spent >= budget:
            stop = True
    if nolangs and not any(v[0] for v in seasons.values()):
        return 0, total, {}                         # nichts erkennbar
    return dub_sum, total, seasons

def _aw_summary(seasons, long=True):
    """Text zum Dub-Stand je Staffel: 'S1-S3 komplett, S4 5/12, S5-S9 offen, Filme komplett'.
    Kurz (long=False): nur Staffeln mit Dub, leer wenn alles geprueft komplett ist."""
    if not seasons:
        return ""
    films = seasons.get("0")
    main = {k: v for k, v in seasons.items() if k != "0"}
    keys = sorted(main, key=lambda k: int(k))
    single = len(keys) == 1
    def st(v):
        d, n = v[0], v[1]
        exact = len(v) < 3 or v[2]
        if d >= n:
            return "full"
        if d == 0:
            return "none" if exact else "open"
        return "part" if exact else "atleast"
    parts, run = [], [None]
    def lab(a, b):
        return ("S%s" % a) if a == b else ("S%s-S%s" % (a, b))
    def flush():
        r = run[0]
        run[0] = None
        if not r:
            return
        kind, a, b = r
        word = {"full": "komplett", "none": "kein Dub", "open": "noch nicht geprueft"}[kind]
        parts.append(word if single else "%s %s" % (lab(a, b), word))
    for k in keys:
        v = main[k]
        kind = st(v)
        if kind in ("part", "atleast"):
            flush()
            txt = ("%d von %d" % (v[0], v[1])) if single else ("S%s %d/%d" % (k, v[0], v[1]))
            parts.append(txt if kind == "part" else "mind. " + txt)
            continue
        r = run[0]
        if r and r[0] == kind and int(k) == int(r[2]) + 1:
            run[0] = (kind, r[1], k)
        else:
            flush()
            run[0] = (kind, k, k)
    flush()
    any_dub = any(v[0] > 0 for v in main.values())
    if not any_dub and not (films and films[0]):
        return "kein Dub" if long and all(st(v) == "none" for v in main.values()) else ""
    if not long:
        parts = [p for p in parts if "kein Dub" not in p and "nicht geprueft" not in p]
        if all(st(v) == "full" for v in main.values()):
            return ""
        return ", ".join(parts)
    if films and films[0]:
        parts.append("Filme/OVAs komplett" if films[0] >= films[1] else "Filme/OVAs %d/%d" % (films[0], films[1]))
    elif films:
        parts.append("Filme/OVAs kein Dub")
    return ", ".join(parts)

_AW_MEMO = {}
_AW_DEADLINE = [0.0]
_AW_HOOK_COUNT = [0]
_AW_LAST_CODE = [None]
_AW_HOOK = [None]          # Aufruf je Serie (Fortschritt); gibt True zurueck, wenn abgebrochen werden soll

def _aw_deadline(seconds):
    """Spaetestzeit fuer AniWorld-Abrufe dieses Laufs; Rest folgt beim naechsten Abgleich."""
    _AW_DEADLINE[0] = time.time() + seconds

def _aw_info(tmdb_id):
    """Eintrag aus dem AniWorld-Speicher (nur lesen, kein Netz) oder None."""
    try:
        if not _aw_enabled():
            return None
        if "d" not in _AW_MEMO:
            _AW_MEMO["d"] = _load_json_file(_AW_DUB_PATH, {})
        e = _AW_MEMO["d"].get(str(tmdb_id))
        return e if e and e.get("v") == 3 and e.get("total") else None
    except Exception:
        return None

def _load_eplang():
    return _load_json_file(_EPLANG_PATH, {})

def _trim_eplang(cache):
    if len(cache) > 6000:                                           # alte Eintraege zuerst loswerden
        for k in sorted(cache, key=lambda x: cache[x].get("ts", 0))[:1500]:
            cache.pop(k, None)

def _save_eplang(cache):
    _save_merged(_EPLANG_PATH, cache, _trim_eplang)

def _save_merged(path, data, trim=None):
    try:
        store.merge_json(path, data, trim)
    except Exception as error:
        log("Speichern fehlgeschlagen (%s): %s" % (os.path.basename(path), error))

def _fetch_aniworld_structure(slug):
    """Liest aniworld.to/anime/<slug> und alle Staffelseiten: Folgenzahl und Sprachen je Folge."""
    base = "https://" + "aniworld." + "to/anime/" + urllib.parse.quote(slug)
    html = _http_text(base, 10)
    seasons = sorted(set(int(x) for x in _re.findall(r"/staffel-(\d+)", html) if int(x) > 0))
    counts, langs = {}, {}
    for n in seasons:
        page = _http_text("%s/staffel-%d" % (base, n), 10)
        nums = sorted(set(int(x) for x in _re.findall(r"/staffel-%d/episode-(\d+)" % n, page) if int(x) >= 1))   # 'Folge 0' hat kein Video
        counts[n] = len(nums)
        langs[n] = {e: [] for e in nums}              # Sprachen stehen auf den Folgenseiten (siehe _dub_state)
    films = sorted(set(int(x) for x in _re.findall(r"/filme/film-(\d+)", html)))
    if films:
        langs[0] = {e: [] for e in range(1, max(films) + 1)}   # Filme/OVAs als Pseudo-Staffel 0
    return counts, langs

def _structure_cache(slug, max_age):
    """(counts, langs) aus dem Zwischenspeicher oder frisch; None, wenn nicht ermittelbar."""
    try:
        with open(_counts_file(), "r", encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    hit = cache.get(slug)
    if hit and time.time() - hit.get("ts", 0) < max_age and hit.get("counts"):
        return ({int(k): v for k, v in hit["counts"].items()},
                {int(k): {int(e): v for e, v in d.items()} for k, d in (hit.get("langs") or {}).items()})
    try:
        counts, langs = _fetch_aniworld_structure(slug)
        if not counts or not any(counts.values()):
            return None
        cache[slug] = {"ts": time.time(), "counts": {str(k): v for k, v in counts.items()},
                       "langs": {str(k): {str(e): v for e, v in d.items()} for k, d in langs.items()}}
        _save_merged(_counts_file(), cache)
        return counts, langs
    except Exception as error:
        _AW_LAST_CODE[0] = getattr(error, "code", None)
        log("AniWorld-Staffelzahlen nicht ermittelbar (%s): %s" % (slug, error))
        return None

def _aniworld_counts(slug):
    """{Staffel: Anzahl Folgen} laut aniworld.to, 14 Tage zwischengespeichert; None wenn nicht ermittelbar."""
    got = _structure_cache(slug, 14 * 86400)
    return got[0] if got else None

def _aniworld_langs(slug):
    """{Staffel: {Folge: [dub, sub, esub]}}, 1 Tag zwischengespeichert."""
    got = _structure_cache(slug, 86400)
    return got[1] if got else None

_EPLANG_LAST = {"line": ""}

def _season_line(sd):
    """Kurzer Klartext zum Staffelstand [deutsch, gesamt, exakt] laut AniWorld."""
    dub, n = int(sd[0]), int(sd[1])
    exact = len(sd) < 3 or bool(sd[2])
    if n and dub >= n and exact:
        return "komplett auf Deutsch (%d von %d Folgen)" % (dub, n)
    if dub > 0:
        return "%d von %d Folgen auf Deutsch%s" % (dub, n, "" if exact else " (mindestens, noch nicht alles geprueft)")
    if exact:
        return "noch keine deutsche Folge (%d Folgen nur mit Untertiteln)" % n
    return "noch nicht geprueft"

def _episode_lang_labels(tmdb_id, show_title, season, episodes):
    """{TMDB-Folge: farbiges Kennzeichen DUB/SUB} fuer Anime, wenn eingeschaltet (sonst leer, ohne Netzzugriff).
    Merkt sich den Staffelstand fuer die Plot-Zeile in _EPLANG_LAST['line']."""
    _EPLANG_LAST["line"] = ""
    try:
        if not (ADDON.getSettingBool("anime_features") and ADDON.getSettingBool("aniworld_langs")):
            return {}
        if not _is_anime_show(tmdb_id):
            return {}
    except Exception:
        return {}
    saved = _load_slugs().get(str(tmdb_id))
    slug = (saved[0] if isinstance(saved, list) and saved else saved) or ""
    if not slug:
        year = None
        try:
            year = int((fetch_tmdb_json("tv/%s" % tmdb_id, lang="en-US").get("first_air_date") or "0000")[:4]) or None
        except Exception:
            pass
        found = _aniworld_lookup([show_title], year)
        slug = found[0] if found and _ANIWORLD_SURE else ""
    if not slug:
        return {}
    structure = _structure_cache(slug, 86400)
    if not structure:
        return {}
    a_counts, _unused = structure
    ep_cache = _load_eplang()
    state_key = "_seasons|" + slug
    st = ep_cache.get(state_key) or {}
    if time.time() - st.get("ts", 0) > 6 * 3600 or not st.get("seasons"):   # Grenze hoechstens alle 6 Stunden neu suchen
        got = _dub_seasons(slug, a_counts, st.get("seasons"), ep_cache, budget=24)
        if got is not None:
            st = {"ts": time.time(), "dub": got[0], "total": got[1], "seasons": got[2]}
            ep_cache[state_key] = st
        _save_eplang(ep_cache)
    if not st.get("seasons"):
        return {}
    t_counts = _tmdb_counts(tmdb_id)
    out = {}
    for ep in episodes:
        e = int(ep.get("episode_number") or 0)
        s2, e2 = _remap(t_counts, a_counts, season, e)
        if e2 < 1 or s2 not in a_counts or e2 > a_counts[s2]:
            continue
        sd = st["seasons"].get(str(s2))
        if not sd:
            continue
        if not _EPLANG_LAST["line"]:
            try:
                _EPLANG_LAST["line"] = "AniWorld Staffel %d: %s" % (s2, _season_line(sd))
            except Exception:
                pass
        if e2 <= sd[0]:
            out[e] = "[COLOR lime][B]DUB[/B][/COLOR]"
        elif len(sd) < 3 or sd[2]:
            out[e] = "[COLOR cyan][B]nur SUB[/B][/COLOR]"
    return out

def _tmdb_counts(tmdb_id):
    try:
        data = fetch_tmdb_json("tv/%s" % tmdb_id, lang="en-US")
        return {int(x["season_number"]): int(x.get("episode_count") or 0)
                for x in data.get("seasons") or [] if int(x.get("season_number") or 0) > 0}
    except Exception as error:
        log("TMDB-Staffelzahlen nicht ermittelbar: %s" % error)
        return None

def _remap(src, dst, season, number):
    """Absolute Folgennummer in 'src' -> (Staffel, Folge) in 'dst'. Unveraendert, wenn beide gleich zaehlen oder es nicht passt."""
    if not src or not dst or int(season) < 1:      # Specials/Filme (Staffel 0) nie umrechnen
        return int(season), int(number)
    season, number = int(season), int(number)
    if all(src.get(k) == dst.get(k) for k in src if k <= season) and season in dst:
        return season, number
    absolute = sum(v for k, v in src.items() if k < season) + number
    left = absolute
    for k in sorted(dst):
        if left <= dst[k]:
            return k, left
        left -= dst[k]
    return season, number

def map_tmdb_to_aniworld(tmdb_id, slug, season, number):
    return _remap(_tmdb_counts(tmdb_id), _aniworld_counts(slug), season, number)

def map_aniworld_to_tmdb(tmdb_id, slug, season, number):
    return _remap(_aniworld_counts(slug), _tmdb_counts(tmdb_id), season, number)

def _anilist_titles(search):
    """Romaji-/Englischer Titel von AniList (nur fuer die Namenssuche, kein Streaming)."""
    if not search:
        return []
    try:
        body = json.dumps({"query": "query($s:String){Media(search:$s,type:ANIME){title{romaji english}synonyms}}",
                           "variables": {"s": search}}).encode("utf-8")
        req = urllib.request.Request("https://" + "graphql." + "anilist.co", data=body,
                                     headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            media = (json.loads(resp.read().decode("utf-8")).get("data") or {}).get("Media") or {}
        t = media.get("title") or {}
        return [t.get("romaji"), t.get("english")]
    except Exception as error:
        log("AniList-Namenssuche fehlgeschlagen: %s" % error)
        return []

def route_setslug(params):
    """Eigenen AniWorld-Namen (Teil der aniworld.to-Adresse) fuer eine Serie festlegen."""
    tmdb_id = params.get("tmdb_id")
    current = _load_slugs().get(str(tmdb_id)) or ""
    if isinstance(current, list):
        current = current[0] if current else ""
    value = xbmcgui.Dialog().input("AniWorld-Name (aniworld.to/anime/NAME)", defaultt=current)
    if value:
        value = value.strip().strip("/").rsplit("/anime/", 1)[-1].split("/")[0]
        _save_slug(tmdb_id, value)
        xbmcgui.Dialog().notification("Refract", "Gespeichert: %s" % value, xbmcgui.NOTIFICATION_INFO)

def xstream_url(slug, season, number, show_title, section=None):
    """section 'filme' = eigenstaendiger Film (aniworld.to/anime/<name>/filme/film-N)."""
    path = ("filme/film-%d" % int(number)) if section == "filme" else ("staffel-%d/episode-%d" % (int(season), int(number)))
    return "plugin://plugin.video.xstream/?" + urllib.parse.urlencode({
        "site": "aniworld", "function": "showHosters",
        "sUrl": "https://xstream.invalid/anime/%s/%s" % (slug, path),
        "season": int(season), "episode": int(number),
        "TVShowTitle": show_title, "sName": show_title,
        "title": "S%02dE%02d" % (int(season), int(number)),
        "MovieTitle": "S%02dE%02d" % (int(season), int(number)),
        "mediaType": "episode", "playMode": "play",
    })

def _dialog_open():
    """True, solange xStream (oder Kodi) einen Auswahl-/Lade-Dialog zeigt, z. B. die Hoster-Auswahl."""
    try:
        for w in ("selectdialog", "busydialog", "busydialognocancel", "progressdialog", "yesnodialog", "okdialog", "contextmenu"):
            if xbmc.getCondVisibility("Window.IsActive(%s)" % w):
                return True
    except Exception:
        pass
    return False

# ---- Sprache (Dub/Sub) pro Serie fuer xStream/AniWorld ----
# xStream hat die Einstellung 'prefLanguage': 0 = Alle, 1 = Deutsch, 2 = Englisch, 3 = Japanisch (Untertitel).

def _langpref_file():
    return os.path.join(_PROFILE_DIR, "lang_pref.json")

def _lang_pref_info(tmdb_id):
    """(Wert, Herkunft): Wert 'dub', 'sub' oder None; Herkunft 'manual', 'marker', 'default' oder ''.
    Reihenfolge: von dir festgelegt > DUB/SUB-Markierung > Standard."""
    try:
        with open(_langpref_file(), "r", encoding="utf-8") as f:
            manual = (json.load(f) or {}).get(str(tmdb_id))
    except Exception:
        manual = None
    if manual in ("dub", "sub"):
        return manual, "manual"
    if manual == "auto":
        return None, ""
    try:
        dub, sub = _get_dub_ids(None)
        if ("tmdb", str(tmdb_id)) in dub:
            return "dub", "marker"
        if ("tmdb", str(tmdb_id)) in sub:
            return "sub", "marker"
    except Exception:
        pass
    try:
        value = {1: "dub", 2: "sub"}.get(ADDON.getSettingInt("anime_lang_default"))
        return value, ("default" if value else "")
    except Exception:
        return None, ""

def _lang_pref(tmdb_id):
    """'dub', 'sub' oder None (= xStream-Standard)."""
    return _lang_pref_info(tmdb_id)[0]

def _lang_pref_text(tmdb_id):
    """Klartext fuer Plot/Menue: 'Deutsch (Dub), von dir festgelegt' usw."""
    value, origin = _lang_pref_info(tmdb_id)
    word = {"dub": "Deutsch (Dub)", "sub": "Japanisch mit Untertiteln (Sub)"}.get(value, "wie in xStream eingestellt")
    why = {"manual": "von dir festgelegt", "marker": "nach DUB/SUB-Markierung", "default": "Standard aus den Einstellungen"}.get(origin, "")
    return word + (", " + why if why else "")

def route_setlang(params):
    tmdb_id = params.get("tmdb_id")
    labels = ["Automatisch (nach Markierung / Standard)", "Immer Deutsch (Dub)", "Immer Japanisch mit Untertiteln (Sub)"]
    choice = xbmcgui.Dialog().select("Sprache f\u00fcr diese Serie - jetzt: %s" % _lang_pref_text(tmdb_id), labels)
    if choice < 0:
        return
    _save_lang_pref(tmdb_id, ("auto", "dub", "sub")[choice])
    xbmcgui.Dialog().notification("Refract", "Gespeichert: " + labels[choice].split(" (")[0], xbmcgui.NOTIFICATION_INFO, 3000)

def _known_codes(slug, season, number, neg_age=3600):
    """Sprachen einer Folge laut AniWorld ('dub'/'sub'/'esub'); None, wenn nicht sicher bekannt."""
    cache = _load_eplang()
    state = ((cache.get("_seasons|" + slug) or {}).get("seasons") or {}).get(str(season))
    if state and number <= state[0]:                    # in dieser Staffel schon als deutsch bekannt
        return {"dub"}
    if _aw_blocked():
        return None
    codes = _episode_codes(slug, season, number, cache, neg_age=neg_age)
    if not codes:
        return None
    _save_eplang(cache)
    return codes

def _xstream_lang_value(pref, slug, season, number):
    """Wert fuer xStreams 'prefLanguage'. Gibt es die Folge laut AniWorld nicht auf Deutsch, wird auf Untertitel ausgewichen."""
    if pref == "sub":
        return "3"
    if pref == "dub":
        try:
            codes = _known_codes(slug, int(season), int(number))
        except Exception:
            codes = None
        if codes is not None and "dub" not in codes:
            return "3" if ("sub" in codes or "esub" in codes) else "0"
        return "1"
    return None

def _set_xstream_lang(value):
    """Stellt xStreams Sprache um und gibt den alten Wert zurueck (zum Wiederherstellen)."""
    if value is None:
        return None
    try:
        xs = xbmcaddon.Addon("plugin.video.xstream")
        old = xs.getSetting("prefLanguage")
        if old != value:
            xs.setSetting("prefLanguage", value)
            log("xStream-Sprache: %s -> %s" % (old, value))
        return old
    except Exception as error:
        log("xStream-Sprache nicht umstellbar: %s" % error)
        return None

def _restore_xstream_lang(old, value):
    if old is None or value is None or old == value:
        return
    try:
        xbmcaddon.Addon("plugin.video.xstream").setSetting("prefLanguage", old)
    except Exception:
        pass

def _wait_for_video(seconds, dialog_max=180, after_dialog=20):
    """True, sobald Kodi ein Video abspielt. Ist ein Dialog offen (z. B. Hoster-Auswahl), wird weiter gewartet
    (bis dialog_max Sekunden) und nach dem Schliessen noch after_dialog Sekunden auf den Start."""
    monitor = xbmc.Monitor()
    waited = 0.0
    deadline = float(seconds)
    while waited < deadline and not monitor.abortRequested():
        if xbmc.getCondVisibility("Player.HasVideo") and xbmc.Player().isPlayingVideo():
            return True
        if _dialog_open() and waited < dialog_max:
            deadline = max(deadline, waited + after_dialog)
        monitor.waitForAbort(0.5)
        waited += 0.5
    return False

def _is_anime_show(tmdb_id):
    try:
        return bool(get_tmdb_meta("show", tmdb_id).get("is_anime"))
    except Exception:
        return False

def start_episode(tmdb_id, season, number, title=""):
    """Startet eine Folge - immer nur ein Start gleichzeitig (mehrfaches Druecken liess Kodi abstuerzen)."""
    win = xbmcgui.Window(10000)
    try:
        busy_until = float(win.getProperty("refract.starting") or 0)
    except (TypeError, ValueError):
        busy_until = 0
    if time.time() < busy_until:
        xbmcgui.Dialog().notification("Refract", "Die Folge startet schon - bitte kurz warten", xbmcgui.NOTIFICATION_INFO, 3000)
        return False
    win.setProperty("refract.starting", str(time.time() + 240))
    try:
        xbmcgui.Dialog().notification("Refract", "Starte S%02dE%02d ..." % (int(season or 0), int(number or 0)),
                                      xbmcgui.NOTIFICATION_INFO, 2500)
        return _start_episode(tmdb_id, season, number, title)
    finally:
        win.setProperty("refract.starting", str(time.time() + 5))

def _start_episode(tmdb_id, season, number, title=""):
    """Startet eine Folge. Anime: erst xStream/AniWorld (wenn eingeschaltet), sonst TMDb Helper (xVAULT)."""
    try:
        use_x = ADDON.getSettingBool("anime_via_xstream") and _is_anime_show(tmdb_id)
    except Exception:
        use_x = False
    if use_x:
        try:
            wait = ADDON.getSettingInt("xstream_wait") or 20
        except Exception:
            wait = 20
        def _candidates():
            """Gemerkter Name sofort (ohne Suche); erst wenn der nicht klappt, Suche und Rateversuche."""
            saved = _load_slugs().get(str(tmdb_id))
            first = [x for x in (saved if isinstance(saved, list) else [saved]) if x]
            for x in first:
                yield x
            for x in _xstream_slugs(tmdb_id, title):
                if x not in first:
                    yield x
        for slug in _candidates():
            xs, xe = map_tmdb_to_aniworld(tmdb_id, slug, season, number)
            url = xstream_url(slug, xs, xe, title or slug)
            log("xStream-AniWorld: versuche '%s' AniWorld S%sE%s (TMDB S%sE%s)" % (slug, xs, xe, season, number))
            set_now(tmdb_id, season, number, title=title)
            lang_value = _xstream_lang_value(_lang_pref(tmdb_id), slug, xs, xe)
            old_lang = _set_xstream_lang(lang_value)
            xbmc.executebuiltin("PlayMedia(%s)" % url)
            started = _wait_for_video(wait)
            _restore_xstream_lang(old_lang, lang_value)
            if started:
                _save_slug(tmdb_id, slug)
                return True
            log("xStream-AniWorld: '%s' lieferte nichts" % slug)
        try:
            fallback = ADDON.getSettingBool("xstream_fallback")
        except Exception:
            fallback = True
        if not fallback:
            xbmcgui.Dialog().notification("Refract", "xStream fand die Folge nicht", xbmcgui.NOTIFICATION_WARNING)
            return False
        log("xStream-AniWorld: nichts gefunden - weiter mit TMDb Helper/xVAULT")
        xbmcgui.Dialog().notification("Refract", "Special startet nicht \u00fcber xStream - suche \u00fcber TMDb Helper" if int(season or 0) == 0
                                      else "AniWorld-Name unbekannt - Rechtsklick auf Folge: AniWorld-Name festlegen", xbmcgui.NOTIFICATION_INFO, 5000)
    log("Starte TMDB Helper: Folge S%sE%s (TMDB %s)" % (season, number, tmdb_id))
    xbmc.executebuiltin("RunPlugin(%s)" % tmdbhelper_url("tv", tmdb_id, season, number))
    return True

def set_now(tmdb_id, season=None, number=None, kind="episode", title=""):
    """Merkt fuer den Hintergrunddienst, welche TMDB-Folge gerade gestartet wurde (xStream liefert nur AniWorld-Zahlen)."""
    try:
        xbmcgui.Window(10000).setProperty("refract.now", json.dumps(
            {"kind": kind, "tmdb": str(tmdb_id), "season": int(season or 0), "number": int(number or 0),
             "title": title or "", "ts": time.time()}))
    except Exception:
        pass

# ---- Anime-Filme ueber AniWorld ("Staffel 0" = Filme/Specials)

def _movie_names(tmdb_id, title):
    names, series = [], []
    try:
        en = fetch_tmdb_json("movie/%s" % tmdb_id, lang="en-US")
        names += [en.get("title"), en.get("original_title")]
        col = ((en.get("belongs_to_collection") or {}).get("name") or "")
        col = _re.sub(r"\s*(-\s*)?(Collection|Filmreihe|Saga|Kollektion)\s*$", "", col, flags=_re.I).strip()
        if col:
            series.append(col)
    except Exception:
        pass
    try:
        alt = fetch_tmdb_json("movie/%s/alternative_titles" % tmdb_id, lang="en-US")
        names += [r.get("title") for r in (alt.get("titles") or [])[:10]
                  if r.get("iso_3166_1") in ("JP", "US", "DE", "GB", "", None)]
    except Exception:
        pass
    try:
        names += [fetch_tmdb_json("movie/%s" % tmdb_id, lang="de-DE").get("title")]
    except Exception:
        pass
    names += [title]
    names = [n for n in names if n]
    for n in names:
        for sep in (":", " - ", "\u2013", " Film", " Movie"):
            if sep in n:
                head = n.split(sep, 1)[0].strip()
                if len(head) >= 4 and head not in series:
                    series.append(head)
    return names, series

def _aniworld_movies(slug):
    """[(Folgennummer in Staffel 0, [Textstuecke])] von aniworld.to/anime/<slug>/staffel-0.
    Zu jeder Folge zaehlt der ganze Text zwischen ihrem Link und dem naechsten Folgen-Link."""
    try:
        html = _http_text("https://" + "aniworld." + "to/anime/%s/staffel-0" % urllib.parse.quote(slug), 10)
    except Exception as error:
        log("AniWorld-Filmliste (%s) nicht ladbar: %s" % (slug, error))
        return []
    marks = list(_re.finditer(r'/staffel-0/episode-(\d+)', html))
    out = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else min(len(html), m.end() + 1500)
        chunk = html[m.start():min(end, m.start() + 1500)]
        pieces = [_re.sub(r"\s+", " ", _re.sub(r"<[^>]+>", " ", x)).strip()
                  for x in _re.findall(r">([^<]{2,}?)<", chunk)]
        pieces += [x.strip() for x in _re.findall(r'(?:title|alt)="([^"]{3,})"', chunk)]
        pieces = [x for x in pieces if x and not x.startswith("/")]
        if pieces:
            out.setdefault(int(m.group(1)), [])
            out[int(m.group(1))] += [x for x in pieces if x not in out[int(m.group(1))]]
    return sorted(out.items())

def _movie_slug_episode(tmdb_id, title):
    """(AniWorld-Name, Nummer in Staffel 0) fuer einen Anime-Film; gemerkt unter 'movie_<id>'."""
    import difflib
    key = "film2_%s" % tmdb_id
    saved = _load_slugs().get(key)
    if isinstance(saved, str) and "|" in saved:
        parts = saved.split("|")
        if len(parts) >= 2 and parts[1].isdigit():
            return parts[0], int(parts[1]), (int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
    names, series = _movie_names(tmdb_id, title)
    year = ""
    try:
        year = (fetch_tmdb_json("movie/%s" % tmdb_id, lang="en-US").get("release_date") or "")[:4]
    except Exception:
        pass
    def clean(text, slug):
        words = set(w for w in slug.split("-") if len(w) > 2)
        t = _slugify(text)
        return "-".join(w for w in t.split("-") if w and w not in words) or t
    best = []
    for slug in _aniworld_lookup(series + names[:2])[:3]:
        rows = _aniworld_movies(slug)
        log("AniWorld-Filmliste %s: %s" % (slug, "; ".join("%d=%s" % (n, " / ".join(t)[:60]) for n, t in rows[:15])))
        wanted = [clean(n, slug) for n in names if n] + [_slugify(n) for n in names if n]
        for num, texts in rows:
            per_name = [0.0] * len(wanted)
            for text in texts:
                for cand in (clean(text, slug), _slugify(text)):
                    if cand:
                        for i, w in enumerate(wanted):
                            if w:
                                per_name[i] = max(per_name[i], difflib.SequenceMatcher(None, cand, w).ratio())
            score = max(per_name) if per_name else 0.0
            # passt die Zeile zu mehreren Namen des Films (deutsch, Original, englisch), ist sie sicherer
            hits = len(set(w for w, v in zip(wanted, per_name) if v >= 0.75))
            score += 0.15 * max(0, hits - 1)
            if year and any(year in t for t in texts):
                score += 0.2
            best.append((score, slug, num))
    if not best or max(b[0] for b in best) < 0.6:
        standalone = _standalone_movie(names, series)
        if standalone:
            _save_movie_slug(key, "%s|%d|1" % standalone)
            return standalone[0], standalone[1], 1
    best.sort(reverse=True)
    log("AniWorld-Film: gesuchte Namen %s; beste Zeilen %s" % (
        [n for n in names[:6]], ["%s#%s=%.2f" % (b[1], b[2], b[0]) for b in best[:3]]))
    top = best[0] if best else (0.0, None, None)
    second = best[1][0] if len(best) > 1 else 0.0
    log("AniWorld-Film: bester Treffer %s Folge %s (%.2f, naechster %.2f)" % (top[1], top[2], top[0], second))
    if top[1] and top[0] >= 0.6 and top[0] - second >= 0.08:
        _save_movie_slug(key, "%s|%d" % (top[1], top[2]))
        return top[1], top[2], 0
    return None

def _save_movie_slug(key, value):
    data = _load_slugs()
    data[key] = value
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        with open(_slug_file(), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
    except Exception:
        pass

def _standalone_movie(names, series):
    """Film, der auf AniWorld eine eigene 'Serie' mit Eintrag unter /filme/film-N ist (z. B. Howl's Moving Castle)."""
    import difflib
    wanted = [_slugify(n) for n in names if _slugify(n)]
    for slug in _aniworld_lookup(names[:3] + series)[:3]:
        sim = max(difflib.SequenceMatcher(None, slug, w).ratio() for w in wanted) if wanted else 0
        if sim < 0.85:
            continue
        try:
            html = _http_text("https://" + "aniworld." + "to/anime/%s" % urllib.parse.quote(slug), 10)
        except Exception as error:
            log("AniWorld-Seite %s nicht ladbar: %s" % (slug, error))
            continue
        nums = sorted(set(int(x) for x in _re.findall(r"/staffel-1/episode-(\d+)", html)))
        log("AniWorld-Einzelfilm %s: Staffel 1 Folgen %s (Aehnlichkeit %.2f)" % (slug, nums or "keine", sim))
        if nums:
            return slug, nums[0]
        if "<html" in html.lower():
            return slug, 1  # Einzelfilme liegen immer unter Staffel 1, Folge 1
    return None

def start_movie(tmdb_id, title=""):
    """Film starten. Anime-Film: erst xStream/AniWorld (Staffel 0), sonst TMDb Helper."""
    try:
        use_x = ADDON.getSettingBool("anime_via_xstream")
        if use_x and not get_tmdb_meta("movie", tmdb_id).get("is_anime"):
            # manche Anime-Filme/OVAs tragen bei TMDB nicht das Genre Animation: Original japanisch genuegt
            use_x = (fetch_tmdb_json("movie/%s" % tmdb_id, lang="en-US").get("original_language") or "") == "ja"
    except Exception:
        use_x = False
    if use_x:
        found = _movie_slug_episode(tmdb_id, title)
        if found:
            slug, num, movie_season = found
            try:
                wait = ADDON.getSettingInt("xstream_wait") or 20
            except Exception:
                wait = 20
            if not title:
                title = (_movie_names(tmdb_id, "")[0] or [slug])[0]
            log("xStream-AniWorld: Film '%s' Staffel %s Folge %s" % (slug, movie_season, num))
            set_now(tmdb_id, kind="movie", title=title)
            lang_value = _xstream_lang_value(_lang_pref(tmdb_id), slug, movie_season, num)
            old_lang = _set_xstream_lang(lang_value)
            xbmc.executebuiltin("PlayMedia(%s)" % xstream_url(slug, movie_season, num, title or slug))
            started = _wait_for_video(wait)
            _restore_xstream_lang(old_lang, lang_value)
            if started:
                return True
            log("xStream-AniWorld: Film lieferte nichts - weiter mit TMDb Helper/xVAULT")
        else:
            log("xStream-AniWorld: Film nicht auf AniWorld gefunden - weiter mit TMDb Helper/xVAULT")
    url = tmdbhelper_url("movie", tmdb_id, None, None)
    log("Starte TMDB Helper: %s" % url)
    xbmc.executebuiltin("RunPlugin(%s)" % url)
    return True

def set_chain(tmdb_id, season, number, title):
    """Merkt sich fuer den Hintergrunddienst: nach dieser Folge automatisch die naechste starten."""
    data = {"tmdb": str(tmdb_id), "season": int(season), "number": int(number), "title": title or "", "ts": time.time()}
    xbmcgui.Window(10000).setProperty("refract.chain", json.dumps(data))
    log("Auto-Weiter: Kette gesetzt ab S%sE%s (TMDB %s)" % (season, number, tmdb_id))

def clear_chain():
    xbmcgui.Window(10000).clearProperty("refract.chain")

def next_episode_after(tmdb_id, season, number):
    """(Staffel, Folge) der naechsten schon erschienenen Folge, sonst None (auch ueber Staffelgrenzen)."""
    today = datetime.date.today().isoformat()
    s, n = int(season), int(number)
    try:
        for _ in range(1 if s == 0 else 2):          # nach einem Special nicht in Staffel 1 springen
            data = fetch_tmdb_json("tv/%s/season/%d" % (tmdb_id, s))
            nums = sorted(int(e.get("episode_number") or 0) for e in data.get("episodes") or []
                          if e.get("air_date") and e["air_date"] <= today and int(e.get("episode_number") or 0) > n)
            if nums:
                return s, nums[0]
            s, n = s + 1, 0
    except Exception as error:
        log("Naechste Folge nicht ermittelbar: %s" % error)
    return None

def next_episode_lang_note(tmdb_id, season, number):
    """Kurzer Hinweis, wenn Deutsch bevorzugt ist, die Folge bei AniWorld aber (noch) keinen deutschen Ton hat.
    Nur wenn die Folgenseite das wirklich zeigt; bei jeder Unsicherheit bleibt der Text leer."""
    try:
        if _lang_pref(tmdb_id) != "dub" or not ADDON.getSettingBool("anime_via_xstream") or not _is_anime_show(tmdb_id):
            return ""
        saved = _load_slugs().get(str(tmdb_id))
        slug = (saved[0] if isinstance(saved, list) and saved else saved) or ""
        if not slug:
            return ""
        xs, xe = map_tmdb_to_aniworld(tmdb_id, slug, season, number)
        codes = _known_codes(slug, int(xs), int(xe))
        if not codes:                                   # nicht sicher bekannt: lieber nichts behaupten
            return ""
        if "dub" in codes:
            return ""
        if "sub" in codes:
            return "noch kein deutscher Ton, l\u00e4uft mit Untertiteln"
        return "noch kein deutscher Ton, nur englische Untertitel"
    except Exception as error:
        log("Hinweis zur Folgen-Sprache nicht ermittelbar: %s" % error)
        return ""

def route_playfrom(params):
    """'Ab hier abspielen': startet die Folge und laesst danach die Staffel automatisch weiterlaufen."""
    tmdb_id, season, number = params.get("tmdb_id"), params.get("season"), params.get("number")
    title = params.get("title") or ""
    try:
        enabled = ADDON.getSettingInt("autonext_seconds") >= 0
    except Exception:
        enabled = True
    if enabled:
        set_chain(tmdb_id, season, number, title)
    xbmcgui.Dialog().notification("Refract", "Ab Folge %s - danach automatisch weiter" % number, xbmcgui.NOTIFICATION_INFO, 3000)
    start_episode(tmdb_id, season, number, title)

def route_play(params):
    if (params.get("type") or "movie") == "show" and params.get("season") and params.get("number"):
        clear_chain()
        try:
            click_chain = ADDON.getSettingBool("autonext_on_click")
        except Exception:
            click_chain = False
        if click_chain:
            set_chain(params.get("tmdb_id"), params.get("season"), params.get("number"), params.get("title") or "")
        start_episode(params.get("tmdb_id"), params.get("season"), params.get("number"), params.get("title") or "")
        return
    if (params.get("type") or "movie") == "movie" and params.get("tmdb_id"):
        start_movie(params.get("tmdb_id"), params.get("title") or "")
        return
    url = tmdbhelper_url(
        params.get("type") or "movie",
        params.get("tmdb_id"),
        params.get("season"),
        params.get("number"),
    )
    log("Starte TMDB Helper: %s" % url)
    xbmc.executebuiltin("RunPlugin(%s)" % url)

def route_sync(params):
    progress = xbmcgui.DialogProgressBG()
    progress.create("Refract Sync", "Starte Synchronisierung...")
    try:
        progress.update(25, "Refract Sync", "Verbinde mit Refract API...")
        api = get_api()
        progress.update(55, "Refract Sync", "Gleiche Gesehen-Status ab...")
        engine = SyncEngine(api, ADDON, log)
        force = params.get("full") == "1"
        engine.run_incremental(
            notify=True,
            unmark=ADDON.getSettingBool("pull_unmark"),
            force_full=force,
        )
        clear_completed_cache()
        if force:
            request_watched_refresh()
        progress.update(100, "Refract Sync", "Abgeschlossen")
    finally:
        progress.close()

def route_syncshow(params):
    api = get_api()
    engine = SyncEngine(api, ADDON, log)
    if params.get("type") == "movie":
        changed = engine.sync_movie_by_ids(
            refract=params.get("refract") or None,
            tmdb=params.get("tmdb") or None,
            imdb=params.get("imdb") or None,
            watched=True,
        )
    else:
        changed = engine.sync_show_by_ids(
            refract=params.get("refract") or None,
            tmdb=params.get("tmdb") or None,
            tvdb=params.get("tvdb") or None,
        )
    clear_completed_cache()
    xbmcgui.Dialog().notification("Refract Sync", "%d Eintraege aktualisiert" % changed)

def route_mark(params):
    api = get_api()
    watched = params.get("watched") != "0"
    was = episode_in_watched_cache(params, params["season"], params["number"])
    api.mark_episode(
        params["refract"], int(params["season"]), int(params["number"]),
        watched=watched,
    )
    invalidate_upnext()
    update_watched_cache(
        {"refract": params.get("refract"), "tmdb": params.get("tmdb"), "tvdb": params.get("tvdb")},
        params["season"],
        params["number"],
        watched=watched,
    )
    _log_manual_mark(params, watched, was)
    xbmcgui.Dialog().notification("Refract Sync", "Episode in Refract aktualisiert")
    xbmc.executebuiltin("Container.Refresh")


def route_watchlist(_params):
    api = get_api()
    dub_ids = _get_dub_ids(api)
    for item in prepare_list_items(api.watchlist(), api):
        add_title(item, dub_ids=dub_ids)
    finish_dir(content="videos", sort=True)

_ANIME_TITLE_HINTS = (
    "haikyu", "tokyo ghoul", "kaiju no. 8", "sword art online", "naruto",
    "one piece", "bleach", "dragon ball", "fate/", "digimon", "pokemon",
    "pokémon", "my hero academia", "attack on titan", "demon slayer",
    "jujutsu kaisen", "hunter x hunter", "fairy tail", "black clover",
    "fullmetal alchemist", "death note", "steins;gate", "re:zero",
    "mushoku tensei", "overlord", "slime", "kobayashi", "kono subarashii",
    "konosuba", "no game no life", "danmachi", "shield hero", "goblin slayer",
    "made in abyss", "violet evergarden", "your name", "suzume", "ghibli",
    "evangelion", "gundam", "code geass", "cowboy bebop", "berserk",
    "jojo", "baki", "kengan", "grimgar", ".hack", "dan da dan",
)

def _is_anime_movie(item):
    title_low = title_of(item).lower()
    if any(hint in title_low for hint in _ANIME_TITLE_HINTS):
        return True
    tmdb_id = (item.get("ids") or {}).get("tmdb")
    if not tmdb_id:
        return False
    meta = get_tmdb_meta("movie", tmdb_id)
    return bool(meta.get("is_anime"))


def route_library(params):
    api = get_api()
    title_type = params.get("type") or "show"
    sub = params.get("sub")
    try:
        split_movies = ADDON.getSettingBool("split_anime_movies") and ADDON.getSettingBool("anime_features")
    except Exception:
        split_movies = True

    if title_type == "movie" and not params.get("status") and split_movies and not sub:
        art = _default_addon_art()
        add_item("Normale Filme", {"mode": "library", "type": "movie", "sub": "regular"}, art=art, is_folder=True)
        add_item("Anime-Filme", {"mode": "library", "type": "movie", "sub": "anime"}, art=art, is_folder=True)
        add_item("Alle Filme", {"mode": "library", "type": "movie", "sub": "all"}, art=art, is_folder=True)
        finish_dir(content="files", sort=False)
        return

    if params.get("status") == "completed" and not params.get("type"):
        # 'Abgeschlossen': Serien UND Filme (bei Filmen gibt es nur 'geplant' oder 'abgeschlossen')
        raw = []
        for tt in ("show", "movie"):
            raw += [i for i in api.library(status="completed", title_type=tt) if (i.get("type") or tt) == tt]
    else:
        raw = [
            item for item in api.library(status=params.get("status"), title_type=title_type)
            if (item.get("type") or title_type) == title_type
        ]
    global _TMDB_MAX_PER_LOAD
    _TMDB_MAX_PER_LOAD = 2000           # alle Titel vorab laden, sonst fehlen Cover und Anime-Erkennung
    prefetch_tmdb(raw, title_type)
    if title_type == "movie" and sub in ("regular", "anime"):
        want_anime = (sub == "anime")
        raw = [item for item in raw if _is_anime_movie(item) == want_anime]

    dub_ids = _get_dub_ids(api)
    # Ordner 'Abgeschlossen'/'Auf dem Laufenden': immer alles zeigen, nach Titel sortiert
    done_folder = params.get("status") in ("completed", "up_to_date")
    for item in prepare_list_items(raw, api, show_all=done_folder, force_title_sort=done_folder):
        add_title(item, dub_ids=dub_ids)
    content = "movies" if title_type == "movie" else "tvshows"
    if params.get("status") == "completed" and not params.get("type"):
        content = "videos"
    finish_dir(content=content, sort=True)

def route_rewatch(params):
    """Alles Gesehene/Abgeschlossene - unabhaengig von 'Gesehenes ausblenden' - zum nochmal Anschauen."""
    api = get_api()
    sub = params.get("sub")
    if not sub:
        art = _default_addon_art()
        add_item("Filme (zuletzt gesehen zuerst)", {"mode": "rewatch", "sub": "movies"}, art=art, is_folder=True)
        add_item("Serien (abgeschlossen)", {"mode": "rewatch", "sub": "shows"}, art=art, is_folder=True)
        finish_dir(content="files", sort=False)
        return
    items = []
    if sub == "movies":
        seen = {}
        for h in api.history_movies():
            movie = h.get("movie") if isinstance(h.get("movie"), dict) else h
            ids = movie.get("ids") or {}
            key = ids.get("refract") or ids.get("tmdb") or ids.get("imdb") or title_of(movie)
            when = str(h.get("watched_at") or h.get("created_at") or "")
            if key not in seen or when > seen[key][0]:
                it = dict(movie)
                it["type"] = "movie"
                it["updated_at"] = when or it.get("updated_at")
                seen[key] = (when, it)
        items = [v[1] for v in sorted(seen.values(), key=lambda v: v[0], reverse=True)]
        content = "movies"
    else:
        for st in ("completed", "up_to_date"):
            items += [i for i in api.library(status=st, title_type="show") if (i.get("type") or "show") == "show"]
        items.sort(key=_added_timestamp, reverse=True)
        content = "tvshows"
    global _TMDB_MAX_PER_LOAD
    _TMDB_MAX_PER_LOAD = 2000           # alle Cover gleich laden
    prefetch_tmdb(items)
    dub_ids = _get_dub_ids(api)
    for item in items:
        add_title(item, dub_ids=dub_ids)
    finish_dir(content=content, sort=False)


def route_lists(_params):
    api = get_api()
    art = _default_addon_art()
    for lst in api.lists():
        if lst.get("is_smart"):
            continue
        add_item(
            title_of(lst),
            {"mode": "list", "id": (lst.get("ids") or {}).get("refract") or lst.get("id") or ""},
            art=art,
            is_folder=True,
        )
    finish_dir(content="files", sort=True)

def route_list(params):
    api = get_api()
    list_id = params.get("id")
    if not list_id and params.get("name"):
        wanted = params.get("name").strip().lower()
        for lst in api.lists():
            if title_of(lst).strip().lower() == wanted:
                list_id = (lst.get("ids") or {}).get("refract") or lst.get("id")
                break
    if not list_id:
        log("Liste nicht gefunden (id/name fehlt)")
        finish_dir(content="videos", sort=False)
        return
    items = prepare_list_items(api.list_items(list_id), api)
    prefetch_tmdb(items)
    dub_ids = _get_dub_ids(api)
    for item in items:
        add_title(item, dub_ids=dub_ids)
    finish_dir(content="videos", sort=True)


_UPNEXT_TTL = 180  # Sekunden: Widgets laden oft nach; so bleibt die Refract-API entlastet

def _upnext_cache_path():
    return os.path.join(_PROFILE_DIR, "upnext_cache.json")

def invalidate_upnext():
    """Nach Markieren/Scrobble: Up Next beim naechsten Aufruf frisch laden."""
    try:
        os.remove(_upnext_cache_path())
    except Exception:
        pass

def _upnext_cached(api):
    """Up Next mit kurzer Zwischenspeicherung (Widgets). Bei Rate-Limit/Fehler: letzte Liste statt Fehler."""
    path = _upnext_cache_path()
    cached = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
            cached = raw
    except Exception:
        pass
    if cached and time.time() - float(cached.get("ts") or 0) < _UPNEXT_TTL:
        return cached["entries"]
    try:
        entries = list(api.up_next())
        try:
            os.makedirs(_PROFILE_DIR, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"ts": time.time(), "entries": entries}, f)
        except Exception:
            pass
        return entries
    except Exception as error:
        log("Up Next nicht ladbar (%s) - nutze gespeicherte Liste" % error)
        if cached:
            return cached["entries"]
        raise

def _pick_logo(images):
    """Schriftzug (Clearlogo) einer Serie: deutsch, sonst englisch, sonst ohne Sprache; kein SVG."""
    logos = [x for x in (images or {}).get("logos") or [] if str(x.get("file_path") or "").endswith(".png")]
    for lang in ("de", "en", None):
        for x in logos:
            if x.get("iso_639_1") == lang:
                return "https://" + "image." + "tmdb.org" + "/t/p/w500" + x["file_path"]
    return ""

def _season_counts(tmdb_ids):
    """Folgenzahl je Staffel und letzte ausgestrahlte Folge (TMDB), 12 Stunden gemerkt."""
    path = os.path.join(_PROFILE_DIR, "season_counts.json")
    cache = _load_json_file(path, {})
    now = time.time()
    wanted = sorted({str(t) for t in tmdb_ids if t and ("first" not in (cache.get(str(t)) or {})
                                                        or now - float(cache[str(t)].get("ts") or 0) > 12 * 3600)})
    if wanted:
        def load(tid):
            try:
                data = fetch_tmdb_json("tv/%s?append_to_response=images&include_image_language=de,en,null" % tid)
            except Exception as error:
                log("Folgenzahl %s: %s" % (tid, error))
                return tid, None
            last = data.get("last_episode_to_air") or {}
            return tid, {"ts": now, "seasons": {str(x.get("season_number")): x.get("episode_count") or 0
                                                for x in data.get("seasons") or []},
                         "last": [last.get("season_number") or 0, last.get("episode_number") or 0],
                         "logo": _pick_logo(data.get("images")),
                         "first": data.get("first_air_date") or "",
                         "runtime": ((data.get("episode_run_time") or [0])[0] or last.get("runtime") or 0)}
        from concurrent.futures import ThreadPoolExecutor
        fresh = {}
        with ThreadPoolExecutor(max_workers=min(_TMDB_WORKERS, len(wanted))) as pool:
            for tid, row in pool.map(load, wanted):
                if row and row["seasons"]:
                    fresh[tid] = row
        if fresh:
            cache.update(fresh)
            _save_merged(path, fresh)
    return cache

def _remaining(row, season, number):
    """(Text fuer die Folge, Folgen in spaeteren Staffeln) - ('', 0) wenn unbekannt."""
    counts = {int(k): int(v or 0) for k, v in ((row or {}).get("seasons") or {}).items() if int(k) > 0}
    total = counts.get(season) or 0

    def position(s, n):                          # manche Anime zaehlen ueber die Staffeln durch
        if 1 <= n <= counts.get(s, 0):
            return n
        n -= sum(v for k, v in counts.items() if k < s)
        return n if 1 <= n <= counts.get(s, 0) else 0

    pos = position(season, number)
    if not pos:
        return "", 0
    last_s, last_n = (row.get("last") or [0, 0])
    aired = total
    if last_s == season:
        aired = position(season, last_n) or total
    elif last_s and last_s < season:
        aired = 0
    later = sum(v for k, v in counts.items() if season < k <= last_s)
    if last_s > season and last_s in counts:     # laufende spaetere Staffel: nur Erschienenes
        later -= counts[last_s] - (position(last_s, last_n) or counts[last_s])
    text = "Folge %d/%d" % (pos, total)
    left = max(aired, pos) - pos + 1
    if pos == total:
        text += ", letzte der Staffel"
    elif aired < total:
        text += ", %d da, %d kommen" % (left, total - max(aired, pos))
    else:
        text += ", noch %d" % left
    return text, max(later, 0)

_SKINTEST_PATH = os.path.join(_PROFILE_DIR, "skintest.on")

def _ruler(name, length=90):
    """'NAME 10--------20--------30...' : an der letzten sichtbaren Zahl liest man die Laenge ab."""
    text = name + " "
    while len(text) < length:
        mark = str(len(text) // 10 * 10 + 10)
        text += "-" * max(1, int(mark) - len(text) - len(mark)) + mark
    return text

def route_skintest(_params):
    if os.path.exists(_SKINTEST_PATH):
        os.remove(_SKINTEST_PATH)
        text = "Testeintrag ist aus."
    else:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        open(_SKINTEST_PATH, "w").close()
        text = ("Testeintrag ist an: Er steht ganz vorne in Up Next.\nKodi neu starten, ihn anw\u00e4hlen und "
                "fotografieren. Danach hier wieder ausschalten.")
    xbmcgui.Dialog().ok("Refract Skin-Test", text)
    xbmc.executebuiltin("Container.Refresh")

def _add_skintest_item():
    art = _default_addon_art()
    add_item(_ruler("LABEL"), {"mode": "noop"}, art=art, info={
        "mediatype": "episode", "title": _ruler("TITEL"), "tvshowtitle": _ruler("SERIE"),
        "tagline": _ruler("TAGLINE"),
        "plot": "\n".join(_ruler("ZEILE%d" % i) for i in (1, 2, 3, 4)),
        "mpaa": "MPAA noch 23", "genre": ["GENRE1", "GENRE2"], "studio": ["STUDIO"], "country": ["LAND"],
        "year": 1999, "rating": 6.0, "duration": 42 * 60, "season": 7, "episode": 77, "aired": "1999-09-09"})

def route_upnext(_params):
    api = get_api()
    # Up Next zeigt per Definition nur Unabgeschlossenes - unabhaengig von 'Gesehenes ausblenden'
    hide = True
    completed_ids = _completed_refract_ids(api)

    dub_set, sub_set = _get_dub_ids(api)
    entries = _upnext_cached(api)
    prefetch_tmdb([{"ids": (e.get("show") or e).get("ids") or {}, "type": "show"} for e in entries])
    season_counts = _season_counts([((e.get("show") or e).get("ids") or {}).get("tmdb") for e in entries])
    if os.path.exists(_SKINTEST_PATH):
        _add_skintest_item()
    for entry in entries:
        show = entry.get("show") or entry
        episode = entry.get("next_episode") or entry.get("episode") or entry
        season = episode.get("season")
        number = episode.get("number") or episode.get("episode")
        ids = show.get("ids") or {}

        if hide and _item_is_completed(show, completed_ids):
            continue

        item_keys = {(k, str(ids[k])) for k in ("refract", "tmdb", "tvdb") if ids.get(k) is not None}
        lang_prefix = ""
        if item_keys & dub_set:
            lang_prefix = "[COLOR lime][B][DUB][/B][/COLOR] "
        elif item_keys & sub_set:
            lang_prefix = "[COLOR cyan][B][SUB][/B][/COLOR] "

        left_text, later = "", 0
        label = lang_prefix + title_of(show)
        if season is not None and number is not None:
            label += "  \u2013  S%02dE%02d" % (int(season), int(number))
            left_text, later = _remaining(season_counts.get(str(ids.get("tmdb"))), int(season), int(number))
            if left_text:
                label += "  [COLOR orange](%s)[/COLOR]" % left_text
            episode_title = episode.get("title")
            if episode_title:
                label += " %s" % episode_title

        mark_params = {
            "mode": "mark",
            "refract": ids.get("refract") or "",
            "tmdb": ids.get("tmdb") or "",
            "title": title_of(show),
            "season": int(season or 0),
            "number": int(number or 0),
            "watched": "1",
        }
        target_params = {"mode": "noop"}
        is_folder = False
        click_ctx = []
        if ADDON.getSettingBool("play_via_tmdbhelper") and ids.get("tmdb"):
            folder_params = {
                "mode": "seasons",
                "tmdb_id": str(ids.get("tmdb")),
                "refract": str(ids.get("refract") or ""),
                "tvdb": str(ids.get("tvdb") or ""),
                "title": title_of(show),
            }
            play_params = None
            if season is not None and number is not None:
                play_params = {"mode": "play", "type": "show", "tmdb_id": str(ids.get("tmdb")),
                               "season": str(int(season)), "number": str(int(number)), "title": title_of(show)}
            if play_params and _setting_int("upnext_click", 0) == 1:
                target_params = play_params
                click_ctx = [("Staffel-Ordner \u00f6ffnen", "ActivateWindow(Videos,%s,return)" % build_url(folder_params))]
            else:
                target_params, is_folder = folder_params, True
                if play_params:
                    click_ctx = [("Folge direkt starten", "RunPlugin(%s)" % build_url(play_params))]
        elif ADDON.getSettingBool("play_via_tmdbhelper"):
            target_params, is_folder = {"mode": "awopen", "title": title_of(show)}, True
        meta = get_tmdb_meta("show", ids.get("tmdb"))
        if meta.get("is_anime") is False and lang_prefix:
            label = label.replace(lang_prefix, "")
            lang_prefix = ""
        art = {}
        if meta.get("poster"):
            art["poster"] = art["thumb"] = art["icon"] = meta["poster"]
        if meta.get("fanart"):
            art["fanart"] = meta["fanart"]
        row = season_counts.get(str(ids.get("tmdb"))) or {}
        if row.get("logo"):                      # Schriftzug wie in den Listen
            art["clearlogo"] = art["tvshow.clearlogo"] = row["logo"]
        # Laufzeit, sonst zeigt "Endet um" nur die aktuelle Uhrzeit
        minutes = int(row.get("runtime") or (24 if meta.get("is_anime") else 45))
        up_word = "GER DUB" if "DUB" in lang_prefix else "GER SUB" if "SUB" in lang_prefix else ""
        up_aw = _aw_info(ids.get("tmdb")) if ids.get("tmdb") else None
        up_plot = _plot_fallback(meta.get("plot") or "", "show", ids.get("tmdb"))
        # Titelzeile (laeuft durch): voller Titel. Darunter Sprache + Folgenzaehlung, dann Dub-Stand
        parts = []                      # Sprache steht farbig im Feld 'AB' des Skins
        if left_text:
            parts.append(left_text.replace(", noch", " \u00b7 noch") + (" (+%d sp\u00e4ter)" % later if later else ""))
        head = [" \u00b7 ".join(parts)] if parts else []
        if up_aw and up_aw.get("dub"):
            head.append("AniWorld Dub: %s" % _aw_summary(up_aw.get("seasons")))
        up_resume = _resume_note("episode", ids.get("tmdb"), season, number)
        if up_resume:
            label += "  [COLOR yellow](%s)[/COLOR]" % up_resume
            head.append(up_resume[:1].upper() + up_resume[1:])
        if head:
            up_plot = "%s\n%s" % ("\n".join(head), up_plot)
        up_extra = {"duration": minutes * 60}
        if up_word:
            up_extra["mpaa"] = "[COLOR %s]%s[/COLOR]" % ("lime" if up_word.endswith("DUB") else "cyan", up_word)
        if row.get("first"):
            up_extra["aired"] = up_extra["premiered"] = row["first"]               # 'Erstauffuehrung': Start der Serie
        if meta.get("rating"):
            up_extra["rating"] = float(meta["rating"])     # Sterne neben dem NFO-Zeichen
        add_item(
            label, target_params,
            is_folder=is_folder,
            art=art,
            info={
                **up_extra,
                "mediatype": "episode",
                "tvshowtitle": title_of(show),
                "tagline": up_word,
                "title": title_of(show),
                "season": int(season or 0),
                "episode": int(number or 0),
                "plot": up_plot,
            },
            context=_prev_episode_context(ids.get("tmdb"), season, number, title_of(show)) + click_ctx +
                    ([("Sprache f\u00fcr diese Serie (Dub/Sub)", "RunPlugin(%s)" % build_url(
                        {"mode": "setlang", "tmdb_id": str(ids.get("tmdb"))}))]
                     if meta.get("is_anime") and _setting_bool("anime_via_xstream", False) else []) +
                    ([("AniWorld f\u00fcr diesen Titel neu pr\u00fcfen", "RunPlugin(%s)" % build_url(
                        {"mode": "awrecheck", "tmdb": str(ids.get("tmdb")), "title": title_of(show)}))]
                     if meta.get("is_anime") and ids.get("tmdb") and _aw_enabled() else []) +
                    [("Als gesehen markieren (Refract)",
                      "RunPlugin(%s)" % build_url(mark_params))],
        )
    finish_dir(content="episodes", sort=True)

def _prev_episode_context(tmdb_id, season, number, title):
    """Auffrischen vor neuen Folgen: in Up Next die Folge davor anbieten (nach langer Pause, neue Staffel)."""
    season, number = int(season or 0), int(number or 0)
    if not tmdb_id or season < 1 or number < 1 or (season, number) == (1, 1):
        return []
    label = "Erst das Finale von Staffel %d ansehen" % (season - 1) if number == 1 else "Erst die Folge davor ansehen"
    return [(label, "RunPlugin(%s)" % build_url(
        {"mode": "playprev", "tmdb_id": str(tmdb_id), "season": season, "number": number, "title": title}))]

def previous_episode(tmdb_id, season, number):
    """(Staffel, Folge) der Folge davor, sonst None (auch ueber Staffelgrenzen und bei durchgehender Zaehlung)."""
    today = datetime.date.today().isoformat()
    s, n = int(season), int(number)
    try:
        while s >= 1:
            data = fetch_tmdb_json("tv/%s/season/%d" % (tmdb_id, s))
            nums = [int(e.get("episode_number") or 0) for e in data.get("episodes") or []
                    if e.get("air_date") and e["air_date"] <= today and 0 < int(e.get("episode_number") or 0) < n]
            if nums:
                return s, max(nums)
            if s < int(season):
                break
            s, n = s - 1, sys.maxsize
    except Exception as error:
        log("Folge davor nicht ermittelbar: %s" % error)
    return None

def route_playprev(params):
    """Erst die Folge davor abspielen; mit Auto-Weiter laeuft danach die neue."""
    tmdb_id = params.get("tmdb_id")
    found = previous_episode(tmdb_id, params.get("season") or 0, params.get("number") or 0)
    if not found:
        xbmcgui.Dialog().notification("Refract", "Folge davor nicht gefunden", xbmcgui.NOTIFICATION_WARNING, 4000)
        return
    route_playfrom({"tmdb_id": str(tmdb_id), "season": str(found[0]), "number": str(found[1]),
                    "title": params.get("title") or ""})

def _desc_enabled():
    return _anime_on() and _setting_bool("desc_fallback", True)

def _plot_fallback(plot, title_type, tmdb_id):
    """Fehlt bei einem Anime die Beschreibung: aus dem Zwischenspeicher nehmen oder zum Nachladen vormerken."""
    if plot or not tmdb_id or not _desc_enabled() or not get_tmdb_meta(title_type, tmdb_id).get("is_anime"):
        return plot
    key = "%s_%s" % ("movie" if title_type == "movie" else "tv", tmdb_id)
    text, again = descriptions.lookup(_PROFILE_DIR, key)
    if again:
        descriptions.want(key)
    return text

def _episode_plots_en(tmdb_id, season, episodes):
    """{Folge: englische Beschreibung} fuer Anime-Staffeln, in denen deutsche fehlen (aniSearch hat keine je Folge)."""
    if not _desc_enabled() or all(e.get("overview") for e in episodes) or _tmdb_language().startswith("en") \
            or not _is_anime_show(tmdb_id):
        return {}
    try:
        data = fetch_tmdb_json("tv/%s/season/%d" % (tmdb_id, int(season)), lang="en-US")
        return {int(e.get("episode_number") or 0): "(Englisch, TMDB)\n" + e["overview"]
                for e in data.get("episodes") or [] if e.get("overview")}
    except Exception as error:
        log("Englische Folgenbeschreibungen nicht ermittelbar: %s" % error)
        return {}

def fill_descriptions(abort=None, limit=5):
    """Vom Hintergrunddienst: ein paar vorgemerkte Beschreibungen holen (aniSearch, sonst Englisch)."""
    if not _desc_enabled() or not descriptions.due(_PROFILE_DIR):
        return 0
    client = _anisearch_client()
    ready = client.refresh()
    from anime_map import AnimeMap
    amap = AnimeMap(_ANIME_MAP_PATH, _user_agent(), log=log)
    if not amap.refresh():
        return 0        # ohne Zuordnung nicht vorschnell auf Englisch ausweichen

    def as_ids(key):
        kind, tmdb_id = key.split("_", 1)
        mals, aids = amap.ids_for("movie" if kind == "movie" else "show", tmdb_id)
        if mals and not aids and not ready:
            return None
        # kleinste Nummer zuerst: das ist in der Regel der erste Teil der Serie
        found = [a for m in sorted(mals, key=int) for a in client.as_ids_for_mal(m)]
        return found + sorted(aids, key=int)

    def english(key):
        kind, tmdb_id = key.split("_", 1)
        return fetch_tmdb_json("%s/%s" % (kind, tmdb_id), lang="en-US").get("overview") or ""

    monitor = xbmc.Monitor()

    def wait(seconds):
        return monitor.waitForAbort(seconds) or bool(abort and abort())

    return descriptions.process(_PROFILE_DIR, as_ids, english, _user_agent(), log, wait, limit)

def _default_addon_art():
    return {
        "icon": ADDON.getAddonInfo("icon"),
        "thumb": ADDON.getAddonInfo("icon"),
        "poster": ADDON.getAddonInfo("icon"),
        "fanart": ADDON.getAddonInfo("fanart"),
    }

def _menu_art(name):
    """Eigenes Menue-Bild (resources/media/<name>.png). Damit Kodi nie ein altes, gecachtes Bild zeigt,
    wird es pro Add-on-Version und Dateiinhalt unter neuem Namen in den Profilordner kopiert."""
    art = _default_addon_art()
    try:
        src = os.path.join(translatePath(ADDON.getAddonInfo("path")), "resources", "media", name + ".png")
        if os.path.exists(src):
            import hashlib
            with open(src, "rb") as f:
                tag = hashlib.md5(f.read()).hexdigest()[:8]
            dst_dir = os.path.join(_PROFILE_DIR, "menu_art")
            dst = os.path.join(dst_dir, "%s_%s.png" % (name, tag))
            if not os.path.exists(dst):
                os.makedirs(dst_dir, exist_ok=True)
                import shutil
                shutil.copyfile(src, dst)
                for old in os.listdir(dst_dir):
                    if old.startswith(name + "_") and old != os.path.basename(dst):
                        try:
                            os.remove(os.path.join(dst_dir, old))
                        except Exception:
                            pass
            path = dst if os.path.exists(dst) else src
            art.update({"icon": path, "thumb": path, "poster": path})
    except Exception:
        pass
    return art

def route_preload(_params):
    """Laedt den Refract-Verlauf und alle fehlenden Poster/Anime-Tags vor."""
    progress = xbmcgui.DialogProgressBG()
    progress.create("Refract Cache", "Starte Vorladen...")
    try:
        api = get_api()

        progress.update(15, "Refract Cache", "Aktualisiere Episoden-Verlauf...")
        get_watched_sets_cached(api)

        global _TMDB_MAX_PER_LOAD
        _TMDB_MAX_PER_LOAD = 2000

        for idx, t_type in enumerate(("movie", "show")):
            pct = 40 if t_type == "movie" else 75
            label = "Filme (inkl. Anime-Erkennung)" if t_type == "movie" else "Serien"
            progress.update(pct, "Refract Cache", "Lade %s..." % label)
            try:
                for item in api.library(title_type=t_type):
                    ids = item.get("ids") or {}
                    get_tmdb_meta(t_type, ids.get("tmdb"))
            except RefractError as err:
                if err.status == 429:
                    progress.update(pct, "Refract Cache", "Kurze API-Pause (36 Sek.)...")
                    time.sleep(36)
                    for item in api.library(title_type=t_type):
                        ids = item.get("ids") or {}
                        get_tmdb_meta(t_type, ids.get("tmdb"))
        progress.update(92, "Refract Cache", "Aktualisiere GER-DUB / GER-SUB Cache...")
        _get_dub_ids(api, force_refresh=True)
                                
        _save_tmdb_cache()

        progress.update(100, "Refract Cache", "Fertig vorgeladen!")
        xbmcgui.Dialog().notification("Refract Sync", "Verlauf & Poster erfolgreich vorgeladen")
    finally:
        progress.close()

def route_noop(_params):
    pass

_DUB_SUB_CACHE = None

def _find_lang_lists(api):
    """Findet deine echten GER-DUB- und GER-SUB-Listen (ignoriert Testlisten wie dubingsun)."""
    dub_lists = []
    sub_lists = []
    for lst in api.lists():
        if lst.get("is_smart"):
            continue
        name = title_of(lst).strip().lower()
        if "dubingsun" in name:
            continue
        lid = (lst.get("ids") or {}).get("refract") or lst.get("id")
        if not lid:
            continue
        if "ger" in name and "dub" in name:
            dub_lists.insert(0, (lid, name))
        elif "dub" in name:
            dub_lists.append((lid, name))
        elif "sub" in name:
            sub_lists.append((lid, name))
    return dub_lists, sub_lists

_DUB_SUB_CACHE_PATH = os.path.join(_PROFILE_DIR, "dub_sub_cache.json")

_LOCAL_SAVED_PATH = os.path.join(_PROFILE_DIR, "local_dub_watchlist.json")

def _load_local_saved():
    try:
        if os.path.exists(_LOCAL_SAVED_PATH):
            with open(_LOCAL_SAVED_PATH, "r", encoding="utf-8") as f:
                return state_merge.tracked(json.load(f))
    except Exception:
        pass
    return state_merge.tracked([])

def _save_local_saved(entries):
    """Speichert die Season-Liste. Was inzwischen anderswo geaendert wurde, wird vorher uebernommen."""
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        base = getattr(entries, "base", None)
        if base is not None and os.path.exists(_LOCAL_SAVED_PATH):
            with open(_LOCAL_SAVED_PATH, "r", encoding="utf-8") as f:
                entries[:] = state_merge.merge(base, entries, json.load(f))
        tmp = _LOCAL_SAVED_PATH + ".%d.tmp" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries, f)
        os.replace(tmp, _LOCAL_SAVED_PATH)
        if base is not None:
            entries.base = json.loads(json.dumps(list(entries)))
    except Exception as err:
        log("Season-Liste speichern fehlgeschlagen: %s" % err)

def _get_dub_ids(api, force_refresh=False, include_local=True):
    """Liest die DUB/SUB-IDs blitzschnell von der Festplatte (+ lokale Merkliste, wenn include_local).

    include_local=False liefert nur, was in deinen Refract-Listen steht. Der Season-Sync braucht
    das, sonst gilt jeder lokale DUB-Eintrag wegen sich selbst als "schon in Refract" und fliegt raus.
    """
    dub_set = set()
    sub_set = set()
    dub_titles = {}
    for loc in (_load_local_saved() if include_local else []):
        tid = str((loc.get("ids") or {}).get("tmdb") or "")
        if tid:
            if loc.get("_lang") == "dub":
                dub_set.add(("tmdb", tid))
            elif loc.get("_lang") == "sub":
                sub_set.add(("tmdb", tid))

    if not force_refresh:
        try:
            if os.path.exists(_DUB_SUB_CACHE_PATH):
                with open(_DUB_SUB_CACHE_PATH, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                dub_set |= set(tuple(x) for x in raw.get("dub", []))
                sub_set |= set(tuple(x) for x in raw.get("sub", []))
        except Exception:
            pass
        return dub_set, sub_set

    fetch_fn = getattr(api, "list_items", None) or getattr(api, "list", None)
    failed = False
    dub_lists, sub_lists = _find_lang_lists(api)
    for lid, _ in dub_lists:
        try:
            for item in fetch_fn(lid):
                ids = item.get("ids") or {}
                for k in ("refract", "tmdb", "tvdb"):
                    if ids.get(k) is not None:
                        dub_set.add((k, str(ids[k])))
                if ids.get("tmdb") is not None:
                    dub_titles[str(ids["tmdb"])] = {
                        "title": title_of(item), "year": item.get("year"),
                        "type": "movie" if item.get("type") == "movie" else "show"}
        except Exception as err:
            failed = True
            log("DUB-Liste (%s) uebersprungen: %s" % (lid, err))
    sub_titles = {}
    for lid, _ in sub_lists:
        try:
            for item in fetch_fn(lid):
                ids = item.get("ids") or {}
                for k in ("refract", "tmdb", "tvdb"):
                    if ids.get(k) is not None:
                        sub_set.add((k, str(ids[k])))
                if ids.get("tmdb") is not None:
                    sub_titles[str(ids["tmdb"])] = {
                        "title": title_of(item), "year": item.get("year"),
                        "type": "movie" if item.get("type") == "movie" else "show"}
        except Exception as err:
            failed = True
            log("SUB-Liste (%s) uebersprungen: %s" % (lid, err))
    if failed:
        # Unvollstaendig geladen: alten Cache dazunehmen und nicht ueberschreiben
        old = _load_json_file(_DUB_SUB_CACHE_PATH, {})
        dub_set |= set(tuple(x) for x in old.get("dub", []))
        sub_set |= set(tuple(x) for x in old.get("sub", []))
        return dub_set, sub_set
    if sub_titles:
        _save_json_file(_SUB_TITLES_PATH, sub_titles)
    if dub_titles:
        _save_json_file(_DUB_TITLES_PATH, dub_titles)
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        tmp = _DUB_SUB_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"dub": [list(x) for x in dub_set], "sub": [list(x) for x in sub_set]}, f)
        os.replace(tmp, _DUB_SUB_CACHE_PATH)
    except Exception:
        pass
    return dub_set, sub_set
    

def _pick_target_list(api, lang_mode, t_type):
    """Waehlt automatisch die passende Liste (DUB oder SUB, jeweils fuer Serie oder Film)."""
    dub_lists, sub_lists = _find_lang_lists(api)
    pool = dub_lists if lang_mode == "dub" else sub_lists
    if not pool:
        return None, None
    chosen_id, chosen_name = pool[0]
    for lid, lname in pool:
        is_movie_list = ("movie" in lname or "film" in lname)
        if t_type == "movie" and is_movie_list:
            return lid, lname
        if t_type != "movie" and not is_movie_list:
            return lid, lname
    return chosen_id, chosen_name

def route_adddub(params):
    """Merkt einen vorhandenen Titel lokal mit GER-DUB- oder GER-SUB-Tag."""
    title = params.get("title") or "Titel"
    t_type = params.get("type") or "show"
    lang_mode = params.get("lang") or "dub"
    tmdb_id = params.get("tmdb") or params.get("refract") or ""
    if not xbmcgui.Dialog().yesno(
        "Lokal als GER %s merken" % lang_mode.upper(),
        "Moechtest du '[B]%s[/B]' lokal mit [B][GER %s][/B]-Tag speichern?" % (title, lang_mode.upper())
    ):
        return
    saved = _load_local_saved()
    if not any(str((x.get("ids") or {}).get("tmdb")) == str(tmdb_id) for x in saved):
        saved.insert(0, {"type": t_type, "title": title, "year": 0, "ids": {"tmdb": tmdb_id}, "_lang": lang_mode})
        _save_local_saved(saved)
    xbmcgui.Dialog().notification("Refract Sync", "%s mit [GER %s] gemerkt!" % (title, lang_mode.upper()))

def _norm_title(text):
    """Vereinheitlicht Apostrophe und Sonderzeichen fuer treffsicheren Abgleich."""
    import re
    t = (text or "").lower()
    for ch in "\u2018\u2019\u02bc\u00b4\u2032`":
        t = t.replace(ch, "'")
    t = t.replace("'", "")
    return re.sub(r"\s+", " ", t).strip()

_NEWS_VERSION = 3   # 3 = Kommentarbereiche werden abgeschnitten; 2 = echtes Veroeffentlichungsdatum + erhaltene Zeilenumbrueche

def _news_body_text(body_html):
    """HTML -> Text, aber mit Zeilenumbruechen an Absaetzen/Listenpunkten/Ueberschriften."""
    import html
    import re
    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", body_html)
    t = re.sub(r"(?i)<br\s*/?>|</(p|li|h[1-6]|tr|div|ul|ol|blockquote)>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    lines = [re.sub(r"[ \t\r\f\v\u00a0]+", " ", ln).strip() for ln in t.split("\n")]
    return "\n".join(ln for ln in lines if ln)

def _news_pub_date(art_html, fallback=""):
    """Veroeffentlichungsdatum (YYYY-MM-DD) aus Meta-Tags, <time> oder JSON-LD; sonst fallback/heute."""
    import re
    patterns = (
        r'article:published_time"[^>]*?content="(\d{4}-\d{2}-\d{2})',
        r'content="(\d{4}-\d{2}-\d{2})[^"]*"[^>]*?article:published_time',
        r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})',
        r'<time[^>]*?datetime="(\d{4}-\d{2}-\d{2})',
    )
    for pat in patterns:
        m = re.search(pat, art_html, re.I | re.S)
        if m:
            return m.group(1)
    return fallback or time.strftime("%Y-%m-%d")

def _news_entry_html(art_html):
    """Artikeltext-Bereich; schneidet Kommentare/Sidebar/Footer ab, soweit erkennbar."""
    import re
    m = re.search(r'<div[^>]*class="[^"]*entry-content[^"]*"[^>]*>', art_html, re.I)
    if not m:
        return art_html
    rest = art_html[m.end():]
    markers = re.compile(r'</article>|<footer|id=["\']comments["\']|id=["\']respond["\']|'
                         r'class=["\'][^"\']*(?:related|sidebar|comment|disqus|wpdiscuz|wpd-)', re.I)
    for cut in markers.finditer(rest):
        if cut.start() > 300:           # ein frueher Treffer (z. B. Kommentar-Zaehler im Kopf) darf den Text nicht leeren
            return rest[:cut.start()]
    return rest.split("</div>")[0]

def _refresh_dub_news_cache(limit=25, force=False):
    """News hoechstens alle 2,5 Stunden neu holen ('Season jetzt aktualisieren' holt sofort)."""
    if not force and extras.news_is_recent(_PROFILE_DIR):
        cached = _load_json_file(os.path.join(_PROFILE_DIR, "dub_news_cache.json"), {})
        if cached:
            return cached
    articles = _fetch_dub_news(limit)
    try:
        extras.news_fetched(_PROFILE_DIR)
    except Exception:
        pass
    return articles

def _fetch_dub_news(limit=25):
    """Sammelt Artikel-Links aus den Anime2You-Uebersichtsseiten + RSS-Feed und speichert sie 120 Tage."""
    import html
    import re
    import urllib.parse

    news_cache_path = os.path.join(_PROFILE_DIR, "dub_news_cache.json")
    cached_articles = {}
    try:
        if os.path.exists(news_cache_path):
            with open(news_cache_path, "r", encoding="utf-8") as f:
                cached_articles = json.load(f)
    except Exception:
        cached_articles = {}

    now_ts = time.time()
    base = "https://" + "www." + "anime2you.de"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    # 1. Haupt-RSS-Feed ueber rss2json (liefert auch das echte Datum)
    api_url = "https://" + "api." + "rss2json.com" + "/v1/api.json?rss_url=" + urllib.parse.quote(base + "/feed/", safe="")
    candidate_links = []
    feed_dates = {}
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            feed_data = json.loads(resp.read().decode("utf-8"))
        for item in feed_data.get("items") or []:
            lnk = (item.get("link") or "").strip()
            if lnk and lnk not in candidate_links:
                candidate_links.append(lnk)
            pd = (item.get("pubDate") or "")[:10]
            if lnk and re.match(r"\d{4}-\d{2}-\d{2}$", pd):
                feed_dates[lnk] = pd
    except Exception:
        pass

    # 2. Uebersichtsseiten nach allen /news/<id>/...-Links durchsuchen
    overview_pages = [
        base + "/news/crunchyroll/",
        base + "/news/synchro/",
        base + "/news/streaming/",
        base + "/news/disc/",
    ]
    for page_url in overview_pages:
        try:
            req = urllib.request.Request(page_url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                page_html = resp.read().decode("utf-8", errors="replace")
            for m in re.finditer(r'href="(https://www\.anime2you\.de/news/\d+/[^"]+)"', page_html):
                lnk = m.group(1).split("#")[0]
                if lnk not in candidate_links:
                    candidate_links.append(lnk)
        except Exception:
            pass

    # 3. Neue (oder noch alte, v1) Artikel laden
    fetched = 0
    for link in candidate_links:
        if fetched >= limit:
            break
        old = cached_articles.get(link)
        if old and int(old.get("v") or 1) >= _NEWS_VERSION:
            continue
        try:
            req = urllib.request.Request(link, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                art_html = resp.read().decode("utf-8", errors="replace")
            m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", art_html, re.S | re.I)
            headline = html.unescape(re.sub(r"<[^>]+>", "", m_h1.group(1))).strip() if m_h1 else ""
            body = _news_body_text(_news_entry_html(art_html))
            pub_date = _news_pub_date(art_html, feed_dates.get(link, ""))
            if headline:
                cached_articles[link] = {"h": headline, "d": pub_date, "b": body,
                                         "ts": (old or {}).get("ts") or now_ts, "v": _NEWS_VERSION}
                fetched += 1
        except Exception:
            pass

    cached_articles = {k: v for k, v in cached_articles.items() if (now_ts - v.get("ts", now_ts)) < 10368000}
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        tmp = news_cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cached_articles, f)
        os.replace(tmp, news_cache_path)
    except Exception:
        pass
    return cached_articles


# ---------- DUB/SUB-Erkennung pro Erwaehnung (statt pro Artikel) ----------


# Nur klare Hinweise. "deutscher Trailer", "Blu-ray", "disc" zaehlen NICHT.
_DUB_RE = _re.compile(
    r"synchro\w*|synchron\w*|sprachausgabe|auf\s+deutsch|simuldub|ger[\s-]?dub|\+\s*dub|"
    r"deutsch\w*\s+(?:fassung|vertonung|sprachfassung|dub|sprecher\w*)")
_SUB_RE = _re.compile(
    r"untertitel\w*|ger[\s-]?sub|(?<![a-zäöüß])omu(?![a-zäöüß])|simulcast\w*|im\s+originalton")

def _ctx_norm(text):
    """Kleinschreibung, Apostrophe weg, Leerzeichen vereinheitlichen, ZEILENUMBRUECHE bleiben."""
    t = (text or "").lower()
    for ch in "\u2018\u2019\u02bc\u00b4\u2032`":
        t = t.replace(ch, "'")
    t = t.replace("'", "")
    return _re.sub(r"[ \t\r\f\v\u00a0]+", " ", t)

def _build_news_corpus(articles):
    """Normierte Texte fuer die Suche.

    all: alle Artikel, durch Leerzeilen getrennt (Treffer gelten nur im selben Satz/Listenpunkt).
    sub: nur Sammelartikel, deren UEBERSCHRIFT auf Simulcast/Untertitel hinweist (und nicht auf
         Synchro). Wer dort aufgelistet ist, laeuft als Sub. Fuer DUB gibt es diese Abkuerzung
         bewusst nicht: eine Synchro muss direkt beim Titel stehen.
    """
    parts, sub_parts, idx, idx_sub = [], [], [], []
    pos = sub_pos = 0
    for link, a in articles.items():
        head = _ctx_norm(a.get("h", ""))
        text = head + "\n" + _ctx_norm(a.get("b", ""))
        idx.append((pos, a.get("h", ""), link))
        pos += len(text) + 2
        parts.append(text)
        if _SUB_RE.search(head) and not _DUB_RE.search(head):
            idx_sub.append((sub_pos, a.get("h", ""), link))
            sub_pos += len(text) + 2
            sub_parts.append(text)
    return {"all": "\n\n".join(parts), "sub": "\n\n".join(sub_parts), "idx": idx, "idx_sub": idx_sub}

def _find_mentions(text, name, quoted_only=False):
    """Fundstellen von name als ganzes Wort (nicht mitten in einem anderen Wort)."""
    start = 0
    while True:
        i = text.find(name, start)
        if i < 0:
            return
        start = i + 1
        j = i + len(name)
        if i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
            continue
        if j < len(text) and (text[j].isalnum() or text[j] == "_"):
            continue
        if quoted_only and not (i > 0 and text[i - 1] == "\u00bb" and text[j:j + 1] == "\u00ab"):
            continue
        yield i, j

_MONTH_RE = _re.compile(r"(januar|februar|m\u00e4rz|maerz|april|mai|juni|juli|august|september|oktober|november|dezember)\b")
_ANAPHOR_RE = _re.compile(r"\b(die|der|den|das|diese[rnm]?)\s+(anime-?serie|anime|serie|reihe|remake|produktion|staffel|show)\b")

def _is_date_dot(s, k):
    """'4. Oktober': der Punkt nach einer Zahl vor einem Monatsnamen beendet keinen Satz."""
    return k > 0 and s[k - 1].isdigit() and bool(_MONTH_RE.match(s[k + 1:].lstrip()))

def _first_end(s, chars=".!?\n\u00bb"):
    for k, ch in enumerate(s):
        if ch in chars and not (ch == "." and _is_date_dot(s, k)):
            return k
    return -1

def _last_end(s):
    for k in range(len(s) - 1, -1, -1):
        if s[k] in ".!?\n" and not (s[k] == "." and _is_date_dot(s, k)):
            return k
    return -1

def _mention_context(text, i, j):
    """Der Satz/Listenpunkt rund um die Fundstelle, ohne Nachbar-Titel in »...«-Aufzaehlungen.

    Datums-Punkte ('seit dem 4. Oktober') beenden keinen Satz. Beginnt der Folgesatz mit 'die Serie',
    'der Anime', 'das Remake' usw. (und nennt keinen anderen Titel), gehoert er noch zum Titel.
    """
    left = text[max(0, i - 140):i]
    cut = _last_end(left)
    if cut >= 0:
        left = left[cut + 1:]
    if "\u00ab" in left:                      # Ende des vorigen Titels
        left = left[left.rfind("\u00ab") + 1:]
    if "," in left or ";" in left:
        left = left[max(left.rfind(","), left.rfind(";")) + 1:]
    right = text[j:j + 260]
    end = _first_end(right)
    follow = ""
    if end >= 0:
        if right[end] == ".":
            nxt = right[end + 1:].lstrip(" ")
            ne = _first_end(nxt, ".!?\n")
            nxt = nxt[:ne] if ne >= 0 else nxt
            if "\u00bb" not in nxt and _ANAPHOR_RE.search(nxt):
                follow = " " + nxt
        right = right[:end]
    return left + " " + right + follow

_LANG_LINE_RE = _re.compile(r"sprachen?\s*:[^\n]*deutsch")

def _lookahead_dub(text, i, j):
    """Titel steht allein in einer kurzen Zeile (Ueberschrift/Infobox), die Sprachen folgen darunter,
    z.B. '»Titel« (Simulcast)' / 'Sprachen: Deutsch und Japanisch mit Untertiteln'."""
    ls = text.rfind("\n", 0, i) + 1
    le = text.find("\n", j)
    if le < 0:
        return False
    if len(text[ls:le].strip()) > 70:
        return False
    pos, lines = le + 1, []
    for _ in range(3):
        e = text.find("\n", pos)
        line = text[pos:e if e >= 0 else len(text)].strip()
        if not line or "\u00bb" in line:
            break
        lines.append(line)
        if e < 0:
            break
        pos = e + 1
    blob = " ".join(lines)
    return bool(blob) and bool(_DUB_RE.search(blob) or _LANG_LINE_RE.search(blob))

def _name_variants_legacy(names):
    """Namensvarianten wie vor 1.1.37 (auch abgeleitete Ein-Wort-Namen). Nur zum Erkennen alter Fehlalarme."""
    out = []
    def add(v):
        v = _re.sub(r"\s+", " ", v or "").strip(" -:")
        if len(v) >= 6 and v not in out:
            out.append(v)
    for n in names:
        if not n:
            continue
        add(n)
        base = _re.sub(r"\s*\((?:19|20)\d\d\)\s*$", "", n)
        add(base)
        for b in (n, base):
            head = _re.split(r"\s*:\s*|\s+-\s+", b)[0]
            if head != b and len(head) >= 10:
                add(head)
            for pre in ("the ", "a "):
                if b.startswith(pre):
                    add(b[len(pre):])
    return out

def _name_variants(names):
    """Schreibweisen, unter denen Anime2You einen Titel nennt: ohne '(2026)', ohne Untertitel nach ':', ohne 'the'.
    Nur fuer die Anime2You-Pruefung gedacht (nicht fuer 'in Bibliothek')."""
    out = []
    def add(v, derived=False):
        v = _re.sub(r"\s+", " ", v or "").strip(" -:")
        if len(v) < 6 or v in out:
            return
        if derived and " " not in v:
            return      # abgeleitete Ein-Wort-Kurzform (z. B. "naruto", "evangelion") ist ein Franchise-Name und trifft fremde Serien
        out.append(v)
    for n in names:
        if not n:
            continue
        add(n)                                                            # Originalnamen immer
        base = _re.sub(r"\s*\((?:19|20)\d\d\)\s*$", "", n)            # "(2026)" = Remake-Kennzeichnung
        add(base, derived=(base != n))
        for b in (n, base):
            head = _re.split(r"\s*:\s*|\s+-\s+", b)[0]
            if head != b and len(head) >= 10:
                add(head, derived=True)
            for pre in ("the ", "a "):
                if b.startswith(pre):
                    add(b[len(pre):], derived=True)
    return out

def _article_at(corpus, key, pos):
    """(Ueberschrift, Link) des Artikels, in dem die Textstelle pos liegt."""
    import bisect
    idx = corpus.get(key) or []
    if not idx:
        return "", ""
    k = bisect.bisect_right([e[0] for e in idx], pos) - 1
    return (idx[k][1], idx[k][2]) if k >= 0 else ("", "")

def _make_why(corpus, which, name, i, ctx, j=None):
    head, link = _article_at(corpus, "idx" if which == "all" else "idx_sub", i)
    text = corpus["all"] if which == "all" else corpus["sub"]
    end = (j if j is not None else i + len(name))
    window = text[max(0, i - 120):min(len(text), end + 220)]
    snippet = _re.sub(r"\s+", " ", window).strip()
    if len(snippet) < 40:
        snippet = _re.sub(r"\s+", " ", ctx or "").strip()
    return {"name": name, "headline": head, "link": link, "snippet": snippet[:360]}

def _classify_in_news_why(corpus, names):
    """('dub' | 'sub' | None, Beleg). Der Beleg nennt den Namen, den Artikel und den Satz des Treffers.

    dub: Titel UND Synchro-Hinweis stehen im selben Satz/Listenpunkt.
    sub: Hinweis im selben Satz/Listenpunkt, oder Titel steht in einem Simulcast-Sammelartikel.
    """
    text = corpus["all"]
    found, found_why = None, None
    for name in names:
        if not name or name not in text:             # schneller Vorfilter (C-Suche)
            continue
        quoted_only = len(name) < 6 and " " not in name
        for i, j in _find_mentions(text, name, quoted_only):
            ctx = _mention_context(text, i, j)
            if _DUB_RE.search(ctx) or _lookahead_dub(text, i, j):
                return "dub", _make_why(corpus, "all", name, i, ctx, j)
            if _SUB_RE.search(ctx) and found is None:
                found, found_why = "sub", _make_why(corpus, "all", name, i, ctx, j)
    sub_text = corpus["sub"]
    if found is None and sub_text:
        for name in names:
            if not name or name not in sub_text:
                continue
            quoted_only = len(name) < 6 and " " not in name
            for i, j in _find_mentions(sub_text, name, quoted_only):
                # Nur echte Listenzeilen (Titel am Zeilenanfang), keine Erwaehnung im Fliesstext
                prefix = sub_text[sub_text.rfind("\n", 0, i) + 1:i].replace("\u00bb", "").strip()
                if len(prefix) <= 4:
                    return "sub", _make_why(corpus, "sub", name, i, sub_text[sub_text.rfind("\n", 0, i) + 1:j + 60], j)
    return found, found_why

def _classify_in_news(corpus, names):
    return _classify_in_news_why(corpus, names)[0]

def _why_short(x):
    """Kurzer Grund fuer das Aenderungsprotokoll."""
    w = x.get("_why") or {}
    src = w.get("src")
    head = (w.get("headline") or "").strip()
    head = (head[:57] + "...") if len(head) > 60 else head
    if src == "news" and w.get("name"):
        return "News-Treffer fuer \u00bb%s\u00ab%s" % (w["name"], " in \u201e%s\u201c" % head if head else "")
    if src == "a2y" and w.get("name"):
        return "Anime2You-Suche: \u00bb%s\u00ab%s" % (w["name"], " in \u201e%s\u201c" % head if head else "")
    if src == "liste":
        return "steht auf deiner Refract-Liste %s" % (w.get("list") or "")
    if src == "aniworld":
        return "AniWorld: %s von %s Folgen auf Deutsch" % (w.get("dub", "?"), w.get("total", "?"))
    return ""

def _why_log(x, why_dict):
    log("DUB durch %s: '%s' | Name: '%s' | Artikel: %s | Satz: %s" % (
        "News" if why_dict.get("src") == "news" else "Anime2You-Suche",
        x.get("_season_title") or x.get("title"), why_dict.get("name"),
        (why_dict.get("headline") or "")[:90], (why_dict.get("snippet") or "")[:200]))


_SEASON_LAST_SYNC_PATH = os.path.join(_PROFILE_DIR, "season_last_sync.txt")

_SEASON_OVERRIDES_PATH = os.path.join(_PROFILE_DIR, "season_overrides.json")
_SEASON_UNRESOLVED_PATH = os.path.join(_PROFILE_DIR, "season_unresolved.json")
_MATCH_VERSION = 4   # Eintraege ohne diese Version werden beim naechsten Voll-Abgleich neu zugeordnet

def _load_json_file(path, default):
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return default

def _save_json_file(path, data):
    try:
        store.write_json(path, data)
    except Exception:
        pass

def _season_key(entry_or_media, name=None):
    """Stabiler Schluessel fuer Korrekturen: AniList-ID, sonst normalisierter Titel."""
    al = entry_or_media.get("_al_id") or entry_or_media.get("id") if isinstance(entry_or_media, dict) else None
    if al:
        return str(al)
    base = name or (entry_or_media.get("_season_title") or entry_or_media.get("title") or "")
    return "t:" + _norm_title(base)

_SEASON_SUFFIX_RE = _re.compile(
    r"\b(season|staffel|part|teil|cour)\s*\d+\b|\b\d+(st|nd|rd|th)\s+(season|part|cour)\b|\bthe\s+final\s+season\b|\bfinal\s+season\b"
    r"|\u7b2c\s*\d+\s*(\u671f|\u30af\u30fc\u30eb|\u30b7\u30fc\u30ba\u30f3|\u5e61)|\d+\u671f",
    _re.I)

def _match_norm(text):
    """Titel fuer den Aehnlichkeitsvergleich: ohne Season-/Part-Zusaetze und Sonderzeichen."""
    t = _SEASON_SUFFIX_RE.sub(" ", (text or "").lower())
    t = _re.sub(r"[^\w\s]", " ", t)
    return _re.sub(r"\s+", " ", t).strip()

def _search_variants(names):
    """Suchbegriffe fuer TMDB: ohne Season-/Part-Zusaetze, ohne Klammern, vor Doppelpunkt, Original zuletzt."""
    out = []
    def add(q):
        q = _re.sub(r"\s+", " ", (q or "")).strip(" -:")
        if len(q) >= 3 and q.lower() not in [o.lower() for o in out]:
            out.append(q)
    for n in names[:2]:
        base = _SEASON_SUFFIX_RE.sub(" ", n)
        base = _re.sub(r"\([^)]*\)", " ", base)
        base = base.replace("[", " ").replace("]", " ")
        base = _re.sub(r"\s+\d+$", "", base.strip())
        add(base)
        head = _re.split(r"\s*:\s*|\s+-\s+", base)[0]
        if head != base and len(head) >= 8:
            add(head)
    for n in names[:2]:
        add(n)
    return out[:5]

def _title_score(names, tmdb_names):
    import difflib
    best = 0.0
    for a in names:
        na = _match_norm(a)
        if not na:
            continue
        for b in tmdb_names:
            nb = _match_norm(b)
            if not nb:
                continue
            r = 1.0 if na == nb else difflib.SequenceMatcher(None, na, nb).ratio()
            if r < 0.85 and min(len(na), len(nb)) >= 6 and (na in nb or nb in na):
                r = 0.85          # ein Titel steht komplett im anderen (z. B. langer Untertitel)
            elif r < 0.8:
                ta, tb = set(na.split()), set(nb.split())
                if min(len(ta), len(tb)) >= 2 and len(ta & tb) / float(min(len(ta), len(tb))) >= 0.8:
                    r = 0.8       # fast alle Woerter des kuerzeren Titels kommen im anderen vor
            best = max(best, r)
    return best

_RESOLVE_DEBUG = {}   # Titel -> kurzer Grund, warum nichts zugeordnet wurde (nur fuers Log)
_COUNTRY_LANG = {"JP": "ja", "CN": "zh", "KR": "ko", "TW": "zh"}

def _is_sequel(media):
    for e in ((media.get("relations") or {}).get("edges") or []):
        if (e.get("relationType") or "").upper() == "PREQUEL":
            return True
    return False

def _air_text(media):
    """Kurzer Hinweis wann es losgeht / welche Folge als naechste kommt."""
    try:
        nxt = media.get("nextAiringEpisode") or {}
        if nxt.get("airingAt"):
            d = datetime.datetime.fromtimestamp(int(nxt["airingAt"]))
            return "Folge %s am %s" % (nxt.get("episode") or "?", d.strftime("%d.%m."))
        sd = media.get("startDate") or {}
        if (media.get("status") or "").upper() == "NOT_YET_RELEASED":
            if sd.get("year") and sd.get("month") and sd.get("day"):
                return "Start %02d.%02d.%02d" % (sd["day"], sd["month"], sd["year"] % 100)
            if sd.get("year") and sd.get("month"):
                return "Start %02d/%d" % (sd["month"], sd["year"])
            if sd.get("year"):
                return "Start %d" % sd["year"]
            return "Start offen"
        if (media.get("status") or "").upper() == "RELEASING":
            return "laeuft"
    except Exception:
        pass
    return ""

_SEASON_GRACE_DAYS = 30

def _keep_until_handled(x):
    """DUB-Titel und Titel mit (geplanter) Synchro bleiben in der Season-Liste, bis du sie speicherst oder aussortierst."""
    return x.get("_lang") == "dub" or x.get("_as") in ("dubbed", "planned")

def _grace_text(item):
    """'noch N Tage', solange ein beendeter Titel in der Nachfrist steht."""
    gone = float(item.get("_gone") or 0)
    if not gone:
        return ""
    if _keep_until_handled(item):
        return "beendet"
    left = int(math.ceil(_SEASON_GRACE_DAYS - (time.time() - gone) / 86400.0))
    return "beendet, noch %d Tag%s" % (max(left, 0), "" if left == 1 else "e")

def _end_text(media):
    """Voraussichtliches Season-Ende (AniList-Daten): ab dann faellt der Titel aus 'Neue Season'."""
    try:
        eps = int(media.get("episodes") or 0)
        nxt = media.get("nextAiringEpisode") or {}
        fmt = (media.get("format") or "").upper()
        status = (media.get("status") or "").upper()
        if fmt == "MOVIE":
            return ""
        if eps and nxt.get("airingAt") and nxt.get("episode"):
            end = datetime.datetime.fromtimestamp(int(nxt["airingAt"])) + datetime.timedelta(
                weeks=max(0, eps - int(nxt["episode"])))
            return "bis ca. %s" % end.strftime("%d.%m.%y")
        sd = media.get("startDate") or {}
        if eps and status == "NOT_YET_RELEASED" and sd.get("year") and sd.get("month") and sd.get("day"):
            end = datetime.datetime(sd["year"], sd["month"], sd["day"]) + datetime.timedelta(weeks=max(0, eps - 1))
            return "bis ca. %s" % end.strftime("%d.%m.%y")
        if status == "RELEASING" and not eps:
            return "Ende offen"
    except Exception:
        pass
    return ""

def _entry_from_tmdb_id(tmdb_id, t_type, name, year=0):
    return {"type": t_type, "title": name, "_season_title": name, "year": year or 0,
            "ids": {"tmdb": tmdb_id}}

def _resolve_season_tmdb(anime_name, anilist_format, media=None):
    """Ordnet einen AniList-Titel einem TMDB-Eintrag zu. Lieber nichts als etwas Falsches.

    Gepruefte Kriterien: Animation, Herkunftsland/-sprache passend zu AniList, Titelaehnlichkeit
    (ohne Season-Zusaetze) und bei Erstseasons das Jahr. Manuelle Korrekturen haben Vorrang.
    """
    media = media or {}
    key = _season_key(media, anime_name) if media else "t:" + _norm_title(anime_name)
    ov = _load_json_file(_SEASON_OVERRIDES_PATH, {}).get(key)
    if ov and ov.get("tmdb"):
        return _entry_from_tmdb_id(ov["tmdb"], ov.get("type") or "show", anime_name)

    if len(anime_name.strip()) < 4:
        return None
    t_obj = media.get("title") or {}
    names = [n for n in [anime_name, t_obj.get("english"), t_obj.get("romaji"), t_obj.get("native")] +
             list(media.get("synonyms") or []) if n and len(n.strip()) >= 3]
    origin = (media.get("countryOfOrigin") or "").upper()
    allowed_c = {origin} if origin else {"JP", "CN", "KR", "TW"}
    allowed_l = {_COUNTRY_LANG.get(c) for c in allowed_c if _COUNTRY_LANG.get(c)} or {"ja", "zh", "ko"}

    rom = (t_obj.get("romaji") or "").strip()
    eng = (t_obj.get("english") or "").strip()
    queries = _search_variants([x for x in (anime_name, eng, rom) if x])
    nat = (t_obj.get("native") or "").strip()
    if len(nat) >= 3 and nat not in queries:
        queries.append(_SEASON_SUFFIX_RE.sub(" ", nat).strip() or nat)    # japanischer Originaltitel als letzte Suche
    seen, results = set(), []
    last_err, ok_q = None, 0
    for q in queries:
        try:
            # Englisch suchen: AniList-Titel sind englisch/romaji, TMDB liefert sonst deutsche Namen
            res = fetch_tmdb_json("search/multi?query=%s" % urllib.parse.quote(q), lang="en-US")
            ok_q += 1
        except Exception as err:
            last_err = err
            continue
        for r in (res.get("results") or []):
            k = (r.get("media_type"), r.get("id"))
            if r.get("media_type") in ("tv", "movie") and k not in seen:
                seen.add(k)
                results.append(r)

    if not ok_q and last_err:
        raise last_err      # Netzfehler: nicht als "nicht gefunden" werten (wird spaeter erneut versucht)
    sequel = _is_sequel(media)
    a_year = (media.get("startDate") or {}).get("year") or media.get("seasonYear")
    prefer_movie = (anilist_format or "").upper() in ("MOVIE", "OVA", "SPECIAL")
    best, best_score = None, 0.0
    dbg_best = None
    n_filtered_out = len(results)
    rank = -1
    for r in results:
        if 16 not in (r.get("genre_ids") or []):
            continue
        countries = set(r.get("origin_country") or [])
        lang = (r.get("original_language") or "").lower()
        if not ((countries & allowed_c) or lang in allowed_l):
            continue
        rank += 1
        score = _title_score(names, [r.get("name"), r.get("original_name"), r.get("title"), r.get("original_title")])
        dbg_best = dbg_best if (dbg_best and dbg_best[0] >= score) else (score, r.get("name") or r.get("title"))
        y0 = (r.get("first_air_date") or r.get("release_date") or "")[:4]
        year_ok = sequel or not (a_year and y0.isdigit()) or abs(int(y0) - int(a_year)) <= 1
        if rank == 0:
            score += 0.1      # TMDB sortiert nach Relevanz: der erste passende Anime-Treffer ist meist der richtige
            if year_ok and score < 0.62 and score >= 0.4:
                score = 0.62  # TMDB findet auch ueber Alternativtitel (z. B. Romaji -> englischer Name)
        y = (r.get("first_air_date") or r.get("release_date") or "")[:4]
        if a_year and y.isdigit() and not sequel:
            diff = abs(int(y) - int(a_year))
            score += 0.08 if diff <= 1 else (-0.2 if diff >= 3 else 0.0)
        if (r.get("media_type") == "movie") == prefer_movie:
            score += 0.04
        if score > best_score:
            best, best_score = r, score
    if not best or best_score < 0.62:
        if not results:
            _RESOLVE_DEBUG[anime_name] = "TMDB ohne Treffer"
        elif not dbg_best:
            _RESOLVE_DEBUG[anime_name] = "%d TMDB-Treffer, aber keiner Animation/%s" % (n_filtered_out, "/".join(sorted(allowed_c)))
        else:
            _RESOLVE_DEBUG[anime_name] = "bester Treffer '%s' nur %.2f" % (dbg_best[1], dbg_best[0])
        return None

    year_str = (best.get("first_air_date") or best.get("release_date") or "")[:4]
    return _entry_from_tmdb_id(best.get("id"), "movie" if best.get("media_type") == "movie" else "show",
                               anime_name, int(year_str) if year_str.isdigit() else 0)

def _fetch_anilist_season():
    """Holt aktuelle & kommende Season-Anime (bis zu 250 Titel) inkl. Start-/Folgen-Infos."""
    all_media = []
    for page_num in range(1, 6):
        query = """
        query {
          Page(page: %d, perPage: 50) {
            media(type: ANIME, status_in: [RELEASING, NOT_YET_RELEASED], sort: POPULARITY_DESC) {
              id
              idMal
              format
              status
              episodes
              season
              seasonYear
              countryOfOrigin
              startDate { year month day }
              nextAiringEpisode { airingAt episode }
              relations { edges { relationType } }
              title { english romaji native }
              coverImage { large }
              synonyms
              externalLinks { site }
            }
          }
        }
        """ % page_num
        try:
            payload = json.dumps({"query": query}).encode("utf-8")
            req = urllib.request.Request(
                "https://" + "graphql." + "anilist.co",
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            items = ((data.get("data") or {}).get("Page") or {}).get("media") or []
            all_media.extend(items)
            if len(items) < 50:
                break
        except Exception as err:
            log("AniList-Season-Abruf (Seite %d) fehlgeschlagen: %s" % (page_num, err))
    return all_media

def _current_season_idx():
    """Berechnet einen fortlaufenden Season-Zaehler (z. B. Winter 2027 = 2027*4 + 0)."""
    import datetime
    today = datetime.date.today()
    q = (today.month - 1) // 3  # 0=Winter, 1=Fruehjahr, 2=Sommer, 3=Herbst
    return today.year * 4 + q

def _media_season_idx(media):
    s_map = {"WINTER": 0, "SPRING": 1, "SUMMER": 2, "FALL": 3}
    yr = media.get("seasonYear")
    sn = (media.get("season") or "").upper()
    if yr and sn in s_map:
        return int(yr) * 4 + s_map[sn]
    return _current_season_idx()    

_SEASON_IGNORED_PATH = os.path.join(_PROFILE_DIR, "season_ignored.json")

def _load_season_ignored():
    try:
        if os.path.exists(_SEASON_IGNORED_PATH):
            with open(_SEASON_IGNORED_PATH, "r", encoding="utf-8") as f:
                return set(str(x) for x in json.load(f))
    except Exception:
        pass
    return set()

def _save_season_ignored(ignored_set):
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        with open(_SEASON_IGNORED_PATH, "w", encoding="utf-8") as f:
            json.dump(list(ignored_set), f)
    except Exception:
        pass

def _title_overlap(a, b):
    """Gleicher Titel, oder der kuerzere (mind. 5 Zeichen) steht als ganze Woerter im laengeren."""
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) < 5:
        return False
    return next(_find_mentions(long_, short), None) is not None

def _season_lang_for(cls, has_de_stream):
    """(sprache, sicherheit): 'ok' = in den News belegt, 'guess' = nur vermutet."""
    if cls == "dub":
        return "dub", "ok"
    if cls == "sub":
        return "sub", "ok"
    if has_de_stream:
        return "sub", "guess"
    return "other", "guess"

_ANISEARCH_CACHE_PATH = os.path.join(_PROFILE_DIR, "anisearch_cache.json")

_AS_NOTES = {
    "dubbed": "AniSearch: deutsche Synchro vorhanden",
    "planned": "AniSearch: deutsche Synchro geplant",
    "paused": "AniSearch: deutsche Synchro pausiert",
    "canceled": "AniSearch: deutsche Synchro abgebrochen",
    "none": "AniSearch: keine deutsche Synchro bekannt",
}

def _anime_on():
    """Hauptschalter 'Anime-Funktionen'. Aus = alles rund um Anime ruht (xStream-Start bleibt davon unberuehrt)."""
    try:
        return ADDON.getSettingBool("anime_features")
    except Exception:
        return True

def _anisearch_enabled():
    try:
        return _anime_on() and ADDON.getSettingBool("anisearch_enabled")
    except Exception:
        return True

def _user_agent():
    try:
        contact = (ADDON.getSettingString("anisearch_contact") or "").strip()
    except Exception:
        contact = ""
    return "RefractSync/%s (Kodi add-on%s)" % (ADDON.getAddonInfo("version"), "; " + contact if contact else "")

def _anisearch_client():
    from anisearch_dubs import AniSearch
    return AniSearch(_ANISEARCH_CACHE_PATH, _user_agent(), log=log)

_SUB_TITLES_PATH = os.path.join(_PROFILE_DIR, "sub_list_titles.json")
_DUB_TITLES_PATH = os.path.join(_PROFILE_DIR, "dub_list_titles.json")
_LIST_HINTS_PATH = os.path.join(_PROFILE_DIR, "list_dub_hints.json")
_ANIME_MAP_PATH = os.path.join(_PROFILE_DIR, "anime_map_cache.json")
_LIST_VIEW_MAX = 200

def _list_dubs_enabled():
    return _anisearch_enabled() and _setting_bool("anisearch_lists_enabled", True)

_TMDB_TVDB_PATH = os.path.join(_PROFILE_DIR, "tmdb_tvdb_cache.json")

def _part_group(kind, typ):
    """'main' = die Serie bzw. der Film selbst, 'movie' = Filme zur Serie, 'other' = OVA/Specials."""
    typ = (typ or "?").upper()
    if kind == "movie" or typ in ("TV", "ONA", "?", "UNKNOWN", ""):
        return "main"
    return "movie" if typ == "MOVIE" else "other"

def _dub_breakdown(kind, parts, client):
    """Aufschluesselung der Teile eines Eintrags: Status, Zaehlung je Gruppe, Text ('Serie 0 von 1 | Filme 2 von 2')."""
    groups = {"main": [0, 0, 0], "movie": [0, 0, 0], "other": [0, 0, 0]}          # [gesamt, deutsch, geplant]
    for aid, typ in parts.items():
        st = client.status_for_as(aid)
        if st is None:
            continue
        g = groups[_part_group(kind, typ)]
        g[0] += 1
        g[1] += 1 if st == "dubbed" else 0
        g[2] += 1 if st == "planned" else 0
    if groups["main"][1]:
        status = "dubbed"
    elif groups["main"][2]:
        status = "planned"
    elif groups["movie"][1] + groups["movie"][2] + groups["other"][1] + groups["other"][2]:
        status = "extras"
    else:
        status = None
    names = {"main": "Film" if kind == "movie" else "Serie", "movie": "Filme", "other": "OVA/Special"}
    bits = []
    for key in ("main", "movie", "other"):
        total, dub, plan = groups[key]
        if total:
            bits.append("%s %d von %d%s" % (names[key], dub, total, " (+%d geplant)" % plan if plan else ""))
    return {"status": status, "groups": groups, "detail": " | ".join(bits),
            "total": sum(g[0] for g in groups.values()), "dubbed": sum(g[1] for g in groups.values()),
            "planned": sum(g[2] for g in groups.values())}

def _resolve_tvdb_ids(tmdb_ids, budget):
    """TMDB-Serien-ID -> TVDB-ID (0 = keine). Dauerhaft gespeichert; pro Lauf nur 'budget' neue Abfragen."""
    cache = _load_json_file(_TMDB_TVDB_PATH, {})
    todo = [t for t in tmdb_ids if t not in cache][:max(0, budget)]
    if not todo:
        return cache, 0
    import urllib.error
    from concurrent.futures import ThreadPoolExecutor
    def one(tid):
        try:
            data = fetch_tmdb_json("tv/%s/external_ids" % tid, lang="en-US")
            return tid, int(data.get("tvdb_id") or 0)
        except urllib.error.HTTPError as err:
            return tid, (0 if err.code == 404 else None)
        except Exception as err:
            if "API-Key" in str(err):
                raise
            return tid, None
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for tid, tvdb in pool.map(one, todo):
            if tvdb is not None:
                cache[tid] = tvdb
                done += 1
    _save_json_file(_TMDB_TVDB_PATH, cache)
    return cache, done

def _check_list_dubs(force=False, budget=150, aw_left=None):
    """Stufe 2: Titel deiner GER-SUB-Liste, fuer die AniSearch inzwischen eine deutsche Synchro kennt.

    TMDB-ID (Serien: ueber die TVDB-ID von TMDB) -> MAL-/aniSearch-ID (Community-Liste) -> Synchro-Status.
    Nur Hinweis: nichts wird geaendert oder auf Listen gesetzt. Neu hinzugekommene Treffer landen im
    Aenderungsprotokoll und loesen eine Meldung aus. Ein Titel loest erst Meldungen aus, nachdem er in einem
    frueheren Lauf schon einmal geprueft wurde (keine Meldungsflut beim Einrichten).
    """
    if not _list_dubs_enabled():
        return
    titles = dict(_load_json_file(_SUB_TITLES_PATH, {}))
    for tid, w in extras.wait_titles(_PROFILE_DIR).items():
        titles.setdefault(tid, {"title": w.get("title"), "year": w.get("year"), "type": w.get("type"), "wait": True})
    if not titles:
        return
    client = _anisearch_client()
    if not client.refresh():
        log("AniSearch Listen: noch keine AniSearch-Daten, uebersprungen")
        return
    from anime_map import AnimeMap
    amap = AnimeMap(_ANIME_MAP_PATH, _user_agent(), log=log)
    if not amap.refresh(force=force):
        log("AniSearch Listen: keine TMDB-Zuordnung verfuegbar, uebersprungen")
        return
    raw = _load_json_file(_DUB_SUB_CACHE_PATH, {})
    dub_tmdb = {str(x[1]) for x in raw.get("dub", []) if len(x) == 2 and x[0] == "tmdb"}
    shows = [tid for tid, t in titles.items() if t.get("type") != "movie" and tid not in dub_tmdb
             and not amap.ids_for("show", tid)[0] and not amap.ids_for("show", tid)[1]]
    try:
        tvdb_cache, looked_up = _resolve_tvdb_ids(shows, budget)
    except Exception as err:
        log("AniSearch Listen: TVDB-IDs nicht abrufbar (%s)" % err)
        tvdb_cache, looked_up = _load_json_file(_TMDB_TVDB_PATH, {}), 0
    store = _load_json_file(_LIST_HINTS_PATH, {})
    old = store.get("hints") or {}
    ignored = set(store.get("ignored") or [])
    seen_prev = set(store.get("seen") or [])
    now = time.time()
    hints, mapped, pending, processed, new_events = {}, 0, 0, set(), []
    aw_budget = {"left": aw_left or (120 if force else 50)}
    aw_cache = _load_json_file(_AW_DUB_PATH, {}) if _aw_enabled() else {}
    def _prio(item):                                         # Serien mit teilweiser Synchro zuerst pruefen
        e = aw_cache.get(item[0]) or {}
        if item[0] in old:                                   # Titel mit bekanntem Treffer (AniSearch) zuerst
            return 0
        return 1 if 0 < e.get("dub", 0) < e.get("total", 0) else 2
    for tid, t in sorted(titles.items(), key=_prio):
        if tid in dub_tmdb:
            continue
        kind = "movie" if t.get("type") == "movie" else "show"
        tvdb = None
        mals, aids = amap.ids_for(kind, tid)
        if not mals and not aids and kind == "show":
            if tid not in tvdb_cache:
                pending += 1
                continue
            tvdb = tvdb_cache.get(tid) or None
            mals, aids = amap.ids_for("show", tid, tvdb)
        processed.add(tid)
        info, aw, aw_only = None, None, False
        if mals or aids:
            mapped += 1
            parts = {}                                       # aniSearch-ID -> Art des Teils
            for a in aids:
                parts.setdefault(int(a), amap.type_of(aid=a))
            for mal in mals:
                for a in client.as_ids_for_mal(mal):
                    parts.setdefault(int(a), amap.type_of(aid=a, mal=mal))
            info = _dub_breakdown(kind, parts, client)
        if kind == "show":
            aw = _aniworld_dub_status(tid, t, aw_budget, aw_cache)   # AniWorld: Zusatzquelle und Detail je Staffel
            if aw and not (info and info["status"] in ("dubbed", "planned")):
                aw_only = True
                info = {"status": "dubbed", "dubbed": 1, "planned": 0, "total": 1,
                        "detail": "%d von %d Folgen" % (aw["dub"], aw["total"])}
        status = info["status"] if info else None
        if not status:
            continue
        prev = old.get(tid) or {}
        hints[tid] = {"title": t.get("title"), "year": t.get("year"), "type": t.get("type"), "status": status,
                      "dubbed": info["dubbed"], "planned": info["planned"], "total": info["total"], "detail": info["detail"],
                      "first": prev.get("first") or now, "pushed": bool(prev.get("pushed"))}
        if t.get("wait"):
            hints[tid]["wait"] = True
        if aw:
            hints[tid].update({"aw_dub": aw["dub"], "aw_total": aw["total"], "aw_ts": aw["ts"],
                               "aw_interval": aw["interval"], "aw_seasons": aw.get("seasons")})
            if aw_only:
                hints[tid]["src"] = "AniWorld"
        if (status in ("dubbed", "planned") and tid in seen_prev and tid not in ignored and not t.get("wait")
                and (tid not in old or (prev.get("status") != "dubbed" and status == "dubbed"))):
            word = "vorhanden" if status == "dubbed" else "geplant"
            new_events.append({"ts": now, "key": "list:" + tid, "tmdb": tid, "title": t.get("title") or "?",
                               "kind": "liste", "short": "Synchro " + word,
                               "text": "%s: deutsche Synchro %s bei einem Titel deiner SUB-Liste (%s)" % ("AniWorld" if aw_only else "AniSearch", word, info["detail"])})
    for tid, h in old.items():              # Treffer noch nicht geprueft gebliebener Titel nicht verlieren
        if tid not in titles or tid in hints or tid in processed:
            continue
        hints[tid] = h
    if _aw_enabled():
        _aw_flush(aw_cache)
    _save_json_file(_LIST_HINTS_PATH, {"baseline": True, "ignored": sorted(ignored), "hints": hints, "ts": now,
                                       "seen": sorted(seen_prev | processed)})
    mdata = amap.cache.get("data") or {}
    log("AniSearch Listen: %d SUB-Titel, %d geprueft, %d davon mit Zuordnung, %d mit deutscher Synchro (davon %d nur geplant); "
        "TVDB-IDs: %d neu abgefragt, %d Serien noch offen; Zuordnungsliste: %d Serien, %d Filme, %d ueber TVDB (%s)"
        % (len(titles), len(processed), mapped, len(hints), sum(1 for h in hints.values() if h["status"] == "planned"),
           looked_up, pending, len(mdata.get("show") or {}), len(mdata.get("movie") or {}), len(mdata.get("tvdb") or {}),
           amap.cache.get("source") or "?"))
    if len(processed) >= 100 and mapped == 0:
        log("AniSearch Listen: Warnung - fuer keinen der geprueften Titel gibt es eine Zuordnung. Die Zuordnungsliste passt "
            "vermutlich nicht zu den TMDB-/TVDB-IDs; 'Season jetzt aktualisieren' laedt sie neu")
    if new_events:
        _append_changes(new_events, now)
        try:
            xbmcgui.Dialog().notification(
                "AniSearch", "SUB-Liste: Synchro bei " + _short_names([e["title"] for e in new_events]), time=8000)
        except Exception:
            pass

_AW_DUB_PATH = os.path.join(_PROFILE_DIR, "aniworld_dub_cache.json")
_AW_NEW = []          # neu erkannte deutsche Folgen (werden am Ende eines Laufs gemeldet)

def _aw_enabled():
    try:
        return bool(_anime_on() and ADDON.getSettingBool("aniworld_dub_check"))
    except Exception:
        return False

def _aw_interval(hist):
    """Tage zwischen zwei neuen deutschen Folgen (Mittelwert der Abstaende, 3-14 Tage, ohne Daten 7)."""
    gaps = sorted((b[0] - a[0]) / 86400.0 / (b[1] - a[1]) for a, b in zip(hist, hist[1:]) if b[1] > a[1])
    if not gaps:
        return 7.0
    return min(14.0, max(3.0, gaps[len(gaps) // 2]))

def _aw_next(e, airing, now):
    """Wann die Serie frueh genug wieder geprueft werden soll (Rechnung statt staendig nachsehen)."""
    day = 86400.0
    dub, total = e.get("dub", 0), e.get("total", 0)
    if not total:
        return now + 30 * day                       # nichts gefunden / nicht auf AniWorld
    if dub >= total:
        return now + 90 * day                       # komplett deutsch: nur noch auf neue Staffeln achten
    if dub == 0:
        return now + (7 if airing else 30) * day    # Dub fehlt noch: laufende Season woechentlich, sonst monatlich
    interval = _aw_interval(e.get("hist") or [])
    last_change = (e.get("hist") or [[e.get("ts", now), dub]])[-1][0]
    if now - last_change > 4 * interval * day:
        return now + 14 * day                       # seit Wochen nichts Neues: Pause bei der Synchro
    remaining = total - dub
    if airing:
        return now + interval * day                 # laufend: so oft wie neue Folgen erwartet werden
    return now + min(remaining * interval, 30) * day  # sonst: erst wieder, wenn es voraussichtlich weitergeht

def _aw_estimate(h):
    """Geschaetzter aktueller Stand (nur Anzeige): letzter Stand plus erwartete Folgen seit dem Abruf."""
    dub, total, ts = h.get("aw_dub") or 0, h.get("aw_total") or 0, h.get("aw_ts")
    if not (0 < dub < total and ts):
        return None
    est = min(total, dub + int((time.time() - ts) / 86400.0 / (h.get("aw_interval") or 7.0)))
    return est if est > dub else None

def _base_title(title):
    """Titel ohne Staffel-/Teil-Zusatz ('DAN DA DAN Season 3' -> 'DAN DA DAN'), damit AniWorld die Serie findet."""
    t = (title or "").strip()
    t = _re.sub(r"\s*[:\-]?\s*\b(?:\d+(?:st|nd|rd|th)\s+season|season\s*\d+|final\s+season|part\s*\d+|cour\s*\d+|staffel\s*\d+)\b.*$", "", t, flags=_re.I)
    t = _re.sub(r"\s+(?:II|III|IV|V|VI|VII|VIII|IX|X)$", "", t)
    t = _re.sub(r"\s+[2-9]$", "", t)
    return t.strip() or (title or "")

_AW_FAILED = [""]      # Serie, an der ein Lauf abgebrochen ist

def _aw_refresh(cache, tid, title, budget, airing=False, year=None):
    """Eintrag zu einer Serie (aus dem Speicher, solange er nicht faellig ist); None bei Fehler."""
    now = time.time()
    e = cache.get(tid)
    cur = e if (e and e.get("v") == 3) else None                  # aeltere Eintraege ohne Jahrespruefung neu pruefen
    # "nichts gefunden" von vor 1.1.83 kann nur an einer Bremse (429) gelegen haben: einmal neu pruefen
    if cur and now < cur.get("next", 0) and not (cur.get("total") == 0 and not cur.get("slug") and cur.get("nm") != 2):
        return cur
    if budget["left"] <= 0:
        return cur
    if _aw_blocked():
        budget["left"] = 0
        return cur
    hook = _AW_HOOK[0]
    if hook and hook(title):
        budget["left"] = 0
        return cur
    if _AW_DEADLINE[0] and time.time() > _AW_DEADLINE[0]:
        budget["left"] = 0
        log("AniWorld: Zeitlimit dieses Laufs erreicht, Rest beim naechsten Abgleich")
        return cur
    budget["left"] -= 1
    if xbmc.Monitor().waitForAbort(1.5):            # Abstand zwischen Serien, bricht bei Kodi-Ende sofort ab
        budget["left"] = 0
        return cur
    saved = _load_slugs().get(str(tid))
    slug = (saved[0] if isinstance(saved, list) and saved else saved) or (cur or {}).get("slug") or ""
    if not slug:
        names = [_base_title(title), title or ""]
        try:                                                    # TMDB-Name (englisch/Original) trifft AniWorld oft besser
            en = fetch_tmdb_json("tv/%s" % tid, lang="en-US")
            names += [en.get("name"), en.get("original_name")]
        except Exception:
            pass
        found = _aniworld_lookup([n for i, n in enumerate(names) if n and n not in names[:i]], year)
        slug = found[0] if found and _ANIWORLD_SURE else ""
        if not slug and (_aw_blocked() or _ANIWORLD_OFFLINE):     # abgewiesen/offline ist nicht "nicht vorhanden"
            budget["left"] = 0
            return cur
    entry = {"v": 3, "nm": 2, "ts": now, "dub": 0, "total": 0, "slug": slug, "hist": list((e or {}).get("hist") or [])}
    if slug:
        got = _structure_cache(slug, 2 * 86400)
        state = None
        if got:
            ep_cache = _load_eplang()
            known = (cur or {}).get("seasons") if (cur or {}).get("slug") == slug else None
            n_before = len(ep_cache)
            films = len((got[1] or {}).get(0) or {})
            eps = {sn: sorted(e for e in ((got[1] or {}).get(sn) or {}) if e >= 1) for sn in got[0]}
            eps = {sn: v for sn, v in eps.items() if v}
            counts = {sn: (len(eps[sn]) if sn in eps else n) for sn, n in got[0].items()}
            state = _dub_seasons(slug, counts, known, ep_cache, films=films, eps=eps)
            if len(ep_cache) != n_before:
                _save_eplang(ep_cache)
        if not got and _AW_LAST_CODE[0] in (404, 410):
            state = (0, 0, {})                       # Serienseite fehlt: nur diese Serie ueberspringen
        elif not got or state is None:               # Fehler/Sperre: nichts merken, Lauf beenden
            log("AniWorld: Abbruch bei '%s' (%s), letzter HTTP-Code: %s, %s" % (
                slug, title, _AW_LAST_CODE[0], "Serienseite nicht lesbar" if not got else "Staffeln nicht lesbar"))
            _AW_FAILED[0] = slug
            budget["left"] = 0
            return cur
        entry["dub"], entry["total"], entry["seasons"] = state
    prev = e.get("dub") if (e and e.get("total")) else None
    if entry["total"] and (not entry["hist"] or entry["hist"][-1][1] != entry["dub"]):
        entry["hist"] = (entry["hist"] + [[now, entry["dub"]]])[-12:]
    if prev is not None and entry["dub"] > prev:
        _AW_NEW.append({"ts": now, "key": "awep:" + tid + ":%d" % entry["dub"], "tmdb": tid, "title": title or "?",
                        "kind": "dubfolge", "short": "neue Dub-Folge",
                        "text": "AniWorld: jetzt %d von %d Folgen auf Deutsch (vorher %d)%s" % (
                            entry["dub"], entry["total"], prev,
                            (" - " + _aw_summary(entry.get("seasons"))) if entry.get("seasons") else "")})
    entry["interval"] = _aw_interval(entry["hist"])
    entry["next"] = _aw_next(entry, airing, now)
    if any(len(v) > 2 and not v[2] for v in (entry.get("seasons") or {}).values()):
        entry["next"] = min(entry["next"], now + 3600)    # Staffeln noch offen: beim naechsten Abgleich weitermachen
    cache[tid] = entry
    _AW_MEMO.pop("d", None)
    _AW_HOOK_COUNT[0] += 1
    if _AW_HOOK_COUNT[0] % 8 == 0:                  # Zwischenstand sichern (Kodi beenden/abstuerzen mitten im Lauf)
        _save_merged(_AW_DUB_PATH, cache)
    return entry

def _notify_dub(text):
    try:
        if ADDON.getSettingBool("notify_dub"):
            xbmcgui.Dialog().notification("AniWorld", text, time=8000)
    except Exception:
        pass

def _aw_flush(cache, notify=True):
    _save_merged(_AW_DUB_PATH, cache)
    _AW_MEMO.pop("d", None)
    if _AW_NEW:
        events = list(_AW_NEW)
        del _AW_NEW[:]
        _append_changes(events, time.time())
        if notify:
            _notify_dub("Neue Dub-Folgen: " + _short_names([e["title"] for e in events]))

def _aniworld_dub_status(tid, t, budget, cache=None):
    """{'dub','total','ts','interval'} wenn AniWorld bei dieser Serie deutsche Folgen hat, sonst None."""
    if not _aw_enabled() or t.get("type") not in (None, "show", "tv"):
        return None
    own = cache is None
    if own:
        cache = _load_json_file(_AW_DUB_PATH, {})
    e = _aw_refresh(cache, tid, t.get("title"), budget, year=t.get("year"))
    if own:
        _aw_flush(cache)
    if not e or not e.get("dub"):
        return None
    return {"dub": e["dub"], "total": e["total"], "ts": e.get("ts"), "interval": e.get("interval") or 7.0,
            "seasons": e.get("seasons")}

_ROMAN = {"II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10}

def _season_no_from_title(title):
    """Staffelnummer aus dem Titel ('Season 3', '2nd Season', 'III', 'Titel 4'); None, wenn keine zu erkennen ist."""
    t = (title or "").strip()
    m = (_re.search(r"\bseason\s*(\d+)\b", t, _re.I) or _re.search(r"\b(\d+)(?:st|nd|rd|th)\s+season\b", t, _re.I)
         or _re.search(r"\bstaffel\s*(\d+)\b", t, _re.I))
    if m:
        return int(m.group(1))
    m = _re.search(r"\s(II|III|IV|V|VI|VII|VIII|IX|X)(?:\s|$|:|\b)", t)
    if m:
        return _ROMAN[m.group(1)]
    m = _re.search(r"\s(\d)$", t)
    if m and int(m.group(1)) >= 2:
        return int(m.group(1))
    return None

def _aw_season_has_dub(e, x):
    """Hat die Staffel dieses Season-Eintrags schon deutsche Folgen? Die Nummer kommt aus dem Titel
    ('Season 3', 'II' ...). Ohne Nummer: gibt es nur eine AniWorld-Staffel, gilt sie; sonst die neueste.
    Kennt AniWorld die Staffel noch nicht, bleibt der Eintrag unveraendert."""
    seasons = {k: v for k, v in (e.get("seasons") or {}).items() if k != "0"}
    if not seasons or not e.get("dub"):
        return False
    nums = sorted(int(k) for k in seasons)
    want = _season_no_from_title(x.get("_season_title") or x.get("title"))
    if want is None:
        want = nums[-1]
    if str(want) not in seasons:
        return False
    return seasons[str(want)][0] > 0

def _aniworld_track_season(budget=12, entries=None):
    """Season-Eintraege (mit TMDB-ID): AniWorld als Dub-Quelle. Neue deutsche Folgen melden,
    und Titel mit mindestens einer deutschen Folge als DUB markieren."""
    if not _aw_enabled():
        return
    cache = _load_json_file(_AW_DUB_PATH, {})
    bud = {"left": budget}
    n = 0
    own = entries is None
    saved = _load_local_saved() if own else entries
    changed, events = False, []
    now = time.time()
    for x in saved:
        tid = str((x.get("ids") or {}).get("tmdb") or "")
        if "_s_idx" not in x or not tid or x.get("type") not in (None, "show", "tv"):
            continue
        sm = _re.search(r"Start\s+(\d{1,2})/(\d{4})", x.get("_air") or "")
        if sm:                                          # kommt erst in 2+ Monaten: bei AniWorld noch nicht da, nichts abfragen
            lt = time.localtime()
            if (int(sm.group(2)) * 12 + int(sm.group(1))) > (lt.tm_year * 12 + lt.tm_mon + 1):
                continue
        n += 1
        title = x.get("_season_title") or x.get("title")
        e = _aw_refresh(cache, tid, title, bud, airing=True, year=x.get("year"))
        log("AniWorld Season-Titel '%s' (erkannte Staffel %s): %s" % (title, _season_no_from_title(title) or "-", (
            "%s von %s Folgen, %s" % (e.get("dub"), e.get("total"), _aw_summary(e.get("seasons")) or "ohne Staffelangabe")
            if e and e.get("total") else "nichts gefunden/geprueft")))
        if e and _aw_season_has_dub(e, x) and x.get("_lang") != "dub" and not x.get("_manual") \
                and (x.get("_why") or {}).get("src") not in ("manual", "liste"):
            x["_lang"], x["_conf"] = "dub", "ok"
            x["_why"] = {"src": "aniworld", "dub": e["dub"], "total": e.get("total") or 0}
            changed = True
            log("DUB durch AniWorld: '%s' (%d von %d Folgen deutsch)" % (title, e["dub"], e.get("total") or 0))
            events.append({"ts": now, "key": "awdub:" + tid, "tmdb": tid, "title": title or "?", "kind": "dub",
                           "short": "DUB auf AniWorld",
                           "text": "AniWorld: %d von %d Folgen auf Deutsch (%s)" % (e["dub"], e.get("total") or 0, _aw_summary(e.get("seasons")))})
        if bud["left"] <= 0 or xbmc.Monitor().abortRequested():
            break
    if changed and own:
        _save_local_saved(saved)
        _append_changes(events, now)
    if events:
        _notify_dub("Jetzt auf Deutsch: " + _short_names([ev["title"] for ev in events]))
    _aw_flush(cache)
    log("AniWorld-Dub-Folgen: %d Season-Titel geprueft/geplant, %d Abrufe uebrig" % (n, bud["left"]))

def _aniworld_track_dublist(budget=12):
    """Titel deiner GER-DUB-Liste: Dub-Stand je Staffel von AniWorld (komplett/teilweise), selten neu geprueft."""
    if not _aw_enabled():
        return
    titles = _load_json_file(_DUB_TITLES_PATH, {})
    if not titles:
        return
    cache = _load_json_file(_AW_DUB_PATH, {})
    bud = {"left": budget}
    n = 0
    for tid, t in titles.items():
        if t.get("type") == "movie":
            continue
        n += 1
        _aw_refresh(cache, tid, t.get("title"), bud, airing=False, year=t.get("year"))
        if bud["left"] <= 0:
            break
    _aw_flush(cache)
    log("AniWorld-DUB-Liste: %d Titel geprueft/geplant, %d Abrufe uebrig" % (n, bud["left"]))

def _list_hint_rows():
    store = _load_json_file(_LIST_HINTS_PATH, {})
    ignored = set(store.get("ignored") or [])
    rows = [(tid, h) for tid, h in (store.get("hints") or {}).items()
            if tid not in ignored and not h.get("pushed") and not h.get("wait")]
    order = {"dubbed": 0, "planned": 1, "extras": 2}
    def partial(h):
        return 0 if 0 < (h.get("aw_dub") or 0) < (h.get("aw_total") or 0) else 1     # laufende Dubs zuerst
    rows.sort(key=lambda r: (order.get(r[1].get("status"), 3), partial(r[1]), (r[1].get("title") or "").lower()))
    return rows

def _list_hint_item(tid, h):
    """Baut einen Eintrag fuer add_title aus einem Treffer der SUB-Liste."""
    detail = h.get("detail") or ""
    est = _aw_estimate(h) if h.get("src") == "AniWorld" else None
    if est:
        detail += ", geschaetzt jetzt ~%d" % est
    if not detail and h.get("total", 1) > 1:
        detail = "%d von %d Teilen" % (h.get("dubbed") or h.get("planned") or 0, h["total"])
    status = h.get("status")
    if status == "extras":
        text = "AniSearch: nur Filme/OVA/Specials haben eine deutsche Synchro, die Serie selbst nicht"
    else:
        text = "%s: deutsche Synchro %s" % (h.get("src") or "AniSearch", "vorhanden" if status == "dubbed" else "geplant")
    aw_sum = _aw_summary(h.get("aw_seasons")) if h.get("aw_dub") else ""
    if aw_sum and h.get("src") != "AniWorld":
        text += " | AniWorld: " + aw_sum
    elif aw_sum:
        text += " | " + aw_sum
    item = {"type": h.get("type") or "show", "title": h.get("title") or "?", "ids": {"tmdb": tid},
            "_lang": "other", "_as": status, "_list_hint": True,
            "_event_text": "%s%s - steht auf deiner SUB-Liste" % (text, " (" + detail + ")" if detail else "")}
    if h.get("year"):
        item["year"] = h["year"]
    if h.get("aw_dub"):                         # AniWorld hat mindestens eine deutsche Folge: bestaetigt
        item["_lang"], item["_conf"] = "dub", "ok"
    return item

def _as_hint(item):
    """AniSearch-Hinweis fuer die Anzeige: 'dubbed' | 'planned' | None.

    Nie bei bestaetigtem DUB/SUB, nie bei von dir bestaetigten Titeln und nie nach 'Kein DUB'.
    """
    status = item.get("_as")
    if not status or item.get("_as_no") or item.get("_manual"):
        return None
    lang, conf = item.get("_lang") or "other", item.get("_conf")
    if lang == "dub" or (lang == "sub" and conf != "guess"):
        return None
    if status == "dubbed":
        return "dubbed"
    if status == "planned" and lang == "other":
        return "planned"
    if status == "extras" and lang == "other":
        return "extras"
    return None

def _as_note(item):
    if item.get("_as_no"):
        return ""
    return _AS_NOTES.get(item.get("_as") or "", "")

def _season_order(item, order_map):
    """Sortierung der Season-Liste: [DUB] oben, direkt danach [DUB?], dann [SUB], dann [OFFEN]."""
    if _as_hint(item) == "dubbed":
        return 0.5
    return order_map.get(item.get("_lang") or "other", 2)

def _short_names(names, limit=3):
    text = ", ".join(names[:limit])
    return text + (" (+%d)" % (len(names) - limit) if len(names) > limit else "")

def _apply_anisearch(saved, media_by_id):
    """Haengt AniSearch-Hinweise (_as) an die Season-Eintraege.

    Aendert nie _lang/_conf: das bleibt News, deinen Listen und deiner Bestaetigung vorbehalten.
    Faellt AniSearch aus, bleibt alles wie zuvor.
    """
    if not _anisearch_enabled():
        return
    try:
        client = _anisearch_client()
        if not client.refresh():
            log("AniSearch: noch keine Daten vorhanden, Hinweise bleiben unveraendert")
            return
    except Exception as err:
        log("AniSearch: uebersprungen (%s)" % err)
        return
    total = with_mal = mapped = dubbed = planned = 0
    fresh = []
    for x in saved:
        if "_s_idx" not in x:
            continue
        total += 1
        media = media_by_id.get(str(x.get("_al_id") or ""))
        if media and media.get("idMal"):
            x["_mal_id"] = media["idMal"]
        mal = x.get("_mal_id")
        if not mal:
            continue
        with_mal += 1
        status = client.status_for_mal(mal)
        if status is None:
            x.pop("_as", None)
            continue
        mapped += 1
        previous = x.get("_as")
        x["_as"] = status
        if status == "dubbed":
            dubbed += 1
        elif status == "planned":
            planned += 1
        if (x.get("_as_seen") and previous != status and status in ("dubbed", "planned")
                and not x.get("_as_no") and not x.get("_manual") and x.get("_lang") != "dub"):
            fresh.append((status, x.get("_season_title") or x.get("title") or "?"))
        x["_as_seen"] = True
    log("AniSearch: %d Season-Titel, %d mit MAL-ID, %d bei AniSearch zugeordnet, "
        "deutsche Synchro: %d, geplant: %d" % (total, with_mal, mapped, dubbed, planned))
    if fresh:
        parts = []
        now_dub = [n for st, n in fresh if st == "dubbed"]
        soon = [n for st, n in fresh if st == "planned"]
        if now_dub:
            parts.append("Synchro: " + _short_names(now_dub))
        if soon:
            parts.append("geplant: " + _short_names(soon))
        try:
            xbmcgui.Dialog().notification("AniSearch", " | ".join(parts), time=8000)
        except Exception:
            pass

_A2Y_BASE = "https://www.anime2you.de"
_A2Y_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_A2Y_SEARCH_CACHE_PATH = os.path.join(_PROFILE_DIR, "a2y_search_cache.json")
_A2Y_NEWS_CACHE_PATH = os.path.join(_PROFILE_DIR, "dub_news_cache.json")   # dieselbe Datei wie der News-Abruf
_A2Y_SEARCH_TTL = 14 * 86400      # dieselbe Suche fruehestens nach 14 Tagen wiederholen
_A2Y_MAX_ARTICLES = 6             # pro Titel hoechstens so viele Artikel laden

def _a2y_enabled():
    try:
        return _anime_on() and ADDON.getSettingBool("a2y_search_enabled")
    except Exception:
        return True

def _http_get_text(url, timeout=10):
    req = urllib.request.Request(url, headers=_A2Y_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")

def _slug_norm(text):
    import re
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", (text or "").lower().replace("'", ""))).strip()

def _media_check_names(media):
    """Alle Namen eines AniList-Titels, wie der Season-Abgleich sie fuer die News-Suche nutzt."""
    titles_obj = media.get("title") or {}
    eng_t = (titles_obj.get("english") or "").strip()
    rom_t = (titles_obj.get("romaji") or "").strip()
    syns = [x.strip() for x in (media.get("synonyms") or []) if x and len(x.strip()) >= 4]
    return [n for n in (_norm_title(x) for x in [eng_t, rom_t] + syns if x) if len(n) >= 4]

def _a2y_slug_matches(link, names):
    """Nur Artikel laden, in deren Adresse der Titel als ganze Wortfolge steht (filtert Zufallstreffer)."""
    import re
    m = re.search(r"/news/\d+/([^/?#]+)", link)
    if not m:
        return False
    slug = " " + _slug_norm(m.group(1)) + " "
    for n in names:
        sn = _slug_norm(n)
        if len(sn) >= 4 and (" " + sn + " ") in slug:
            return True
    return False

_A2Y_CACHE_V = "v3|"     # erhoehen, wenn sich Suche/Erkennung aendert: alte (leere) Treffer werden dann verworfen

def _a2y_ckey(query):
    return _A2Y_CACHE_V + _norm_title(query)

def _a2y_clean_query(query):
    """Apostrophe/Anfuehrungszeichen raus: die Suchseite findet 'Devils Crest' besser als "Devils' Crest"."""
    import re
    q = query
    for ch in "\u2018\u2019\u02bc\u00b4\u2032`'\"\u201c\u201d\u00bb\u00ab":
        q = q.replace(ch, "")
    return re.sub(r"\s+", " ", q).strip()

def _a2y_search_links(query):
    import re
    q = _a2y_clean_query(query)
    q = re.sub(r"\s*\((?:19|20)\d\d\)\s*$", "", q)                 # "(2026)" steht in keiner Artikel-Ueberschrift
    head = re.split(r"\s*:\s*|\s+-\s+", q)[0]
    if head != q and len(head) >= 10:
        q = head                                                       # Untertitel weglassen
    # ohne "Synchro": die Suche liefert sonst Synchro-Sammelartikel statt der Artikel zum Titel
    text = _http_get_text(_A2Y_BASE + "/?s=" + urllib.parse.quote_plus(q))
    links = []
    for m in re.finditer(r'href="(https://www\.anime2you\.de/news/\d+/[^"]+)"', text):
        lnk = m.group(1).split("#")[0]
        if lnk not in links:
            links.append(lnk)
    return links

def _a2y_fetch_article(link):
    import html
    import re
    art_html = _http_get_text(link, timeout=8)
    m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", art_html, re.S | re.I)
    headline = html.unescape(re.sub(r"<[^>]+>", "", m_h1.group(1))).strip() if m_h1 else ""
    if not headline:
        return None
    return {"h": headline, "d": _news_pub_date(art_html, ""), "b": _news_body_text(_news_entry_html(art_html)),
            "ts": time.time(), "v": _NEWS_VERSION}

def _a2y_confirm_dubs(saved, media_by_id, max_titles):
    """Sucht fuer [DUB?]-Titel gezielt auf Anime2You nach Synchro-News und bestaetigt sie damit.

    Der normale News-Abruf sieht nur die neuesten Seiten; wer lange nicht in Kodi war, hat Luecken.
    Die Suche holt zu jedem Titel, den AniSearch als synchronisiert meldet, die passenden Artikel nach
    und gibt sie durch dieselbe Pruefung wie alle News (Titel und Synchro-Hinweis im selben Satz).
    Bestaetigt wird nur so; findet sich nichts, bleibt es bei [DUB?]. Aenderungen: nur [DUB?] -> [DUB].
    """
    if not _a2y_enabled() or max_titles <= 0:
        return 0
    cands = []
    for x in saved:
        if "_s_idx" not in x or x.get("_as") != "dubbed" or x.get("_as_no") or x.get("_manual"):
            continue
        if x.get("_lang") == "dub" and x.get("_conf") == "ok":
            continue
        media = media_by_id.get(str(x.get("_al_id") or "")) or {}
        names = _media_check_names(media) if media else []
        for t in [x.get("_season_title"), x.get("title")] + list(x.get("_names") or []):   # alle bekannten Namen
            base = _norm_title(t or "")
            if len(base) >= 4 and base not in names:
                names.append(base)
        names = _name_variants(names)
        if not names:
            continue
        tobj = media.get("title") or {}
        queries = []
        for q in ((tobj.get("romaji") or "").strip(), (tobj.get("english") or "").strip(),
                  (x.get("_season_title") or "").strip(), (x.get("title") or "").strip()):
            if q and _norm_title(q) not in [_norm_title(e) for e in queries]:
                queries.append(q)
        cands.append({"entry": x, "names": names, "queries": queries[:3]})
    if not cands:
        return 0

    search_cache = _load_json_file(_A2Y_SEARCH_CACHE_PATH, {})
    now = time.time()

    def last_search(c):
        return min((search_cache.get(_a2y_ckey(q), {}).get("ts", 0) for q in c["queries"]), default=0)

    due = [c for c in cands if any(now - search_cache.get(_a2y_ckey(q), {}).get("ts", 0) >= _A2Y_SEARCH_TTL
                                   for q in c["queries"])]
    due.sort(key=last_search)
    news = _load_json_file(_A2Y_NEWS_CACHE_PATH, {})
    searched = added = fails = 0
    for c in due:
        if searched >= max_titles or fails >= 2:
            break
        searched += 1
        found = []
        for q in c["queries"]:
            key = _a2y_ckey(q)
            cached = search_cache.get(key)
            if cached and now - cached.get("ts", 0) < _A2Y_SEARCH_TTL:
                links = cached.get("links", [])
            else:
                try:
                    links = _a2y_search_links(q)
                except Exception as err:
                    fails += 1
                    log("Anime2You-Suche '%s' fehlgeschlagen: %s" % (q, err))
                    break
                search_cache[key] = {"ts": now, "links": links}
                time.sleep(0.7)
            found += [l for l in links if l not in found and _a2y_slug_matches(l, c["names"])]
            log("Anime2You-Suche '%s': %d Links, %d mit passendem Titel in der Adresse" % (q, len(links), len(found)))
            # alle Namen durchsuchen (AniList kann "Demons'", TMDB/Anime2You "Devils'" nennen)
        for link in found[:_A2Y_MAX_ARTICLES]:
            if link in news:
                continue
            try:
                art = _a2y_fetch_article(link)
            except Exception as err:
                log("Anime2You-Artikel nicht ladbar (%s): %s" % (link, err))
                continue
            if art:
                news[link] = art
                added += 1
            time.sleep(0.5)
    _save_json_file(_A2Y_SEARCH_CACHE_PATH, search_cache)
    if added:
        _save_json_file(_A2Y_NEWS_CACHE_PATH, news)

    corpus = _build_news_corpus(news)
    confirmed = []
    for c in cands:
        cls_a, why_a = _classify_in_news_why(corpus, c["names"])
        if cls_a == "dub":
            x = c["entry"]
            x["_lang"], x["_conf"], x["_via"] = "dub", "ok", "a2y"
            if why_a:
                x["_why"] = dict(why_a, src="a2y")
                _why_log(x, x["_why"])
            confirmed.append(x.get("_season_title") or x.get("title") or "?")
    log("Anime2You-Suche: %d Titel gesucht, %d neue Artikel, %d als DUB bestaetigt, %d noch offen"
        % (searched, added, len(confirmed), len(cands) - len(confirmed)))
    # Pro offenem [DUB?]-Titel: warum? (hilft bei der Fehlersuche, steht komplett im Log)
    for c in cands:
        x = c["entry"]
        if x.get("_lang") == "dub" and x.get("_conf") == "ok":
            continue
        links = []
        last = 0
        for q in c["queries"]:
            ent = search_cache.get(_a2y_ckey(q)) or {}
            last = max(last, ent.get("ts", 0))
            links += [l for l in ent.get("links", []) if l not in links and _a2y_slug_matches(l, c["names"])]
        age = "noch nie" if not last else "vor %d Tag(en)" % int((now - last) // 86400)
        snip = ""
        for l in links:
            a = news.get(l)
            if not a:
                continue
            txt = _ctx_norm((a.get("h") or "") + "\n" + (a.get("b") or ""))
            pos = min([txt.find(n) for n in c["names"] if n and txt.find(n) >= 0] or [-1])
            if pos >= 0:
                snip = " | Textstelle: ..." + txt[max(0, pos - 80):pos + 260].replace("\n", " / ") + "..."
                break
        log("DUB? offen: '%s' | Namen: %s | gesucht: %s | Artikel mit Titel in Adresse: %d (davon geladen: %d) | Ergebnis: %s"
            % (x.get("_season_title") or x.get("title"), ", ".join(c["names"][:6]), age, len(links),
               sum(1 for l in links if l in news),
               "kein passender Artikel gefunden" if not links else
               ("Artikel nicht geladen" if not any(l in news for l in links) else
                "Artikel da, aber Synchro nicht beim Titel erkannt")) + snip)
    if confirmed:
        try:
            xbmcgui.Dialog().notification("Anime2You", "Synchro bestaetigt: " + _short_names(confirmed), time=8000)
        except Exception:
            pass
    return len(confirmed)

_CHANGES_PATH = os.path.join(_PROFILE_DIR, "season_changes.json")
_CHANGES_KEEP_DAYS = 120
_CHANGES_MAX = 300

def _load_changes():
    data = _load_json_file(_CHANGES_PATH, {})
    return data if isinstance(data, dict) else {}

def _save_changes(data):
    _save_json_file(_CHANGES_PATH, data)

def _unread_changes():
    data = _load_changes()
    last = float(data.get("last_seen") or 0)
    return sum(1 for e in data.get("events") or [] if float(e.get("ts") or 0) > last)

def _age_text(ts):
    days = int((time.time() - float(ts or 0)) // 86400)
    if days <= 0:
        return "heute"
    if days == 1:
        return "gestern"
    return "vor %d Tagen" % days

def _season_snapshot(saved):
    """Merkt sich vor dem Abgleich den Stand jedes Season-Titels, um danach Aenderungen zu erkennen."""
    snap = {}
    for x in saved:
        if "_s_idx" in x:
            snap[str(_season_key(x))] = {"lang": x.get("_lang"), "conf": x.get("_conf"), "as": x.get("_as")}
    return snap

def _record_season_changes(before, saved):
    """Schreibt Aenderungen seit dem letzten Abgleich ins Protokoll (Ansicht 'Neu seit letztem Besuch').

    Erfasst: Titel wird DUB (auch SUB -> DUB), AniSearch meldet Synchro vorhanden/geplant, neue Staffel
    oder neuer Titel, den du schon hast. Von dir selbst gesetzte Markierungen zaehlen nicht.
    """
    try:
        now = time.time()
        found = []
        for x in saved:
            if "_s_idx" not in x:
                continue
            key = str(_season_key(x))
            title = x.get("_season_title") or x.get("title") or "?"

            def add(kind, short, text, x=x, key=key, title=title):
                found.append({"ts": now, "key": key, "tmdb": str((x.get("ids") or {}).get("tmdb") or ""),
                              "title": title, "kind": kind, "short": short, "text": text})

            old = before.get(key)
            if old is None:
                if not before:          # erster Abgleich: nicht alles als neu melden
                    continue
                if x.get("_owned") and x.get("_sequel"):
                    add("staffel", "neue Staffel", "Neue Staffel/Fortsetzung eines Titels, den du schon hast")
                elif x.get("_owned"):
                    add("neu", "neu in der Season", "Neu in der Season, du hast den Titel schon")
                elif x.get("_sequel"):
                    add("staffel", "neue Staffel", "Neue Staffel/Fortsetzung")
                continue
            if x.get("_manual"):
                continue
            now_dub = x.get("_lang") == "dub" and x.get("_conf") == "ok"
            was_dub = old.get("lang") == "dub" and old.get("conf") == "ok"
            if now_dub and not was_dub:
                text = "Jetzt DUB" + (" (vorher SUB)" if old.get("lang") == "sub" else "")
                if _why_short(x):
                    text += ", " + _why_short(x)
                elif x.get("_via") == "a2y":
                    text += ", durch Anime2You-News belegt"
                add("dub", "jetzt DUB", text)
            elif was_dub and not now_dub:
                add("undub", "DUB zurueckgenommen", "DUB zurueckgenommen: nur durch einen zu allgemeinen Kurznamen belegt")
            elif (x.get("_as") in ("dubbed", "planned") and old.get("as") is not None
                  and old.get("as") != x.get("_as") and not x.get("_as_no")):
                if x["_as"] == "dubbed":
                    add("as", "Synchro vorhanden", "AniSearch: deutsche Synchro vorhanden")
                else:
                    add("as", "Synchro geplant", "AniSearch: deutsche Synchro geplant")
        _append_changes(found, now)
    except Exception as err:
        log("Aenderungsprotokoll uebersprungen: %s" % err)

def _append_changes(found, now):
    if not found:
        return
    data = _load_changes()
    events = data.get("events") or []
    recent = {(e.get("key"), e.get("kind")) for e in events if now - float(e.get("ts") or 0) < 12 * 3600}
    events += [e for e in found if (e["key"], e["kind"]) not in recent]
    cutoff = now - _CHANGES_KEEP_DAYS * 86400
    data["events"] = [e for e in events if float(e.get("ts") or 0) >= cutoff][-_CHANGES_MAX:]
    _save_changes(data)
    log("Aenderungsprotokoll: %d neue Eintraege" % len(found))

def _entry_names(x):
    names = []
    for t in [x.get("_season_title"), x.get("title")] + list(x.get("_names") or []):
        n = _norm_title(t or "")
        if len(n) >= 4 and n not in names:
            names.append(n)
    return names

def _dub_support(corpus, names, media_names=None):
    """(belegt nach aktuellen Regeln, belegt nach den alten Regeln)"""
    now_ok = _classify_in_news(corpus, _name_variants(names)) == "dub"
    if not now_ok and media_names:
        now_ok = _classify_in_news(corpus, media_names) == "dub"
    old_ok = now_ok or _classify_in_news(corpus, _name_variants_legacy(names)) == "dub"
    return now_ok, old_ok

_REVERT_MAX_SHARE = 0.25     # mehr als ein Viertel auf einmal zuruecknehmen deutet auf ein Problem hin, nicht auf Fehlalarme

def _revalidate_news_dubs(saved, media_by_id, corpus):
    """Nimmt automatisch gesetzte DUB-Markierungen zurueck, die nur durch zu allgemeine Kurznamen belegt waren.

    Vorsichtig: Eintraege mit Beleg (News/Anime2You) werden nur zurueckgenommen, wenn ihr Treffername nicht mehr
    erlaubt ist und nichts anderes DUB belegt. Aeltere Eintraege ohne Beleg nur, wenn sie ausschliesslich ueber die
    frueheren Kurznamen trafen. Alles andere (Listen, eigene Festlegungen, unbekannte Herkunft) bleibt unveraendert.
    Werden ungewoehnlich viele auf einmal faellig, passiert nichts (Schutz vor einem Fehler in den News-Daten).
    """
    total_dub = [x for x in saved if "_s_idx" in x and x.get("_lang") == "dub" and x.get("_conf") == "ok"]
    todo = []
    for x in total_dub:
        if x.get("_manual") or (x.get("_why") or {}).get("src") in ("liste", "manual", "restored", "aniworld"):
            continue
        media = media_by_id.get(str(x.get("_al_id") or "")) or {}
        media_names = _media_check_names(media) if media else None
        names = _entry_names(x)
        now_ok, old_ok = _dub_support(corpus, names, media_names)
        if now_ok:
            continue
        why = x.get("_why") or {}
        if why.get("src") in ("news", "a2y"):
            todo.append(x)                       # hatte einen Beleg, der nicht mehr gilt
        elif old_ok:
            todo.append(x)                       # aelterer Eintrag: nur ueber die frueheren Kurznamen belegt
    if not todo:
        return []
    if len(todo) > max(5, int(_REVERT_MAX_SHARE * len(total_dub))):
        log("DUB-Pruefung: %d von %d DUB-Eintraegen waeren zurueckzunehmen, das ist ungewoehnlich viel - nichts geaendert"
            % (len(todo), len(total_dub)))
        return []
    reverted = []
    for x in todo:
        x["_lang"], x["_conf"] = "other", "guess"
        for k in ("_why", "_via"):
            x.pop(k, None)
        reverted.append(x.get("_season_title") or x.get("title") or "?")
        log("DUB zurueckgenommen: '%s' (nur durch zu allgemeinen Kurznamen belegt)" % reverted[-1])
    return reverted

def _repair_wrongly_reverted(saved):
    """Einmalig: stellt DUB-Markierungen wieder her, die Version 1.1.37 zu grob zurueckgenommen hat."""
    store = _load_changes()
    if store.get("repair_undub_v1"):
        return
    events = store.get("events") or []
    undub = [e for e in events if e.get("kind") == "undub"]
    restored_keys = set()
    if undub:
        corpus = _build_news_corpus(_load_json_file(_A2Y_NEWS_CACHE_PATH, {}))
        by_key = {str(_season_key(x)): x for x in saved if "_s_idx" in x}
        for e in undub:
            x = by_key.get(str(e.get("key")))
            if not x or x.get("_manual") or (x.get("_lang") == "dub" and x.get("_conf") == "ok"):
                continue
            now_ok, old_ok = _dub_support(corpus, _entry_names(x))
            if old_ok and not now_ok:
                continue                         # echter Fehlalarm (nur ueber Kurznamen belegt): bleibt zurueckgenommen
            x["_lang"], x["_conf"], x["_why"] = "dub", "ok", {"src": "restored"}
            restored_keys.add(str(e.get("key")))
        if restored_keys:
            _save_local_saved(saved)
            store["events"] = [e for e in events if not (e.get("kind") == "undub" and str(e.get("key")) in restored_keys)]
    store["repair_undub_v1"] = True
    _save_changes(store)
    log("DUB-Reparatur: %d zu Unrecht zurueckgenommene Markierungen wiederhergestellt, %d bleiben zurueckgenommen"
        % (len(restored_keys), len(undub) - len(restored_keys)))

def _reevaluate_saved(saved, corpus):
    """Bewertet lokale Eintraege anhand der aktuellen News neu.

    Nur Eintraege aus dem Season-Sync (mit _s_idx) werden ggf. zurueckgestuft; was du selbst
    gemerkt hast (ohne _s_idx), bleibt unangetastet.
    """
    changed = False
    for entry in saved:
        if entry.get("_manual"):        # von dir festgelegt: News duerfen daran nichts aendern
            continue
        names = []
        for t in [entry.get("_season_title"), entry.get("title")] + list(entry.get("_names") or []):   # alle bekannten Namen
            n = _norm_title(t or "")
            if len(n) >= 4 and n not in names:
                names.append(n)
        cls, why = _classify_in_news_why(corpus, _name_variants(names)) if names else (None, None)
        auto = "_s_idx" in entry
        before = (entry.get("_lang"), entry.get("_conf"))
        if cls == "dub":
            entry["_lang"], entry["_conf"] = "dub", "ok"
            if why and before != ("dub", "ok"):
                entry["_why"] = dict(why, src="news")
                _why_log(entry, entry["_why"])
        elif auto and entry.get("_lang") == "dub" and entry.get("_conf") != "ok":
            # Alt-Eintrag aus der frueheren Artikel-Pauschale: nicht belegt -> zurueckstufen
            entry["_lang"], entry["_conf"] = "other", "guess"
        elif cls == "sub" and entry.get("_lang") in (None, "other", "sub"):
            entry["_lang"], entry["_conf"] = "sub", "ok"
            if why and before != ("sub", "ok"):
                entry["_why"] = dict(why, src="news")
        elif auto and "_conf" not in entry:
            entry["_conf"] = "guess"
        changed = changed or before != (entry.get("_lang"), entry.get("_conf"))
    return changed

_BUSY_PROP = "refract.busy_until"

def _busy():
    """True, solange irgendein Aufruf des Add-ons (Dienst, Liste, Widget) gerade abgleicht."""
    try:
        return float(xbmcgui.Window(10000).getProperty(_BUSY_PROP) or 0) > time.time()
    except Exception:
        return False

def _busy_set(seconds):
    """Belegt fuer hoechstens so viele Sekunden; 0 gibt wieder frei."""
    try:
        win = xbmcgui.Window(10000)
        if seconds:
            win.setProperty(_BUSY_PROP, str(time.time() + seconds))
        else:
            win.clearProperty(_BUSY_PROP)
    except Exception:
        pass

def _busy_notice():
    xbmcgui.Dialog().notification("Refract", "Ein Abgleich läuft gerade schon", xbmcgui.NOTIFICATION_INFO, 4000)

def _sync_season_background(show_progress=False, force=False):
    """Immer nur ein Abgleich gleichzeitig: sonst bremsen Refract und AniWorld (429)."""
    if _busy():
        log("Season-Sync: ein Abgleich laeuft schon, es wird nur die gespeicherte Liste genutzt")
        saved = _load_local_saved()
        if force or (show_progress and not saved):
            _busy_notice()
        return saved
    _busy_set(1800)
    try:
        return _sync_season_run(show_progress, force)
    finally:
        _busy_set(0)

def _sync_season_run(show_progress=False, force=False):
    """Season-Abgleich: News neu bewerten (immer), AniList-Season neu einlesen (hoechstens taeglich)."""
    saved = _load_local_saved()
    try:
        _repair_wrongly_reverted(saved)
    except Exception as err:
        log("DUB-Reparatur uebersprungen: %s" % err)
    before_snap = _season_snapshot(saved)
    progress = None
    if show_progress:
        progress = xbmcgui.DialogProgress()
        progress.create("Neue Season", "Lade deutsche Synchro- & Simulcast-News...")

    try:
        # 1) News holen und lokale Eintraege neu bewerten (billig, ohne Refract-API)
        corpus = _build_news_corpus(_refresh_dub_news_cache(limit=25 if show_progress else 60, force=force))
        if _reevaluate_saved(saved, corpus):
            _save_local_saved(saved)

        full_due = True
        if not force and saved and os.path.exists(_SEASON_LAST_SYNC_PATH):
            try:
                full_due = (time.time() - os.path.getmtime(_SEASON_LAST_SYNC_PATH)) >= 86400
            except Exception:
                full_due = True
        if not full_due and any("_s_idx" in x and x.get("_match_v") != _MATCH_VERSION for x in saved):
            full_due = True     # alte Zuordnungen pruefen (z. B. BLESS -> falsche Serie)
        if not full_due:
            _record_season_changes(before_snap, saved)
            _check_waitlist(saved)
            return saved

        # 2) Voller Abgleich: Refract-Bestand + AniList-Season
        if progress:
            progress.update(15, "Gleiche mit Refract-Listen ab...")
        api = get_api()
        if not show_progress:
            api.max_wait = 120      # im Hintergrund lieber warten als mit halbem Bestand rechnen
        try:
            # Dub/Sub-Listen aus Refract bei jedem Voll-Abgleich frisch laden (kein Cache-Loeschen noetig)
            dub_set, sub_set = _get_dub_ids(api, force_refresh=True, include_local=False)
        except Exception as err:
            log("Season-Sync: DUB/SUB-Listen nicht erreichbar, nutze Cache (%s)" % err)
            dub_set, sub_set = _get_dub_ids(api, include_local=False)
        ignored_ids = _load_season_ignored()

        existing_norm = set()
        started_tmdb = set()
        refract_ok = True
        for src_fn in (lambda: api.watchlist(), lambda: api.library(title_type="show"),
                       lambda: api.library(title_type="movie")):
            try:
                for item in src_fn():
                    t = _norm_title(title_of(item).strip())
                    if len(t) >= 4:
                        existing_norm.add(t)
                    ids = item.get("ids") or {}
                    if ids.get("tmdb") is not None:
                        started_tmdb.add(str(ids["tmdb"]))
            except Exception as err:
                refract_ok = False
                log("Season-Sync: Refract-Bestand unvollstaendig (%s)" % err)

        def _owned_by_title(names):
            for cn in names:
                for en in existing_norm:
                    if cn == en:
                        return True
                    if min(len(cn), len(en)) >= 10 and _title_overlap(cn, en):
                        return True
            return False

        def _owned_by_id(tid):
            return bool(tid) and (tid in started_tmdb or ("tmdb", tid) in dub_set or ("tmdb", tid) in sub_set)

        if progress:
            progress.update(30, "Lade aktuelle Season von AniList...")
        season_media = _fetch_anilist_season()
        season_ids = {str(m.get("id")) for m in season_media if m.get("id")}
        media_by_id = {str(m.get("id")): m for m in season_media if m.get("id")}

        saved_before = list(saved)      # Rueckfall, falls TMDB gar nicht erreichbar ist
        cur_s_idx = _current_season_idx()
        kept = []
        for x in saved:
            tid = str((x.get("ids") or {}).get("tmdb") or "")
            auto = "_s_idx" in x
            if tid in ignored_ids:
                continue
            if auto:
                if x.get("_match_v") != _MATCH_VERSION:
                    continue    # alte Zuordnung (evtl. falsch) -> unten neu zuordnen
                if season_media and x.get("_al_id") and str(x["_al_id"]) not in season_ids:
                    # Anime ist nicht mehr in der laufenden/kommenden Season: 30 Tage Nachfrist, dann raus
                    gone = float(x.get("_gone") or 0)
                    if not gone:
                        x["_gone"] = gone = time.time()
                        x["_air"] = "beendet"
                        x["_end"] = ""
                    if time.time() - gone >= _SEASON_GRACE_DAYS * 86400 and not _keep_until_handled(x):
                        continue
                    if _keep_until_handled(x) and ("tmdb", tid) in dub_set and not x.get("_sequel"):
                        continue        # beendet und inzwischen auf deiner DUB-Liste gespeichert: erledigt
                if x.get("_lang") == "other" and not x.get("_owned") and not _keep_until_handled(x) \
                        and (cur_s_idx - int(x.get("_s_idx") or cur_s_idx)) >= 2:
                    continue
            elif tid in started_tmdb or ("tmdb", tid) in dub_set:
                continue        # von dir selbst gemerkt und inzwischen in Refract
            kept.append(x)
        saved = state_merge.tracked(kept, base=getattr(saved, "base", None) or [])
        # Mehrere AniList-Staffeln koennen auf dieselbe TMDB-Serie zeigen -> nur gegen
        # von dir von Hand gemerkte Titel (ohne _s_idx) entduplizieren.
        existing_tmdb_in_saved = {str((x.get("ids") or {}).get("tmdb") or "") for x in saved if "_s_idx" not in x}
        unresolved = []
        overrides_all = _load_json_file(_SEASON_OVERRIDES_PATH, {})
        n_hidden = n_dupe = n_ign = 0

        candidates = []
        for media in season_media:
            titles_obj = media.get("title") or {}
            eng_t = (titles_obj.get("english") or "").strip()
            rom_t = (titles_obj.get("romaji") or "").strip()
            syns = [s.strip() for s in (media.get("synonyms") or []) if s and len(s.strip()) >= 4]
            display_t = eng_t or rom_t
            if not display_t:
                continue
            if (overrides_all.get(str(media.get("id"))) or {}).get("ignore"):
                n_hidden += 1
                continue
            check_names = [n for n in (_norm_title(x) for x in [eng_t, rom_t] + syns if x) if len(n) >= 4]
            if not check_names:
                continue

            sites = {(lnk.get("site") or "").lower() for lnk in (media.get("externalLinks") or [])}
            has_de_stream = bool(sites & {"crunchyroll", "netflix", "amazon prime video", "hidive"})
            cls_news, why_news = _classify_in_news_why(corpus, check_names)
            lang_mode, conf = _season_lang_for(cls_news, has_de_stream)
            air, sequel, al_id = _air_text(media), _is_sequel(media), media.get("id")

            already = next((x for x in saved if (al_id and str(x.get("_al_id") or "") == str(al_id))
                            or _norm_title(x.get("_season_title") or x.get("title") or "") in check_names), None)
            if already:
                already["_al_id"], already["_air"], already["_sequel"] = al_id, air, sequel
                already["_end"] = _end_text(media)
                already.pop("_gone", None)
                already["_names"] = check_names[:10]
                if not already.get("_manual") and (
                        lang_mode == "dub" or (lang_mode == "sub" and already.get("_lang") in (None, "other"))
                        or (lang_mode == "sub" and conf == "ok" and already.get("_conf") == "guess")):
                    changed_lang = (already.get("_lang"), already.get("_conf")) != (lang_mode, conf)
                    already["_lang"], already["_conf"] = lang_mode, conf
                    if cls_news in ("dub", "sub") and why_news and conf == "ok":
                        already["_why"] = dict(why_news, src="news")
                        if lang_mode == "dub" and changed_lang:
                            _why_log(already, already["_why"])
                continue
            candidates.append({"media": media, "name": display_t, "lang": lang_mode, "conf": conf,
                               "why": why_news if cls_news in ("dub", "sub") else None,
                               "owned_title": _owned_by_title(check_names), "check_names": check_names[:10]})

        # 3) Neue Titel parallel auf TMDB aufloesen (keine Refract-Anfrage pro Titel)
        if candidates:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            cancelled = False
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = {pool.submit(_resolve_season_tmdb, c["name"], c["media"].get("format"), c["media"]): c
                        for c in candidates}
                done = 0
                for fut in as_completed(futs):
                    c = futs[fut]
                    done += 1
                    try:
                        c["resolved"] = fut.result()
                    except Exception as err:
                        c["failed"] = True
                        log("Season-Sync: TMDB-Suche fuer '%s' fehlgeschlagen: %s" % (c["name"], err))
                    if progress:
                        progress.update(40 + int(done * 55.0 / len(candidates)),
                                        "Pruefe Titel %d von %d..." % (done, len(candidates)))
                        if progress.iscanceled():
                            cancelled = True
                            for f in futs:
                                f.cancel()
                            break
            if cancelled:
                _save_local_saved(saved)
                return saved
            n_failed = sum(1 for c in candidates if c.get("failed"))
            if n_failed >= max(3, len(candidates) // 2):
                log("Season-Sync: abgebrochen, TMDB bei %d von %d Titeln fehlgeschlagen (Key/Netz pruefen). "
                    "Bisherige Liste bleibt unveraendert." % (n_failed, len(candidates)))
                return saved_before

            for c in candidates:
                media = c["media"]
                al_id = media.get("id")
                common = {"_lang": c["lang"], "_conf": c["conf"], "_s_idx": _media_season_idx(media),
                          "_al_id": al_id, "_air": _air_text(media), "_end": _end_text(media), "_sequel": _is_sequel(media),
                          "_match_v": _MATCH_VERSION, "_mal_id": media.get("idMal")}
                if c.get("why") and c["conf"] == "ok":
                    common["_why"] = dict(c["why"], src="news")
                cover = ((media.get("coverImage") or {}).get("large") or "")
                resolved = c.get("resolved")
                if not resolved:
                    if not c.get("failed"):
                        u = {"name": c["name"], "_owned": c["owned_title"], "_cover": cover}
                        u.update(common)
                        unresolved.append(u)
                    continue
                tid_str = str((resolved.get("ids") or {}).get("tmdb") or "")
                if tid_str in ignored_ids:
                    n_ign += 1
                    log("Season-Sync: '%s' uebersprungen (TMDB %s steht auf 'Nicht interessiert')" % (c["name"], tid_str))
                    continue
                if not tid_str or tid_str in existing_tmdb_in_saved:
                    n_dupe += 1
                    continue
                resolved.update(common)
                resolved["_names"] = c.get("check_names") or []
                saved.append(resolved)

        # 4) Besitz markieren und Sprache aus deinen Refract-Listen uebernehmen
        for x in saved:
            if "_s_idx" not in x:
                continue
            tid = str((x.get("ids") or {}).get("tmdb") or "")
            names = [n for n in [_norm_title(x.get("_season_title") or x.get("title") or "")] if len(n) >= 4]
            owned = _owned_by_id(tid) or _owned_by_title(names)
            x["_owned"] = owned
            if owned and x.get("_conf") != "ok":
                if ("tmdb", tid) in dub_set:
                    x["_lang"], x["_conf"], x["_why"] = "dub", "ok", {"src": "liste", "list": "GER-DUB"}
                elif ("tmdb", tid) in sub_set:
                    x["_lang"], x["_conf"], x["_why"] = "sub", "ok", {"src": "liste", "list": "GER-SUB"}

        try:
            _revalidate_news_dubs(saved, media_by_id, corpus)
        except Exception as err:
            log("DUB-Pruefung uebersprungen: %s" % err)

        # 5) AniSearch: Zweitmeinung zur deutschen Synchro (nur Hinweis, aendert nie _lang/_conf)
        _store_airing(saved, media_by_id)
        _apply_anisearch(saved, media_by_id)
        if progress:
            progress.update(96, "Suche Synchro-News zu [DUB?]-Titeln...")
        try:
            _a2y_confirm_dubs(saved, media_by_id, 3 if progress else 8)
        except Exception as err:
            log("Anime2You-Suche uebersprungen: %s" % err)
        _aw_deadline(90 if progress else 300)       # AniWorld hoechstens so lange; Rest folgt beim naechsten Mal
        try:
            _aniworld_track_season(120 if force else 25, saved)
        except Exception as err:
            log("AniWorld-Dub-Folgen uebersprungen: %s" % err)
        try:
            _check_list_dubs(force=force, budget=400 if force else (40 if show_progress else 150))
        except Exception as err:
            log("AniSearch Listen uebersprungen: %s" % err)
        _check_waitlist(saved)
        try:
            _aniworld_track_dublist(120 if force else 25)
        except Exception as err:
            log("AniWorld-DUB-Liste uebersprungen: %s" % err)

        if _anime_on() and _setting_bool("season_auto_push", False):
            todo = [x for x in saved if _season_push_needed(x, dub_set, sub_set)]
            if todo:
                if progress:
                    progress.update(97, "Setze %d Titel auf deine Refract-Listen..." % len(todo))
                try:
                    pres = _push_season_to_refract(api, todo, dub_set, sub_set)
                    log("Season->Refract automatisch: " + _season_push_summary(pres).replace("\n", " "))
                except Exception as err:
                    log("Season->Refract automatisch fehlgeschlagen: %s" % err)

        for u in unresolved[:40]:
            log("Season-Sync: nicht zugeordnet: '%s' - %s" % (u.get("name"), _RESOLVE_DEBUG.get(u.get("name"), "?")))
        log("Season-Sync: AniList %d Titel, neu geprueft %d, nicht zugeordnet %d, ausgeblendet %d, "
            "'Nicht interessiert' %d, schon von Hand gemerkt %d, in Liste insgesamt %d"
            % (len(season_media), len(candidates), len(unresolved), n_hidden, n_ign, n_dupe, len(saved)))
        _save_local_saved(saved)
        _record_season_changes(before_snap, saved)
        _save_json_file(_SEASON_UNRESOLVED_PATH, unresolved)
        if refract_ok and season_media:
            os.makedirs(_PROFILE_DIR, exist_ok=True)
            with open(_SEASON_LAST_SYNC_PATH, "w", encoding="utf-8") as f:
                f.write(str(int(time.time())))
    finally:
        if progress:
            progress.close()
    return saved

def route_dub_news(_params):
    """Prueft News auf neue Season-/DUB-/SUB-Anime und uebernimmt neue Titel automatisch lokal."""
    import html
    import re
    import urllib.parse
    api = get_api()
    art = _default_addon_art()

    last_check_path = os.path.join(_PROFILE_DIR, "last_dub_check.txt")
    last_visit = "2000-01-01"
    try:
        if os.path.exists(last_check_path):
            with open(last_check_path, "r", encoding="utf-8") as f:
                last_visit = f.read().strip() or "2000-01-01"
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        with open(last_check_path, "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d"))
    except Exception:
        pass

    dub_set, sub_set = _get_dub_ids(api)

    my_entries = []
    seen_ids = set()
    sources = [
        ("show", _load_local_saved()),
        ("show", api.watchlist()),
        ("show", api.library(title_type="show")),
        ("movie", api.library(title_type="movie")),
    ]
    for default_type, src in sources:
        try:
            for item in src:
                t = title_of(item).strip()
                ids = item.get("ids") or {}
                uid = str(ids.get("refract") or ids.get("tmdb") or "")
                if len(t) >= 4 and uid and uid not in seen_ids:
                    seen_ids.add(uid)
                    item_keys = {(k, str(ids[k])) for k in ("refract", "tmdb", "tvdb") if ids.get(k) is not None}
                    in_dub = bool(item_keys & dub_set)
                    in_sub = bool(item_keys & sub_set)
                    my_entries.append((_norm_title(t), t, uid, item.get("type") or default_type, in_dub, in_sub))
        except Exception:
            pass

    cached_articles = _refresh_dub_news_cache()
    sorted_arts = sorted(cached_articles.values(), key=lambda x: x.get("ts", 0), reverse=True)
    entries = [(a["h"], a["d"], a["b"]) for a in sorted_arts]

    _IGNORE_WORDS = {
        "crunchyroll", "netflix", "adn", "aniverse", "prime video", "anime2you",
        "limitiert", "last-minute-geschenke", "geschenke", "vorbestellung",
        "blu-ray", "dvd", "limited edition", "collector's edition", "disc",
    }

    upgrades = []
    new_animes = []
    seen_candidates = set()
    auto_added_count = 0

    for headline, pub_date, clean_desc in entries:
        h_low = headline.lower()
        if "filme und serien" in h_low or "dümmer" in h_low or "duemmer" in h_low:
            continue

        is_dub_news = bool(_DUB_RE.search(h_low))
        is_sub_news = bool(_SUB_RE.search(h_low))
        if not is_dub_news and not is_sub_news:
            continue

        is_brand_new = "[COLOR yellow][NEU!][/COLOR] " if pub_date >= last_visit else ""
        default_lang = "dub" if is_dub_news else "sub"

        # Nur bei echten Sammel-Artikeln (ohne »...« in der Ueberschrift) den Text durchsuchen!
        search_area = headline if "»" in headline else (headline + " " + clean_desc)
        extracted_titles = []
        for m in re.finditer(r"»([^«]{4,70})«([^»]{0,45})", search_area):
            cand = m.group(1).strip()
            after_text = (m.group(2) or "").lower()
            # Saetze/Zitate mit mehr als 8 Woertern oder Satzzeichen ignorieren
            if len(cand.split()) > 8 or "!" in cand or "?" in cand or "," in cand:
                continue
            if cand.lower() not in _IGNORE_WORDS and not cand.islower():
                item_lang = "dub" if ("+ dub" in after_text or "auf deutsch" in after_text or "deutsch (" in after_text) else default_lang
                if not any(x[0] == cand for x in extracted_titles):
                    extracted_titles.append((cand, item_lang))

        if not extracted_titles:
            continue

        for anime_name, detected_lang in extracted_titles:
            norm_cand = _norm_title(anime_name)
            if not norm_cand or norm_cand in seen_candidates:
                continue
            seen_candidates.add(norm_cand)

            parts = [norm_cand] + [_norm_title(p) for p in anime_name.split(":") if len(p.strip()) >= 5]
            found = next(
                (e for e in my_entries if any(_title_overlap(e[0], p) for p in parts)),
                None,
            )

            if found:
                _, orig_title, ref_id, t_type, in_dub, in_sub = found
                if detected_lang == "dub" and not in_dub:
                    label = "%s[COLOR lime][B][NEU AUF GER DUB] %s[/B][/COLOR] (%s)" % (is_brand_new, orig_title, pub_date)
                    upgrades.append((label, headline + "\n\n" + clean_desc, {"mode": "adddub", "refract": ref_id, "type": t_type, "title": orig_title, "lang": "dub"}))
                elif detected_lang == "sub" and not in_dub and not in_sub:
                    label = "%s[COLOR cyan][B][NEU AUF GER SUB] %s[/B][/COLOR] (%s)" % (is_brand_new, orig_title, pub_date)
                    upgrades.append((label, headline + "\n\n" + clean_desc, {"mode": "adddub", "refract": ref_id, "type": t_type, "title": orig_title, "lang": "sub"}))
            else:
                tag = "[COLOR lime][NEUER DUB][/COLOR]" if detected_lang == "dub" else "[COLOR cyan][NEUER SUB][/COLOR]"
                label = "%s%s %s (%s)" % (is_brand_new, tag, anime_name, pub_date)
                new_animes.append((label, headline + "\n\n" + clean_desc, {"mode": "searchadd", "q": anime_name, "lang": detected_lang}))

    if auto_added_count > 0:
        xbmcgui.Dialog().notification("Refract Sync", "%d neue Season-Anime lokal gemerkt!" % auto_added_count)

    if not upgrades and not new_animes:
        add_item("Alles aktuell – keine neuen DUB/SUB-Vorschlaege", {"mode": "noop"}, art=art)
    else:
        for label, plot, target_p in upgrades + new_animes:
            add_item(
                label,
                target_p,
                art=art,
                info={"mediatype": "video", "title": label, "plot": plot},
            )
    finish_dir(content="videos", sort=False)

def route_search_add(params):
    """Sucht einen neuen Anime auf TMDB und merkt ihn lokal inkl. DUB/SUB-Tag."""
    import urllib.parse
    query = (params.get("q") or "").strip()
    lang_mode = params.get("lang") or "sub"
    if not query:
        return
    tmdb_res = fetch_tmdb_json("search/multi?query=%s" % urllib.parse.quote(query))
    hits = [
        r for r in (tmdb_res.get("results") or [])
        if r.get("media_type") in ("tv", "movie") and (16 in (r.get("genre_ids") or []))
    ]
    if not hits:
        xbmcgui.Dialog().notification("Refract Sync", "Kein Anime gefunden zu: %s" % query, xbmcgui.NOTIFICATION_WARNING)
        return
    top = hits[0]
    t_type = "movie" if top.get("media_type") == "movie" else "show"
    hit_title = top.get("name") or top.get("title") or query
    tmdb_id = top.get("id")
    year_str = (top.get("first_air_date") or top.get("release_date") or "")[:4]

    if not xbmcgui.Dialog().yesno(
        "Lokal merken (%s)" % lang_mode.upper(),
        "Gefunden: [B]%s[/B] (%s)\n\nMoechtest du diesen Titel lokal mit [B][GER %s][/B]-Tag merken und direkt abspielbar speichern?"
        % (hit_title, "Film" if t_type == "movie" else "Serie", lang_mode.upper())
    ):
        return

    saved = _load_local_saved()
    if not any(str((x.get("ids") or {}).get("tmdb")) == str(tmdb_id) for x in saved):
        saved.insert(0, {
            "type": t_type,
            "title": hit_title,
            "year": int(year_str) if year_str.isdigit() else 0,
            "ids": {"tmdb": tmdb_id},
            "_lang": lang_mode,
        })
        _save_local_saved(saved)
    xbmcgui.Dialog().notification("Refract Sync", "%s lokal gemerkt!" % hit_title)

_WIDGET_FILTERS = [
    ("dub", "Neu auf Deutsch (DUB)"),
    ("sub", "Neu mit deutschem Untertitel (SUB)"),
    ("sequel", "Neue Staffeln"),
    ("all", "Alle aus der Season"),
]

def route_season_widgets(_params):
    """Ordner fuer die Widget-Auswahl im Skin (Startseite -> Widget -> Add-on -> Refract Sync)."""
    art = _default_addon_art()
    for key, label in _WIDGET_FILTERS:
        add_item(label, {"mode": "seasonwidget", "filter": key}, art=art, is_folder=True)
    finish_dir(content="files", sort=False)

def route_season_widget(params):
    """Schnelle Ansicht fuer Widgets: liest nur die gespeicherte Liste (kein Netz, kein Fortschrittsfenster).
    Aktuell gehalten wird sie vom Hintergrunddienst (alle 12 Stunden) und beim Oeffnen von 'Neue Season'."""
    flt = params.get("filter") or "all"
    try:
        limit = max(1, min(500, int(params.get("limit") or 300)))
    except ValueError:
        limit = 300
    saved = [x for x in _load_local_saved() if "_s_idx" in x]
    if flt == "dub":
        saved = [x for x in saved if x.get("_lang") == "dub"]
    elif flt == "sub":
        saved = [x for x in saved if x.get("_lang") == "sub"]
    elif flt == "sequel":
        saved = [x for x in saved if x.get("_sequel")]
    # Reihenfolge: erst ohne Bibliothek, dann DUB -> SUB -> Rest ([OFFEN]/[?]), dann neueste Season, dann Titel
    _lang_rank = {"dub": 0, "sub": 1}
    saved.sort(key=lambda x: (bool(x.get("_owned")), _lang_rank.get(x.get("_lang"), 2),
                              -int(x.get("_s_idx") or 0),
                              (x.get("_season_title") or x.get("title") or "").lower()))
    try:
        dub_ids = _get_dub_ids(get_api())
    except Exception:
        dub_ids = (set(), set())      # Widget darf nie am Netz haengen
    for item in saved[:limit]:
        add_title(item, dub_ids=dub_ids)
    finish_dir(content="tvshows", sort=False)

def _setting_int(key, default):
    try:
        return int(ADDON.getSettingInt(key))
    except Exception:
        return default

def _setting_bool(key, default):
    try:
        return ADDON.getSettingBool(key)
    except Exception:
        return default

def _show_owned_setting():
    try:
        return ADDON.getSettingBool("season_show_owned")
    except Exception:
        return True

def route_local_saved(_params):
    """Zeigt die Season-Liste: [DUB] oben, [SUB] mitte, [OFFEN] hinten; Bestand ist markiert."""
    api = get_api()
    dub_ids = _get_dub_ids(api)
    saved = _sync_season_background(show_progress=True, force=False)
    show_owned = _show_owned_setting()

    order_map = {"dub": 0, "sub": 1, "other": 2}
    entries = [x for x in saved if show_owned or not x.get("_owned")]
    entries.sort(key=lambda x: (_season_order(x, order_map), bool(x.get("_owned")),
                                (x.get("_season_title") or x.get("title") or "").lower()))
    unresolved = [u for u in _load_json_file(_SEASON_UNRESOLVED_PATH, [])
                  if show_owned or not u.get("_owned")]

    art = _default_addon_art()
    add_item("[COLOR gray]Season jetzt aktualisieren[/COLOR]", {"mode": "refreshseason"}, art=art)
    add_item("[COLOR gray]Alle bestaetigten DUB/SUB auf Refract-Liste setzen[/COLOR]", {"mode": "season2refract"}, art=art)
    if not entries and not unresolved:
        add_item("Aktuell keine Season-Anime", {"mode": "noop"}, art=art)
    for item in entries:
        add_title(item, dub_ids=dub_ids)
    for u in unresolved:
        key = _season_key(u, u.get("name"))
        label = "[COLOR red][?][/COLOR] %s [COLOR gray]- nicht zugeordnet (OK = zuordnen)[/COLOR]" % u.get("name")
        if u.get("_air"):
            label += " [COLOR gray]- %s[/COLOR]" % u["_air"]
        uart = dict(art or {})
        if u.get("_cover"):
            uart.update({"thumb": u["_cover"], "poster": u["_cover"], "icon": u["_cover"]})
        add_item(label, {"mode": "localfix", "key": key}, art=uart,
                 info={"title": u.get("name"), "plot": "Noch keiner TMDB-Serie zugeordnet. OK = Titel suchen und zuordnen; "
                       "Kontextmenue: Ausblenden. " + (u.get("_air") or "")},
                 context=[("Neu zuordnen", "RunPlugin(%s)" % build_url({"mode": "localfix", "key": key})),
                          ("Ausblenden (kein Anime / nicht interessiert)",
                           "RunPlugin(%s)" % build_url({"mode": "localfix", "key": key, "ignore": "1"}))])
    finish_dir(content="tvshows", sort=False)

def route_refresh_season(_params):
    """Erzwingt einen Voll-Abgleich (News, Refract-Listen inkl. DUB/SUB, AniList)."""
    if _busy():
        _busy_notice()
        return
    try:
        _get_dub_ids(get_api(), force_refresh=True)
    except Exception as err:
        log("Season-Aktualisierung: DUB/SUB-Listen nicht erreichbar (%s)" % err)
    try:
        _sync_season_background(show_progress=True, force=True)
    except Exception as err:
        log("Season-Aktualisierung fehlgeschlagen: %s" % err)
        xbmcgui.Dialog().notification("Refract", "Aktualisierung fehlgeschlagen", xbmcgui.NOTIFICATION_ERROR)
        return
    xbmc.executebuiltin("Container.Refresh")

def route_local_fix(params):
    """Falsch erkannten Season-Titel einer anderen TMDB-Serie/einem anderen Film zuordnen."""
    key = str(params.get("key") or "")
    if not key:
        return
    saved = _load_local_saved()
    unresolved = _load_json_file(_SEASON_UNRESOLVED_PATH, [])
    entry = next((x for x in saved if _season_key(x) == key), None)
    unres = next((u for u in unresolved if _season_key(u, u.get("name")) == key), None)
    base = entry or unres
    if not base:
        return
    if str(params.get("ignore") or "") == "1":
        overrides = _load_json_file(_SEASON_OVERRIDES_PATH, {})
        overrides[key] = {"ignore": True}
        _save_json_file(_SEASON_OVERRIDES_PATH, overrides)
        _save_json_file(_SEASON_UNRESOLVED_PATH, [u for u in unresolved if _season_key(u, u.get("name")) != key])
        saved = [x for x in saved if _season_key(x) != key]
        _save_local_saved(saved)
        xbmcgui.Dialog().notification("Refract", "Ausgeblendet")
        xbmc.executebuiltin("Container.Refresh")
        return
    name = (entry or {}).get("_season_title") or (entry or {}).get("title") or (unres or {}).get("name") or ""
    dlg = xbmcgui.Dialog()
    query = name
    while True:
        query = dlg.input("TMDB-Suche fuer '%s'" % name, defaultt=query)
        if not query:
            return
        try:
            res = fetch_tmdb_json("search/multi?query=%s" % urllib.parse.quote(query))
        except Exception as err:
            dlg.notification("Refract", "TMDB-Suche fehlgeschlagen", xbmcgui.NOTIFICATION_ERROR)
            log("Neu zuordnen: TMDB-Suche fehlgeschlagen: %s" % err)
            return
        hits = [r for r in (res.get("results") or []) if r.get("media_type") in ("tv", "movie")][:15]
        if not hits:
            dlg.notification("Refract", "Nichts gefunden - anderer Suchbegriff?")
            continue
        labels = []
        for r in hits:
            y = (r.get("first_air_date") or r.get("release_date") or "")[:4]
            labels.append("%s (%s) - %s %s" % (r.get("name") or r.get("title"), y or "?",
                                              "Film" if r.get("media_type") == "movie" else "Serie",
                                              "/".join(r.get("origin_country") or [])))
        labels.append("[Neu suchen]")
        pick = dlg.select("Richtige Serie waehlen", labels)
        if pick < 0:
            return
        if pick == len(hits):
            continue
        chosen = hits[pick]
        break

    t_type = "movie" if chosen.get("media_type") == "movie" else "show"
    overrides = _load_json_file(_SEASON_OVERRIDES_PATH, {})
    overrides[key] = {"tmdb": chosen.get("id"), "type": t_type}
    _save_json_file(_SEASON_OVERRIDES_PATH, overrides)

    year_str = (chosen.get("first_air_date") or chosen.get("release_date") or "")[:4]
    new_entry = dict(entry or {})
    new_entry.update({
        "type": t_type, "title": name, "_season_title": name,
        "year": int(year_str) if year_str.isdigit() else 0,
        "ids": {"tmdb": chosen.get("id")}, "_match_v": _MATCH_VERSION,
    })
    for k in ("_lang", "_conf", "_s_idx", "_al_id", "_air", "_end", "_sequel", "_owned", "_mal_id"):
        if k in (unres or {}) and k not in new_entry:
            new_entry[k] = unres[k]
    new_entry.setdefault("_lang", "other")
    new_entry.setdefault("_conf", "guess")
    new_entry.setdefault("_s_idx", _current_season_idx())
    saved = [x for x in saved if _season_key(x) != key]
    saved.append(new_entry)
    _save_local_saved(saved)
    _save_json_file(_SEASON_UNRESOLVED_PATH,
                    [u for u in unresolved if _season_key(u, u.get("name")) != key])
    dlg.notification("Refract", "Neu zugeordnet: %s" % (chosen.get("name") or chosen.get("title")))
    xbmc.executebuiltin("Container.Refresh")

def _season_push_needed(x, dub_set, sub_set):
    """Soll dieser Season-Eintrag auf eine Refract-Liste? Nur bestaetigte DUB/SUB, nur einmal pro Sprache."""
    lang = x.get("_lang")
    if lang not in ("dub", "sub") or x.get("_conf") != "ok" or "_s_idx" not in x:
        return False
    tid = str((x.get("ids") or {}).get("tmdb") or "")
    if not tid or x.get("_pushed_lang") == lang:
        return False
    return ("tmdb", tid) not in (dub_set if lang == "dub" else sub_set)

def _push_season_to_refract(api, entries, dub_set, sub_set, wait_abort=None):
    """Setzt Season-Eintraege auf deine Refract-Liste GER-DUB bzw. GER-SUB.

    Gibt es keine passende Liste (oder schlaegt das Eintragen fehl), kommt der Titel auf die
    Merkliste - aber nur, wenn er noch nicht in deiner Bibliothek ist (sonst wuerde sein Status
    ueberschrieben). Rueckgabe: dict mit Zaehlern; geaenderte Eintraege tragen _pushed_lang.
    """
    from sync_engine import IDMap
    idmap = IDMap(os.path.join(_PROFILE_DIR, "idmap.json"))
    res = {"list": 0, "watchlist": 0, "failed": [], "stopped": False}
    lib_ids = None
    for x in entries:
        lang = x.get("_lang")
        t_type = "movie" if x.get("type") == "movie" else "show"
        tmdb = str((x.get("ids") or {}).get("tmdb") or "")
        name = x.get("_season_title") or x.get("title") or tmdb
        try:
            mk = "tmdb" if t_type == "show" else "mtmdb"
            rid = idmap.get(mk, tmdb)
            if not rid:
                rid = api.resolve_refract_id("tmdb", tmdb, t_type)
                if rid:
                    idmap.put(mk, tmdb, rid)
            if not rid:
                res["failed"].append(name + " (nicht bei Refract gefunden)")
                continue
            list_id, _lname = _pick_target_list(api, lang, t_type)
            done = False
            if list_id:
                try:
                    done = bool(api.add_to_list(list_id, rid, t_type))
                    if done:
                        res["list"] += 1
                except RefractError as err:
                    if err.code == "RATE_LIMITED" or err.status in (429, 503):
                        raise
                    log("Season->Refract: Liste fuer '%s' fehlgeschlagen (%s)" % (name, err))
            if not done:
                if lib_ids is None:
                    lib_ids = set()
                    for src in (api.library(), api.watchlist()):
                        for it in src:
                            for v in (it.get("ids") or {}).values():
                                if v is not None:
                                    lib_ids.add(str(v))
                if rid in lib_ids or tmdb in lib_ids:
                    res["failed"].append(name + " (keine passende Liste, schon in Bibliothek)")
                    continue
                api.add_to_watchlist(rid, t_type)
                res["watchlist"] += 1
                done = True
            x["_pushed_lang"] = lang
            x["_owned"] = True
        except RefractError as err:
            if err.code == "RATE_LIMITED" or err.status in (429, 503):
                res["stopped"] = True
                break
            log("Season->Refract: '%s' fehlgeschlagen (%s)" % (name, err))
            res["failed"].append(name)
        except Exception as err:
            log("Season->Refract: '%s' fehlgeschlagen (%s)" % (name, err))
            res["failed"].append(name)
    return res

def _season_push_summary(res):
    msg = "%d auf GER-DUB/SUB-Liste, %d auf Merkliste." % (res["list"], res["watchlist"])
    if res["failed"]:
        msg += "\nNicht moeglich: %d (z. B. %s)" % (len(res["failed"]), ", ".join(res["failed"][:3]))
    if res["stopped"]:
        msg += "\nRate-Limit erreicht - spaeter erneut versuchen."
    return msg

def route_season_to_refract(params):
    """Ein Titel (key) oder alle bestaetigten DUB/SUB-Titel (ohne key) auf die Refract-Liste setzen."""
    dlg = xbmcgui.Dialog()
    api = get_api()
    try:
        dub_set, sub_set = _get_dub_ids(api, force_refresh=True, include_local=False)
    except Exception:
        dub_set, sub_set = _get_dub_ids(api, include_local=False)
    saved = _load_local_saved()
    key = str(params.get("key") or "")
    if key:
        targets = [x for x in saved if _season_key(x) == key]
        for x in targets:     # Einzelauswahl: auch unbestaetigte (SUB?/OFFEN) bewusst erlauben
            if x.get("_lang") not in ("dub", "sub"):
                lang = "dub" if dlg.yesno("Refract-Liste", "Auf welche Liste?", yeslabel="GER-DUB", nolabel="GER-SUB") else "sub"
                x["_lang"], x["_conf"] = lang, "ok"
            else:
                x["_conf"] = "ok"
            x.pop("_pushed_lang", None)
    else:
        targets = [x for x in saved if _season_push_needed(x, dub_set, sub_set)]
        if not targets:
            dlg.ok("Refract", "Nichts Neues: alle bestaetigten DUB/SUB-Titel sind schon auf deinen Listen.")
            return
        if not dlg.yesno("Refract", "%d bestaetigte DUB/SUB-Titel auf deine Refract-Listen setzen?" % len(targets)):
            return
    res = _push_season_to_refract(api, targets, dub_set, sub_set)
    _save_local_saved(saved)
    try:
        _get_dub_ids(api, force_refresh=True)
    except Exception:
        pass
    dlg.ok("Refract", _season_push_summary(res))
    xbmc.executebuiltin("Container.Refresh")

def _make_qr_window(qr_png, bg_png, text):
    """Dunkles Vollbild-Fenster mit QR-Code und Hinweistext (erst bei Bedarf gebaut)."""
    class _QRWindow(xbmcgui.WindowDialog):
        def __init__(self):
            super(_QRWindow, self).__init__()
            self.closed = False
            self.addControl(xbmcgui.ControlImage(0, 0, 1280, 720, bg_png))
            self.addControl(xbmcgui.ControlImage(450, 40, 380, 380, qr_png))
            self.addControl(xbmcgui.ControlLabel(90, 440, 1100, 240, text, textColor="0xFFFFFFFF", alignment=2))

        def onAction(self, action):
            if action.getId() in (9, 10, 13, 92):   # Zurueck / Escape / Stop
                self.closed = True
                self.close()
    return _QRWindow()

def route_qr_key(_params):
    """API-Key per Handy eingeben: QR-Code scannen, Key einfuegen, fertig."""
    import qr
    from keyserver import KeyServer
    dlg = xbmcgui.Dialog()
    got = {}
    def store(key, tmdb=""):
        # Nur merken: gespeichert wird unten im Hauptthread, nachdem das Fenster zu ist
        got["key"], got["tmdb"] = key, tmdb
    try:
        ks = KeyServer(store, host_ip=xbmc.getIPAddress())
        log("QR-Key: lausche auf Port %d, URL %s (weitere IPs: %s)" % (ks.port, ks.url, ", ".join(ks.ips[1:]) or "-"))
    except Exception as err:
        log("QR-Key: Server nicht startbar: %s" % err)
        dlg.ok("Refract", "Der kleine Server fuer die Eingabe liess sich nicht starten:\n%s" % err)
        return
    os.makedirs(_PROFILE_DIR, exist_ok=True)
    qr_png = os.path.join(_PROFILE_DIR, "qr_key.png")
    bg_png = os.path.join(_PROFILE_DIR, "qr_bg.png")
    try:
        qr.make_png(ks.url, qr_png, scale=8)
        qr.make_solid_png(bg_png)
    except Exception as err:
        log("QR-Key: QR-Bild fehlgeschlagen: %s" % err)
        dlg.ok("Refract", "QR-Code konnte nicht erzeugt werden: %s" % err)
        return
    ks.start()
    text = ("Handy im selben WLAN (nicht mobile Daten/Gast-WLAN): QR-Code scannen, Key einfuegen, absenden.\n"
            "Oder im Browser oeffnen: %s\n" % ks.url)
    if ks.alt_urls:
        text += "Falls nicht erreichbar: %s\n" % "  oder  ".join(ks.alt_urls[:2])
    text += "Windows: Firewall-Frage fuer Kodi mit 'Privates Netzwerk zulassen' bestaetigen. Zurueck = abbrechen (max. 5 Min.)."
    win = _make_qr_window(qr_png, bg_png, text)
    win.show()
    mon = xbmc.Monitor()
    t0 = time.time()
    try:
        while not ks.received.is_set() and not win.closed and not mon.abortRequested() and time.time() - t0 < 300:
            xbmc.sleep(300)
    finally:
        try:
            win.close()
        except Exception:
            pass
        ks.stop()
        for f in (qr_png, bg_png):
            try:
                os.remove(f)
            except Exception:
                pass
    if got.get("key"):
        ok1 = secrets_store.save("api_key", got["key"])
        ok2 = True
        if got.get("tmdb"):
            ok2 = secrets_store.save("tmdb_api_key", got["tmdb"])
            _TMDB_KEY_CACHE["t"] = 0.0
        log("QR-Key: gespeichert (Einstellung api_key=%s, tmdb_api_key=%s; zusaetzlich im Profilordner)"
            % ("ok" if ok1 else "NICHT uebernommen", ("ok" if ok2 else "NICHT uebernommen") if got.get("tmdb") else "-"))
        msg = "Key gespeichert" + ("" if (ok1 and ok2) else " (Einstellungen zeigen ihn evtl. leer, wird trotzdem benutzt)")
        dlg.notification("Refract", msg, xbmcgui.NOTIFICATION_INFO)
        xbmc.executebuiltin("Container.Refresh")

def route_kodi_export(_params):
    """Gesehene Titel aus der Kodi-Bibliothek ins Refract-Konto uebertragen (mit Vorschau)."""
    from export_engine import KodiExporter
    from sync_engine import KodiLibrary, IDMap
    dlg = xbmcgui.Dialog()
    key = secrets_store.get("api_key")
    if not key:
        dlg.ok("Refract", "Kein API-Key gesetzt (Add-on-Einstellungen).")
        return
    api = RefractAPI(key, log, max_wait=120)
    monitor = xbmc.Monitor()
    prog = xbmcgui.DialogProgress()
    prog.create("Kodi \u2192 Refract", "Lese Kodi-Bibliothek und vergleiche mit Refract...")
    ex = KodiExporter(api, KodiLibrary(), IDMap(os.path.join(_PROFILE_DIR, "idmap.json")),
                      os.path.join(_PROFILE_DIR, "export_done.json"), log,
                      wait_fn=lambda secs: monitor.waitForAbort(secs) or prog.iscanceled(),
                      cancelled_fn=lambda: monitor.abortRequested() or prog.iscanceled())
    try:
        try:
            plan = ex.plan()
        finally:
            prog.close()
    except Exception as err:
        log("Kodi-Export Vorschau fehlgeschlagen: %s" % err)
        dlg.ok("Refract", "Vorschau fehlgeschlagen: %s" % err)
        return
    if not (plan["n_episodes"] or plan["movies"] or plan["unknown_titles"]):
        dlg.ok("Kodi \u2192 Refract", "Nichts zu tun.\n%d Eintraege sind bereits in Refract.%s" % (
            plan["already"], ("\n%d ohne TMDB/TVDB-ID in Kodi (nicht zuordenbar)." % len(plan["unmatched"])) if plan["unmatched"] else ""))
        return
    text = ("Neu zu uebertragen:\n- %d Episoden aus %d Serien\n- %d Filme\n"
            "Schon in Refract: %d\nOhne Datum in Kodi (bekommen das heutige): %d\n"
            "Nicht zuordenbar (keine ID): %d" % (plan["n_episodes"], len(plan["episodes"]), len(plan["movies"]),
                                                 plan["already"], plan["no_date"], len(plan["unmatched"])))
    if not dlg.yesno("Kodi \u2192 Refract: Vorschau", text + "\n\nJetzt uebertragen?"):
        return
    add_unknown = False
    if plan["unknown_titles"]:
        add_unknown = dlg.yesno("Merkliste", "%d Titel aus Kodi sind noch nicht in Refract (ungesehen).\n"
                                "Auf die Refract-Merkliste setzen?" % len(plan["unknown_titles"]))
    prog = xbmcgui.DialogProgress()
    prog.create("Kodi \u2192 Refract", "Uebertrage...")
    def on_progress(done, total, txt):
        prog.update(int(done * 100.0 / max(total, 1)), "%d / %d\n%s" % (done, total, txt))
    try:
        out = ex.run(plan, add_unknown=add_unknown, progress=on_progress)
    finally:
        prog.close()
    msg = "%d Episoden, %d Filme%s uebertragen." % (out["episodes"], out["movies"],
          (", %d Merklisten-Titel" % out["watchlist"]) if add_unknown else "")
    if out["failed"]:
        msg += "\nFehlgeschlagen: %d (z. B. %s)" % (len(out["failed"]), ", ".join(out["failed"][:3]))
    if out["aborted"]:
        msg += "\nAbgebrochen - beim naechsten Start geht es dort weiter."
    dlg.ok("Kodi \u2192 Refract", msg)

_GENRE_STATE_PATH = os.path.join(_PROFILE_DIR, "genre_sort.json")

def run_genre_sort(api, interactive=False, max_lookups=300, max_adds=150, cancelled_fn=None, progress_fn=None):
    """Sortiert Bibliothek + Merkliste in eigene Genre-Listen auf Refract (siehe genre_sort.py)."""
    from genre_sort import GenreSorter
    from genre_sort import parse_names
    def _txt(key, default):
        v = ADDON.getSetting(key)
        return default if v is None else v           # leer ist erlaubt (= kein Namensanfang / alle Genres)
    sorter = GenreSorter(api, fetch_tmdb_json, _GENRE_STATE_PATH, log,
                         prefix_movies=_txt("genre_prefix", ""), prefix_series=_txt("genre_prefix_series", "Anime "),
                         series_allow=parse_names(_txt("genre_series_lists", "Isekai, Drama")),
                         movie_allow=parse_names(_txt("genre_movie_lists", "")),
                         movie_first=_setting_bool("genre_movie_only_first", True),
                         anime_movie_list=_txt("genre_anime_movie_list", "Anime Filme"),
                         regular_movie_list=_regular_movie_list_name(),
                         cancelled_fn=cancelled_fn, progress_fn=progress_fn)
    res = sorter.run(max_lookups=max_lookups, max_adds=max_adds)
    log("Genre-Sortierung: %d Titel, %d neu bewertet, %d eingetragen, %d Listen neu, %d offen%s"
        % (res["titles"], res["new_genres"], res["added"], res["lists_created"], res["pending"],
           ", pausiert" if res["paused"] else ""))
    return res

def route_genre_sort(_params):
    """Menue: Titel jetzt in Genre-Listen sortieren (mit Fortschritt)."""
    dlg = xbmcgui.Dialog()
    key = secrets_store.get("api_key")
    if not key:
        dlg.ok("Refract", "Kein API-Key gesetzt (Add-on-Einstellungen).")
        return
    if not _tmdb_api_key():
        dlg.ok("Genre-Listen", "Dafuer wird dein TMDB-API-Key gebraucht (Add-on-Einstellungen).")
        return
    if not dlg.yesno("Genre-Listen auf Refract",
                     "Titel aus deiner Bibliothek und Merkliste kommen in normale Listen: Anime-Serien in "
                     "Listen wie [B]Anime Isekai[/B] und [B]Anime Drama[/B], Anime-Filme in [B]Anime Filme[/B] und [B]Anime Filme Drama[/B] usw., "
                     "Filme und andere Serien nach "
                     "ihrem ersten Genre (z. B. [B]Horror[/B]). Fehlende Listen werden angelegt "
                     "(Auswahl und Namen in den Einstellungen).\n\n"
                     "Das kann beim ersten Mal etwas dauern. Jetzt starten?"):
        return
    monitor = xbmc.Monitor()
    prog = xbmcgui.DialogProgress()
    prog.create("Genre-Listen", "Lese Bibliothek und Merkliste...")
    def on_progress(done, total, text):
        prog.update(int(done * 100.0 / max(total, 1)), "%d / %d\n%s" % (done, total, text))
    try:
        api = RefractAPI(key, log, max_wait=120)
        res = run_genre_sort(api, interactive=True, max_lookups=2000, max_adds=2000,
                             cancelled_fn=lambda: monitor.abortRequested() or prog.iscanceled(),
                             progress_fn=on_progress)
    except Exception as err:
        prog.close()
        log("Genre-Sortierung fehlgeschlagen: %s" % err)
        dlg.ok("Genre-Listen", "Fehlgeschlagen: %s" % err)
        return
    prog.close()
    msg = "%d Titel geprueft (davon %d Anime).\n%d Eintraege auf Genre-Listen gesetzt, %d Listen neu angelegt." % (
        res["titles"], res.get("anime", 0), res["added"], res["lists_created"])
    if res["failed"]:
        msg += "\nNicht eintragbar: %d (siehe Log)" % res["failed"]
    if res["paused"] and res["pending"]:
        msg += "\nPausiert (Rate-Limit/Abbruch): %d Eintraege folgen beim naechsten Lauf." % res["pending"]
    dlg.ok("Genre-Listen", msg)

def route_local_del(params):
    """Blendet einen Titel dauerhaft aus 'Neue Season' aus (kommt nicht wieder)."""
    tmdb_id = str(params.get("tmdb") or "")
    if tmdb_id:
        ignored = _load_season_ignored()
        ignored.add(tmdb_id)
        _save_season_ignored(ignored)
    saved = [x for x in _load_local_saved() if str((x.get("ids") or {}).get("tmdb") or "") != tmdb_id]
    _save_local_saved(saved)
    xbmc.executebuiltin("Container.Refresh")


def _update_season_entries(tmdb_id, updater):
    saved = _load_local_saved()
    hit = False
    for x in saved:
        if str((x.get("ids") or {}).get("tmdb") or "") == tmdb_id:
            updater(x)
            hit = True
    if hit:
        _save_local_saved(saved)
    return hit

def _remember_previous(x):
    """Merkt sich den automatischen Stand, damit 'Zuruecksetzen' ihn wiederherstellen kann."""
    if not x.get("_manual") and "_prev" not in x:
        x["_prev"] = {"lang": x.get("_lang"), "conf": x.get("_conf")}

def route_confirm_dub(params):
    """Von dir bestaetigt: Titel gilt als [DUB] und wird von News/AniSearch nicht mehr geaendert."""
    tmdb_id = str(params.get("tmdb") or "")

    def mark(x):
        _remember_previous(x)
        x["_lang"], x["_conf"], x["_manual"] = "dub", "ok", True
        x["_why"] = {"src": "manual"}
        x.pop("_via", None)

    if tmdb_id and _update_season_entries(tmdb_id, mark):
        xbmcgui.Dialog().notification("Refract Sync", "Als DUB bestaetigt")
        xbmc.executebuiltin("Container.Refresh")

def route_no_dub(params):
    """Blendet den AniSearch-Hinweis fuer diesen Titel aus (z. B. Synchro laeuft in deiner Quelle nicht)."""
    tmdb_id = str(params.get("tmdb") or "")

    def mark(x):
        x["_as_no"] = True

    if tmdb_id and _update_season_entries(tmdb_id, mark):
        xbmcgui.Dialog().notification("Refract Sync", "AniSearch-Hinweis ausgeblendet")
        xbmc.executebuiltin("Container.Refresh")


def _why_text(x):
    """Erklaert, warum ein Season-Titel seinen Status hat (Quelle, Name, Artikel, Satz, gesuchte Namen)."""
    lang, conf = x.get("_lang") or "other", x.get("_conf")
    label = {"dub": "DUB", "sub": "SUB", "other": "OFFEN"}.get(lang, lang.upper())
    label += "" if conf == "ok" or lang == "other" else " (vermutet)"
    if x.get("_manual"):
        label += ", von dir festgelegt"
    lines = ["Status: " + label]
    w = dict(x.get("_why") or {})
    recomputed = False
    names = []
    for t in [x.get("_season_title"), x.get("title")] + list(x.get("_names") or []):
        n = _norm_title(t or "")
        if len(n) >= 4 and n not in names:
            names.append(n)
    shown = []
    for n in names:                       # Skins zeigen CJK-Zeichen oft als Kaestchen
        clean = "".join(ch for ch in n if ord(ch) < 0x2E80)
        clean = _re.sub(r"\s+", " ", _re.sub(r"\s*-{2,}\s*", " ", clean)).strip(" -")
        if len(clean) >= 4 and clean not in shown:
            shown.append(clean)
    if not w and lang in ("dub", "sub") and conf == "ok" and not x.get("_manual"):
        try:      # aeltere Eintraege: mit den gespeicherten News jetzt nachsehen
            corpus = _build_news_corpus(_load_json_file(_A2Y_NEWS_CACHE_PATH, {}))
            cls, found = _classify_in_news_why(corpus, _name_variants(names))
            if found:
                w, recomputed = dict(found, src="news"), True
        except Exception as err:
            log("Warum: Nachpruefung fehlgeschlagen: %s" % err)
    src = w.get("src")
    if src == "news":
        lines.append("Quelle: Anime2You-News" + (" (jetzt neu nachgesehen)" if recomputed else ""))
    elif src == "a2y":
        lines.append("Quelle: gezielte Anime2You-Suche")
    elif src == "aniworld":
        lines.append("Quelle: AniWorld (%s von %s Folgen auf Deutsch)" % (w.get("dub", "?"), w.get("total", "?")))
    elif src == "restored":
        lines.append("Quelle: frueherer Stand (Beleg nicht mehr gespeichert)")
    elif src == "liste":
        lines.append("Quelle: deine Refract-Liste %s (gleiche TMDB-ID)" % (w.get("list") or ""))
    elif src == "manual":
        lines.append("Quelle: von dir festgelegt")
    elif conf != "ok" and lang != "other":
        lines.append("Quelle: Vermutung (laeuft bei Crunchyroll/Netflix/Amazon/HiDive, aber keine News dazu)")
    else:
        lines.append("Quelle: nicht belegt")
    if w.get("name"):
        lines.append("Treffer fuer den Namen: \u00bb%s\u00ab" % w["name"])
    if w.get("headline"):
        lines.append("Artikel: " + w["headline"])
    if w.get("link"):
        lines.append("Link: " + w["link"])
    if w.get("snippet"):
        lines.append("Satz: " + w["snippet"])
    lines.append("")
    lines.append("Gesuchte Namen: " + (", ".join(shown[:12]) if shown else "-"))
    asx = x.get("_as")
    lines.append("AniSearch: " + ({"dubbed": "deutsche Synchro vorhanden", "planned": "deutsche Synchro geplant",
                                   "paused": "Synchro pausiert", "canceled": "Synchro abgebrochen",
                                   "none": "keine deutsche Synchro bekannt"}.get(asx) or "nicht zugeordnet"))
    ids = x.get("ids") or {}
    lines.append("TMDB-ID: %s | AniList-ID: %s | MAL-ID: %s" % (ids.get("tmdb") or "-", x.get("_al_id") or "-", x.get("_mal_id") or "-"))
    return "\n".join(lines)

def route_why(params):
    tmdb_id = str(params.get("tmdb") or "")
    for x in _load_local_saved():
        if str((x.get("ids") or {}).get("tmdb") or "") == tmdb_id:
            xbmcgui.Dialog().textviewer("Warum? - %s" % (x.get("_season_title") or x.get("title") or tmdb_id), _why_text(x))
            return

def route_list_dubs(_params):
    """Titel deiner GER-SUB-Liste, bei denen AniSearch eine deutsche Synchro kennt."""
    art = _default_addon_art()
    rows = _list_hint_rows()
    if not rows:
        add_item("Keine Treffer - die Pruefung laeuft beim naechsten Season-Abgleich", {"mode": "noop"}, art=art)
    for tid, h in rows[:_LIST_VIEW_MAX]:
        add_title(_list_hint_item(tid, h), dub_ids=None)
    if len(rows) > _LIST_VIEW_MAX:
        add_item("... und %d weitere (Liste ist auf %d Eintraege begrenzt)" % (len(rows) - _LIST_VIEW_MAX, _LIST_VIEW_MAX),
                 {"mode": "noop"}, art=art)
    finish_dir(content="tvshows", sort=False)

def _update_list_hints(tid, updater):
    store = _load_json_file(_LIST_HINTS_PATH, {})
    if not store:
        return False
    updater(store, tid)
    _save_json_file(_LIST_HINTS_PATH, store)
    return True

def route_list_dub_no(params):
    tid = str(params.get("tmdb") or "")

    def upd(store, t):
        ign = set(store.get("ignored") or [])
        ign.add(t)
        store["ignored"] = sorted(ign)

    if tid and _update_list_hints(tid, upd):
        xbmcgui.Dialog().notification("Refract Sync", "Hinweis ausgeblendet")
        xbmc.executebuiltin("Container.Refresh")

def route_list_dub_push(params):
    """Setzt den Titel auf deine GER-DUB-Liste. Von GER-SUB entfernt ihn das Addon nicht."""
    tid = str(params.get("tmdb") or "")
    h = ((_load_json_file(_LIST_HINTS_PATH, {}).get("hints") or {}).get(tid))
    if not h:
        return
    dlg = xbmcgui.Dialog()
    detail = h.get("detail") or ""
    warn = ("\nAchtung: Nur Filme/OVA/Specials haben eine Synchro, nicht die Serie selbst." if h.get("status") == "extras" else "")
    if not dlg.yesno("Refract-Liste", "'%s' auf GER-DUB setzen?%s%s\nGesetzt wird dieser Listeneintrag als Ganzes (nicht einzelne Teile). "
                     "Auf GER-SUB bleibt er stehen (Entfernen geht nur in Refract)."
                     % (h.get("title") or tid, ("\nSynchro laut %s: %s" % (h.get("src") or "AniSearch", detail)) if detail else "", warn)):
        return
    api = get_api()
    dub_set, sub_set = _get_dub_ids(api, include_local=False)
    entry = {"type": h.get("type") or "show", "title": h.get("title") or tid, "ids": {"tmdb": tid}, "_lang": "dub"}
    res = _push_season_to_refract(api, [entry], dub_set, sub_set)
    dlg.ok("Refract-Liste", _season_push_summary(res))
    if res.get("list") or res.get("watchlist"):
        def upd(store, t):
            if t in (store.get("hints") or {}):
                store["hints"][t]["pushed"] = True
        _update_list_hints(tid, upd)
        xbmc.executebuiltin("Container.Refresh")

def route_not_dub(params):
    """Von dir korrigiert: laeuft bei dir nur als SUB. News, Anime2You und AniSearch aendern das nicht mehr."""
    tmdb_id = str(params.get("tmdb") or "")

    def mark(x):
        _remember_previous(x)
        x["_lang"], x["_conf"], x["_manual"], x["_as_no"] = "sub", "ok", True, True
        x["_why"] = {"src": "manual"}
        x.pop("_via", None)

    if tmdb_id and _update_season_entries(tmdb_id, mark):
        xbmcgui.Dialog().notification("Refract Sync", "Als SUB festgelegt")
        xbmc.executebuiltin("Container.Refresh")

def route_reset_auto(params):
    """Nimmt deine Festlegung zurueck: Markierung wird wieder automatisch bewertet."""
    tmdb_id = str(params.get("tmdb") or "")

    def mark(x):
        prev = x.pop("_prev", None) or {}
        for k in ("_manual", "_as_no", "_via", "_why"):
            x.pop(k, None)
        x["_lang"] = prev.get("lang") or "other"
        x["_conf"] = prev.get("conf") or "guess"

    if tmdb_id and _update_season_entries(tmdb_id, mark):
        try:      # sofort mit den gespeicherten News neu bewerten (ohne Netz)
            saved = _load_local_saved()
            if _reevaluate_saved(saved, _build_news_corpus(_load_json_file(_A2Y_NEWS_CACHE_PATH, {}))):
                _save_local_saved(saved)
        except Exception as err:
            log("Zuruecksetzen: Neubewertung uebersprungen (%s)" % err)
        xbmcgui.Dialog().notification("Refract Sync", "Wieder automatisch")
        xbmc.executebuiltin("Container.Refresh")

def route_season_changes(_params):
    """Ansicht 'Neu seit letztem Besuch': was sich bei den Season-Titeln geaendert hat."""
    art = _default_addon_art()
    data = _load_changes()
    last_seen = float(data.get("last_seen") or 0)
    events = sorted(data.get("events") or [], key=lambda e: float(e.get("ts") or 0), reverse=True)
    current = {str(_season_key(x)): x for x in _load_local_saved() if "_s_idx" in x}
    if not events:
        add_item("Noch nichts Neues - Aenderungen erscheinen nach dem naechsten Season-Abgleich",
                 {"mode": "noop"}, art=art)
    for ev in events:
        is_new = float(ev.get("ts") or 0) > last_seen
        age = _age_text(ev.get("ts"))
        entry = current.get(str(ev.get("key")))
        hint = ((_load_json_file(_LIST_HINTS_PATH, {}).get("hints") or {}).get(str(ev.get("tmdb")))
                if ev.get("kind") == "liste" else None)
        if hint:
            add_title(dict(_list_hint_item(str(ev.get("tmdb")), hint), _event_new=is_new,
                           _event_short="%s, %s" % (ev.get("short") or "", age), _event_short_age=age), dub_ids=None)
        elif entry:
            add_title(dict(entry, _event_new=is_new, _event_short="%s, %s" % (ev.get("short") or "", age),
                           _event_text=ev.get("text") or "", _event_short_age=age), dub_ids=None)
        else:
            label = ("[COLOR red][B]NEU[/B][/COLOR] " if is_new else "") + "%s [COLOR gold]· %s, %s[/COLOR]" % (
                ev.get("title") or "?", ev.get("short") or "", age)
            add_item(label, {"mode": "noop"}, art=art, info={"mediatype": "tvshow", "title": ev.get("title") or "?",
                                                           "plot": (ev.get("text") or "") + " (" + age + ")"})
    data["last_seen"] = time.time()
    _save_changes(data)
    finish_dir(content="tvshows", sort=False)


def _regular_movie_list_name():
    """Name der Sammelliste fuer normale Filme. Das Emoji steht nur hier im Code (nie in den Kodi-Einstellungen)."""
    try:
        name = (ADDON.getSettingString("genre_regular_movie_list") or "Movies").strip()
    except Exception:
        name = "Movies"
    return "Movies \U0001F37F" if name.lower() == "movies" else name

def route_awfull(_params):
    """Langer AniWorld-Abgleich: Season-Liste, SUB-Liste und DUB-Liste, bis alles faellige geprueft ist (abbrechbar)."""
    dlg = xbmcgui.Dialog()
    if not _aw_enabled():
        dlg.ok("AniWorld", "Bitte erst in den Einstellungen (Anime) 'Anime-Funktionen' und 'AniWorld deutsch synchro pruefen' einschalten.")
        return
    if not dlg.yesno("AniWorld: alles prüfen",
                     "Prüft alle fälligen Titel deiner Season-, SUB- und DUB-Liste bei AniWorld (ca. 1,5 s Pause pro Serie).\n"
                     "Das kann beim ersten Mal ein bis zwei Stunden dauern. Du kannst jederzeit abbrechen und später "
                     "weitermachen. Bei einer Sperre durch AniWorld stoppt der Lauf sofort.\nJetzt starten?"):
        return
    if _busy():
        dlg.ok("AniWorld: alles prüfen", "Gerade läuft noch ein Abgleich. Bitte in ein paar Minuten nochmal starten.")
        return
    if _aw_blocked():
        dlg.ok("AniWorld: alles prüfen", "AniWorld bremst gerade. Bitte in etwa %d Minuten nochmal starten." % (_aw_blocked() // 60 + 1))
        return
    n_sub = len(_load_json_file(_SUB_TITLES_PATH, {}))
    n_dub = len(_load_json_file(_DUB_TITLES_PATH, {}))
    n_season = len([x for x in _load_local_saved() if "_s_idx" in x])
    total = max(1, n_sub + n_dub + n_season)
    prog = xbmcgui.DialogProgress()
    prog.create("AniWorld: alles prüfen", "Starte ...")
    done0 = sum(1 for v in _load_json_file(_AW_DUB_PATH, {}).values() if isinstance(v, dict) and v.get("v") == 3)
    state = {"n": min(done0, total - 1), "cancel": False}      # schon geprueft: Zaehler startet dort, nicht bei 0
    def hook(title):
        state["n"] += 1
        prog.update(min(99, int(100 * state["n"] / total)), "Titel %d von etwa %d (schon geprüft: %d)\n%s" % (state["n"] + 1, total, done0, title or ""))
        if prog.iscanceled() or xbmc.Monitor().abortRequested():
            state["cancel"] = True
        return state["cancel"]
    _busy_set(6 * 3600)
    _AW_HOOK[0] = hook
    _AW_FAILED[0] = ""
    _aw_deadline(6 * 3600)
    log("AniWorld-Vollabgleich gestartet (etwa %d Titel)" % total)
    try:
        for name, fn in (("Season-Liste", lambda: _aniworld_track_season(100000)),
                         ("SUB-Liste", lambda: _check_list_dubs(force=False, budget=400, aw_left=100000)),
                         ("DUB-Liste", lambda: _aniworld_track_dublist(100000))):
            if state["cancel"]:
                break
            try:
                fn()
            except Exception as err:
                log("AniWorld-Vollabgleich (%s) Fehler: %s" % (name, err))
    finally:
        _busy_set(0)
        _AW_HOOK[0] = None
        _AW_DEADLINE[0] = 0.0
        prog.close()
    log("AniWorld-Vollabgleich beendet (%d Titel angefasst, abgebrochen: %s)" % (state["n"] - min(done0, total - 1), state["cancel"]))
    if _aw_blocked():
        dlg.ok("AniWorld: alles prüfen", "AniWorld hat gebremst, deshalb ist der Lauf angehalten. In etwa %d Minuten "
               "nochmal starten, dann geht es dort weiter." % (_aw_blocked() // 60 + 1))
        return
    if _AW_FAILED[0] and not state["cancel"]:
        dlg.ok("AniWorld: alles prüfen", "Nicht alles geprüft: bei '%s' gab es einen Fehler (Details im Log). "
               "Beim nächsten Start geht es weiter." % _AW_FAILED[0])
        return
    dlg.ok("AniWorld: alles prüfen", ("Abgebrochen. Insgesamt sind jetzt etwa %d von %d Titeln geprüft. Beim nächsten Start geht es dort weiter." % (state["n"], total)) if state["cancel"]
           else "Fertig: etwa %d Titel sind geprüft. Bereits geprüfte Titel werden erst wieder fällig, wenn ihre Prüfzeit um ist." % state["n"])

# ---------- Gesehen-Protokoll (mit Rueckgaengig) ----------

_LOG_WORDS = {"watched": "gesehen", "rewatch": "Wiederholung eingetragen", "again": "war schon gesehen",
              "unwatched": "auf ungesehen gesetzt", "skipped": "NICHT eingetragen"}

def episode_in_watched_cache(ids, season, number):
    """Steht die Folge im gespeicherten Gesehen-Verlauf? ids: {'refract':..,'tmdb':..,'tvdb':..}"""
    try:
        with open(_WATCHED_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        target = data["sets"] if (isinstance(data, dict) and "sets" in data) else data
        pair = [int(season), int(number)]
        for kind in ("refract", "tmdb", "tvdb"):
            value = ids.get(kind)
            if value and pair in (target.get("%s:%s" % (kind, value)) or []):
                return True
    except Exception:
        pass
    return False

def _log_manual_mark(params, watched, was_watched):
    """Eintrag fuer eine von Hand gesetzte Markierung."""
    try:
        import marklog
        name = params.get("title") or ("TMDB %s" % params.get("tmdb") if params.get("tmdb") else "Serie")
        action = ("again" if was_watched else "watched") if watched else "unwatched"
        marklog.add(_PROFILE_DIR, kind="episode", action=action, refract=params.get("refract"),
                    tmdb=params.get("tmdb") or None, tvdb=params.get("tvdb") or None,
                    season=int(params["season"]), number=int(params["number"]),
                    title="%s S%02dE%02d" % (name, int(params["season"]), int(params["number"])),
                    source="Von Hand (Kontextmen\u00fc)")
    except Exception as error:
        log("Protokoll nicht geschrieben: %s" % error)

def _log_label(e):
    when = time.strftime("%d.%m. %H:%M", time.localtime(e.get("ts") or 0))
    word = _LOG_WORDS.get(e.get("action"), e.get("action") or "")
    color = {"skipped": "khaki", "unwatched": "orange", "again": "gray"}.get(e.get("action"), "lime")
    label = "%s  %s - [COLOR %s]%s[/COLOR]" % (when, e.get("title") or "?", color, word)
    if e.get("undone"):
        label = "[COLOR dimgray]%s  %s - %s (r\u00fcckg\u00e4ngig gemacht)[/COLOR]" % (when, e.get("title") or "?", word)
    return label

def route_mark_log(_params):
    import marklog
    art = _default_addon_art()
    entries = marklog.load(_PROFILE_DIR)
    if not entries:
        add_item("Noch nichts im Protokoll (ab jetzt wird jede Markierung gemerkt)", {"mode": "noop"}, art=art)
    for e in entries:
        plot = "Ausl\u00f6ser: %s" % (e.get("source") or "-")
        if e.get("detail"):
            plot += "\n%s" % e["detail"]
        if e.get("action") == "skipped":
            plot += "\n\nAnklicken: trotzdem als gesehen eintragen."
        elif e.get("action") != "again" and not e.get("undone"):
            plot += "\n\nAnklicken: r\u00fcckg\u00e4ngig machen."
        add_item(_log_label(e), {"mode": "markundo", "id": e["id"]}, art=art, info={"plot": plot})
    finish_dir(content="files", sort=False)

def _resolve_for_log(api, e):
    """Refract-Id zu einem Protokolleintrag (beim Ueberspringen wird sie erst hier gesucht)."""
    if e.get("refract"):
        return e["refract"]
    movie = e.get("kind") == "movie"
    for kind, value in (("tmdb", e.get("tmdb")), ("imdb", e.get("imdb")), ("tvdb", e.get("tvdb"))):
        if not value or (movie and kind == "tvdb") or (not movie and kind == "imdb"):
            continue
        rid = api.resolve_refract_id(kind, value, title_type="movie" if movie else "show")
        if rid:
            return rid
    return None

def _mark_anyway(api, e):
    """'Trotzdem eintragen' fuer einen uebersprungenen Eintrag."""
    import marklog
    rid = _resolve_for_log(api, e)
    if not rid:
        xbmcgui.Dialog().ok("Gesehen-Protokoll", "Der Titel wurde bei Refract nicht gefunden.")
        return
    changes = {"refract": rid, "action": "watched", "source": "Nachtr\u00e4glich von Hand"}
    if e.get("kind") == "movie":
        res = api.mark_movie_play(rid) or {}
        changes["play_id"] = (res.get("play") or {}).get("id")
        if res.get("result") == "duplicate":
            changes["action"] = "again"
        clear_completed_cache()
    else:
        ids = {"refract": rid, "tmdb": e.get("tmdb"), "tvdb": e.get("tvdb")}
        if episode_in_watched_cache(ids, e["season"], e["number"]):
            changes["action"] = "again"
        api.mark_episode(rid, e["season"], e["number"], watched=True)
        update_watched_cache(ids, e["season"], e["number"], watched=True)
    marklog.update(_PROFILE_DIR, e["id"], **changes)
    xbmcgui.Dialog().notification("Refract Sync", "Als gesehen eingetragen")

def route_mark_undo(params):
    import marklog
    dlg = xbmcgui.Dialog()
    e = marklog.get(_PROFILE_DIR, params.get("id"))
    if not e:
        return
    title, action = e.get("title") or "?", e.get("action")
    if e.get("undone"):
        dlg.ok("Gesehen-Protokoll", "Schon r\u00fcckg\u00e4ngig gemacht.")
        return
    if action == "again":
        dlg.ok("Gesehen-Protokoll", "%s war schon vorher als gesehen markiert - dabei wurde nichts ge\u00e4ndert." % title)
        return
    api = get_api()
    try:
        if action == "skipped":
            if dlg.yesno("Gesehen-Protokoll", "%s wurde nicht eingetragen:\n%s\n\nTrotzdem als gesehen eintragen?"
                         % (title, e.get("detail") or "")):
                _mark_anyway(api, e)
                invalidate_upnext()
                xbmc.executebuiltin("Container.Refresh")
            return
        question = {"watched": "wieder auf ungesehen setzen?", "rewatch": "die Wiederholung wieder entfernen?",
                    "unwatched": "wieder als gesehen eintragen?"}.get(action)
        if not question or not dlg.yesno("Gesehen-Protokoll", "%s\n%s" % (title, question)):
            return
        rid = _resolve_for_log(api, e)
        if not rid:
            dlg.ok("Gesehen-Protokoll", "Der Titel wurde bei Refract nicht gefunden.")
            return
        ids = {"refract": rid, "tmdb": e.get("tmdb"), "tvdb": e.get("tvdb")}
        if e.get("kind") == "movie":
            if not e.get("play_id"):
                dlg.ok("Gesehen-Protokoll", "Zu diesem Eintrag fehlt die Nummer des Aufrufs - bitte in Refract l\u00f6schen.")
                return
            api.remove_movie_play(e["play_id"])
            clear_completed_cache()
        elif action == "rewatch":
            if not e.get("rewatch_id"):
                dlg.ok("Gesehen-Protokoll", "Zu diesem Eintrag fehlt die Nummer der Wiederholung - bitte in Refract l\u00f6schen.")
                return
            api.remove_rewatch(e["rewatch_id"])
        elif action == "unwatched":
            api.mark_episode(rid, e["season"], e["number"], watched=True)
            update_watched_cache(ids, e["season"], e["number"], watched=True)
        else:
            api.mark_episode(rid, e["season"], e["number"], watched=False)
            update_watched_cache(ids, e["season"], e["number"], watched=False)
    except RefractError as error:
        if "remove_rewatches_first" in (error.detail or ""):
            dlg.ok("Gesehen-Protokoll", "Von diesem Film gibt es sp\u00e4tere Wiederholungen - nimm zuerst die zur\u00fcck.")
        else:
            dlg.ok("Gesehen-Protokoll", "Refract hat abgelehnt: %s (%s)" % (error.detail or error.code, error.status))
        return
    marklog.update(_PROFILE_DIR, e["id"], undone=True)
    invalidate_upnext()
    dlg.notification("Refract Sync", "R\u00fcckg\u00e4ngig gemacht")
    xbmc.executebuiltin("Container.Refresh")

# ---------- Fortsetzen (eigene gemerkte Stellen) ----------

_RESUME_MEMO = {}

def _resume_all():
    if "d" not in _RESUME_MEMO:
        try:
            import resumepoints
            _RESUME_MEMO["d"] = resumepoints.load(_PROFILE_DIR) if ADDON.getSettingInt("resume_mode") > 0 else {}
        except Exception:
            _RESUME_MEMO["d"] = {}
    return _RESUME_MEMO["d"]

def _resume_note(kind, tmdb, season=None, number=None):
    """'weiter bei 12:34' oder ''."""
    try:
        import resumepoints
        if not tmdb or (kind == "episode" and (season is None or number is None)):
            return ""
        e = _resume_all().get(resumepoints.key(kind, tmdb, season, number))
        return "weiter bei %s" % resumepoints.fmt(e["pos"]) if e else ""
    except Exception:
        return ""

def route_resume_list(_params):
    import resumepoints
    base = _default_addon_art()
    entries = sorted(resumepoints.load(_PROFILE_DIR).items(), key=lambda kv: kv[1].get("ts") or 0, reverse=True)
    if not entries:
        add_item("Nichts angefangen", {"mode": "noop"}, art=base)
    for k, e in entries:
        tmdb, movie = e.get("tmdb"), e.get("kind") == "movie"
        meta = get_tmdb_meta("movie" if movie else "show", tmdb) if tmdb else {}
        art = dict(base)
        if meta.get("poster"):
            art["poster"] = art["thumb"] = art["icon"] = meta["poster"]
        if meta.get("fanart"):
            art["fanart"] = meta["fanart"]
        name = e.get("label") or e.get("title") or ("TMDB %s" % tmdb)
        label = "%s  [COLOR yellow](weiter bei %s von %s)[/COLOR]" % (
            name, resumepoints.fmt(e.get("pos")), resumepoints.fmt(e.get("total")))
        target = {"mode": "play", "type": "movie" if movie else "show", "tmdb_id": str(tmdb), "title": e.get("title") or ""}
        if not movie:
            target.update({"season": str(e.get("season")), "number": str(e.get("number"))})
        ctx = [("Aus Weiterschauen entfernen", "RunPlugin(%s)" % build_url({"mode": "resumedrop", "key": k}))]
        plot = "Zuletzt am %s.\n\n%s" % (time.strftime("%d.%m. %H:%M", time.localtime(e.get("ts") or 0)), meta.get("plot") or "")
        add_item(label, target, art=art, info={"plot": plot}, context=ctx)
    finish_dir(content="videos", sort=False)

def route_resume_drop(params):
    import resumepoints
    if resumepoints.drop(_PROFILE_DIR, params.get("key") or ""):
        xbmcgui.Dialog().notification("Refract", "Entfernt")
    xbmc.executebuiltin("Container.Refresh")

# ---------- DUB/SUB-Widersprueche ----------

_CONFLICT_IGNORE_PATH = os.path.join(_PROFILE_DIR, "conflict_ignore.json")

_CONFLICT_WORDS = {"both": "DUB und SUB", "listdub": "DUB-Liste ohne deutsche Folge",
                   "seasondub": "Season: DUB, aber keine deutsche Folge", "seasonsub": "Season: SUB, aber deutsche Folgen"}

def _aw_surely_no_dub(e):
    """AniWorld hat alle Staffeln geprueft und nirgends eine deutsche Folge gefunden."""
    seasons = [v for k, v in (e.get("seasons") or {}).items() if k != "0"]
    return (bool(seasons) and sum(v[1] for v in seasons) > 0
            and all(not v[0] and (len(v) < 3 or v[2]) for v in seasons))

def _aw_season_state(e, x):
    """'dub', 'nodub' oder None (unbekannt) fuer die Staffel eines Season-Eintrags (Nummer wie beim Markieren)."""
    seasons = {k: v for k, v in (e.get("seasons") or {}).items() if k != "0"}
    if not seasons:
        return None
    want = _season_no_from_title(x.get("_season_title") or x.get("title"))
    if want is None:
        want = max(int(k) for k in seasons)
    v = seasons.get(str(want))
    if not v:
        return None
    if v[0] > 0:
        return "dub"
    return "nodub" if v[1] and (len(v) < 3 or v[2]) else None

def _conflicts():
    """Widersprueche zwischen deinen Refract-Listen, den Season-Eintraegen und AniWorld (nur Speicher, kein Netz)."""
    dub, sub = _get_dub_ids(None, include_local=False)
    dub_t = {i for k, i in dub if k == "tmdb"}
    sub_t = {i for k, i in sub if k == "tmdb"}
    dub_names = _load_json_file(_DUB_TITLES_PATH, {})
    sub_names = _load_json_file(_SUB_TITLES_PATH, {})
    saved = _load_local_saved()
    ignore = set(_load_json_file(_CONFLICT_IGNORE_PATH, []))
    rows = []

    def name_of(tid):
        for source in (dub_names, sub_names):
            if (source.get(tid) or {}).get("title"):
                return source[tid]["title"]
        for x in saved:
            if str((x.get("ids") or {}).get("tmdb") or "") == tid:
                return x.get("title") or "TMDB %s" % tid
        return "TMDB %s" % tid

    def add(kind, tid, text, title=None):
        if "%s:%s" % (kind, tid) not in ignore:
            rows.append({"kind": kind, "tmdb": tid, "title": title or name_of(tid), "text": text})

    for tid in sorted(dub_t & sub_t):
        a, b = (dub_names.get(tid) or {}).get("type"), (sub_names.get(tid) or {}).get("type")
        if a and b and a != b:
            continue                      # Film und Serie mit derselben Nummer: zwei verschiedene Titel
        add("both", tid, "Steht auf deiner DUB- und auf deiner SUB-Liste.")
    for tid in sorted(dub_t - sub_t):
        if (dub_names.get(tid) or {}).get("type") == "movie":
            continue
        e = _aw_info(tid)
        if e and _aw_surely_no_dub(e):
            add("listdub", tid, "Steht auf deiner DUB-Liste, AniWorld kennt aber keine deutsche Folge (%d Folgen gepr\u00fcft). "
                                "Vielleicht gibt es die Synchro nur bei einem anderen Anbieter, oder der AniWorld-Name ist falsch." % e["total"])
    done = set()
    for x in saved:
        tid = str((x.get("ids") or {}).get("tmdb") or "")
        if not tid or tid in done or x.get("_manual") or x.get("type") == "movie" or x.get("_lang") not in ("dub", "sub"):
            continue
        done.add(tid)
        e = _aw_info(tid)
        state = _aw_season_state(e, x) if e else None
        title = x.get("_season_title") or x.get("title")
        if x["_lang"] == "dub" and state == "nodub":
            add("seasondub", tid, "In der Season-Liste als DUB, AniWorld hat f\u00fcr diese Staffel noch keine deutsche Folge.", title)
        elif x["_lang"] == "sub" and state == "dub":
            add("seasonsub", tid, "In der Season-Liste als SUB, AniWorld hat f\u00fcr diese Staffel aber deutsche Folgen.", title)
    return rows

# ---------- Anime-Filme: deutsche Fassung auf AniWorld ----------
_MOVIE_DUB_PATH = os.path.join(_PROFILE_DIR, "movie_dub.json")
_MOVIE_DUB_WORDS = {"dub": "[COLOR lime]AniWorld: deutsch[/COLOR]", "sub": "[COLOR orange]AniWorld: kein Dub[/COLOR]",
                    "fehlt": "[COLOR red]nicht auf AniWorld gefunden[/COLOR]",
                    "unklar": "[COLOR gray]AniWorld: Sprache nicht lesbar[/COLOR]"}

def _listed_anime_movies():
    """[(tmdb, Titel, 'dub'|'sub')] der Anime-Filme auf deinen DUB- und SUB-Listen (aus dem Speicher)."""
    out = {}
    for lang, path in (("sub", _SUB_TITLES_PATH), ("dub", _DUB_TITLES_PATH)):
        for tid, t in _load_json_file(path, {}).items():
            if isinstance(t, dict) and t.get("type") == "movie":
                out[tid] = (t.get("title") or "TMDB %s" % tid, lang)
    prefetch_tmdb([{"ids": {"tmdb": tid}, "type": "movie"} for tid in out])
    return sorted(((tid, title, lang) for tid, (title, lang) in out.items()
                   if get_tmdb_meta("movie", tid).get("is_anime")), key=lambda x: x[1].lower())

def _movie_dub_state(tid, title):
    """Eintrag zu einem Film, oder None wenn AniWorld gerade nicht antwortet (dann nichts merken)."""
    found = _movie_slug_episode(tid, title)
    if _aw_blocked() or _ANIWORLD_OFFLINE:
        return None
    entry = {"ts": time.time(), "state": "fehlt", "title": title}
    if found:
        slug, number, season = found
        entry.update({"slug": slug, "num": number})
        try:
            codes = _episode_codes(slug, season, number, {})
            entry["state"] = "unklar" if codes is None else "dub" if "dub" in codes else "sub"
        except urllib.error.HTTPError as error:
            if error.code != 404:
                return None
        except Exception as error:
            log("AniWorld-Film '%s': %s" % (title, error))
            return None
    return entry

def route_filmdubcheck(params):
    """Prueft die Anime-Filme deiner DUB-/SUB-Listen (oder einen einzelnen) bei AniWorld."""
    dlg = xbmcgui.Dialog()
    if not _aw_enabled():
        dlg.ok("Anime-Filme", "Bitte erst in den Einstellungen (Anime) die AniWorld-Pr\u00fcfung einschalten.")
        return
    one = str(params.get("tmdb") or "")
    bar = xbmcgui.DialogProgress()
    bar.create("Anime-Filme pr\u00fcfen", "Lese deine Listen ...")
    stopped = False
    try:
        _get_dub_ids(get_api(), force_refresh=True, include_local=False)
        cache = _load_json_file(_MOVIE_DUB_PATH, {})
        films = _listed_anime_movies()
        if one:
            todo = [f for f in films if f[0] == one]
        else:                       # deutsch Bestaetigtes 90 Tage, den Rest nach 7 Tagen erneut
            todo = [f for f in films if time.time() - float((cache.get(f[0]) or {}).get("ts") or 0)
                    > (90 if (cache.get(f[0]) or {}).get("state") == "dub" else 7) * 86400]
        for index, (tid, title, _lang) in enumerate(todo):
            if bar.iscanceled() or xbmc.Monitor().waitForAbort(1.5):
                break
            bar.update(int(100.0 * index / max(1, len(todo))), "%d von %d: %s" % (index + 1, len(todo), title))
            entry = _movie_dub_state(tid, title)
            if entry is None:
                stopped = True
                break
            cache[tid] = entry
            _save_json_file(_MOVIE_DUB_PATH, cache)
    finally:
        bar.close()
    if stopped:
        dlg.ok("Anime-Filme", "AniWorld antwortet gerade nicht oder bremst. Sp\u00e4ter nochmal starten, "
                              "dann geht es dort weiter.")
    xbmc.executebuiltin("Container.Refresh")

def route_filmdub(_params):
    art = _default_addon_art()
    cache = _load_json_file(_MOVIE_DUB_PATH, {})
    films = _listed_anime_movies()
    add_item("Jetzt pr\u00fcfen (%d Anime-Filme auf deinen Listen)" % len(films), {"mode": "filmdubcheck"}, art=art)
    order = {"sub": 0, "fehlt": 1, "unklar": 2, None: 3, "dub": 4}
    for tid, title, lang in sorted(films, key=lambda f: (order.get((cache.get(f[0]) or {}).get("state"), 3),
                                                         f[2] != "dub", f[1].lower())):
        e = cache.get(tid) or {}
        word = _MOVIE_DUB_WORDS.get(e.get("state"), "[COLOR gray]noch nicht gepr\u00fcft[/COLOR]")
        label = "%s  |  Liste: %s  |  %s" % (title, "DUB" if lang == "dub" else "SUB", word)
        plot = "Anklicken: diesen Film neu pr\u00fcfen."
        if e.get("slug"):
            plot = "Gefunden als %s (Nr. %s). Passt das nicht, ist die Zuordnung falsch.\n\n%s" % (e["slug"], e.get("num"), plot)
        meta = get_tmdb_meta("movie", tid)
        item_art = dict(art, poster=meta["poster"], thumb=meta["poster"]) if meta.get("poster") else art
        add_item(label, {"mode": "filmdubcheck", "tmdb": tid}, art=item_art, info={"title": label, "plot": plot})
    finish_dir(content="files", sort=False)

def route_conflicts(_params):
    art = _default_addon_art()
    rows = _conflicts()
    add_item("Anime-Filme: deutsche Fassung auf AniWorld", {"mode": "filmdub"}, art=art, is_folder=True)
    if not _aw_enabled():
        add_item("[COLOR gray]AniWorld-Pr\u00fcfung ist aus - nur deine Listen werden verglichen[/COLOR]", {"mode": "noop"}, art=art)
    try:
        n_list = sum(1 for _, h in _list_hint_rows() if h.get("status") == "dubbed")
    except Exception:
        n_list = 0
    if n_list:
        add_item("SUB-Liste: %d Titel haben inzwischen eine Synchro [COLOR lime](ansehen)[/COLOR]" % n_list,
                 {"mode": "listdubs"}, art=art, is_folder=True)
    if not rows:
        add_item("Keine Widerspr\u00fcche gefunden", {"mode": "noop"}, art=art)
    for r in rows:
        add_item("%s  [COLOR yellow](%s)[/COLOR]" % (r["title"], _CONFLICT_WORDS[r["kind"]]),
                 {"mode": "conflictfix", "tmdb": r["tmdb"], "kind": r["kind"]}, art=art,
                 info={"plot": r["text"] + "\n\nAnklicken zum Beheben."})
    finish_dir(content="files", sort=False)

def _save_lang_pref(tmdb_id, value):
    try:
        with open(_langpref_file(), "r", encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        data = {}
    data[str(tmdb_id)] = value
    _save_json_file(_langpref_file(), data)

def _ignore_conflict(kind, tid):
    data = _load_json_file(_CONFLICT_IGNORE_PATH, [])
    data.append("%s:%s" % (kind, tid))
    _save_json_file(_CONFLICT_IGNORE_PATH, data)

def _remove_from_lang_list(tid, which, title):
    """Titel aus deinen DUB- bzw. SUB-Listen auf Refract entfernen (nach Rueckfrage)."""
    api = get_api()
    dub_lists, sub_lists = _find_lang_lists(api)
    found = []
    for lid, name in (dub_lists if which == "dub" else sub_lists):
        for item in api.list_items(lid):
            ids = item.get("ids") or {}
            if str(ids.get("tmdb")) == tid and ids.get("refract"):
                found.append((lid, name, ids["refract"]))
                break
    if not found:
        xbmcgui.Dialog().notification("Refract Sync", "Nicht (mehr) auf der Liste gefunden")
    else:
        if not xbmcgui.Dialog().yesno("Von der Liste entfernen", "%s wirklich von \u00bb%s\u00ab entfernen?"
                                      % (title, ", ".join(name for _, name, _ in found))):
            return
        for lid, _name, rid in found:
            api.remove_from_list(lid, rid)
        xbmcgui.Dialog().notification("Refract Sync", "Von der Liste entfernt")
    _get_dub_ids(api, force_refresh=True)

def _recheck_aniworld(tid, title):
    """AniWorld-Stand eines Titels sofort neu holen (auch die 'nicht deutsch'-Merker dieser Serie verwerfen)."""
    if not _aw_enabled():
        xbmcgui.Dialog().notification("Refract", "AniWorld-Pr\u00fcfung ist in den Einstellungen aus")
        return
    cache = _load_json_file(_AW_DUB_PATH, {})
    entry = cache.get(tid)
    slugs = _load_slugs().get(str(tid))
    slug = (slugs[0] if isinstance(slugs, list) and slugs else slugs) or (entry or {}).get("slug") or ""
    if slug:
        ep_cache = _load_eplang()
        gone = [k for k, v in ep_cache.items() if k.startswith(slug + "|") and "dub" not in (v.get("c") or [])]
        store.delete_json(_EPLANG_PATH, gone)
        _forget_aw_state([slug])                    # auch die Folgenliste frisch holen
    if entry:
        entry["next"], entry["nm"] = 0, 1
        if not entry.get("total"):
            cache.pop(tid, None)
            store.delete_json(_AW_DUB_PATH, [tid])  # auch in der Datei loeschen
    progress = xbmcgui.DialogProgress()
    progress.create("AniWorld", "Pr\u00fcfe %s ..." % title)
    try:
        _aw_deadline(90)
        fresh = _aw_refresh(cache, tid, title, {"left": 30})
        _aw_flush(cache)
    finally:
        _AW_DEADLINE[0] = 0
        progress.close()
    if fresh and fresh.get("total"):
        text = _aw_summary(fresh.get("seasons")) or "%d von %d auf Deutsch" % (fresh.get("dub", 0), fresh["total"])
    else:
        text = "Nicht auf AniWorld gefunden"
    xbmcgui.Dialog().ok(title, text)

def route_awrecheck(params):
    """Aus Up Next: AniWorld-Stand dieser Serie sofort neu holen und die Ansicht neu laden."""
    tid = str(params.get("tmdb") or "")
    if tid:
        _recheck_aniworld(tid, params.get("title") or "Serie")
        xbmc.executebuiltin("Container.Refresh")

def route_conflict_fix(params):
    tid, kind = str(params.get("tmdb") or ""), params.get("kind") or ""
    row = next((r for r in _conflicts() if r["tmdb"] == tid and r["kind"] == kind), None)
    if not row:
        xbmc.executebuiltin("Container.Refresh")
        return
    title = row["title"]

    def set_pref(value, word):
        _save_lang_pref(tid, value)
        _ignore_conflict(kind, tid)
        xbmcgui.Dialog().notification("Refract", "Wiedergabe: %s" % word)

    def rename():
        route_setslug({"tmdb_id": tid})
        _recheck_aniworld(tid, title)

    actions = []
    if kind == "both":
        actions += [("Von der SUB-Liste entfernen (bleibt DUB)", lambda: _remove_from_lang_list(tid, "sub", title)),
                    ("Von der DUB-Liste entfernen (bleibt SUB)", lambda: _remove_from_lang_list(tid, "dub", title))]
    elif kind == "listdub":
        actions.append(("Von der DUB-Liste entfernen", lambda: _remove_from_lang_list(tid, "dub", title)))
    elif kind == "seasondub":
        actions.append(("Season-Eintrag auf SUB setzen", lambda: route_not_dub({"tmdb": tid})))
    elif kind == "seasonsub":
        actions.append(("Season-Eintrag auf DUB setzen", lambda: route_confirm_dub({"tmdb": tid})))
    actions += [
        ("AniWorld f\u00fcr diesen Titel neu pr\u00fcfen", lambda: _recheck_aniworld(tid, title)),
        ("AniWorld-Namen \u00e4ndern und neu pr\u00fcfen", rename),
        ("Wiedergabe immer Deutsch (Dub)", lambda: set_pref("dub", "Deutsch (Dub)")),
        ("Wiedergabe immer Japanisch mit Untertiteln (Sub)", lambda: set_pref("sub", "Japanisch mit Untertiteln")),
        ("Nicht mehr anzeigen", lambda: _ignore_conflict(kind, tid)),
    ]
    choice = xbmcgui.Dialog().select(title, [label for label, _ in actions])
    if choice < 0:
        return
    actions[choice][1]()
    xbmc.executebuiltin("Container.Refresh")

# ---------- Einrichtung pruefen ----------

def _check_site(url):
    """(Zustand, Zusatz) fuer eine Webseite."""
    try:
        _http_text(url, 8)
        return "ok", "erreichbar"
    except urllib.error.HTTPError as error:
        if error.code in (403, 429, 503):
            return "warn", "lehnt gerade ab (HTTP %s), sp\u00e4ter nochmal versuchen" % error.code
        return "warn", "antwortet mit HTTP %s" % error.code
    except Exception as error:
        return "bad", "nicht erreichbar (%s)" % type(error).__name__

def _setup_checks(step=lambda text: None):
    """Liste (Zustand, Text) mit Zustand ok / bad / warn / info. Schreibt nichts und gibt keine Schluessel aus."""
    out = []
    step("Refract")
    if not secrets_store.get("api_key"):
        out.append(("bad", "Refract-API-Key fehlt - im Men\u00fc \u00bbAPI-Key per Handy eingeben\u00ab"))
    else:
        api = get_api()
        denied = []
        state = None
        for label, path in (("Listen (lists:read)", "/lists"), ("Verlauf (history:read)", "/history/episodes"),
                            ("Bibliothek (library:read)", "/library")):
            try:
                api._request("GET", path, params={"limit": 1})
            except RefractError as error:
                if error.status == 401:
                    state = ("bad", "Refract: der API-Key wird abgelehnt (401) - neuen Key eingeben")
                    break
                if error.status == 403:
                    denied.append(label)
                    continue
                state = ("warn", "Refract: %s (%s)" % (error.detail or error.code, error.status))
                break
        if state:
            out.append(state)
        else:
            out.append(("ok", "Refract erreichbar, API-Key angenommen"))
            if denied:
                out.append(("bad", "Dem API-Key fehlen Leserechte: %s" % ", ".join(denied)))
            out.append(("info", "Schreibrechte (history, lists, ratings) lassen sich ohne Eintragen nicht pr\u00fcfen"))
    step("TMDB")
    if not _tmdb_api_key():
        out.append(("bad", "TMDB-API-Key fehlt (Einstellungen oder QR-Eingabe) - ohne ihn keine Staffeln/Poster"))
    else:
        try:
            fetch_tmdb_json("configuration")
            out.append(("ok", "TMDB erreichbar, API-Key angenommen"))
        except urllib.error.HTTPError as error:
            out.append(("bad" if error.code == 401 else "warn", "TMDB antwortet mit HTTP %s%s" % (
                error.code, " - API-Key pr\u00fcfen" if error.code == 401 else "")))
        except Exception as error:
            out.append(("warn", "TMDB nicht erreichbar (%s)" % type(error).__name__))
    step("Add-ons")
    anime = _anime_on()
    for addon_id, name, needed, why in (
            ("plugin.video.themoviedb.helper", "TMDb Helper", True, "die Wiedergabe"),
            ("plugin.video.xstream", "xStream", _setting_bool("anime_via_xstream", False), "Anime \u00fcber AniWorld")):
        installed = xbmc.getCondVisibility("System.HasAddon(%s)" % addon_id)
        enabled = installed and xbmc.getCondVisibility("System.AddonIsEnabled(%s)" % addon_id)
        if enabled:
            out.append(("ok", "%s installiert" % name))
        elif needed:
            out.append(("bad", "%s %s - wird f\u00fcr %s gebraucht" % (name, "ist deaktiviert" if installed else "fehlt", why)))
        else:
            out.append(("info", "%s %s (bei deinen Einstellungen nicht n\u00f6tig)" % (name, "deaktiviert" if installed else "nicht installiert")))
    if anime:
        step("AniWorld / Anime2You")
        for name, url in (("AniWorld", "https://aniworld." + "to/"), ("Anime2You", _A2Y_BASE + "/")):
            state, extra = _check_site(url)
            out.append((state, "%s %s" % (name, extra)))
    step("Daten")
    for name, path in (("DUB/SUB-Listen", _DUB_SUB_CACHE_PATH), ("Gesehen-Verlauf", _WATCHED_CACHE_PATH)):
        try:
            hours = (time.time() - os.path.getmtime(path)) / 3600.0
            out.append(("ok" if hours < 48 else "warn", "%s geladen vor %s" % (
                name, "%d Stunden" % hours if hours < 48 else "%d Tagen" % (hours / 24))))
        except OSError:
            out.append(("warn", "%s noch nie geladen (kommt beim n\u00e4chsten Abgleich)" % name))
    try:
        on = lambda key: "an" if ADDON.getSettingBool(key) else "aus"
        mode = {0: "aus", 1: "fragen", 2: "automatisch"}.get(ADDON.getSettingInt("resume_mode"), "?")
        out.append(("info", "Automatisch als gesehen: %s | Auto-Sync: %s | Fortsetzen: %s | Anime-Funktionen: %s"
                    % (on("scrobble_enabled"), on("pull_enabled"), mode, "an" if anime else "aus")))
    except Exception:
        pass
    return out

def route_setup_check(_params):
    progress = xbmcgui.DialogProgress()
    progress.create("Einrichtung pr\u00fcfen", "Starte ...")
    try:
        checks = _setup_checks(lambda text: progress.update(0, "Pr\u00fcfe %s ..." % text))
    finally:
        progress.close()
    words = {"ok": "[COLOR lime][B]OK[/B][/COLOR]    ", "bad": "[COLOR red][B]FEHLT[/B][/COLOR]  ",
             "warn": "[COLOR yellow][B]ACHTUNG[/B][/COLOR]  ", "info": "[COLOR gray]Info[/COLOR]    "}
    text = "\n".join(words[state] + line for state, line in checks)
    log("Einrichtung: " + " | ".join("%s: %s" % (state, line) for state, line in checks))
    xbmcgui.Dialog().textviewer("Einrichtung pr\u00fcfen", text)

_WAITING = None

def _waiting_ids():
    """Nur neu gelesen, wenn sich die Datei geaendert hat (lange Listen, wiederverwendeter Kodi-Interpreter)."""
    global _WAITING
    try:
        stamp = os.stat(os.path.join(_PROFILE_DIR, "waitlist.json")).st_mtime_ns
    except OSError:
        stamp = 0
    if _WAITING is None or _WAITING[0] != stamp:
        _WAITING = (stamp, set(extras.wait_titles(_PROFILE_DIR)))
    return _WAITING[1]

def _dub_list_tmdb():
    raw = _load_json_file(_DUB_SUB_CACHE_PATH, {})
    return {str(x[1]) for x in raw.get("dub", []) if len(x) == 2 and x[0] == "tmdb"}

def _store_airing(saved, media_by_id):
    """Merkt sich die naechste Sendezeit (Japan) fuer die Ansicht 'Diese Woche'."""
    for x in saved:
        media = media_by_id.get(str(x.get("_al_id") or ""))
        if not media:
            continue
        nxt = media.get("nextAiringEpisode") or {}
        if nxt.get("airingAt"):
            x["_next_at"], x["_next_ep"] = nxt["airingAt"], nxt.get("episode")
        else:
            x.pop("_next_at", None)
            x.pop("_next_ep", None)

def _check_waitlist(saved):
    try:
        hints = _load_json_file(_LIST_HINTS_PATH, {}).get("hints") or {}
        found = extras.wait_check(_PROFILE_DIR, _dub_list_tmdb(), saved, hints)
        if not found:
            return
        now = time.time()
        _append_changes([{"ts": now, "key": "wait:" + tid, "tmdb": tid, "title": title, "kind": "wait",
                          "short": "jetzt auf Deutsch", "text": "Du hast darauf gewartet: jetzt auf Deutsch (%s)" % src}
                         for tid, title, src in found], now)
        xbmcgui.Dialog().notification("Jetzt auf Deutsch", _short_names([t for _, t, _ in found]), time=10000)
    except Exception as err:
        log("Warteliste uebersprungen: %s" % err)

def route_wait_add(params):
    tid = str(params.get("tmdb") or "")
    if not tid:
        return
    extras.wait_add(_PROFILE_DIR, tid, params.get("title") or tid, params.get("type") or "show")
    xbmcgui.Dialog().notification("Refract Sync", "Du wirst benachrichtigt, sobald es deutsch ist")
    xbmc.executebuiltin("Container.Refresh")

def route_wait_del(params):
    extras.wait_remove(_PROFILE_DIR, str(params.get("tmdb") or ""))
    xbmc.executebuiltin("Container.Refresh")

def route_waitlist(_params):
    art = _default_addon_art()
    rows = sorted(extras.wait_all(_PROFILE_DIR).items(), key=lambda r: (not r[1].get("done"), (r[1].get("title") or "").lower()))
    if not rows:
        add_item("Noch nichts gemerkt - im Kontextmenue eines Titels 'Auf DUB warten' waehlen", {"mode": "noop"}, art=art)
    for tid, v in rows:
        done = v.get("done")
        item = {"type": v.get("type") or "show", "title": v.get("title") or tid, "ids": {"tmdb": tid},
                "_cal_prefix": "[COLOR lime][JETZT DEUTSCH][/COLOR]" if done else "[COLOR khaki][wartet][/COLOR]"}
        if v.get("year"):
            item["year"] = v["year"]
        add_title(item, dub_ids=None)
    finish_dir(content="tvshows", sort=False)

# ---------- AniWorld: neue Folgen, Kalender, Jahresliste ----------

_AW_NEWS_PATH = os.path.join(_PROFILE_DIR, "aniworld_news.json")
_AW_NEWS_SEEN_PATH = os.path.join(_PROFILE_DIR, "aniworld_news_seen.json")
_AW_NEWS_TTL = 3 * 3600          # neue Folgen und Kalender
_AW_YEARS_TTL = 24 * 3600        # Jahreslisten
_AW_GAP = 6 * 86400              # "Neue Episoden" reicht etwa eine Woche zurueck

def _news_enabled():
    return _anime_on() and _setting_bool("aw_news", True)

def _news_store():
    data = _load_json_file(_AW_NEWS_PATH, {})
    return data if isinstance(data, dict) else {}

def _news_save(store):
    _save_json_file(_AW_NEWS_PATH, store)

def _news_key(row):
    return "%s|%s|%s|%s" % (row.get("slug"), row.get("s"), row.get("e"), row.get("lang"))

def _news_get(url):
    """Eine Uebersichtsseite mit Abstand holen; None bei Bremse oder wenn Kodi beendet wird."""
    if _aw_blocked() or xbmc.Monitor().waitForAbort(1.5):
        return None
    return _http_text(url, timeout=15, xhr=url == aniworld_news.CAL_URL)     # Seiten wie im Browser laden

_AW_EXTRAS_KEEP = 120 * 86400       # Filme/Specials bleiben laenger als die 7 Tage der Folgenliste

def _news_part(r):
    """'Film 2', 'Special 3' oder 'S01E04'."""
    if r.get("s") == 0:
        return "%s %d" % ("Film" if r.get("film") else "Special", r["e"])
    return "S%02dE%02d" % (r["s"], r["e"])

def _collect_extras(store):
    """Neue Filme/Specials/OVAs (Staffel 0) aus 'Neue Episoden' merken."""
    now = time.time()
    kept = {}
    for r in (store.get("extras") or []) + [dict(x) for x in store.get("news") or []
                                            if x.get("s") == 0 and x.get("lang") in ("dub", "sub")]:
        key = "%s|%s|%s" % (_news_key(r), r.get("film") or "", r.get("lang"))
        old = kept.get(key)
        r["found"] = (old or r).get("found") or now
        if now - r["found"] < _AW_EXTRAS_KEEP:
            kept[key] = r
    store["extras"] = sorted(kept.values(), key=lambda r: r["found"])[-200:]

def _news_fetch(store):
    """Neue Folgen und Kalender lesen; False = ging nicht (Bremse, offline, Seite umgebaut)."""
    try:
        text = _news_get(aniworld_news.NEWS_URL)
        if text is None:
            return False
        news = aniworld_news.parse_new_episodes(text)
    except Exception as error:
        log("AniWorld 'Neue Episoden' nicht lesbar: %s" % error)
        return False
    if not news:
        log("AniWorld 'Neue Episoden': nichts erkannt (Seite umgebaut?)")
        return False
    store["news"], store["ts"] = news, time.time()
    _collect_extras(store)
    try:
        text = _news_get(aniworld_news.CAL_URL)
        if text is not None:
            cal = aniworld_news.parse_calendar(text)
            if cal:
                store["cal"] = cal
            else:
                log("AniWorld-Kalender: nichts erkannt, Anfang der Antwort: %s" % _re.sub(r"\s+", " ", text[:300]))
    except Exception as error:
        log("AniWorld-Kalender nicht lesbar: %s" % error)
    cal = store.get("cal") or []
    log("AniWorld: %d neue Folgen (%d deutsch vertont, %d deutsch untertitelt), Kalender %d Eintraege (%d deutsch)" % (
        len(news), sum(1 for r in news if r["lang"] == "dub"), sum(1 for r in news if r["lang"] == "sub"),
        len(cal), sum(1 for r in cal if r["lang"] in ("dub", "sub"))))
    return True

def _year_page(year, page):
    try:
        text = _news_get(aniworld_news.year_url(year, page))
    except urllib.error.HTTPError as error:
        if error.code == 404 and page == 1:
            return {"items": [], "pages": 1, "total": 0}
        raise
    if text is None:
        return None
    got = aniworld_news.parse_year_page(text)
    if not got["items"] and got["total"]:
        raise ValueError("keine Eintraege erkannt (Seite umgebaut?)")
    return got

def _scan_year(st, year, now):
    """Neue Eintraege einer Jahresliste. Solange sich nichts aendert nur Seite 1, sonst weiterblaettern.
    Ergebnis (neu, zustand); zustand None = nicht vollstaendig gelesen, dann wird nichts gemerkt."""
    known = set(st.get("known") or [])
    first = _year_page(year, 1)
    if first is None or (not first["items"] and st.get("total")):
        return [], None
    items = {i["slug"]: i for i in first["items"]}
    full = not st.get("complete") or now - float(st.get("full_ts") or 0) >= 7 * 86400
    missing = first["total"] - int(st.get("total") or 0)
    if not full and missing <= 0 and not set(items) - known:
        return [], dict(st, ts=now, total=first["total"])
    for page in range(2, min(first["pages"], 60) + 1):
        if not full and missing > 0 and len(set(items) - known) >= missing:
            break
        got = _year_page(year, page)
        if got is None:
            return [], None
        items.update((i["slug"], i) for i in got["items"])
    else:
        full = True
    new = [item for slug, item in items.items() if slug not in known]
    return new, {"known": sorted(known | set(items)), "total": first["total"], "complete": True,
                 "ts": now, "full_ts": now if full else st.get("full_ts")}

def _queue_new(store, item, year, now):
    queue = store.setdefault("new_anime", [])
    if any(q.get("slug") == item["slug"] for q in queue):
        return
    queue.append({"slug": item["slug"], "title": item["title"], "cover": item.get("cover") or "",
                  "year": year, "ts": now, "status": "pending", "tries": 0})
    store["new_anime"] = [q for q in queue if q.get("status") == "pending"
                          or now - float(q.get("ts") or 0) < 120 * 86400][-200:]

def _news_years(store, now):
    """Jahreslisten (Vorjahr, Jahr, Folgejahr) lesen und neu aufgetauchte Anime vormerken.
    Beim allerersten Mal wird nur der Stand gemerkt, sonst waeren hunderte Titel 'neu'."""
    years = store.setdefault("years", {})
    this = time.localtime(now).tm_year
    wanted = (this - 1, this, this + 1)
    ready = bool(store.get("years_ready"))
    done = 0
    for year in wanted:
        st = years.get(str(year)) or {}
        try:
            new, state = _scan_year(st, year, now)
        except Exception as error:
            log("AniWorld-Jahresliste %d nicht lesbar: %s" % (year, error))
            continue
        if state is None:
            continue
        years[str(year)] = state
        done += 1
        if (not st.get("complete") and not ready) or len(new) > 100:    # erster Blick bzw. Seite umgebaut
            log("AniWorld %d: Stand gemerkt (%d Anime)" % (year, len(state["known"])))
        elif new:
            for item in new:
                _queue_new(store, item, year, now)
            log("AniWorld %d: %d neue Anime (%s)" % (year, len(new), ", ".join(i["title"] for i in new[:8])))
    if done == len(wanted):
        store["years_ready"] = True
        store["years_ts"] = now
    for key in [k for k in years if int(k) < this - 1]:
        del years[key]

def _news_slug_map():
    """AniWorld-Name -> TMDB-Id aus allem, was das Add-on schon weiss (gemerkte Namen haben Vorrang)."""
    out = {}
    for tid, t in _load_json_file(_DUB_TITLES_PATH, {}).items():
        if isinstance(t, dict) and t.get("type") != "movie":
            out.setdefault(_slugify(t.get("title")), str(tid))
    for x in _load_local_saved():
        tid = (x.get("ids") or {}).get("tmdb")
        if tid:
            for name in (x.get("title"), _base_title(x.get("_season_title") or "")):
                out.setdefault(_slugify(name), str(tid))
    out.pop("", None)
    for tid, e in _load_json_file(_AW_DUB_PATH, {}).items():
        if isinstance(e, dict) and e.get("slug"):
            out[e["slug"]] = str(tid)
    for tid, value in _load_slugs().items():
        if str(tid).isdigit():
            for slug in (value if isinstance(value, list) else [value]):
                if slug:
                    out[slug] = str(tid)
    return out

def _own_show_ids():
    """TMDB-Ids, die bei dir stehen: schon etwas gesehen, DUB/SUB-Liste, 'Auf DUB warten', Season-Liste."""
    own = set()
    data = _load_json_file(_WATCHED_CACHE_PATH, {})
    sets = data.get("sets") if isinstance(data, dict) and "sets" in data else data
    if isinstance(sets, dict):
        own |= {k[5:] for k, v in sets.items() if k.startswith("tmdb:") and v}
    raw = _load_json_file(_DUB_SUB_CACHE_PATH, {})
    own |= {str(x[1]) for key in ("dub", "sub") for x in raw.get(key, []) if len(x) == 2 and x[0] == "tmdb"}
    own |= {str(t) for t in extras.wait_titles(_PROFILE_DIR)}
    own |= {str((x.get("ids") or {}).get("tmdb")) for x in _load_local_saved() if x.get("_owned")}
    own.discard("None")
    return own

def _news_can_wait(e, feed, now):
    """Muss diese Serie nicht neu geprueft werden? (nichts Neues laut Uebersicht, vor kurzem vollstaendig geprueft)"""
    return bool(isinstance(e, dict) and e.get("v") == 3 and e.get("slug") and e["slug"] not in feed
                and e.get("total") and now - float(e.get("ts") or 0) < 30 * 86400
                and all(len(v) <= 2 or v[2] for v in (e.get("seasons") or {}).values()))

def _forget_aw_state(slugs, episodes=()):
    """Gemerkten Stand verwerfen: Folgenliste der Serien und 'noch kein Dub' zu einzelnen Folgen."""
    if slugs:
        store.delete_json(_counts_file(), list(slugs))
    keys = ["%s|%d|%d" % (slug, s, e) for slug, s, e in episodes]
    cache = _load_eplang()
    gone = [k for k in keys if k in cache and "dub" not in (cache[k].get("c") or [])]
    if gone:
        store.delete_json(_EPLANG_PATH, gone)

def _news_dub_checks(todo, rows, smap, own, previous, data_ts, limit=15):
    """Nur die Serien neu pruefen, bei denen gerade deutsche Folgen dazugekommen sind. Alle anderen
    duerfen warten, solange die Uebersicht lueckenlos gelesen wurde (spaetestens nach 30 Tagen wieder)."""
    if not _aw_enabled():
        return 0
    cache = _load_json_file(_AW_DUB_PATH, {})
    hits = {}
    for r in todo:
        tid = smap.get(r["slug"])
        if r["lang"] == "dub" and tid and (tid in cache or tid in own):
            hits.setdefault(tid, r)
    waiting = 0
    if previous and data_ts - previous < _AW_GAP:
        feed = {r["slug"] for r in rows}
        for e in cache.values():
            if _news_can_wait(e, feed, data_ts):
                e["next"] = max(float(e.get("next") or 0), data_ts + 3 * 86400)
                waiting += 1
    for tid, r in hits.items():
        e = cache.get(tid)
        if isinstance(e, dict) and e.get("v") == 3:
            e["next"] = 0
        else:
            cache[tid] = {"v": 3, "nm": 2, "ts": 0, "next": 0, "dub": 0, "total": 0, "slug": r["slug"], "hist": []}
    # AniWorld meldet die Folge als deutsch: ein aelteres "kein Dub" im Speicher darf nicht gewinnen
    fresh = [r for r in todo if r["lang"] == "dub" and smap.get(r["slug"]) in hits]
    _forget_aw_state({r["slug"] for r in fresh},
                     [(r["slug"], int(r["s"]), int(r["e"])) for r in fresh])
    budget = {"left": limit}
    done = 0
    for tid, r in hits.items():
        if budget["left"] <= 0 or xbmc.Monitor().abortRequested():
            break
        _aw_refresh(cache, tid, r["title"], budget, airing=True)
        done += 1
    _aw_flush(cache, notify=False)
    if done or waiting:
        log("AniWorld: %d Serien mit neuen deutschen Folgen geprueft, %d ohne Neues muessen nicht geprueft werden" % (done, waiting))
    return done

def _news_short(rows):
    return _short_names(["%s %s (%s)" % (r["title"], _news_part(r), "Dub" if r["lang"] == "dub" else "Sub")
                         for r in rows])

def _aw_list_name():
    return (ADDON.getSetting("aw_newlist_name") or "").strip() or "Anime Welt"

def _name_key(text):
    return _re.sub(r"[\W_]+", "", (text or "").lower())

def _aw_list_find(api):
    """(Id, Name) der Liste fuer neue Anime. Zeichen wie Emojis/Leerzeichen sind egal: 'Anime Welt' findet 'Anime\u26e9\ufe0fWelt'."""
    wanted = _name_key(_aw_list_name())
    lists = [(title_of(l), (l.get("ids") or {}).get("refract") or l.get("id"))
             for l in api.lists() if not l.get("is_smart")]
    exact = [x for x in lists if x[1] and _name_key(x[0]) == wanted]
    partly = [x for x in lists if x[1] and wanted and wanted in _name_key(x[0])]
    if exact:
        return exact[0][1], exact[0][0]
    if len(partly) == 1:
        return partly[0][1], partly[0][0]
    log("Refract-Liste '%s' nicht gefunden. Vorhandene Listen: %s" % (_aw_list_name(), ", ".join(sorted(n for n, _ in lists))))
    return None, None

def _news_tmdb_id(q):
    """Eindeutiger Anime-Treffer bei TMDB (Serie, sonst Film): (Id, 'show'|'movie'), sonst (None, 'show')."""
    slug, title = q.get("slug") or "", _plain_text(q.get("title") or "")
    want = {slug, _slugify(title)}
    year = q.get("year")
    m = _re.match(r"(.+)-((?:19|20)\d\d)$", slug)
    if m:
        want.add(m.group(1))
        year = int(m.group(2))
    want.discard("")
    kinds = (("show", "tv", ("name", "original_name"), "first_air_date", ("en-US", "de-DE")),
             ("movie", "movie", ("title", "original_title"), "release_date", ("en-US",)))
    for kind, path, name_keys, date_key, langs in kinds:
        for lang in langs:
            res = fetch_tmdb_json("search/%s?query=%s" % (path, urllib.parse.quote(title)), lang=lang)
            hits = [x for x in res.get("results") or [] if 16 in (x.get("genre_ids") or [])]
            exact = [x for x in hits if {_slugify(_plain_text(x.get(k) or "")) for k in name_keys} & want]
            near = lambda x: bool(year) and str(x.get(date_key) or "")[:4] in (str(year - 1), str(year), str(year + 1))
            if not exact and year and kind == "show":
                asian = [x for x in hits if set(x.get("origin_country") or []) & {"JP", "CN", "KR"}]
                exact = [x for x in asian if near(x)] if len(asian) == 1 else []
            elif len(exact) > 1 and year:
                exact = [x for x in exact if near(x)]
            if exact:
                return str(exact[0]["id"]), kind
    return None, "show"

def _news_refract_id(api, q, smap):
    """(Refract-Id, TMDB-Id, 'show'|'movie') zu einem AniWorld-Titel; Refract-Id None = nicht gefunden."""
    tid, kind = smap.get(q.get("slug")), "show"
    if not tid and _tmdb_api_key():
        try:
            tid, kind = _news_tmdb_id(q)
        except Exception as error:
            log("TMDB-Suche fuer '%s' fehlgeschlagen: %s" % (q.get("title"), error))
    if tid:
        try:
            rid = api.resolve_refract_id("tmdb", tid, title_type=kind)
        except RefractError as error:
            if error.status != 404:
                raise
            rid = None
        if rid:
            return rid, tid, kind
    want = {q.get("slug"), _slugify(q.get("title"))} - {"", None}
    for entry in api.search(q.get("title") or "", "show"):
        item = entry.get("show") if isinstance(entry.get("show"), dict) else entry
        ids = item.get("ids") or {}
        if ids.get("refract") and _slugify(title_of(item)) in want:
            return ids["refract"], str(ids.get("tmdb") or tid or "") or None, "show"
    if not tid:                              # Staffel mit Untertitel: die Hauptserie eintragen
        title = _plain_text(q.get("title") or "")
        found_kind, hit = _tmdb_hit(title) if title and _tmdb_api_key() else (None, None)
        name = _slugify(_plain_text((hit or {}).get("name") or (hit or {}).get("title") or ""))
        if name and (_slugify(title) + "-").startswith(name + "-"):
            rid = api.resolve_refract_id("tmdb", str(hit["id"]), title_type=found_kind)
            if rid:
                return rid, str(hit["id"]), found_kind
    return None, tid, kind

def _news_add_new(store, now, limit=25, progress=None):
    """Neu entdeckte Anime auf die eigene Refract-Liste setzen (Standard: 'Anime Welt')."""
    if not _setting_bool("aw_newlist", True) or not secrets_store.get("api_key"):
        return []
    pending = [q for q in store.get("new_anime") or []
               if q.get("status") == "pending" and now >= float(q.get("again") or 0)]
    if not pending:
        return []
    added = []
    try:
        api = get_api()
        api.max_wait = 60
        list_id, name = _aw_list_find(api)
        if not list_id:
            if not store.get("list_missing"):
                store["list_missing"] = True
                xbmcgui.Dialog().notification("Refract", "Liste '%s' nicht gefunden (Name in den Einstellungen)" % _aw_list_name(),
                                              xbmcgui.NOTIFICATION_WARNING, 8000)
            return []
        store.pop("list_missing", None)
        smap = _news_slug_map()
        for index, q in enumerate(pending[:limit]):
            if xbmc.Monitor().waitForAbort(0.5) or (progress and progress.iscanceled()):
                break
            if progress:
                progress.update(int(100.0 * index / max(1, len(pending[:limit]))), "Trage ein: %s" % q.get("title"))
            try:
                rid, tid, kind = _news_refract_id(api, q, smap)
                if tid:
                    q["tmdb"] = tid
                if rid:
                    api.add_to_list(list_id, rid, kind)
                    q["status"], q["type"] = "added", kind
                    added.append(q["title"])
                    continue
                q["why"] = "Refract" if tid else "TMDB"
            except RefractError as error:
                if error.status == 429:
                    break
                if error.status == 409:          # steht schon auf der Liste
                    q["status"] = "added"
                    continue
                log("Neue Anime: '%s' nicht eingetragen: %s" % (q.get("title"), error))
            except Exception as error:
                log("Neue Anime: '%s' nicht eingetragen: %s" % (q.get("title"), error))
            q["tries"] = int(q.get("tries") or 0) + 1
            q["again"] = now + 86400
            if q["tries"] >= 7:
                q["status"] = "notfound"
        if added:
            log("Neue Anime auf '%s' gesetzt: %s" % (name, ", ".join(added)))
            xbmcgui.Dialog().notification("Refract", "%d neue Anime auf %s: %s" % (len(added), _aw_list_name(), _short_names(added)),
                                          time=8000)
    except Exception as error:
        log("Neue Anime nicht eingetragen: %s" % error)
    return added

def aw_news_refresh(force=False, process=True):
    """Neue Folgen/Kalender (alle 3 Stunden) und Jahreslisten (einmal am Tag) holen und auswerten.
    process=False: nur holen, damit eine Ansicht nicht lange wartet."""
    if not _news_enabled():
        return False
    store = _news_store()
    if force or time.time() - float(store.get("ts") or 0) >= _AW_NEWS_TTL:
        if _news_fetch(store):
            _news_save(store)
    if not process or _busy():
        return True
    _busy_set(20 * 60)
    try:
        _news_process(store, force)
    finally:
        _busy_set(0)
    return True

def _news_process(store, force=False):
    now = time.time()
    rows = store.get("news") or []
    previous = float(store.get("processed") or 0)
    data_ts = float(store.get("ts") or 0)
    if rows and data_ts != previous:
        seen = store.get("seen") or {}
        todo = [r for r in rows if _news_key(r) not in seen]
        smap = _news_slug_map()
        own = _own_show_ids()
        _news_dub_checks(todo, rows, smap, own, previous, data_ts)
        mine = [r for r in todo if r["lang"] in ("dub", "sub") and smap.get(r["slug"]) in own]
        if mine and previous:
            store["mine"] = (store.get("mine") or [])[-60:] + [[now, _news_key(r)] for r in mine]
            _notify_dub("Neu: " + _news_short(mine))
        for r in todo:
            seen[_news_key(r)] = now
        store["seen"] = {k: v for k, v in seen.items() if now - v < 21 * 86400}
        store["processed"] = data_ts
        _news_save(store)
    due = (now - float(store.get("years_ts") or 0) >= _AW_YEARS_TTL
           and now - float(store.get("years_try") or 0) >= 6 * 3600)
    if (force or due) and not _aw_blocked():
        store["years_try"] = now
        _news_years(store, now)
        _news_save(store)
    _news_add_new(store, now)
    _news_save(store)

def _news_when(ts, clock=True):
    """'Heute 11:05', 'Morgen 17:00', 'Sa 26.12. 15:00'."""
    if not ts:
        return ""
    t = time.localtime(ts)
    days = (datetime.date(t.tm_year, t.tm_mon, t.tm_mday) - datetime.date.today()).days
    name = {0: "Heute", -1: "Gestern", 1: "Morgen"}.get(days) or "%s %d.%d." % (extras.WEEKDAYS[t.tm_wday], t.tm_mday, t.tm_mon)
    return "%s %02d:%02d" % (name, t.tm_hour, t.tm_min) if clock else name

def _news_unread():
    since = float((_load_json_file(_AW_NEWS_SEEN_PATH, {}) or {}).get("ts") or 0)
    return sum(1 for ts, _key in _news_store().get("mine") or [] if ts > since)

def _news_art(art, tid, cover):
    meta = get_tmdb_meta("show", int(tid)) if tid and str(tid).isdigit() else {}
    out = dict(art)
    poster = meta.get("poster") or cover
    if poster:
        out["poster"] = out["thumb"] = out["icon"] = poster
    if meta.get("fanart"):
        out["fanart"] = meta["fanart"]
    return out, meta

def route_awnews(params):
    """Eine Liste: diese Woche auf AniWorld erschienen (neueste zuerst), dahinter was noch kommt. * = steht bei dir."""
    art = _default_addon_art()
    aw_news_refresh(process=False)
    store = _news_store()
    only_mine = params.get("mine") == "1"
    if not only_mine:
        count = sum(1 for q in store.get("new_anime") or [] if time.time() - float(q.get("ts") or 0) < 14 * 86400)
        add_item("Neue Anime (Jahresliste)" + (" (%d)" % count if count else ""), {"mode": "awneu"}, art=art, is_folder=True)
        add_item("Nur meine Serien", {"mode": "awnews", "mine": "1"}, art=art, is_folder=True)
        add_item("Neue Filme & Specials", {"mode": "awextras"}, art=art, is_folder=True)
    since = time.time() - 7 * 86400
    rows = sorted((r for r in store.get("news") or [] if r.get("lang") in ("dub", "sub")
                   and (not r.get("ts") or r["ts"] >= since)), key=lambda r: -(r.get("ts") or 0))
    if not rows:
        add_item("Noch nichts gelesen - AniWorld gerade nicht erreichbar?", {"mode": "noop"}, art=art)
    smap = _news_slug_map()
    own = _own_show_ids()
    covers = {c["slug"]: c.get("cover") for c in store.get("cal") or [] if c.get("cover")}
    prefetch_tmdb([{"ids": {"tmdb": int(smap[r["slug"]])}, "type": "show"} for r in rows
                   if str(smap.get(r["slug"]) or "").isdigit()])
    waiting = _waiting_ids()
    if rows:
        add_item("[COLOR gray]--- Schon da (letzte 7 Tage) ---[/COLOR]", {"mode": "noop"}, art=art)
    for r in rows:
        tid = smap.get(r["slug"])
        mine = tid in own
        if only_mine and not mine:
            continue
        tag = "[COLOR lime][B]DUB[/B][/COLOR]" if r["lang"] == "dub" else "[COLOR cyan]SUB[/COLOR]"
        label = "[COLOR gold]%s[/COLOR]  %s%s  %s  %s" % (
            _news_when(r.get("ts")), "* " if mine else "", r["title"], _news_part(r), tag)
        if (r["s"], r["e"]) == (1, 1):
            label += "  [COLOR orange]NEU[/COLOR]"
        item_art, meta = _news_art(art, tid, covers.get(r["slug"]))
        plot = "%s - %s - %s" % (_news_when(r.get("ts")), _news_part(r),
                                                   "Deutsch (Dub)" if r["lang"] == "dub" else "Deutsch untertitelt (Sub)")
        if meta.get("plot"):
            plot += "\n\n" + meta["plot"]
        ctx = [("Auf '%s' setzen" % _aw_list_name(), "RunPlugin(%s)" % build_url(
            {"mode": "awlistadd", "slug": r["slug"], "title": r["title"], "tmdb": tid or ""}))]
        if tid and r["lang"] == "sub" and str(tid) not in waiting:
            ctx.append(("Auf DUB warten", "RunPlugin(%s)" % build_url(
                {"mode": "waitadd", "tmdb": tid, "title": r["title"], "type": "show"})))
        target = ({"mode": "seasons", "tmdb_id": tid, "title": r["title"]} if tid
                  else {"mode": "awopen", "slug": r["slug"], "title": r["title"]})
        add_item(label, target, is_folder=True, art=item_art, info={"mediatype": "video", "title": label, "plot": plot},
                 context=ctx)
    upcoming = [row for row in _week_rows() if row[0] > time.time()]
    if only_mine:
        upcoming = [row for row in upcoming if row[1].endswith("*")]
    if upcoming:
        add_item("[COLOR gray]--- Kommt noch (deine Serien; 'JP' = nur Japan-Termin) ---[/COLOR]", {"mode": "noop"}, art=art)
        for _at, prefix, x, short in upcoming:
            add_title(dict(x, _cal_prefix=prefix, _event_short=short), dub_ids=None)
    add_item("[COLOR gray]Jetzt neu laden[/COLOR]", {"mode": "awnewsload"}, art=art)
    finish_dir(content="videos", sort=False)
    _save_json_file(_AW_NEWS_SEEN_PATH, {"ts": time.time()})

def route_awextras(_params):
    """Neue Filme/Specials/OVAs auf AniWorld; deine Serien stehen oben und sind mit * markiert."""
    art = _default_addon_art()
    aw_news_refresh(process=False)
    store = _news_store()
    _collect_extras(store)
    _news_save(store)
    smap = _news_slug_map()
    own = _own_show_ids()
    rows = sorted(store.get("extras") or [],
                  key=lambda r: (smap.get(r["slug"]) not in own, -(r.get("ts") or r.get("found") or 0)))
    if not rows:
        add_item("Noch keine neuen Filme oder Specials gesehen - ab jetzt werden sie gesammelt", {"mode": "noop"}, art=art)
    for r in rows:
        tid = smap.get(r["slug"])
        tag = "[COLOR lime][B]DUB[/B][/COLOR]" if r["lang"] == "dub" else "[COLOR cyan]SUB[/COLOR]"
        label = "[COLOR gold]%s[/COLOR]  %s%s  %s  %s" % (
            _news_when(r.get("ts") or r.get("found"), clock=False), "* " if tid in own else "",
            r["title"], _news_part(r), tag)
        item_art, meta = _news_art(art, tid, None)
        target = ({"mode": "seasons", "tmdb_id": tid, "title": r["title"]} if tid
                  else {"mode": "awopen", "slug": r["slug"], "title": r["title"]})
        add_item(label, target, is_folder=True, art=item_art,
                 info={"mediatype": "video", "title": label, "plot": meta.get("plot") or r["title"]})
    finish_dir(content="videos", sort=False)

def route_awneu(_params):
    """Anime, die neu in den Jahreslisten aufgetaucht sind."""
    art = _default_addon_art()
    store = _news_store()
    queue = sorted(store.get("new_anime") or [], key=lambda q: -(q.get("ts") or 0))
    if not queue:
        add_item("Noch nichts Neues - ab jetzt wird jeder neu auftauchende Anime gemerkt" if store.get("years_ready")
                 else "Die Jahreslisten werden beim naechsten Abgleich das erste Mal gelesen", {"mode": "noop"}, art=art)
    add_item("Fehlende aus den Jahreslisten nachholen ...", {"mode": "awmissing"}, art=art)
    smap = _news_slug_map()
    name = _aw_list_name()
    for q in queue:
        tid = q.get("tmdb") or smap.get(q["slug"])
        if q.get("status") == "added":
            state = "[COLOR lime]auf %s[/COLOR]" % name
        elif q.get("why"):
            state = "[COLOR red]bei %s nicht gefunden[/COLOR]" % q["why"]
        elif q.get("status") == "notfound":
            state = "[COLOR red]bei Refract nicht gefunden[/COLOR]"
        else:
            state = "[COLOR gray]noch nicht auf %s[/COLOR]" % name
        label = "[COLOR gold]%s[/COLOR]  %s (%s)  %s" % (_news_when(q.get("ts"), clock=False), q["title"], q.get("year"), state)
        item_art, meta = _news_art(art, tid if q.get("type") != "movie" else None, q.get("cover"))
        ctx = [("Auf '%s' setzen" % name, "RunPlugin(%s)" % build_url(
            {"mode": "awlistadd", "slug": q["slug"], "title": q["title"], "tmdb": tid or ""}))]
        if q.get("status") != "added":
            ctx.append(("Von Hand zuordnen ...", "RunPlugin(%s)" % build_url(
                {"mode": "awassign", "slug": q["slug"], "title": q["title"]})))
        ctx.append(("Habe ich schon / ausblenden", "RunPlugin(%s)" % build_url({"mode": "awhide", "slug": q["slug"]})))
        if tid and q.get("type") != "movie":
            target = {"mode": "seasons", "tmdb_id": tid, "title": q["title"]}
        else:
            target = {"mode": "awopen", "slug": q["slug"], "title": q["title"]}
        add_item(label, target, is_folder=True, art=item_art,
                 info={"mediatype": "video", "title": label, "plot": meta.get("plot") or q["title"]}, context=ctx)
    finish_dir(content="videos", sort=False)

def route_awopen(params):
    """Titel ohne bekannte TMDB-Id oeffnen: erst jetzt bei TMDB suchen, dann die Staffeln zeigen."""
    slug, title = params.get("slug") or "", params.get("title") or ""
    tid = _news_slug_map().get(slug) if slug else None
    if not tid and title:
        try:
            tid, kind = _news_tmdb_id({"slug": slug or _slugify(title), "title": title})
            if kind != "show":
                tid = None
        except Exception as error:
            log("TMDB-Suche fuer '%s' fehlgeschlagen: %s" % (title, error))
    if not tid:
        xbmcgui.Dialog().notification("Refract", "Bei TMDB nicht gefunden: %s" % title, xbmcgui.NOTIFICATION_INFO, 4000)
        finish_dir(content="videos", sort=False)
        return
    route_seasons({"tmdb_id": str(tid), "title": title, "refract": params.get("refract") or ""})

def route_awlistadd(params):
    dlg = xbmcgui.Dialog()
    q = {"slug": params.get("slug") or "", "title": params.get("title") or ""}
    api = get_api()
    api.max_wait = 20
    list_id, name = _aw_list_find(api)
    if not list_id:
        dlg.notification("Refract", "Liste '%s' nicht gefunden (Name in den Einstellungen)" % _aw_list_name(),
                         xbmcgui.NOTIFICATION_WARNING, 6000)
        return
    smap = _news_slug_map()
    if params.get("tmdb"):
        smap[q["slug"]] = params["tmdb"]
    rid, tid, kind = _news_refract_id(api, q, smap)
    if not rid:
        dlg.notification("Refract", "Bei Refract nicht gefunden: %s" % q["title"], xbmcgui.NOTIFICATION_WARNING, 5000)
        return
    api.add_to_list(list_id, rid, kind)
    dlg.notification("Refract", "'%s' auf %s gesetzt" % (q["title"], _aw_list_name()), time=4000)
    store = _news_store()
    for item in store.get("new_anime") or []:
        if item.get("slug") == q["slug"]:
            item.update(status="added", tmdb=tid, type=kind)
    _news_save(store)

def route_awnewsload(_params):
    if _aw_blocked():
        xbmcgui.Dialog().notification("Refract", "AniWorld bremst gerade - spaeter nochmal", xbmcgui.NOTIFICATION_WARNING, 5000)
        return
    if _busy():
        _busy_notice()
        return
    aw_news_refresh(force=True)
    xbmc.executebuiltin("Container.Refresh")

def _plain_text(text):
    """Ohne Striche ueber den Buchstaben: 'Gentōshō' -> 'Gentosho'."""
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c))

def _title_keys(text):
    text = _plain_text(text)
    plain = _re.sub(r"[\(\[]\s*(?:19|20)\d\d\s*[\)\]]", "", text or "")
    return {_name_key(text), _name_key(plain)} - {""}

def _have_titles(api, list_id):
    """Namen und TMDB-Ids von allem, was du schon hast: alle eigenen Listen, Bibliothek, Gesehenes."""
    names, ids = set(), set()
    def take(entry):
        media = entry.get("show") or entry.get("movie") or entry
        for key in ("title", "name", "original_title", "original_name"):
            if isinstance(media.get(key), str):
                names.update(_title_keys(media[key]))
        tid = (media.get("ids") or {}).get("tmdb")
        if tid:
            ids.add(str(tid))
    for entry in api.list_items(list_id):
        take(entry)
    try:
        for entry in api.library():
            take(entry)
        for lst in api.lists():
            other = (lst.get("ids") or {}).get("refract") or lst.get("id")
            if other and other != list_id and not lst.get("is_smart"):
                for entry in api.list_items(other):
                    take(entry)
    except RefractError as error:
        log("Bestand nur teilweise lesbar: %s" % error)
    ids |= _own_show_ids()
    return names, ids

def _season_free(text):
    """'Titel Season 2', 'Titel 2nd Season', 'Titel Part 2' -> 'Titel'."""
    return _re.sub(r"(?i)\s*[:\-]?\s*(?:(?:season|staffel|part|cour)\s*\d+|\d+(?:st|nd|rd|th)\s+season)\s*$", "", text or "")

def _tmdb_hit(title):
    """Bester Anime-Treffer bei TMDB als (Art, Treffer). Kennt TMDB den vollen Titel nicht
    (Staffel-Untertitel wie 'Arknights: Prelude to Dawn'), zaehlt der Teil vor dem Doppelpunkt."""
    full = _plain_text(_season_free(title))
    head = _re.split(r":\s| [-\u2013] ", full)[0].strip()
    for query in [full] + ([head] if head and head != full else []):
        for kind, path in (("show", "tv"), ("movie", "movie")):
            res = fetch_tmdb_json("search/%s?query=%s" % (path, urllib.parse.quote(query)), lang="en-US")
            for hit in res.get("results") or []:
                if 16 in (hit.get("genre_ids") or []):
                    return kind, hit
    return None, None

def _tmdb_candidates(title):
    hit = _tmdb_hit(title)[1]
    return [str(hit["id"])] if hit else []

def _have_match(item, names, ids, tid):
    if tid and str(tid) in ids:
        return True
    keys = _title_keys(item.get("title")) | {_name_key(_re.sub(r"-(?:19|20)\d\d$", "", item.get("slug") or ""))}
    keys |= _title_keys(_season_free(item.get("title")))
    return bool((keys - {""}) & names)

def route_awhide(params):
    store = _news_store()
    slug = params.get("slug")
    store["hidden"] = sorted(set(store.get("hidden") or []) | {slug})
    store["new_anime"] = [q for q in store.get("new_anime") or [] if q.get("slug") != slug]
    _news_save(store)
    xbmc.executebuiltin("Container.Refresh")

def route_awassign(params):
    """Anime, den die Automatik nicht findet: selbst aus den TMDB-Treffern waehlen und auf die Liste setzen."""
    title = xbmcgui.Dialog().input("Suchen nach", _plain_text(params.get("title") or ""))
    if not title:
        return
    found = []
    for kind, path in (("show", "tv"), ("movie", "movie")):
        res = fetch_tmdb_json("search/%s?query=%s" % (path, urllib.parse.quote(title)), lang="de-DE")
        for x in (res.get("results") or [])[:8]:
            year = str(x.get("first_air_date") or x.get("release_date") or "")[:4]
            found.append((kind, str(x["id"]), "%s (%s)  %s" % (
                x.get("name") or x.get("title"), year or "?", "Serie" if kind == "show" else "Film")))
    if not found:
        xbmcgui.Dialog().ok("Refract", "TMDB hat dazu nichts. Dann kann Refract den Titel auch nicht fuehren.")
        return
    pick = xbmcgui.Dialog().select("Welcher ist es?", [f[2] for f in found])
    if pick < 0:
        return
    kind, tid = found[pick][0], found[pick][1]
    api = get_api()
    list_id, name = _aw_list_find(api)
    if not list_id:
        xbmcgui.Dialog().ok("Refract", "Liste '%s' nicht gefunden" % _aw_list_name())
        return
    try:
        rid = api.resolve_refract_id("tmdb", tid, title_type=kind)
        if not rid:
            xbmcgui.Dialog().ok("Refract", "Refract kennt diesen Titel nicht.")
            return
        api.add_to_list(list_id, rid, kind)
    except RefractError as error:
        if error.status != 409:
            xbmcgui.Dialog().ok("Refract", "Ging nicht: %s" % error)
            return
    store = _news_store()
    for q in store.get("new_anime") or []:
        if q.get("slug") == params.get("slug"):
            q.update({"status": "added", "tmdb": tid, "type": kind})
            q.pop("why", None)
    _news_save(store)
    xbmcgui.Dialog().notification("Refract", "Auf %s gesetzt" % name)
    xbmc.executebuiltin("Container.Refresh")

def route_awmissing(_params):
    """Anime aus einer Jahresliste, die noch nicht auf der eigenen Liste stehen, zum Auswaehlen nachholen."""
    if _aw_blocked():
        xbmcgui.Dialog().notification("Refract", "AniWorld bremst gerade - spaeter nochmal", xbmcgui.NOTIFICATION_WARNING, 5000)
        return
    this = time.localtime().tm_year
    years = [this + 1, this, this - 1]
    pick = xbmcgui.Dialog().select("Welches Jahr?", [str(y) for y in years] + [
        "%d bis %d auf einmal" % (years[-1], years[0]), "Alle Jahre ab 1970 (dauert lange)"])
    if pick < 0:
        return
    if pick == len(years) + 1:
        years = list(range(this + 1, 1969, -1))
    elif pick < len(years):
        years = [years[pick]]
    year = years[0]
    span = str(year) if len(years) == 1 else "%d-%d" % (years[-1], years[0])
    api = get_api()
    api.max_wait = 60
    list_id, name = _aw_list_find(api)
    if not list_id:
        xbmcgui.Dialog().ok("Refract", "Liste '%s' nicht gefunden (Name in den Einstellungen)" % _aw_list_name())
        return
    progress = xbmcgui.DialogProgress()
    progress.create("AniWorld %s" % span, "Lese Jahresliste ...")
    items = []
    try:
        seen, stopped = set(), False
        for number, one in enumerate(years):
            page, pages = 1, 1
            while page <= pages and not progress.iscanceled() and not stopped:
                if (number or page > 1) and xbmc.Monitor().waitForAbort(1.5):
                    stopped = True
                    break
                got = _year_page(one, page)
                if got is None:                      # AniWorld bremst: mit dem Gelesenen weiter
                    stopped = True
                    break
                for entry in got["items"]:
                    if entry["slug"] not in seen:
                        seen.add(entry["slug"])
                        items.append(dict(entry, year=one))
                pages = got["pages"]
                progress.update(int(100.0 * number / len(years)), "Jahr %d, Seite %d von %d" % (one, page, pages))
                page += 1
            if stopped or progress.iscanceled():
                break
        if stopped:
            xbmcgui.Dialog().notification("Refract", "Nicht alle Seiten gelesen - spaeter nochmal",
                                          xbmcgui.NOTIFICATION_WARNING, 6000)
        progress.update(0, "Lese, was du schon hast ...")
        have_names, have_ids = _have_titles(api, list_id)
        smap = _news_slug_map()
        hidden = set(_news_store().get("hidden") or [])
        log("Jahresliste %s: %d von dir ausgeblendet" % (span, len([i for i in items if i["slug"] in hidden])))
        items = [i for i in items if i["slug"] not in hidden]
        missing = [i for i in items if not _have_match(i, have_names, have_ids, smap.get(i["slug"]))]
        # Rest ueber TMDB pruefen (andere Titel-Schreibweise); Ergebnisse werden gemerkt
        store = _news_store()
        for old_key in ("tmdb_of", "tmdb_top", "tmdb_top2"):
            store.pop(old_key, None)
        cache = store.setdefault("tmdb_top3", {})
        by_tmdb = []                       # nur zur Kontrolle im Log
        if _tmdb_api_key():
            still = []
            for index, item in enumerate(missing):
                if progress.iscanceled():
                    still += missing[index:]
                    break
                progress.update(int(100.0 * index / max(1, len(missing))), "Vergleiche %s" % item["title"])
                if item["slug"] not in cache:
                    try:
                        exact = _news_tmdb_id(item)[0]
                        cache[item["slug"]] = ([exact] if exact else []) + _tmdb_candidates(item["title"])
                    except Exception as error:
                        log("TMDB-Vergleich '%s': %s" % (item["title"], error))
                if index % 25 == 24:
                    _news_save(store)                # Zwischenstand, falls abgebrochen wird
                if not set(cache.get(item["slug"]) or []) & have_ids:
                    still.append(item)
                else:
                    by_tmdb.append(item["title"])
            missing = still
            _news_save(store)
            log("Jahresliste %s: ueber TMDB als vorhanden erkannt (%d): %s" % (span, len(by_tmdb), " | ".join(by_tmdb[:80])))
    except Exception as error:
        log("Jahresliste %s nicht lesbar: %s" % (span, error))
        xbmcgui.Dialog().ok("Refract", "Konnte die Liste nicht lesen: %s" % error)
        return
    finally:
        progress.close()
    log("Jahresliste %s: %d Titel, du hast %d Namen und %d TMDB-Ids, es fehlen %d: %s" % (
        span, len(items), len(have_names), len(have_ids), len(missing), " | ".join(i["title"] for i in missing[:60])))
    store = _news_store()
    gone = {i["slug"] for i in items} - {i["slug"] for i in missing}
    store["new_anime"] = [q for q in store.get("new_anime") or []
                          if q.get("status") == "added" or q.get("slug") not in gone]
    _news_save(store)
    if not missing:
        xbmcgui.Dialog().ok("Refract", "Alle %d Anime aus %s hast du schon" % (len(items), span))
        return
    how = xbmcgui.Dialog().select("%d aus %s fehlen dir" % (len(missing), span),
                                  ["Alle %d hinzufuegen" % len(missing), "Einzeln auswaehlen"])
    if how < 0:
        return
    if how == 0:
        chosen = list(range(len(missing)))
    else:
        chosen = xbmcgui.Dialog().multiselect("Auswaehlen (%s)" % span, [i["title"] for i in missing])
        if chosen is None:
            return
        rest = [x for n, x in enumerate(missing) if n not in chosen]
        if rest and xbmcgui.Dialog().yesno("Refract", "Die %d nicht angehakten k\u00fcnftig ausblenden?\n(z. B. weil du sie schon hast oder nicht willst)" % len(rest)):
            store = _news_store()
            store["hidden"] = sorted(set(store.get("hidden") or []) | {x["slug"] for x in rest})
            _news_save(store)
    if not chosen:
        return
    chosen = [missing[i] for i in chosen]
    store, now = _news_store(), time.time()
    slugs = {i["slug"] for i in chosen}
    store["new_anime"] = [q for q in store.get("new_anime") or [] if q.get("slug") not in slugs] + [
        {"slug": i["slug"], "title": i["title"], "cover": i.get("cover") or "", "year": i.get("year") or year,
         "ts": now, "status": "pending", "tries": 0} for i in chosen]
    bar = xbmcgui.DialogProgress()
    bar.create("Refract", "Trage ein ...")
    try:
        added = _news_add_new(store, now, limit=len(store["new_anime"]), progress=bar)
    finally:
        bar.close()
    _news_save(store)
    mine = [t for t in added if t in {i["title"] for i in chosen}]
    xbmcgui.Dialog().ok("Refract", "%d von %d auf %s gesetzt%s" % (
        len(mine), len(chosen), name, "" if len(mine) == len(chosen) else "\nDie anderen stehen unter Neue Anime mit Grund. Rechtsklick: Von Hand zuordnen"))
    xbmc.executebuiltin("Container.Refresh")

# ---------- Diese Woche ----------

def _week_german(entries, own, now=None):
    """[(zeit, tmdb, eigen, eintrag, kalenderzeile)] der naechsten 7 Tage laut AniWorld-Kalender (deutsch)."""
    now = now or time.time()
    cal = _news_store().get("cal") or []
    if not cal:
        return []
    smap = _news_slug_map()
    by_tid = {str((x.get("ids") or {}).get("tmdb")): x for x in entries}
    mine_all = own | _own_show_ids()
    first = {}
    for r in sorted(cal, key=lambda r: r.get("ts") or 0):
        ts = r.get("ts") or 0
        if r.get("lang") not in ("dub", "sub") or not now - 6 * 3600 <= ts <= now + 7 * 86400:
            continue
        tid = smap.get(r["slug"])
        if tid and (tid in by_tid or tid in mine_all):
            first.setdefault((tid, r["lang"]), r)
    out = []
    for (tid, _lang), r in first.items():
        entry = by_tid.get(tid)
        mine = tid in mine_all or bool(entry and entry.get("_owned"))
        if not entry:
            entry = {"title": r["title"], "ids": {"tmdb": int(tid) if tid.isdigit() else tid}, "type": "show"}
        out.append((r["ts"], tid, mine, entry, r))
    return sorted(out, key=lambda row: row[0])

def _week_rows():
    """[(zeit, vorsatz, eintrag, kurz)] der naechsten 7 Tage."""
    raw = _load_json_file(_DUB_SUB_CACHE_PATH, {})
    own = {str(x[1]) for key in ("dub", "sub") for x in raw.get(key, []) if len(x) == 2 and x[0] == "tmdb"}
    own |= set(extras.wait_titles(_PROFILE_DIR))
    entries = _load_local_saved()
    german = []
    if _news_enabled():
        german = _week_german(entries, own)
    covered = {tid for _at, tid, _mine, _x, _r in german}
    rows = []
    for at, tid, mine, x, r in german:
        rows.append((at, "[COLOR gold][%s][/COLOR]%s" % (extras.day_label(at), " *" if mine else ""), x,
                     "S%02dE%02d %s" % (r["s"] or 0, r["e"] or 0, "DUB" if r["lang"] == "dub" else "SUB")))
    for at, estimated, mine, x in extras.week(entries, own):
        if str((x.get("ids") or {}).get("tmdb")) in covered:
            continue
        label = "%s%s%s" % (extras.day_label(at), " JP" if german else "", " ca." if estimated else "")
        prefix = "[COLOR %s][%s][/COLOR]%s" % ("gray" if german else "gold", label, " *" if mine else "")
        rows.append((at, prefix, x, "Folge %s" % x["_next_ep"] if x.get("_next_ep") and not estimated else ""))
    return sorted(rows, key=lambda row: row[0])

def route_week(params):
    if _news_enabled():
        return route_awnews(params)
    art = _default_addon_art()
    rows = _week_rows()
    header = ("[COLOR gray]Zeiten = Ausstrahlung in Japan; die deutsche Fassung kommt oft spaeter. * = steht bei dir[/COLOR]"
              if rows else "Noch keine Sendezeiten - nach dem naechsten vollen Season-Abgleich")
    add_item(header, {"mode": "noop"}, art=art)
    for _at, prefix, x, short in rows:
        add_title(dict(x, _cal_prefix=prefix, _event_short=short), dub_ids=None)
    finish_dir(content="tvshows", sort=False)

# ---------- Vorsorge: Kopie des Refract-Bestands + Warnung bei angekuendigter Umstellung ----------

def _slim(entry):
    item = entry.get("show") or entry.get("movie") or entry
    if not isinstance(item, dict):
        item = entry
    out = {"ids": item.get("ids") or {}, "title": title_of(item)}
    for key in ("type", "year", "status", "watched_at", "added_at"):
        value = entry.get(key) or item.get(key)
        if value:
            out[key] = value
    return out

def route_snapshot(_params):
    """Kopie deines Bestands (gesehen, Bibliothek, Listen) als Datei. Liest nur, aendert nichts."""
    api = get_api()
    api.max_wait = 90
    progress = xbmcgui.DialogProgress()
    progress.create("Refract-Bestand sichern", "Bibliothek ...")
    data = {"created": time.strftime("%Y-%m-%d %H:%M"), "format": 1,
            "watched": _load_json_file(_WATCHED_CACHE_PATH, {}), "library": [], "movies": [], "lists": [], "errors": []}
    try:
        for key, label, reader in (("library", "Bibliothek", api.library), ("movies", "Film-Verlauf", api.history_movies)):
            progress.update(5, "%s ..." % label)
            try:
                data[key] = [_slim(x) for x in reader()]
            except RefractError as error:
                data["errors"].append("%s: %s" % (label, error))
        try:
            lists = [l for l in api.lists() if not l.get("is_smart")]
        except RefractError as error:
            lists = []
            data["errors"].append("Listen: %s" % error)
        for index, lst in enumerate(lists):
            if progress.iscanceled():
                data["errors"].append("abgebrochen")
                break
            lid = (lst.get("ids") or {}).get("refract") or lst.get("id")
            progress.update(10 + int(90.0 * index / max(1, len(lists))), "Liste %s" % title_of(lst))
            row = {"name": title_of(lst), "id": lid, "items": []}
            try:
                row["items"] = [_slim(x) for x in api.list_items(lid)]
            except RefractError as error:
                data["errors"].append("Liste %s: %s" % (row["name"], error))
            data["lists"].append(row)
    finally:
        progress.close()
    name = "refract_bestand_%s.json" % time.strftime("%Y%m%d_%H%M")
    text = json.dumps(data)
    os.makedirs(os.path.join(_PROFILE_DIR, "backups"), exist_ok=True)
    with open(os.path.join(_PROFILE_DIR, "backups", name), "w", encoding="utf-8") as f:
        f.write(text)
    folder = xbmcgui.Dialog().browse(3, "Ordner fuer die Kopie (Abbrechen = nur im Add-on)", "files")
    where = "nur im Addon-Profil"
    if folder:
        target = folder.rstrip("/\\") + "/" + name
        handle = xbmcvfs.File(target, "w")
        ok = handle.write(text)
        handle.close()
        where = target if ok else "nur im Addon-Profil (Ordner nicht beschreibbar)"
    summary = "%d Titel, %d Filme, %d Listen%s\n%s" % (
        len(data["library"]), len(data["movies"]), len(data["lists"]),
        " (nicht alles gelesen, siehe Log)" if data["errors"] else "", where)
    log("Refract-Bestand gesichert: %s%s" % (summary.replace("\n", " - "),
                                            " - " + "; ".join(data["errors"]) if data["errors"] else ""))
    xbmcgui.Dialog().ok("Refract-Bestand gesichert", summary)

_CHANGELOG_URL = "https://getrefract.app/developers/changelog"
_WATCH_PATH = os.path.join(_PROFILE_DIR, "refract_watch.json")

def check_refract_changelog():
    """Einmal am Tag den Aenderungsverlauf der Refract-API lesen und warnen, sobald dort neu
    AniList/MyAnimeList auftaucht (angekuendigte Umstellung der Anime-Daten)."""
    if not _setting_bool("refract_watch", True):
        return
    state = _load_json_file(_WATCH_PATH, {})
    if time.time() - float(state.get("ts") or 0) < 86400:
        return
    state["ts"] = time.time()
    try:
        request = urllib.request.Request(_CHANGELOG_URL, headers={"User-Agent": "Refract-Kodi-Addon"})
        with urllib.request.urlopen(request, timeout=15) as response:
            text = response.read().decode("utf-8", "replace")
        if "/v1/" not in text:
            log("Refract-Changelog: Inhalt nicht erkannt")
        else:
            count = len(_re.findall(r"(?i)anilist|myanimelist", text))
            if "count" not in state:
                state["count"] = count
            elif count > state["count"] and not state.get("warned"):
                state["warned"] = time.strftime("%Y-%m-%d")
                log("Refract-Changelog erwaehnt jetzt AniList/MyAnimeList: %s" % _CHANGELOG_URL)
                xbmcgui.Dialog().notification("Refract", "Refract kuendigt Anime-Aenderungen an - vor Updates den Bestand sichern",
                                              xbmcgui.NOTIFICATION_WARNING, 15000)
    except Exception as error:
        log("Refract-Changelog nicht lesbar: %s" % error)
    _save_json_file(_WATCH_PATH, state)

def route_recap(_params):
    xbmcgui.Dialog().textviewer("Wochenrueckblick", extras.recap_text(_load_changes().get("events") or []))

def route_status(_params):
    xbmcgui.Dialog().textviewer("Status", extras.status_text(_PROFILE_DIR, ADDON.getAddonInfo("version")))

def route_backup(_params):
    """Sicherung in einen Ordner deiner Wahl (z. B. Netzwerkfreigabe) und zusaetzlich ins Addon-Profil."""
    name = "refract_sicherung_%s.json" % time.strftime("%Y%m%d_%H%M")
    text = json.dumps(extras.collect(_PROFILE_DIR))
    os.makedirs(os.path.join(_PROFILE_DIR, "backups"), exist_ok=True)
    with open(os.path.join(_PROFILE_DIR, "backups", name), "w", encoding="utf-8") as f:
        f.write(text)
    folder = xbmcgui.Dialog().browse(3, "Ordner fuer die Sicherung", "files")
    where = "nur im Addon-Profil"
    if folder:
        target = folder.rstrip("/\\") + "/" + name
        handle = xbmcvfs.File(target, "w")
        ok = handle.write(text)
        handle.close()
        where = target if ok else "nur im Addon-Profil (Ordner nicht beschreibbar)"
    xbmcgui.Dialog().ok("Sicherung erstellt", where)

def route_restore(_params):
    path = xbmcgui.Dialog().browse(1, "Sicherung waehlen", "files", ".json")
    if not path or not str(path).endswith(".json"):
        return
    if not xbmcgui.Dialog().yesno("Sicherung einspielen", "Deine gespeicherten Entscheidungen werden ergaenzt bzw. ueberschrieben. Fortfahren?"):
        return
    try:
        handle = xbmcvfs.File(path)
        data = json.loads(handle.read())
        handle.close()
        res = extras.restore(_PROFILE_DIR, data)
        log("Sicherung eingespielt: %d Titel aktualisiert, %d hinzugefuegt (%s)" % (res["updated"], res["added"], path))
        xbmcgui.Dialog().ok("Sicherung eingespielt", "%d Titel aktualisiert, %d hinzugefuegt" % (res["updated"], res["added"]))
    except Exception as err:
        log("Sicherung einspielen fehlgeschlagen: %s" % err)
        xbmcgui.Dialog().ok("Sicherung", "Die Datei konnte nicht gelesen werden: %s" % err)

def route_tools(_params):
    art = _default_addon_art()
    anime, unread, n_list, n_wait = _menu_counts()
    if not refract_queue.load(_PROFILE_DIR):
        add_item("Meine Reihenfolge (leer)", {"mode": "queue"}, art=art, is_folder=True)
    add_item("Gesehen \u2013 nochmal schauen", {"mode": "rewatch"}, art=art, is_folder=True)
    add_item("Gesehen-Protokoll (r\u00fcckg\u00e4ngig machen)", {"mode": "marklog"}, art=art, is_folder=True)
    if anime:
        if not unread:
            add_item("Neu seit letztem Besuch", {"mode": "seasonchanges"}, art=_menu_art("changes"), is_folder=True)
        if not n_wait:
            add_item("Auf DUB warten", {"mode": "waitlist"}, art=_menu_art("season"), is_folder=True)
        add_item("Neue Season (Widget-Ansichten)", {"mode": "seasonwidgets"}, art=_menu_art("widgets"), is_folder=True)
    add_item("Verlauf & Poster vorladen (Cache)", {"mode": "preload"}, art=_menu_art("preload"))
    add_item("Genre-Listen auf Refract sortieren", {"mode": "genresort"}, art=_menu_art("genre"))
    if _anime_on():
        add_item("AniWorld: alles pr\u00fcfen (langer Abgleich)", {"mode": "awfull"}, art=art)
        add_item("DUB/SUB-Widerspr\u00fcche pr\u00fcfen", {"mode": "conflicts"}, art=art, is_folder=True)
    add_item("Status (Abgleiche, Zahlen, letzte Fehler)", {"mode": "status"}, art=art)
    add_item("Einrichtung pr\u00fcfen", {"mode": "setupcheck"}, art=art)
    add_item("Sicherung (nur Add-on-Daten, selten n\u00f6tig)", {"mode": "backupmenu"}, art=art, is_folder=True)
    add_item("Skin-Test (was zeigt der Skin wo?) ein/aus", {"mode": "skintest"}, art=_default_addon_art())
    add_item("Anime-Filme: deutsche Fassung auf AniWorld", {"mode": "filmdub"}, art=_default_addon_art(), is_folder=True)
    finish_dir(content="files", sort=False)

def route_backup_menu(_params):
    art = _default_addon_art()
    add_item("Add-on-Einstellungen je Serie sichern (Sprache, Namen, DUB/SUB von Hand)", {"mode": "backup"}, art=art)
    add_item("Diese Sicherung einspielen", {"mode": "restore"}, art=art)
    add_item("Kopie von Refract (gesehen, Listen) als Datei - nur zur Vorsorge", {"mode": "snapshot"}, art=art)
    finish_dir(content="files", sort=False)

ROUTES = {
    "tools": route_tools,
    "ctxmore": route_ctx_more,
    "queue": route_queue,
    "qadd": route_qadd,
    "awhide": route_awhide,
    "awassign": route_awassign,
    "qstart": route_qstart,
    "qitem": route_qitem,
    "qclear": route_qclear,
    "backupmenu": route_backup_menu,
    "awmissing": route_awmissing,
    "status": route_status,
    "backup": route_backup,
    "restore": route_restore,
    "waitlist": route_waitlist,
    "waitadd": route_wait_add,
    "waitdel": route_wait_del,
    "week": route_week,
    "awnews": route_awnews,
    "awneu": route_awneu,
    "awextras": route_awextras,
    "skintest": route_skintest,
    "filmdub": route_filmdub,
    "filmdubcheck": route_filmdubcheck,
    "awopen": route_awopen,
    "awlistadd": route_awlistadd,
    "awnewsload": route_awnewsload,
    "snapshot": route_snapshot,
    "recap": route_recap,
    "localsaved": route_local_saved,
    "why": route_why,
    "listdubs": route_list_dubs,
    "listdubno": route_list_dub_no,
    "listdubpush": route_list_dub_push,
    "seasonchanges": route_season_changes,
    "notdub": route_not_dub,
    "resetauto": route_reset_auto,
    "seasonwidgets": route_season_widgets,
    "seasonwidget": route_season_widget,
    "localdel": route_local_del,
    "localfix": route_local_fix,
    "confirmdub": route_confirm_dub,
    "nodub": route_no_dub,
    "kodiexport": route_kodi_export,
    "genresort": route_genre_sort,
    "awfull": route_awfull,
    "qrkey": route_qr_key,
    "season2refract": route_season_to_refract,
    "refreshseason": route_refresh_season,
    "seasons": route_seasons,
    "episodes": route_episodes,
    "play": route_play,
    "playfrom": route_playfrom,
    "playprev": route_playprev,
    "setslug": route_setslug,
    "setlang": route_setlang,
    "sync": route_sync,
    "syncshow": route_syncshow,
    "mark": route_mark,
    "watchlist": route_watchlist,
    "library": route_library,
    "lists": route_lists,
    "list": route_list,
    "upnext": route_upnext,
    "rewatch": route_rewatch,
    "preload": route_preload,
    "noop": route_noop,
    "dubnews": route_dub_news,
    "adddub": route_adddub, 
    "searchadd": route_search_add,   
    "marklog": route_mark_log,
    "markundo": route_mark_undo,
    "resume": route_resume_list,
    "resumedrop": route_resume_drop,
    "conflicts": route_conflicts,
    "conflictfix": route_conflict_fix,
    "awrecheck": route_awrecheck,
    "setupcheck": route_setup_check,
}

def _menu_counts():
    anime = ADDON.getSettingBool("anime_features")
    if not anime:
        return anime, 0, 0, 0
    return (anime, _unread_changes(), sum(1 for _, h in _list_hint_rows() if h.get("status") == "dubbed"),
            len(extras.wait_titles(_PROFILE_DIR)))

def route_index(_params):
    art = _default_addon_art()
    anime, unread, n_list, n_wait = _menu_counts()
    if not secrets_store.get("api_key"):
        add_item("[COLOR yellow]API-Key per Handy eingeben (QR-Code)[/COLOR]", {"mode": "qrkey"}, art=art)
    add_item("Up Next", {"mode": "upnext"}, art=art, is_folder=True)
    queued = len(refract_queue.load(_PROFILE_DIR))
    if queued:
        add_item("Meine Reihenfolge (%d)" % queued, {"mode": "queue"}, art=art, is_folder=True)
    if _resume_all():
        add_item("Weiterschauen (angefangen)", {"mode": "resume"}, art=art, is_folder=True)
    if anime:
        if _news_enabled():
            n_news = _news_unread()
            add_item("AniWorld: diese Woche" + (" [COLOR red](%d neu)[/COLOR]" % n_news if n_news else ""),
                     {"mode": "week"}, art=_menu_art("season"), is_folder=True)
        else:
            add_item("Diese Woche", {"mode": "week"}, art=_menu_art("season"), is_folder=True)
        if unread:
            add_item("Neu seit letztem Besuch [COLOR red](%d)[/COLOR]" % unread,
                     {"mode": "seasonchanges"}, art=_menu_art("changes"), is_folder=True)
        if n_list:
            add_item("SUB-Liste: Synchro vorhanden [COLOR lime](%d)[/COLOR]" % n_list, {"mode": "listdubs"},
                     art=_menu_art("season"), is_folder=True)
        if n_wait:
            add_item("Auf DUB warten (%d)" % n_wait, {"mode": "waitlist"}, art=_menu_art("season"), is_folder=True)
    add_item("Meine Listen", {"mode": "lists"}, art=art, is_folder=True)
    add_item("Merkliste", {"mode": "watchlist"}, art=art, is_folder=True)
    for status, label in STATUS_LABELS:
        if status != "in_progress":          # "Am Schauen" = Up Next in anderer Reihenfolge, steht unter "Mehr"
            add_item(label, {"mode": "library", "status": status}, art=art, is_folder=True)
    add_item("Filme", {"mode": "library", "type": "movie"}, art=art, is_folder=True)
    if anime:
        add_item("Neue Season", {"mode": "localsaved"}, art=_menu_art("season"), is_folder=True)
    add_item("Mehr (Verlauf, Werkzeuge, Sicherung)", {"mode": "tools"}, art=_menu_art("preload"), is_folder=True)
    finish_dir(content="files", sort=False)

# Routen ohne Verzeichnis: sie starten etwas oder aendern Daten.
ACTION_ROUTES = {"filmdubcheck", "skintest", "awrecheck", "awhide", "awassign", "ctxmore", "qadd", "qstart", "qitem", "qclear", "status", "backup", "restore", "waitadd", "waitdel", "recap", "play", "playfrom", "playprev", "setslug", "setlang", "sync", "syncshow", "mark", "adddub", "searchadd", "localdel", "localfix", "refreshseason", "kodiexport", "genresort", "awfull", "awlistadd", "awnewsload", "awmissing", "snapshot", "qrkey", "season2refract", "confirmdub", "nodub", "notdub", "resetauto", "listdubno", "listdubpush", "why", "noop", "markundo", "resumedrop", "conflictfix", "setupcheck"}

def _close_handle(is_action, ok=True):
    """Schliesst das Plugin-Handle, damit Kodi weder haengt noch einen Fehler zeigt.

    Aktionen: setResolvedUrl(False) = "es gibt nichts abzuspielen", ohne Fehlerdialog.
    Verzeichnisse: endOfDirectory. Bei Handle -1 (RunPlugin, Kontextmenue) nichts tun.
    """
    if HANDLE < 0:
        return
    try:
        if is_action:
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        else:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=ok, cacheToDisc=False)
    except Exception:
        log(traceback.format_exc())

PLAY_MODES = ("play", "playfrom", "playprev", "qstart")

def _wait_no_busy(seconds=8.0):
    monitor, waited = xbmc.Monitor(), 0.0
    while waited < seconds and (xbmc.getCondVisibility("Window.IsActive(busydialog)")
                                or xbmc.getCondVisibility("Window.IsActive(busydialognocancel)")):
        if monitor.waitForAbort(0.2):
            return
        waited += 0.2

def main():
    _RESUME_MEMO.clear()
    query = sys.argv[2].lstrip("?") if len(sys.argv) > 2 else ""
    params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
    mode = params.get("mode")
    handler = ROUTES.get(mode, route_index)
    is_action = mode in ACTION_ROUTES
    if mode in PLAY_MODES:
        if HANDLE >= 0:
            # Aus Widget/Liste wartet Kodi mit einem Lade-Fenster auf uns. Startet xStream dann ein zweites, beendet
            # sich Kodi. Deshalb: sofort abschliessen und den Start als eigenen Aufruf ausfuehren.
            _close_handle(True)
            xbmc.executebuiltin("RunPlugin(%s%s)" % (sys.argv[0], sys.argv[2]))
            return
        _wait_no_busy()
        if mode in ("play", "playfrom") and ask_while_playing(params):
            return
    try:
        handler(params)
    except RefractError as error:
        log("Refract-Fehler: %s" % error)
        xbmcgui.Dialog().notification(
            "Refract Sync", "%s (%s)" % (error.detail or error.code, error.code),
            xbmcgui.NOTIFICATION_ERROR)
        _close_handle(is_action, ok=False)
    except Exception:
        log(traceback.format_exc())
        xbmcgui.Dialog().notification(
            "Refract Sync", "Fehler, Details im Kodi-Log",
            xbmcgui.NOTIFICATION_ERROR)
        _close_handle(is_action, ok=False)
    else:
        if is_action:
            _close_handle(True)

if __name__ == "__main__":
    main()
