# -*- coding: utf-8 -*-
"""Fehlende Anime-Beschreibungen: aniSearch (deutsch), sonst TMDB (englisch).

Die Listen selbst laden nichts. Sie merken nur vor, was fehlt (want/flush). Der Hintergrunddienst holt
es spaeter (process), langsam wegen der Grenzen von aniSearch: ohne Token 10 s Pause, 150 Abrufe je Tag.
Bedingung von aniSearch: als Quelle nennen, bei deren Texten mit Link direkt dabei.

Kein xbmc-Import, damit es sich ausserhalb von Kodi testen laesst.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

API = "https://api.anisearch.com/v1/anime/%s?lang=de"
CACHE = "descriptions.json"
WANTED = "descriptions_wanted.json"
PAUSE = 10                    # Sekunden zwischen zwei aniSearch-Abrufen
DAILY = 100                   # je Tag (Grenze 150, der Synchro-Abgleich braucht auch welche)
KEEP = 90 * 86400
RETRY_NONE = 30 * 86400       # nichts gefunden: erst nach 30 Tagen wieder fragen

_pending = set()
_memo = {}                    # Pfad -> (Aenderungszeit, Inhalt)


def _load(folder, name):
    path = os.path.join(folder, name)
    try:
        stamp = os.path.getmtime(path)
        if _memo.get(path, (None,))[0] != stamp:
            with open(path, "r", encoding="utf-8") as f:
                _memo[path] = (stamp, json.load(f))
        data = _memo[path][1]
        return dict(data) if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(folder, name, data):
    path = os.path.join(folder, name)
    try:
        os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        _memo.pop(path, None)
    except Exception:
        pass


def lookup(folder, key):
    """(Text fuer den Plot, neu holen?)"""
    entry = _load(folder, CACHE).get(key)
    if not entry:
        return "", True
    age = time.time() - float(entry.get("ts") or 0)
    text = entry.get("text") or ""
    if not text:
        return "", age >= RETRY_NONE
    if entry.get("src") == "anisearch":
        text = "%s\n\nQuelle: aniSearch, %s" % (text, entry.get("url") or "https://www.anisearch.de")
    else:
        text = "(Englisch, TMDB)\n%s" % text
    return text, age >= KEEP


def want(key):
    _pending.add(key)


def flush(folder):
    """Die beim Aufbau einer Liste vorgemerkten Titel in einem Rutsch speichern."""
    if not _pending:
        return
    wanted = _load(folder, WANTED)
    new = [k for k in _pending if k not in wanted]
    _pending.clear()
    if new:
        now = int(time.time())
        wanted.update((k, now) for k in new)
        _save(folder, WANTED, wanted)


def due(folder, now=time.time):
    """Ist etwas vorgemerkt und darf aniSearch gerade gefragt werden? (spart sonst das Laden der Zuordnungen)"""
    if not _load(folder, WANTED):
        return False
    state = _load(folder, CACHE).get("_state") or {}
    if state.get("day") == time.strftime("%Y-%m-%d", time.localtime(now())) and state.get("n", 0) >= DAILY:
        return False
    return now() >= state.get("pause", 0)


def clean(text):
    """Spoiler-Abschnitte, BBCode und HTML entfernen."""
    text = re.sub(r"(?is)\[spoiler[^\]]*\].*?\[/spoiler\]", "", text or "")
    text = re.sub(r"(?i)\[/?(b|i|u|s|url|quote|spoiler|center|color|size)(=[^\]]*)?\]", "", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", text.replace("\r", "")).strip()


def parse_synopsis(data):
    """Antwort des Id-Endpunkts -> (deutscher Text, Link) oder None."""
    if isinstance(data, dict) and data.get("not_found_ids") and not data.get("results"):
        return None
    result = data.get("results", data) if isinstance(data, dict) else data
    if isinstance(result, dict) and "releases" not in result:
        result = list(result.values())
    if isinstance(result, list):
        result = result[0] if result else {}
    if not isinstance(result, dict) or "releases" not in result:
        raise ValueError("unbekanntes Format: %s" % sorted(data)[:8] if isinstance(data, dict) else "unbekanntes Format")
    release = (result.get("releases") or {}).get("de")
    if isinstance(release, list):
        release = release[0] if release else {}
    synopsis = (release or {}).get("synopsis")
    text = clean(synopsis.get("text")) if isinstance(synopsis, dict) else ""
    return (text, result.get("url") or "") if text else None


def fetch_synopsis(as_id, user_agent, opener=urllib.request.urlopen):
    req = urllib.request.Request(API % as_id, headers={"User-Agent": user_agent, "Accept": "application/json"})
    with opener(req, timeout=30) as resp:
        return parse_synopsis(json.loads(resp.read().decode("utf-8")))


def process(folder, as_ids, english, user_agent, log, wait, limit=5, fetch=fetch_synopsis, now=time.time):
    """Holt bis zu `limit` vorgemerkte Beschreibungen. Gibt die Anzahl zurueck.

    as_ids(key) -> aniSearch-IDs (beste zuerst; None = Zuordnung noch nicht geladen, spaeter);
    english(key) -> englischer Text; wait(sekunden) -> True, wenn abgebrochen werden soll.
    """
    wanted = _load(folder, WANTED)
    store = _load(folder, CACHE)
    state = dict(store.get("_state") or {})
    today = time.strftime("%Y-%m-%d", time.localtime(now()))
    if state.get("day") != today:
        state = {"day": today, "n": 0, "pause": state.get("pause", 0)}
    done, requests = [], 0
    for key in list(wanted):
        if len(done) >= limit:
            break
        text, url, src, stamp = "", "", "", int(now())
        try:
            ids = as_ids(key) if as_ids else []
        except Exception as error:
            log("Beschreibungen: Zuordnung fehlgeschlagen (%s)" % error)
            ids = []
        if ids is None:
            continue
        odd = False
        if ids:
            if now() < state.get("pause", 0) or state["n"] >= DAILY:
                continue                           # spaeter deutsch, nicht vorschnell englisch
            if requests and wait(PAUSE):
                break
            requests += 1
            state["n"] += 1
            try:
                found = fetch(ids[0], user_agent)
                if found:
                    text, url, src = found[0], found[1], "anisearch"
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    retry = (error.headers or {}).get("Retry-After") if error.code == 429 else None
                    pause = 86400 if error.code in (401, 403) else int(retry) if str(retry).isdigit() else 3600
                    state["pause"] = now() + max(pause, 600)
                    log("Beschreibungen: aniSearch HTTP %s, Pause" % error.code)
                    continue
            except ValueError as error:            # Antwort unlesbar: erst einmal englisch, morgen neu
                log("Beschreibungen: unerwartete Antwort von aniSearch (%s)" % error)
                odd = True
            except Exception as error:
                state["pause"] = now() + 3600
                log("Beschreibungen: aniSearch nicht nutzbar (%s)" % error)
                continue
        if not text:
            try:
                text = clean(english(key))
                src = "tmdb" if text else ""
                if odd:
                    stamp -= (KEEP if text else RETRY_NONE) - 86400
            except Exception as error:
                log("Beschreibungen: TMDB fehlgeschlagen (%s)" % error)
                stamp -= RETRY_NONE - 86400        # morgen neu, nicht alle paar Minuten
        store[key] = {"text": text, "src": src, "url": url, "ts": stamp}
        done.append(key)
    if done or state != store.get("_state"):
        store["_state"] = state
        _save(folder, CACHE, store)
    if done:
        latest = _load(folder, WANTED)             # Listen koennen inzwischen Neues vorgemerkt haben
        for key in done:
            latest.pop(key, None)
        _save(folder, WANTED, latest)
    return len(done)
