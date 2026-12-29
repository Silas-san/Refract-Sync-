# -*- coding: utf-8 -*-
"""Sortiert Titel aus Refract-Bibliothek und Merkliste automatisch in Genre-Listen (normale Listen).

Refract-Smart-Lists lassen sich ueber die API weder anlegen noch befuellen oder lesen, deshalb legt das
Add-on eigene, normale Listen an ("Genre: Action", ...) und setzt die Titel anhand der TMDB-Genres hinein.
Der Stand wird gespeichert: bei jedem Lauf werden nur neue Titel bearbeitet; bei Rate-Limit (429) wird
sauber unterbrochen und spaeter fortgesetzt.
"""
import json
import os
import time

from refract_api import RefractError

# TMDB-Genre-ID -> Listenname (Serien und Filme). Kombi-Genres der Serien werden aufgeteilt.
_TV = {
    10759: ["Action", "Abenteuer"], 35: ["Komödie"], 80: ["Krimi"], 99: ["Dokumentarfilm"], 18: ["Drama"],
    10751: ["Familie"], 9648: ["Mystery"], 10765: ["Science-Fiction", "Fantasy"], 10768: ["Krieg"],
    37: ["Western"],
}
_MOVIE = {
    28: ["Action"], 12: ["Abenteuer"], 35: ["Komödie"], 80: ["Krimi"], 99: ["Dokumentarfilm"], 18: ["Drama"],
    10751: ["Familie"], 14: ["Fantasy"], 36: ["Historie"], 27: ["Horror"], 10402: ["Musik"],
    9648: ["Mystery"], 10749: ["Romantik"], 878: ["Science-Fiction"], 53: ["Thriller"], 10752: ["Krieg"],
    37: ["Western"],
}
# nicht als Liste: 16 Animation (fast alles bei Anime), Kids, News, Reality, Soap, Talk, TV-Film

def genres_for(kind, genre_ids, keywords=None):
    """Listennamen fuer eine Titel-Art ('show'/'movie') und TMDB-Genre-IDs, in TMDB-Reihenfolge, ohne Doppelte.

    keywords: TMDB-Schlagwoerter (Namen). Enthalten sie 'isekai' / 'another world', kommt 'Isekai' dazu
    (kein TMDB-Genre, aber bei Anime das wichtigste Raster).
    """
    table = _MOVIE if kind == "movie" else _TV
    out = []
    for gid in genre_ids or []:
        for name in table.get(gid, []):
            if name not in out:
                out.append(name)
    for kw in keywords or []:
        k = (kw or "").lower()
        if "isekai" in k or "another world" in k:
            if "Isekai" not in out:
                out.insert(0, "Isekai")
            break
    return out


def parse_names(text):
    """'Isekai, Drama' -> {'isekai', 'drama'}; leer = None (alle)."""
    names = {n.strip().lower() for n in (text or "").replace(";", ",").split(",") if n.strip()}
    return names or None

_STATE_VERSION = 3


class GenreSorter(object):
    """Anime (Refract 'is_anime' oder Animation unter den ersten zwei TMDB-Genres): Serien kommen in Listen
    mit prefix_series (z. B. 'Anime Isekai', 'Anime Drama'), Anime-Filme in die eine Liste anime_movie_list.
    Alles andere kommt in Listen mit prefix_movies (z. B. 'Horror', nur das erste Genre, wenn movie_first)."""

    def __init__(self, api, fetch_tmdb, state_path, log, prefix_movies="", prefix_series="Anime ",
                 movie_first=True, series_allow=None, movie_allow=None, cancelled_fn=None, progress_fn=None,
                 anime_movie_list="Anime Filme", regular_movie_list=""):
        self.api = api
        self.fetch_tmdb = fetch_tmdb
        self.state_path = state_path
        self.log = log
        self.prefix_movies = prefix_movies or ""
        self.prefix_series = prefix_series or ""
        self.movie_first = movie_first
        self.anime_movie_list = (anime_movie_list or "").strip()    # leer = Anime-Filme in keine eigene Liste
        self.regular_movie_list = (regular_movie_list or "").strip()   # Sammelliste fuer alle Nicht-Anime-Filme
        self.series_allow = series_allow      # None = alle Genres; sonst Menge kleingeschriebener Namen
        self.movie_allow = movie_allow
        self.cancelled = cancelled_fn or (lambda: False)
        self.progress = progress_fn or (lambda done, total, text: None)
        self.state = self._load()

    # ---------- Zustand ----------

    def _load(self):
        try:
            if os.path.exists(self.state_path):
                with open(self.state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("v") == _STATE_VERSION:
                    data.setdefault("titles", {})
                    data.setdefault("lists", {})
                    return data
        except Exception:
            pass
        return {"v": _STATE_VERSION, "titles": {}, "lists": {}}

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False)
            os.replace(tmp, self.state_path)
        except Exception as err:
            self.log("Genre-Sortierung: Zustand nicht gespeichert: %s" % err)

    # ---------- Quellen ----------

    def _source_items(self):
        """Bibliothek + Merkliste: refract_id -> (Art, tmdb, is_anime)."""
        items = {}
        for it in list(self.api.library()) + list(self.api.watchlist()):
            ids = it.get("ids") or {}
            rid = ids.get("refract")
            tmdb = ids.get("tmdb")
            if rid and tmdb and str(rid) not in items:
                items[str(rid)] = ("movie" if it.get("type") == "movie" else "show", int(tmdb),
                                   bool(it.get("is_anime")))
        return items

    def _lookup_genres(self, todo, max_lookups):
        """Holt fehlende TMDB-Genres parallel. Gibt die Anzahl der geholten Titel zurueck."""
        from concurrent.futures import ThreadPoolExecutor
        batch = list(todo.items())[:max_lookups]
        if not batch:
            return 0

        def one(entry):
            rid, (kind, tmdb, is_anime) = entry
            if kind == "movie":
                data = self.fetch_tmdb("movie/%s" % tmdb)
                kws = []
            else:
                data = self.fetch_tmdb("tv/%s?append_to_response=keywords" % tmdb)
                kws = [k.get("name") for k in ((data.get("keywords") or {}).get("results") or [])]
            ids = [g.get("id") for g in (data.get("genres") or [])]
            anime = bool(is_anime) or 16 in ids[:2]
            return rid, kind, anime, genres_for(kind, ids, kws)

        got = 0
        with ThreadPoolExecutor(max_workers=6) as pool:
            for fut in [pool.submit(one, e) for e in batch]:
                if self.cancelled():
                    break
                try:
                    rid, kind, anime, names = fut.result()
                except Exception as err:
                    self.log("Genre-Sortierung: TMDB-Genres fehlen fuer einen Titel: %s" % err)
                    continue
                self.state["titles"][rid] = {"k": kind, "a": anime, "g": names, "done": []}
                got += 1
        return got

    def _targets(self, st):
        """Vollstaendige Listennamen, in die dieser Titel gehoert."""
        if st.get("a") and st.get("k") == "movie":
            if not self.anime_movie_list:
                return []
            # eine Sammelliste "Anime Filme" plus Genre-Listen "Anime Filme Drama", "Anime Filme Action", ...
            names = [g for g in st["g"] if self.movie_allow is None or g.lower() in self.movie_allow]
            return [self.anime_movie_list] + ["%s %s" % (self.anime_movie_list, g) for g in names]
        if st.get("a"):
            names = [g for g in st["g"] if self.series_allow is None or g.lower() in self.series_allow]
            return [self.prefix_series + g for g in names]
        names = [g for g in st["g"] if self.movie_allow is None or g.lower() in self.movie_allow]
        if self.movie_first:
            names = names[:1]
        out = [self.prefix_movies + g for g in names]
        if st.get("k") == "movie" and self.regular_movie_list:
            out.insert(0, self.regular_movie_list)
        return out

    # ---------- Listen ----------

    def _list_id(self, name, existing):
        """Id der Liste; legt sie bei Bedarf an. None = nicht beschreibbar (z. B. Smart List)."""
        key = name.lower()
        cached = self.state["lists"].get(key)
        if cached:
            return cached
        info = existing.get(key)
        if not info:                      # "Movies" und "Movies " gelten als dieselbe Liste
            norm = self._norm(name)
            for k, v in existing.items():
                if self._norm(k) == norm:
                    info = v
                    break
        if info:
            if info["smart"]:
                self.log("Genre-Sortierung: '%s' ist eine Smart List und kann nicht befuellt werden - uebersprungen" % name)
                return None
            self.state["lists"][key] = info["id"]
            return info["id"]
        lid = self.api.create_list(name)
        if lid:
            self.log("Genre-Sortierung: Liste '%s' angelegt" % name)
            self.state["lists"][key] = lid
        return lid

    @staticmethod
    def _norm(name):
        return "".join(ch for ch in (name or "").lower() if ch.isalnum())

    def _existing_lists(self):
        out = {}
        for lst in self.api.lists():
            nm = (lst.get("name") or lst.get("title") or "").strip().lower()
            lid = (lst.get("ids") or {}).get("refract") or lst.get("id")
            if nm and lid:
                out[nm] = {"id": lid, "smart": bool(lst.get("is_smart"))}
        return out

    # ---------- Lauf ----------

    def run(self, max_lookups=300, max_adds=150):
        """Ein Durchgang. Gibt eine Zusammenfassung zurueck."""
        res = {"titles": 0, "new_genres": 0, "added": 0, "lists_created": 0, "paused": False,
               "failed": 0, "pending": 0, "anime": 0}
        items = self._source_items()
        res["titles"] = len(items)
        todo = {rid: v for rid, v in items.items() if rid not in self.state["titles"]}
        res["new_genres"] = self._lookup_genres(todo, max_lookups)
        self._save()

        try:
            existing = self._existing_lists()
        except RefractError as err:
            self.log("Genre-Sortierung: Listen nicht lesbar: %s" % err)
            res["paused"] = err.status == 429
            return res
        # veraltete Listen-Ids (Liste auf Refract geloescht): vergessen, betroffene Titel neu eintragen
        live_ids = set(v["id"] for v in existing.values())
        stale = [k for k, lid in self.state["lists"].items() if lid not in live_ids]
        if stale:
            for k in stale:
                del self.state["lists"][k]
            stale_set = set(stale)
            for st in self.state["titles"].values():
                st["done"] = [d for d in st["done"] if d.lower() not in stale_set]
            self.log("Genre-Sortierung: %d geloeschte Listen erkannt, werden neu angelegt" % len(stale))
        work = []
        for rid in items:
            st = self.state["titles"].get(rid)
            if not st:
                continue
            if st.get("a"):
                res["anime"] += 1
            for name in self._targets(st):
                if name not in st["done"]:
                    work.append((rid, st, name))
        res["pending"] = len(work)
        if not work:
            self._save()
            return res
        before = len(self.state["lists"])
        added = 0
        recreated = set()
        for n, (rid, st, name) in enumerate(work):
            if self.cancelled() or added >= max_adds:
                res["paused"] = True
                break
            try:
                lid = self._list_id(name, existing)
                if not lid:
                    st["done"].append(name)         # Smart List / nicht anlegbar: nicht endlos neu versuchen
                    continue
                self.api.add_to_list(lid, rid, st["k"])
                st["done"].append(name)
                added += 1
            except RefractError as err:
                if err.status == 429:
                    self.log("Genre-Sortierung: Rate-Limit, mache beim naechsten Lauf weiter")
                    res["paused"] = True
                    break
                if err.status == 404 and name.lower() not in recreated:
                    # Liste evtl. nicht (mehr) vorhanden: pruefen, ggf. neu anlegen und einmal wiederholen
                    recreated.add(name.lower())
                    try:
                        existing = self._existing_lists()
                        if self.state["lists"].get(name.lower()) not in set(v["id"] for v in existing.values()):
                            self.state["lists"].pop(name.lower(), None)
                            lid = self._list_id(name, existing)
                            if lid:
                                self.api.add_to_list(lid, rid, st["k"])
                                st["done"].append(name)
                                added += 1
                                continue
                    except RefractError as err2:
                        if err2.status == 429:
                            res["paused"] = True
                            break
                if err.status in (404, 422):         # Titel/Liste nicht schreibbar: merken, nicht wiederholen
                    self.log("Genre-Sortierung: '%s' nicht eintragbar (%s)" % (name, err))
                    st["done"].append(name)
                    res["failed"] += 1
                else:
                    self.log("Genre-Sortierung: Fehler bei '%s': %s" % (name, err))
                    res["failed"] += 1
            if n % 10 == 0:
                self.progress(n, len(work), name)
                self._save()
        res["added"] = added
        res["lists_created"] = len(self.state["lists"]) - before
        res["pending"] = sum(1 for rid, st, g in work if g not in st["done"])
        self._save()
        return res
