# -*- coding: utf-8 -*-
"""Kodi -> Refract: gesehene Serien/Filme aus der Kodi-Bibliothek ins Refract-Konto uebertragen.

Ablauf: plan() liest Kodi und vergleicht mit Refract (nur Lesen, fuer die Vorschau),
run() schreibt. Wiederholbar: Fertiges steht in export_done.json, Rate-Limits (429) werden
abgewartet, ein Abbruch setzt beim naechsten Start dort fort.
"""
import json
import os
import time
import datetime

from refract_api import RefractError


def _iso_utc(kodi_ts):
    """'2024-05-01 20:15:00' (lokale Zeit) -> '2024-05-01T18:15:00Z'. Leer/ungueltig -> None."""
    if not kodi_ts or kodi_ts.startswith("0000"):
        return None
    try:
        t = time.mktime(time.strptime(kodi_ts[:19], "%Y-%m-%d %H:%M:%S"))
        return datetime.datetime.utcfromtimestamp(t).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


class Aborted(Exception):
    pass


class KodiExporter:
    def __init__(self, api, lib, idmap, done_path, log_fn=None, wait_fn=None, cancelled_fn=None):
        self.api, self.lib, self.idmap = api, lib, idmap
        self.done_path = done_path
        self.log = log_fn or (lambda m: None)
        self.wait = wait_fn or time.sleep            # wait(seconds) -> True wenn abgebrochen werden soll
        self.cancelled = cancelled_fn or (lambda: False)
        self.done = self._load_done()

    # ---------- Fortschritt ----------
    def _load_done(self):
        try:
            with open(self.done_path, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()

    def _save_done(self):
        try:
            tmp = self.done_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(sorted(self.done), f)
            os.replace(tmp, self.done_path)
        except Exception as err:
            self.log("Export: Fortschritt nicht speicherbar (%s)" % err)

    # ---------- API mit Rate-Limit-Pause ----------
    def _call(self, fn, *a, **k):
        for _ in range(30):
            if self.cancelled():
                raise Aborted()
            try:
                return fn(*a, **k)
            except RefractError as err:
                if err.status in (429, 503) or err.code == "RATE_LIMITED":
                    secs = int(getattr(err, "retry_after", None) or 30) + 1
                    self.log("Export: Rate-Limit, warte %d s" % secs)
                    if self.wait(secs):
                        raise Aborted()
                    continue
                raise
        raise RefractError(429, "RATE_LIMITED", "zu viele Wiederholungen")

    # ---------- Kodi lesen ----------
    @staticmethod
    def _ids(d, kinds):
        uid = d.get("uniqueid") or {}
        return {k: str(uid[k]) for k in kinds if uid.get(k)}

    def read_kodi(self):
        from sync_engine import rpc
        shows, movies = [], []
        for show in self.lib.shows():
            ids = self._ids(show, ("tmdb", "tvdb", "imdb"))
            eps = rpc("VideoLibrary.GetEpisodes", tvshowid=int(show["tvshowid"]),
                      properties=["season", "episode", "playcount", "lastplayed"]).get("episodes") or []
            watched = [(int(e["season"]), int(e["episode"]), _iso_utc(e.get("lastplayed")))
                       for e in eps if int(e.get("playcount") or 0) > 0 and int(e.get("season") or 0) >= 0]
            shows.append({"title": show.get("title"), "ids": ids, "watched": watched, "total": len(eps)})
        for m in (rpc("VideoLibrary.GetMovies",
                      properties=["uniqueid", "title", "playcount", "lastplayed"]).get("movies") or []):
            movies.append({"title": m.get("title"), "ids": self._ids(m, ("tmdb", "imdb")),
                           "watched": int(m.get("playcount") or 0) > 0, "when": _iso_utc(m.get("lastplayed"))})
        return shows, movies

    # ---------- Vorschau (nur Lesen) ----------
    def plan(self):
        shows, movies = self.read_kodi()
        ep_sets = self._call(self.api.watched_sets)
        mov_done = self._call(self.api.watched_movie_ids)
        lib_ids = set()
        for src in (lambda: self.api.library(), ):
            for it in self._call(lambda: list(src())):
                for k, v in (it.get("ids") or {}).items():
                    if v is not None:
                        lib_ids.add((k, str(v)))
        wl = self._call(lambda: list(self.api.watchlist()))
        for it in wl:
            for k, v in (it.get("ids") or {}).items():
                if v is not None:
                    lib_ids.add((k, str(v)))

        res = {"episodes": [], "movies": [], "unmatched": [], "unknown_titles": [],
               "already": 0, "no_date": 0}
        for s in shows:
            if not s["ids"] and s["watched"]:
                res["unmatched"].append(s["title"])
                continue
            have = set()
            for k, v in s["ids"].items():
                have |= ep_sets.get((k, v), set())
            todo = [(se, ep, w) for se, ep, w in s["watched"] if (se, ep) not in have]
            res["already"] += len(s["watched"]) - len(todo)
            res["no_date"] += sum(1 for _, _, w in todo if not w)
            if todo:
                res["episodes"].append({"title": s["title"], "ids": s["ids"], "todo": todo})
            elif not s["watched"] and not any((k, v) in lib_ids for k, v in s["ids"].items()) and s["ids"]:
                res["unknown_titles"].append({"title": s["title"], "ids": s["ids"], "type": "show"})
        for m in movies:
            if not m["ids"]:
                if m["watched"]:
                    res["unmatched"].append(m["title"])
                continue
            seen = any((k, v) in mov_done for k, v in m["ids"].items())
            if m["watched"] and seen:
                res["already"] += 1
            elif m["watched"]:
                res["movies"].append(m)
                res["no_date"] += 0 if m["when"] else 1
            elif not any((k, v) in lib_ids for k, v in m["ids"].items()):
                res["unknown_titles"].append({"title": m["title"], "ids": m["ids"], "type": "movie"})
        res["n_episodes"] = sum(len(x["todo"]) for x in res["episodes"])
        return res

    # ---------- Refract-Id ----------
    def _refract_id(self, ids, title_type):
        for kind in ("tmdb", "tvdb", "imdb"):
            v = ids.get(kind)
            if not v:
                continue
            cached = self.idmap.get(kind, v) if title_type == "show" else self.idmap.get("m" + kind, v)
            if cached:
                return cached
            rid = self._call(self.api.resolve_refract_id, kind, v, title_type)
            if rid:
                self.idmap.put(kind if title_type == "show" else "m" + kind, v, rid)
                return rid
        return None

    # ---------- Schreiben ----------
    def run(self, plan, add_unknown=False, progress=None):
        """progress(done, total, text) -> optional. Rueckgabe: Zusammenfassung als dict."""
        total = plan["n_episodes"] + len(plan["movies"]) + (len(plan["unknown_titles"]) if add_unknown else 0)
        out = {"episodes": 0, "movies": 0, "watchlist": 0, "failed": [], "aborted": False}
        n = 0
        try:
            for s in plan["episodes"]:
                rid = self._refract_id(s["ids"], "show")
                if not rid:
                    out["failed"].append(s["title"])
                    n += len(s["todo"])
                    continue
                for se, ep, when in s["todo"]:
                    n += 1
                    key = "e:%s:%d:%d" % (rid, se, ep)
                    if key in self.done:
                        continue
                    try:
                        self._call(self.api.mark_episode, rid, se, ep, True, when)
                        self.done.add(key)
                        out["episodes"] += 1
                    except RefractError as err:
                        self.log("Export: %s S%02dE%02d: %s" % (s["title"], se, ep, err))
                        out["failed"].append("%s S%02dE%02d" % (s["title"], se, ep))
                    if n % 25 == 0:
                        self._save_done()
                    if progress:
                        progress(n, total, "%s S%02dE%02d" % (s["title"], se, ep))
            for m in plan["movies"]:
                n += 1
                rid = self._refract_id(m["ids"], "movie")
                if not rid:
                    out["failed"].append(m["title"])
                    continue
                key = "m:%s" % rid
                if key not in self.done:
                    try:
                        self._call(self.api.mark_movie_play, rid, m.get("when"))
                        self.done.add(key)
                        out["movies"] += 1
                    except RefractError as err:
                        self.log("Export: Film %s: %s" % (m["title"], err))
                        out["failed"].append(m["title"])
                if progress:
                    progress(n, total, m["title"])
            if add_unknown:
                for u in plan["unknown_titles"]:
                    n += 1
                    rid = self._refract_id(u["ids"], u["type"])
                    if rid and ("w:%s" % rid) not in self.done:
                        try:
                            self._call(self.api.add_to_watchlist, rid, u["type"])
                            self.done.add("w:%s" % rid)
                            out["watchlist"] += 1
                        except RefractError as err:
                            self.log("Export: Merkliste %s: %s" % (u["title"], err))
                            out["failed"].append(u["title"])
                    if progress:
                        progress(n, total, u["title"])
        except Aborted:
            out["aborted"] = True
        finally:
            self._save_done()
        return out
