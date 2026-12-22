# -*- coding: utf-8 -*-
"""TMDB-ID -> MyAnimeList-ID(s), aus der Community-Liste Kometa-Team/Anime-IDs (MIT-Lizenz).

anime_ids.json ist nach AniDB-ID geordnet; jeder Eintrag kennt mal_id und tmdb_show_id/tmdb_movie_id
(auch mehrere, kommagetrennt). Daraus entsteht eine kleine Tabelle TMDB -> [MAL, ...]. Eine Serie kann
mehrere MAL-Eintraege haben (Staffeln/Teile). Das Modul kennt kein Kodi und laesst sich so testen.
Faellt der Abruf aus, bleibt der zuletzt gespeicherte Stand erhalten.
"""
import json
import os
import time
import urllib.request

URL = "https://raw.githubusercontent.com/Kometa-Team/Anime-IDs/master/anime_ids.json"
_TTL = 7 * 86400
_BACKOFF = 6 * 3600


def _ids(value):
    """5 | '1,2,3' | [1, '2'] -> [1, 2, 3]"""
    if value is None:
        return []
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [int(value)]
    parts = value if isinstance(value, list) else str(value).split(",")
    return [int(str(p).strip()) for p in parts if str(p).strip().isdigit()]


_MAL_KEYS = ("mal_id", "myanimelist_id", "mal")
_SHOW_KEYS = ("tmdb_show_id", "tmdb_tv_id")
_MOVIE_KEYS = ("tmdb_movie_id",)


def _first(entry, keys):
    for k in keys:
        if entry.get(k) not in (None, ""):
            return entry[k]
    return None


def _entries(data, depth=0):
    """Die Eintraege (dicts) der Datei, auch wenn sie verpackt oder als Liste geliefert werden."""
    known = _MAL_KEYS + _SHOW_KEYS + _MOVIE_KEYS + ("anidb_id",)
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    if not isinstance(data, dict) or depth > 2:
        return []
    direct = [v for v in data.values() if isinstance(v, dict) and any(k in v for k in known)]
    if direct:
        return direct
    for v in data.values():
        if isinstance(v, (dict, list)):
            found = _entries(v, depth + 1)
            if found:
                return found
    return []


def describe(data):
    """Kurze Beschreibung des Aufbaus (fuers Log, wenn nichts erkannt wird)."""
    try:
        if isinstance(data, dict):
            keys = list(data.keys())[:4]
            first = data[keys[0]] if keys else None
            return "dict mit %d Schluesseln, erste: %s, Beispiel: %s" % (len(data), keys, json.dumps(first)[:240])
        if isinstance(data, list):
            return "Liste mit %d Eintraegen, Beispiel: %s" % (len(data), json.dumps(data[0] if data else None)[:240])
        return "Typ %s" % type(data).__name__
    except Exception:
        return "Typ %s" % type(data).__name__


def parse(data):
    out = {"show": {}, "movie": {}}
    for entry in _entries(data):
        mals = _ids(_first(entry, _MAL_KEYS))
        if not mals:
            continue
        for kind, keys in (("show", _SHOW_KEYS), ("movie", _MOVIE_KEYS)):
            for tid in _ids(_first(entry, keys)):
                bucket = out[kind].setdefault(str(tid), [])
                bucket.extend(m for m in mals if m not in bucket)
    if not out["show"] and not out["movie"]:
        raise ValueError("anime_ids: keine Zuordnungen gefunden (%s)" % describe(data))
    return out


def _download(user_agent, timeout=120):
    req = urllib.request.Request(URL, headers={"User-Agent": user_agent, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AnimeMap:
    def __init__(self, cache_path, user_agent, log=None, now=None, fetch=None):
        self.cache_path, self.user_agent = cache_path, user_agent
        self.log = log or (lambda m: None)
        self._now = now or time.time
        self._fetch = fetch or _download
        self.cache = self._load()

    def _load(self):
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self):
        disk = self._load()
        if disk.get("data") and disk.get("ts", 0) > self.cache.get("ts", 0):
            self.cache = dict(disk, next_try=max(self.cache.get("next_try", 0), disk.get("next_try", 0)))
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.cache, f)
            os.replace(tmp, self.cache_path)
        except Exception as err:
            self.log("Anime-Zuordnung: Zwischenspeicher nicht schreibbar (%s)" % err)

    def refresh(self, force=False):
        """Laedt die Liste nach, wenn sie aelter als 7 Tage ist. True, wenn Daten vorhanden sind.

        Nach einem Fehler wird 6 Stunden pausiert; force=True (z. B. 'Season jetzt aktualisieren')
        ignoriert diese Pause einmal.
        """
        now = self._now()
        c = self.cache
        if c.get("next_try", 0) > now + _BACKOFF:          # unsinniger Wert (z. B. Uhr verstellt): zuruecksetzen
            c["next_try"] = 0
        due = not c.get("data") or now - c.get("ts", 0) >= _TTL
        if due and (force or now >= c.get("next_try", 0)):
            try:
                c["data"] = parse(self._fetch(self.user_agent))
                c["ts"], c["next_try"] = now, 0
                self.log("Anime-Zuordnung: %d Serien, %d Filme geladen" % (len(c["data"]["show"]), len(c["data"]["movie"])))
            except Exception as err:
                c["next_try"] = now + _BACKOFF
                self.log("Anime-Zuordnung: Abruf fehlgeschlagen (%s)" % err)
            self._save()
        elif due:
            self.log("Anime-Zuordnung: Pause nach einem Fehler, naechster Versuch in %d Min. "
                     "('Season jetzt aktualisieren' versucht es sofort)" % max(1, int((c.get("next_try", 0) - now) // 60)))
        return bool(self.cache.get("data"))

    def mals_for(self, kind, tmdb_id):
        """MAL-IDs zu einer TMDB-ID (kind 'show' oder 'movie'); leere Liste, wenn unbekannt."""
        data = self.cache.get("data") or {}
        return list((data.get("movie" if kind == "movie" else "show") or {}).get(str(tmdb_id), []))
