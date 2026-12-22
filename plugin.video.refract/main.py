# -*- coding: utf-8 -*-
"""Refract Sync - Kodi-Video-Plugin."""
import json
import math
import os
import sys
import time
import traceback
import urllib.parse
import urllib.request
import datetime

import xbmc
import xbmcaddon
import secrets_store
import xbmcgui
import xbmcplugin
from xbmcvfs import translatePath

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
    if not _TMDB_CACHE:
        return
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        tmp = _TMDB_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_TMDB_CACHE, f)
        os.replace(tmp, _TMDB_CACHE_PATH)
    except Exception:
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
        usable = isinstance(entry, dict) and not is_miss and "is_anime" in entry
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
    if isinstance(entry, dict) and "_miss" not in entry and "is_anime" in entry:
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

def tmdbhelper_url(title_type, tmdb_id, season=None, number=None):
    base = "plugin://plugin.video.themoviedb.helper/?"
    if title_type == "movie":
        return base + urllib.parse.urlencode(
            {"info": "play", "type": "movie", "tmdb_id": tmdb_id})
    if season is not None and number is not None:
        return base + urllib.parse.urlencode(
            {"info": "play", "type": "tv", "tmdb_id": tmdb_id,
             "season": int(season), "episode": int(number)})
    return base + urllib.parse.urlencode(
        {"info": "seasons", "type": "tv", "tmdb_id": tmdb_id})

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
    display_name = prefix + raw_name
    if item.get("_lang") and item.get("_air"):
        display_name += " [COLOR gray]- %s[/COLOR]" % item["_air"]
    if item.get("_event_short"):
        display_name += " [COLOR gold]· %s[/COLOR]" % item["_event_short"]

    meta = get_tmdb_meta(title_type, tmdb_id)
    art = {}
    if meta.get("poster"):
        art["poster"] = art["thumb"] = art["icon"] = meta["poster"]
    if meta.get("fanart"):
        art["fanart"] = meta["fanart"]

    info = {
        "mediatype": mediatype,
        "title": display_name,
        "plot": meta.get("plot") or "",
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
        info["tagline"] = "[COLOR %s][B]%s[/B][/COLOR] [COLOR gray]\u00b7 %s%s[/COLOR]" % (
            color, status, "Film" if mediatype == "movie" else "Serie",
            (" \u00b7 " + (_grace_text(item) or item["_end"])) if (item.get("_gone") or item.get("_end")) else "")
        if item.get("_event_text"):
            notes.append(item["_event_text"] + (" (" + item["_event_short_age"] + ")" if item.get("_event_short_age") else ""))
        if item.get("_manual"):
            notes.append("Von dir festgelegt (Menue: Zuruecksetzen)")
        if item.get("_owned"):
            notes.append("In deiner Bibliothek/Refract-Liste")
        if item.get("_sequel"):
            notes.append("Neue Staffel/Fortsetzung")
        if item.get("_air"):
            notes.append(item["_air"])
        if item.get("_gone"):
            notes.append("Season beendet: bleibt noch %s, danach faellt der Titel aus 'Neue Season'" % _grace_text(item).replace("beendet, noch ", ""))
        elif item.get("_end"):
            notes.append("Bleibt in 'Neue Season' %s (danach faellt der Titel automatisch raus)" % item["_end"])
        if _as_note(item):
            notes.append(_as_note(item))
        if item.get("_via") == "a2y":
            notes.append("Synchro durch Anime2You-News belegt")
        if notes:
            info["plot"] = " | ".join(notes) + "\n\n" + info["plot"]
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

    ctx = [(SYNC_LABEL, "RunPlugin(%s)" % sync_url)]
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
            "plot": season.get("overview") or data.get("overview") or "",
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
        elif not is_watched and not highlighted_next:
            prefix = "[HEUTE] " if is_today else ""
            display_title = "[COLOR red][B]>> %s%s[/B][/COLOR]" % (prefix, ep_title)
            highlighted_next = True
        elif is_today:
            display_title = "[COLOR yellow][HEUTE] %s[/COLOR]" % ep_title
        else:
            display_title = ep_title

        label = "%d. %s" % (e_num, display_title)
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
            "plot": ep.get("overview") or "",
            "aired": ep.get("air_date") or "",
        }
        if ep.get("vote_average"):
            info["rating"] = float(ep["vote_average"])
        if is_watched:
            info["playcount"] = 1

        context = []
        if refract_id:
            if is_watched:
                mark_p = {
                    "mode": "mark", "refract": refract_id, "tmdb": str(tmdb_id or ""),
                    "tvdb": str(tvdb_id or ""), "season": s_num, "number": e_num, "watched": "0",
                }
                context.append(("Als ungesehen markieren (Refract)", "RunPlugin(%s)" % build_url(mark_p)))
            else:
                mark_p = {
                    "mode": "mark", "refract": refract_id, "tmdb": str(tmdb_id or ""),
                    "tvdb": str(tvdb_id or ""), "season": s_num, "number": e_num, "watched": "1",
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




def route_play(params):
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
    api.mark_episode(
        params["refract"], int(params["season"]), int(params["number"]),
        watched=watched,
    )
    update_watched_cache(
        {"refract": params.get("refract"), "tmdb": params.get("tmdb"), "tvdb": params.get("tvdb")},
        params["season"],
        params["number"],
        watched=watched,
    )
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
        split_movies = ADDON.getSettingBool("split_anime_movies")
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


def route_upnext(_params):
    api = get_api()
    # Up Next zeigt per Definition nur Unabgeschlossenes - unabhaengig von 'Gesehenes ausblenden'
    hide = True
    completed_ids = _completed_refract_ids(api)

    dub_set, sub_set = _get_dub_ids(api)
    entries = list(api.up_next())
    prefetch_tmdb([{"ids": (e.get("show") or e).get("ids") or {}, "type": "show"} for e in entries])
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

        label = lang_prefix + title_of(show)
        if season is not None and number is not None:
            label += "  \u2013  S%02dE%02d" % (int(season), int(number))
            episode_title = episode.get("title")
            if episode_title:
                label += " %s" % episode_title

        mark_params = {
            "mode": "mark",
            "refract": ids.get("refract") or "",
            "season": int(season or 0),
            "number": int(number or 0),
            "watched": "1",
        }
        target_params = {"mode": "noop"}
        is_folder = False
        if ADDON.getSettingBool("play_via_tmdbhelper") and ids.get("tmdb"):
            target_params = {
                "mode": "seasons",
                "tmdb_id": str(ids.get("tmdb")),
                "refract": str(ids.get("refract") or ""),
                "tvdb": str(ids.get("tvdb") or ""),
                "title": title_of(show),
            }
            is_folder = True
        meta = get_tmdb_meta("show", ids.get("tmdb"))
        art = {}
        if meta.get("poster"):
            art["poster"] = art["thumb"] = art["icon"] = meta["poster"]
        if meta.get("fanart"):
            art["fanart"] = meta["fanart"]
        add_item(
            label, target_params,
            is_folder=is_folder,
            art=art,
            info={
                "mediatype": "episode",
                "tvshowtitle": lang_prefix + title_of(show),
                "title": "%s%s - S%02dE%02d" % (lang_prefix, title_of(show), int(season or 0), int(number or 0)),
                "season": int(season or 0),
                "episode": int(number or 0),
                "plot": meta.get("plot") or "",
            },
            context=[("Als gesehen markieren (Refract)",
                      "RunPlugin(%s)" % build_url(mark_params))],
        )
    finish_dir(content="episodes", sort=True)

def _default_addon_art():
    return {
        "icon": ADDON.getAddonInfo("icon"),
        "thumb": ADDON.getAddonInfo("icon"),
        "poster": ADDON.getAddonInfo("icon"),
        "fanart": ADDON.getAddonInfo("fanart"),
    }

def _menu_art(name):
    """Eigenes Menue-Bild (resources/media/<name>.png); fehlt es, gilt das Standard-Icon."""
    art = _default_addon_art()
    try:
        path = os.path.join(translatePath(ADDON.getAddonInfo("path")), "resources", "media", name + ".png")
        if os.path.exists(path):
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
                return json.load(f)
    except Exception:
        pass
    return []

def _save_local_saved(entries):
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        tmp = _LOCAL_SAVED_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries, f)
        os.replace(tmp, _LOCAL_SAVED_PATH)
    except Exception:
        pass

def _get_dub_ids(api, force_refresh=False, include_local=True):
    """Liest die DUB/SUB-IDs blitzschnell von der Festplatte (+ lokale Merkliste, wenn include_local).

    include_local=False liefert nur, was in deinen Refract-Listen steht. Der Season-Sync braucht
    das, sonst gilt jeder lokale DUB-Eintrag wegen sich selbst als "schon in Refract" und fliegt raus.
    """
    dub_set = set()
    sub_set = set()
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

def _refresh_dub_news_cache(limit=25):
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

import re as _re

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
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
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

def _grace_text(item):
    """'noch N Tage', solange ein beendeter Titel in der Nachfrist steht."""
    gone = float(item.get("_gone") or 0)
    if not gone:
        return ""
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

def _anisearch_enabled():
    try:
        return ADDON.getSettingBool("anisearch_enabled")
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
_LIST_HINTS_PATH = os.path.join(_PROFILE_DIR, "list_dub_hints.json")
_ANIME_MAP_PATH = os.path.join(_PROFILE_DIR, "anime_map_cache.json")
_LIST_VIEW_MAX = 200

def _list_dubs_enabled():
    return _anisearch_enabled() and _setting_bool("anisearch_lists_enabled", True)

def _check_list_dubs(force=False):
    """Stufe 2: Titel deiner GER-SUB-Liste, fuer die AniSearch inzwischen eine deutsche Synchro kennt.

    TMDB-ID -> MAL-ID(s) (Community-Liste) -> aniSearch-ID -> Synchro-Status. Nur Hinweis: nichts wird
    geaendert oder auf Listen gesetzt. Neu hinzugekommene Treffer landen im Aenderungsprotokoll und
    loesen eine Meldung aus; der allererste Lauf legt nur die Ausgangslage an (keine Meldungsflut).
    """
    if not _list_dubs_enabled():
        return
    titles = _load_json_file(_SUB_TITLES_PATH, {})
    if not titles:
        return
    client = _anisearch_client()
    if not client.refresh():
        log("AniSearch Listen: noch keine AniSearch-Daten, uebersprungen")
        return
    from anime_map import AnimeMap
    amap = AnimeMap(_ANIME_MAP_PATH, _user_agent(), log=log)
    if not amap.refresh(force=force):
        log("AniSearch Listen: keine TMDB-MAL-Zuordnung verfuegbar, uebersprungen")
        return
    raw = _load_json_file(_DUB_SUB_CACHE_PATH, {})
    dub_tmdb = {str(x[1]) for x in raw.get("dub", []) if len(x) == 2 and x[0] == "tmdb"}
    store = _load_json_file(_LIST_HINTS_PATH, {})
    old = store.get("hints") or {}
    ignored = set(store.get("ignored") or [])
    baseline = bool(store.get("baseline"))
    now = time.time()
    hints, mapped, new_events = {}, 0, []
    for tid, t in titles.items():
        if tid in dub_tmdb:
            continue
        mals = amap.mals_for(t.get("type"), tid)
        if not mals:
            continue
        mapped += 1
        states = [st for st in (client.status_for_mal(m) for m in mals) if st]
        dubbed = sum(1 for st in states if st == "dubbed")
        planned = sum(1 for st in states if st == "planned")
        if not dubbed and not planned:
            continue
        status = "dubbed" if dubbed else "planned"
        prev = old.get(tid) or {}
        hints[tid] = {"title": t.get("title"), "year": t.get("year"), "type": t.get("type"), "status": status,
                      "dubbed": dubbed, "planned": planned, "total": len(states),
                      "first": prev.get("first") or now, "pushed": bool(prev.get("pushed"))}
        if baseline and tid not in ignored and (tid not in old or (prev.get("status") != "dubbed" and status == "dubbed")):
            part = "" if len(states) < 2 else " (%d von %d Teilen)" % (dubbed or planned, len(states))
            word = "vorhanden" if status == "dubbed" else "geplant"
            new_events.append({"ts": now, "key": "list:" + tid, "tmdb": tid, "title": t.get("title") or "?",
                               "kind": "liste", "short": "Synchro " + word,
                               "text": "AniSearch: deutsche Synchro %s bei einem Titel deiner SUB-Liste%s" % (word, part)})
    _save_json_file(_LIST_HINTS_PATH, {"baseline": True, "ignored": sorted(ignored), "hints": hints, "ts": now})
    log("AniSearch Listen: %d SUB-Titel, %d mit MAL-Zuordnung, %d mit deutscher Synchro (davon %d nur geplant)"
        % (len(titles), mapped, len(hints), sum(1 for h in hints.values() if h["status"] == "planned")))
    if new_events:
        _append_changes(new_events, now)
        try:
            xbmcgui.Dialog().notification(
                "AniSearch", "SUB-Liste: Synchro bei " + _short_names([e["title"] for e in new_events]), time=8000)
        except Exception:
            pass

def _list_hint_rows():
    store = _load_json_file(_LIST_HINTS_PATH, {})
    ignored = set(store.get("ignored") or [])
    rows = [(tid, h) for tid, h in (store.get("hints") or {}).items() if tid not in ignored and not h.get("pushed")]
    rows.sort(key=lambda r: (0 if r[1].get("status") == "dubbed" else 1, (r[1].get("title") or "").lower()))
    return rows

def _list_hint_item(tid, h):
    """Baut einen Eintrag fuer add_title aus einem Treffer der SUB-Liste."""
    part = ""
    if h.get("total", 1) > 1:
        part = " (%d von %d Teilen)" % (h.get("dubbed") or h.get("planned") or 0, h["total"])
    word = "vorhanden" if h.get("status") == "dubbed" else "geplant"
    item = {"type": h.get("type") or "show", "title": h.get("title") or "?", "ids": {"tmdb": tid},
            "_lang": "other", "_as": h.get("status"), "_list_hint": True,
            "_event_text": "AniSearch: deutsche Synchro %s%s - steht auf deiner SUB-Liste" % (word, part)}
    if h.get("year"):
        item["year"] = h["year"]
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
        return ADDON.getSettingBool("a2y_search_enabled")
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
                add("undub", "DUB zurueckgenommen", "DUB zurueckgenommen: kein Treffer mehr bei der strengeren Namenspruefung")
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

def _revalidate_news_dubs(saved, media_by_id, corpus):
    """Nimmt automatisch gesetzte DUB-Markierungen zurueck, die die aktuelle Namenspruefung nicht mehr belegt.

    Gilt nur fuer Markierungen aus News/Anime2You-Suche (oder aeltere ohne Beleg). Deine eigenen
    Festlegungen und Treffer aus deinen Refract-Listen bleiben unberuehrt.
    """
    reverted = []
    for x in saved:
        if "_s_idx" not in x or x.get("_manual"):
            continue
        if not (x.get("_lang") == "dub" and x.get("_conf") == "ok"):
            continue
        if (x.get("_why") or {}).get("src") in ("liste", "manual"):
            continue
        media = media_by_id.get(str(x.get("_al_id") or "")) or {}
        names = []
        for t in [x.get("_season_title"), x.get("title")] + list(x.get("_names") or []):
            n = _norm_title(t or "")
            if len(n) >= 4 and n not in names:
                names.append(n)
        supported = _classify_in_news(corpus, _name_variants(names)) == "dub"
        if not supported and media:
            supported = _classify_in_news(corpus, _media_check_names(media)) == "dub"
        if supported:
            continue
        x["_lang"], x["_conf"] = "other", "guess"
        for k in ("_why", "_via"):
            x.pop(k, None)
        reverted.append(x.get("_season_title") or x.get("title") or "?")
        log("DUB zurueckgenommen: '%s' (kein News-Treffer mehr bei der aktuellen Namenspruefung)" % reverted[-1])
    return reverted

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

def _sync_season_background(show_progress=False, force=False):
    """Season-Abgleich: News neu bewerten (immer), AniList-Season neu einlesen (hoechstens taeglich)."""
    saved = _load_local_saved()
    before_snap = _season_snapshot(saved)
    progress = None
    if show_progress:
        progress = xbmcgui.DialogProgress()
        progress.create("Neue Season", "Lade deutsche Synchro- & Simulcast-News...")

    try:
        # 1) News holen und lokale Eintraege neu bewerten (billig, ohne Refract-API)
        corpus = _build_news_corpus(_refresh_dub_news_cache(limit=25 if show_progress else 60))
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
            return saved

        # 2) Voller Abgleich: Refract-Bestand + AniList-Season
        if progress:
            progress.update(15, "Gleiche mit Refract-Listen ab...")
        api = get_api()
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
                    if time.time() - gone >= _SEASON_GRACE_DAYS * 86400:
                        continue
                if x.get("_lang") == "other" and not x.get("_owned") \
                        and (cur_s_idx - int(x.get("_s_idx") or cur_s_idx)) >= 2:
                    continue
            elif tid in started_tmdb or ("tmdb", tid) in dub_set:
                continue        # von dir selbst gemerkt und inzwischen in Refract
            kept.append(x)
        saved = kept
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
        _apply_anisearch(saved, media_by_id)
        if progress:
            progress.update(96, "Suche Synchro-News zu [DUB?]-Titeln...")
        try:
            _a2y_confirm_dubs(saved, media_by_id, 3 if progress else 8)
        except Exception as err:
            log("Anime2You-Suche uebersprungen: %s" % err)
        try:
            _check_list_dubs(force=force)
        except Exception as err:
            log("AniSearch Listen uebersprungen: %s" % err)

        if _setting_bool("season_auto_push", False):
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
        _record_season_changes(before_snap, saved)
        _save_local_saved(saved)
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
    if not dlg.yesno("Refract-Liste", "'%s' auf GER-DUB setzen?\nAuf GER-SUB bleibt der Titel stehen (Entfernen geht nur in Refract)."
                     % (h.get("title") or tid)):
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


ROUTES = {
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
    "qrkey": route_qr_key,
    "season2refract": route_season_to_refract,
    "refreshseason": route_refresh_season,
    "seasons": route_seasons,
    "episodes": route_episodes,
    "play": route_play,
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
}

def route_index(_params):
    art = _default_addon_art()
    if not secrets_store.get("api_key"):
        add_item("[COLOR yellow]API-Key per Handy eingeben (QR-Code)[/COLOR]", {"mode": "qrkey"}, art=art)
    add_item("Verlauf & Poster vorladen (Cache)", {"mode": "preload"}, art=_menu_art("preload"))
    if ADDON.getSettingBool("anime_features"):
        add_item("Neue Season", {"mode": "localsaved"}, art=_menu_art("season"), is_folder=True)
        n_list = sum(1 for _, h in _list_hint_rows() if h.get("status") == "dubbed")
        if n_list:
            add_item("SUB-Liste: Synchro vorhanden [COLOR lime](%d)[/COLOR]" % n_list, {"mode": "listdubs"}, art=_menu_art("season"), is_folder=True)
        unread = _unread_changes()
        add_item("Neu seit letztem Besuch" + (" [COLOR red](%d)[/COLOR]" % unread if unread else ""),
                 {"mode": "seasonchanges"}, art=_menu_art("changes"), is_folder=True)
        add_item("Neue Season (Widget-Ansichten)", {"mode": "seasonwidgets"}, art=_menu_art("widgets"), is_folder=True)
    add_item("Genre-Listen auf Refract sortieren", {"mode": "genresort"}, art=_menu_art("genre"))
    add_item("Merkliste", {"mode": "watchlist"}, art=art, is_folder=True)
    add_item("Filme", {"mode": "library", "type": "movie"}, art=art, is_folder=True)
    add_item("Up Next", {"mode": "upnext"}, art=art, is_folder=True)
    add_item("Gesehen \u2013 nochmal schauen", {"mode": "rewatch"}, art=art, is_folder=True)   
    add_item("Meine Listen", {"mode": "lists"}, art=art, is_folder=True)
    for status, label in STATUS_LABELS:
        add_item(label, {"mode": "library", "status": status}, art=art, is_folder=True)
    finish_dir(content="files", sort=False)

# Routen ohne Verzeichnis: sie starten etwas oder aendern Daten.
ACTION_ROUTES = {"play", "sync", "syncshow", "mark", "adddub", "searchadd", "localdel", "localfix", "refreshseason", "kodiexport", "genresort", "qrkey", "season2refract", "confirmdub", "nodub", "notdub", "resetauto", "listdubno", "listdubpush", "why", "noop"}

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

def main():
    query = sys.argv[2].lstrip("?") if len(sys.argv) > 2 else ""
    params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
    mode = params.get("mode")
    handler = ROUTES.get(mode, route_index)
    is_action = mode in ACTION_ROUTES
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
