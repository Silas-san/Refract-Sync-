# -*- coding: utf-8 -*-
"""Schlanker Client fuer die Refract-API (https://getrefract.app)."""
import datetime
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE = "https://getrefract.app" + "/v1"
USER_AGENT = "Kodi-Refract/0.1.7 (plugin.video.refract)"

class RefractError(Exception):
    def __init__(self, status, code, detail=""):
        super().__init__("Refract %s %s: %s" % (status, code, detail))
        self.status = status
        self.code = code
        self.detail = detail

class RefractAPI:
    def __init__(self, key, log_fn=None, max_wait=60):
        self.key = key
        self.log = log_fn or (lambda msg: None)
        self.etags = {}
        # Laengste Wartezeit bei HTTP 429/503. Im Plugin (UI) klein halten,
        # damit Menues nicht bis zu 45 s haengen; im Hintergrunddienst gross.
        self.max_wait = max_wait

    # ---------- HTTP ----------

    def _request(self, method, path, params=None, body=None, extra_headers=None):
        url = BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        attempt = 0
        # Nach einem Abriss darf nur wiederholt werden, was doppelt nicht schadet
        repeatable = method in ("GET", "PUT", "DELETE") or "Idempotency-Key" in (extra_headers or {})
        while True:
            attempt += 1
            request = urllib.request.Request(url, method=method)
            request.add_header("User-Agent", USER_AGENT)
            request.add_header("Authorization", "Bearer " + self.key)
            request.add_header("Accept", "application/json")
            cached = self.etags.get(url) if method == "GET" else None
            if cached:
                request.add_header("If-None-Match", cached[0])
            if body is not None:
                request.add_header("Content-Type", "application/json")
                request.data = json.dumps(body).encode("utf-8")
            for name, value in (extra_headers or {}).items():
                request.add_header(name, value)
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    etag = response.headers.get("ETag")
                    raw = response.read().decode("utf-8", errors="replace")
                    if not raw.strip():
                        return None
                    data = json.loads(raw)
                    if method == "GET":
                        if etag:
                            # ETag zusammen mit dem Body merken, damit ein 304 den Inhalt liefern kann
                            self.etags[url] = (etag, data)
                        else:
                            self.etags.pop(url, None)
                    return data
            except urllib.error.HTTPError as error:
                if error.code == 304 and cached:
                    return cached[1]
                retry_after = error.headers.get("Retry-After") if error.headers else None
                if error.code in (429, 503) and retry_after and attempt < 4:
                    try:
                        wait = float(retry_after) + 0.5
                    except ValueError:
                        wait = 5.0
                    if wait > self.max_wait:
                        self.log("Refract: HTTP %s, Wartezeit %.0f s zu lang, breche ab" % (error.code, wait))
                        limited = RefractError(error.code, "RATE_LIMITED",
                                               "Zu viele Anfragen, bitte in %.0f s erneut versuchen" % wait)
                        limited.retry_after = wait
                        raise limited
                    self.log("Refract: HTTP %s, warte %.0f Sekunden" % (error.code, wait))
                    time.sleep(wait)
                    continue
                if error.code in (500, 502, 504) and repeatable and attempt < 3:
                    time.sleep(2 * attempt)
                    continue
                problem = {}
                try:
                    problem = json.loads(error.read().decode("utf-8"))
                except Exception:
                    pass
                raise RefractError(
                    error.code,
                    problem.get("code") or "HTTP_%d" % error.code,
                    problem.get("detail") or problem.get("title") or "",
                )
            except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as error:
                # auch Abriss oder Zeitueberschreitung erst beim Lesen der Antwort
                if attempt < 3 and (repeatable or isinstance(error, urllib.error.URLError)):
                    time.sleep(2 * attempt)
                    continue
                raise RefractError(0, "NETWORK", str(getattr(error, "reason", error)))

    def _iter(self, path, params=None):
        """Laeuft durch alle Seiten eines Endpunkts (Cursor-Paginierung)."""
        params = dict(params or {})
        seen_cursors = set()
        total = 0
        while True:
            data = self._request("GET", path, params=params)
            if data is None:
                return
            items = data.get("data") or []
            for item in items:
                total += 1
                yield item

            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            pag = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
            cursor = (
                data.get("next_cursor")
                or data.get("cursor")
                or meta.get("next_cursor")
                or meta.get("cursor")
                or pag.get("next_cursor")
                or pag.get("cursor")
            )
            if not cursor or cursor in seen_cursors:
                if total >= 1000 and len(items) > 0:
                    keys = [k for k in data.keys() if k != "data"]
                    self.log("Paginierung beendet bei %d Eintraegen (Rest-Keys: %s)" % (total, keys))
                return
            seen_cursors.add(cursor)
            params["cursor"] = cursor

    # ---------- Lesen ----------

    def me(self):
        return self._request("GET", "/me")

    def changes(self, cursor, limit=200):
        """Holt EINE Seite des /changes-Feeds.

        Rueckgabe: (aenderungen, next_cursor, has_more). Wirft RefractError
        (z. B. SYNC_RESET_REQUIRED), wenn der Cursor nicht mehr gueltig ist.
        """
        try:
            data = self._request("GET", "/changes",
                                 params={"cursor": cursor, "limit": limit}) or {}
        except RefractError as error:
            if error.status != 400:
                raise
            data = self._request("GET", "/changes",
                                 params={"since": cursor, "limit": limit}) or {}
        items = data.get("data") or []
        next_cursor = data.get("next_cursor") or data.get("cursor") or cursor
        if "has_more" in data:
            has_more = bool(data.get("has_more"))
        else:
            # Ohne Flag: weiterlesen, solange es Eintraege gab und der Cursor vorwaerts ging
            has_more = bool(items) and next_cursor != cursor
        return items, next_cursor, has_more

    def changes_head(self):
        """Liefert den aktuellen Stand (Cursor) des /changes-Feeds oder None.

        Die API lehnt `limit=1` mit 400 ab. Deshalb werden nacheinander mehrere
        Varianten probiert; die erste akzeptierte gewinnt. Bevorzugt ein
        explizites Head-Feld, sonst wird bis ans Ende des Feeds geblaettert
        (begrenzt), damit nach dem Komplett-Sync nicht die ganze Historie noch
        einmal abgespielt wird.
        """
        now = datetime.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"
        variants = [{}, {"limit": 200}, {"since": now, "limit": 200}, {"cursor": "now"}]
        data = None
        for params in variants:
            try:
                data = self._request("GET", "/changes", params=params or None) or {}
                break
            except RefractError as error:
                self.log("changes_head %s abgelehnt (%s %s)" % (params or "{}", error.status, error.code))
                if error.status not in (400, 404, 422):
                    return None
        if data is None:
            self.log("changes_head nicht verfuegbar, nutze Komplett-Sync")
            return None
        try:
            for key in ("head", "latest_cursor", "latest"):
                if data.get(key):
                    return data[key]
            cursor = data.get("next_cursor") or data.get("cursor")
            if not cursor:
                return None
            more = bool(data.get("has_more", True)) if data.get("data") else False
            for _ in range(500):
                if not more:
                    break
                items, next_cursor, more = self.changes(cursor, limit=200)
                cursor = next_cursor or cursor
            return cursor
        except RefractError as error:
            self.log("changes_head: Blaettern fehlgeschlagen (%s)" % error)
            return None

    def changes_since(self, since):
        """Laeuft durch alle Aenderungen seit dem gespeicherten Cursor."""
        cursor = since
        while cursor:
            items, next_cursor, has_more = self.changes(cursor)
            for item in items:
                yield item
            if not has_more or next_cursor == cursor:
                return
            cursor = next_cursor


    def library(self, status=None, title_type=None):
        params = {"limit": 200}
        if status:
            params["status"] = status
        if title_type:
            params["type"] = title_type
        return self._iter("/library", params)

    def watchlist(self):
        return self._iter("/watchlist", {"limit": 200})

    def lists(self):
        return self._iter("/lists", {"limit": 200})

    def list_items(self, list_id):
        return self._iter("/lists/%s/items" % list_id, {"limit": 200})

    def up_next(self):
        return self._iter("/up-next", {"limit": 200})

    def history_episodes(self):
        return self._iter("/history/episodes", {"limit": 200})

    @staticmethod
    def _add_watched(sets, item):
        ids = item.get("ids")
        if not ids and isinstance(item.get("show"), dict):
            ids = item["show"].get("ids")
        ep = item.get("episode") if isinstance(item.get("episode"), dict) else {}
        season = item.get("season") if item.get("season") is not None else ep.get("season")
        number = item.get("number") or ep.get("number") or ep.get("episode")
        if not ids or season is None or number is None:
            return
        for kind in ("refract", "tmdb", "tvdb"):
            value = ids.get(kind)
            if value is not None:
                sets.setdefault((kind, str(value)), set()).add((int(season), int(number)))

    def watched_sets(self):
        """Alle gesehenen Episoden, gruppiert nach Serien-Id."""
        sets = {}
        for item in self.history_episodes():
            self._add_watched(sets, item)
        return sets

    def watched_sets_resumable(self, sets=None, cursor=None):
        """Wie watched_sets(), bricht bei Rate-Limit aber ab statt zu scheitern.

        Rueckgabe: (sets, cursor, complete, retry_after_s). Mit dem zurueckgegebenen
        cursor kann der Abruf spaeter dort fortgesetzt werden, wo er stehen blieb.
        """
        sets = sets if sets is not None else {}
        params = {"limit": 200}
        if cursor:
            params["cursor"] = cursor
        while True:
            try:
                data = self._request("GET", "/history/episodes", params=params)
            except RefractError as error:
                if error.status in (429, 503):
                    return sets, params.get("cursor"), False, getattr(error, "retry_after", None) or 30
                raise
            if data is None:
                return sets, None, True, 0
            for item in data.get("data") or []:
                self._add_watched(sets, item)
            nxt = data.get("next_cursor") or data.get("cursor")
            if not nxt:
                return sets, None, True, 0
            params["cursor"] = nxt

    def watched_sets_for_show(self, refract=None, tmdb=None, tvdb=None):
        all_sets = self.watched_sets()
        wanted = set()
        for kind, value in (("refract", refract), ("tmdb", tmdb), ("tvdb", tvdb)):
            if value:
                wanted |= all_sets.get((kind, str(value)), set())
        return wanted

    def watched_movie_ids(self):
        """Alle Filme mit mindestens einem Aufruf, als {(id_typ, id)}-Menge."""
        watched = set()
        for item in self.history_movies():
            ids = item.get("ids")
            if not ids and isinstance(item.get("movie"), dict):
                ids = item["movie"].get("ids")
            if not ids:
                continue
            for kind in ("refract", "tmdb", "imdb"):
                value = ids.get(kind)
                if value is not None:
                    watched.add((kind, str(value)))
        return watched

    def history_movies(self):
        return self._iter("/history/movies", {"limit": 200})

    # ---------- Suche ----------

    def resolve_refract_id(self, id_type, external_id, title_type="show"):
        data = self._request(
            "GET", "/search/%s/%s" % (id_type, external_id),
            params={"type": title_type},
        )
        if not data:
            return None
        entries = data.get("data") or []
        if not entries:
            return None
        return (entries[0].get("ids") or {}).get("refract")

    # ---------- Schreiben ----------    

    def mark_episode(self, refract_id, season, number, watched=True, watched_at=None):
        path = "/history/episodes/%s/%s/%s" % (refract_id, int(season), int(number))
        if watched:
            body = {}
            if watched_at:
                body["watched_at"] = watched_at
            self._request("PUT", path, body=body)
        else:
            self._request("DELETE", path)

    @staticmethod
    def _rating_path(kind, refract_id, season=None, number=None):
        if kind == "episode":
            return "/ratings/episodes/%s/%d/%d" % (refract_id, int(season), int(number))
        return "/ratings/%s/%s" % ("movies" if kind == "movie" else "shows", refract_id)

    def set_rating(self, kind, refract_id, value, season=None, number=None):
        """Bewertung 1-10 setzen (PUT /ratings/...). Braucht die Berechtigung ratings:write."""
        self._request("PUT", self._rating_path(kind, refract_id, season, number), body={"value": int(value)})

    def remove_rating(self, kind, refract_id, season=None, number=None):
        self._request("DELETE", self._rating_path(kind, refract_id, season, number))

    def add_to_list(self, list_id, refract_id, title_type="show"):
        """Setzt einen Titel (Serie oder Film) auf eine eigene Liste: PUT /lists/{id}/items/{refract_id}.

        Schon vorhanden (200 oder 409 ITEM_ALREADY_IN_LIST) zaehlt als Erfolg.
        """
        headers = {"Idempotency-Key": str(uuid.uuid5(uuid.NAMESPACE_URL, "refract-list:%s:%s" % (list_id, refract_id)))}
        try:
            self._request("PUT", "/lists/%s/items/%s" % (list_id, refract_id), extra_headers=headers)
        except RefractError as err:
            if err.status == 409 and "ALREADY" in (err.detail or "").upper():
                return True
            raise
        return True

    def create_list(self, name, description=None, visibility="private"):
        """Legt eine normale Liste an: POST /lists. Gibt die Listen-Id zurueck (bei Namensdoppel die vorhandene)."""
        # zufaellig: ein fester Schluessel liefert nach dem Loeschen der Liste die alte (tote) Id erneut
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        body = {"name": name, "visibility": visibility}
        if description:
            body["description"] = description
        try:
            data = self._request("POST", "/lists", body=body, extra_headers=headers) or {}
        except RefractError as err:
            if err.status == 409:           # duplicate_list_name: existiert schon -> Id suchen
                for lst in self.lists():
                    if (lst.get("name") or "").strip().lower() == name.strip().lower():
                        return (lst.get("ids") or {}).get("refract") or lst.get("id")
            raise
        if isinstance(data.get("data"), dict):
            data = data["data"]
        return (data.get("ids") or {}).get("refract") or data.get("id")

    def search(self, query, title_type=None):
        """Sucht einen Titel auf Refract nach Namen."""
        params = {"q": query, "limit": 5}
        if title_type:
            params["type"] = title_type
        try:
            data = self._request("GET", "/search", params=params) or {}
        except RefractError as error:
            if error.status not in (400, 404, 405):
                raise
            self.log("Refract-Namenssuche /v1/search?q= nicht verfuegbar (%s) - nur Suche ueber Ids" % error.status)
            return []
        return data.get("data") or []

    def add_to_watchlist(self, refract_id, title_type="show"):
        """Merkliste = Bibliotheksstatus 'planned': PUT /library/{refract_id}.

        Achtung: verschiebt einen schon vorhandenen Titel auf 'planned'. Nur fuer Titel aufrufen,
        die noch nicht in der Bibliothek sind.
        """
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        self._request("PUT", "/library/%s" % refract_id, body={"status": "planned"}, extra_headers=headers)

    @staticmethod
    def _unwrap(data):
        """Einzelergebnis, auch wenn es in {"data": {...}} steckt."""
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            return data["data"]
        return data if isinstance(data, dict) else {}

    def mark_movie_play(self, refract_id, watched_at=None):
        """Ein Aufruf eines Films. Antwort: {"result": watched|rewatched|duplicate, "play": {"id": ...}}.

        Ein neuer Schluessel je Aufruf (gegen Doppelte sorgt Refract selbst: 30 Minuten); ein fester
        Tagesschluessel wuerde nach 'Rueckgaengig' das erneute Eintragen am selben Tag verschlucken.
        """
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        body = {"movie_id": refract_id}
        if watched_at:
            body["watched_at"] = watched_at
        return self._unwrap(self._request("POST", "/history/movies", body=body, extra_headers=headers))

    def remove_movie_play(self, play_id):
        """Genau diesen einen Aufruf loeschen (DELETE /history/movies/{play_id})."""
        self._request("DELETE", "/history/movies/%s" % play_id)

    def log_rewatch(self, show_id, season, number, watched_at=None):
        """Wiederholung einer schon gesehenen Folge: POST /history/rewatches (409 not_watched sonst)."""
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        body = {"show_id": show_id, "season": int(season), "number": int(number)}
        if watched_at:
            body["watched_at"] = watched_at
        return self._unwrap(self._request("POST", "/history/rewatches", body=body, extra_headers=headers))

    def remove_rewatch(self, rewatch_id):
        self._request("DELETE", "/history/rewatches/%s" % rewatch_id)

    def remove_from_list(self, list_id, refract_id):
        """Titel von einer eigenen Liste nehmen: DELETE /lists/{id}/items/{refract_id}."""
        self._request("DELETE", "/lists/%s/items/%s" % (list_id, refract_id))
