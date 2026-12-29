# -*- coding: utf-8 -*-
"""TMDB-ID -> MyAnimeList-ID(s) und aniSearch-ID(s), aus Community-Zuordnungslisten.

Quellen (in dieser Reihenfolge, die erste brauchbare gewinnt):
  1. Fribb/anime-lists  anime-list-full.json  (kennt themoviedb_id, mal_id, anisearch_id)
  2. Fribb/anime-lists  anime-list-mini.json
  3. Kometa-Team/Anime-IDs anime_ids.json    (nur, wenn dort TMDB-Felder vorhanden sind)
Eine Serie kann mehrere Eintraege haben (Staffeln/Teile): alle IDs werden zusammengefasst.
Das Modul kennt kein Kodi und laesst sich so testen. Faellt der Abruf aus, bleibt der alte Stand erhalten.
"""
import json
import os
import time
import urllib.request

SOURCES = (
    "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json",
    "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-mini.json",
    "https://raw.githubusercontent.com/Kometa-Team/Anime-IDs/master/anime_ids.json",
)
_TTL = 7 * 86400
_BACKOFF = 6 * 3600
_MAL_KEYS = ("mal_id", "myanimelist_id")
_AS_KEYS = ("anisearch_id",)
_TMDB_KEYS = ("themoviedb_id", "tmdb_id")
_SHOW_KEYS = ("tmdb_show_id", "tmdb_tv_id")
_TVDB_KEYS = ("thetvdb_id", "tvdb_id")
_MIN_PLAUSIBLE = 300      # weniger Zuordnungen insgesamt: Datei ist offenbar nicht die erwartete
_MOVIE_KEYS = ("tmdb_movie_id",)
_KNOWN = _MAL_KEYS + _AS_KEYS + _TMDB_KEYS + _SHOW_KEYS + _MOVIE_KEYS + ("anidb_id", "thetvdb_id", "tvdb_id")


def _ids(value):
    """5 | '1,2,3' | [1, '2'] -> [1, 2, 3]"""
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [int(value)]
    parts = value if isinstance(value, list) else str(value).split(",")
    return [int(str(p).strip()) for p in parts if str(p).strip().isdigit()]


def _first(entry, keys):
    for k in keys:
        if entry.get(k) not in (None, ""):
            return entry[k]
    return None


def _entries(data, depth=0):
    """Die Eintraege (dicts) der Datei, auch wenn sie verpackt oder als Liste geliefert werden."""
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    if not isinstance(data, dict) or depth > 2:
        return []
    direct = [v for v in data.values() if isinstance(v, dict) and any(k in v for k in _KNOWN)]
    if direct:
        return direct
    for v in data.values():
        if isinstance(v, (dict, list)):
            found = _entries(v, depth + 1)
            if found:
                return found
    return []


def describe(data):
    """Aufbau der Datei fuers Log: bei erkannten Eintraegen deren haeufigste Felder, sonst eine Strukturskizze."""
    try:
        entries = _entries(data)
        if entries:
            counts = {}
            for e in entries:
                for k in e:
                    counts[k] = counts.get(k, 0) + 1
            top = ", ".join("%s:%d" % (k, n) for k, n in sorted(counts.items(), key=lambda kv: -kv[1])[:14])
            return "%d Eintraege, Felder: %s, Beispiel: %s" % (len(entries), top, json.dumps(entries[0])[:200])
        if isinstance(data, dict):
            keys = list(data.keys())[:4]
            first = data[keys[0]] if keys else None
            return "dict mit %d Schluesseln, erste: %s, Beispiel: %s" % (len(data), keys, json.dumps(first)[:200])
        if isinstance(data, list):
            return "Liste mit %d Eintraegen, Beispiel: %s" % (len(data), json.dumps(data[0] if data else None)[:200])
        return "Typ %s" % type(data).__name__
    except Exception:
        return "Typ %s" % type(data).__name__


def parse(data, min_total=1):
    """-> {'show': {tmdb: {'m': [mal], 'a': [anisearch]}}, 'movie': {...}, 'tvdb': {tvdb: {...}}}

    'tvdb' ist die Bruecke fuer Serien: Fribb kennt fuer Serien meist nur die TVDB-ID, TMDB liefert sie per external_ids.
    """
    out = {"v": 2, "show": {}, "movie": {}, "tvdb": {}, "types": {"a": {}, "m": {}}}

    def put(bucket, key, mals, aids):
        b = out[bucket].setdefault(str(key), {"m": [], "a": []})
        b["m"].extend(m for m in mals if m not in b["m"])
        b["a"].extend(a for a in aids if a not in b["a"])

    for entry in _entries(data):
        mals, aids = _ids(_first(entry, _MAL_KEYS)), _ids(_first(entry, _AS_KEYS))
        if not mals and not aids:
            continue
        typ = str(entry.get("type") or "").upper() or "?"        # TV, MOVIE, OVA, ONA, SPECIAL ...
        for m_ in mals:
            out["types"]["m"].setdefault(str(m_), typ)
        for a_ in aids:
            out["types"]["a"].setdefault(str(a_), typ)
        for t in _ids(_first(entry, _SHOW_KEYS)):
            put("show", t, mals, aids)
        for t in _ids(_first(entry, _MOVIE_KEYS)):
            put("movie", t, mals, aids)
        kind = "movie" if str(entry.get("type") or "").upper() == "MOVIE" else "show"
        for t in _ids(_first(entry, _TMDB_KEYS)):
            put(kind, t, mals, aids)
        for t in _ids(_first(entry, _TVDB_KEYS)):
            put("tvdb", t, mals, aids)
    total = len(out["show"]) + len(out["movie"]) + len(out["tvdb"])
    if total < max(1, min_total):
        raise ValueError("%s Zuordnungen gefunden, erwartet mindestens %d (%s)"
                         % ("nur %d" % total if total else "keine", max(1, min_total), describe(data)))
    return out


def _download(user_agent, url, timeout=180):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AnimeMap:
    def __init__(self, cache_path, user_agent, log=None, now=None, fetch=None, sources=None, min_total=_MIN_PLAUSIBLE):
        self.cache_path, self.user_agent = cache_path, user_agent
        self.min_total = min_total
        self.log = log or (lambda m: None)
        self._now = now or time.time
        self._fetch = fetch or _download
        self.sources = sources or SOURCES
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
        if c.get("data") is not None and ("tvdb" not in (c.get("data") or {}) or (c.get("data") or {}).get("v") != 2):
            # Zwischenspeicher aus aelterer Version (ohne TVDB-Teil): verwerfen und neu laden
            self.log("Anime-Zuordnung: Zwischenspeicher im alten Format, wird neu geladen")
            c["data"], c["ts"] = None, 0
        due = not c.get("data") or now - c.get("ts", 0) >= _TTL
        if due and (force or now >= c.get("next_try", 0)):
            for url in self.sources:
                name = url.rsplit("/", 1)[-1]
                try:
                    data = parse(self._fetch(self.user_agent, url), self.min_total)
                except Exception as err:
                    self.log("Anime-Zuordnung: %s nicht brauchbar (%s)" % (name, err))
                    continue
                c["data"], c["ts"], c["next_try"], c["source"] = data, now, 0, name
                self.log("Anime-Zuordnung: %s: %d Serien, %d Filme, %d Serien ueber TVDB-ID geladen"
                         % (name, len(data["show"]), len(data["movie"]), len(data["tvdb"])))
                break
            else:
                c["next_try"] = now + _BACKOFF
                self.log("Anime-Zuordnung: keine Quelle brauchbar, naechster Versuch in %d Min." % (_BACKOFF // 60))
            self._save()
        elif due:
            self.log("Anime-Zuordnung: Pause nach einem Fehler, naechster Versuch in %d Min. "
                     "('Season jetzt aktualisieren' versucht es sofort)" % max(1, int((c.get("next_try", 0) - now) // 60)))
        return bool(self.cache.get("data"))

    def type_of(self, aid=None, mal=None):
        """Art eines Teils laut Liste ('TV', 'MOVIE', 'OVA', 'ONA', 'SPECIAL' ...) oder '?'."""
        types = (self.cache.get("data") or {}).get("types") or {}
        return (types.get("a", {}).get(str(aid)) if aid else None) or (types.get("m", {}).get(str(mal)) if mal else None) or "?"

    def ids_for(self, kind, tmdb_id, tvdb_id=None):
        """(MAL-IDs, aniSearch-IDs) zu einer TMDB-ID (kind 'show' oder 'movie'), bei Serien zusaetzlich ueber die TVDB-ID."""
        data = self.cache.get("data") or {}
        mals, aids = [], []
        recs = [(data.get("movie" if kind == "movie" else "show") or {}).get(str(tmdb_id))]
        if kind != "movie" and tvdb_id:
            recs.append((data.get("tvdb") or {}).get(str(tvdb_id)))
        for rec in recs:
            if isinstance(rec, list):                       # aelteres Zwischenspeicher-Format
                rec = {"m": rec, "a": []}
            for m in (rec or {}).get("m") or []:
                if m not in mals:
                    mals.append(m)
            for a in (rec or {}).get("a") or []:
                if a not in aids:
                    aids.append(a)
        return mals, aids

    def mals_for(self, kind, tmdb_id, tvdb_id=None):
        """Nur die MAL-IDs (Kurzform von ids_for)."""
        return self.ids_for(kind, tmdb_id, tvdb_id)[0]
