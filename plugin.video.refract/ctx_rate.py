# -*- coding: utf-8 -*-
"""Kontextmenue 'Refract: Bewerten' (nur wenn in den Einstellungen eingeschaltet)."""
import traceback
import xbmc
import xbmcgui
import ctx_common as C

LABELS = ["10 \u2013 Meisterwerk", "9 \u2013 Hervorragend", "8 \u2013 Sehr gut", "7 \u2013 Gut", "6 \u2013 Ganz ok",
          "5 \u2013 Mittelmaessig", "4 \u2013 Schwach", "3 \u2013 Schlecht", "2 \u2013 Sehr schlecht", "1 \u2013 Katastrophe"]


def run():
    import main as refract_main
    sel = C.selected_title()
    dbtype = C._lab("ListItem.DBType").lower()
    season = C._lab("ListItem.Season")
    episode = C._lab("ListItem.Episode")
    is_ep = dbtype == "episode" and season.isdigit() and episode.isdigit()
    if is_ep:
        sel = {"kind": "show", "tmdb": "", "imdb": "", "title": C._lab("ListItem.TVShowTitle"), "year": ""}
    if not (sel["tmdb"] or sel["imdb"] or sel["title"]):
        C.info("Titel nicht erkannt", "red")
        return
    try:
        api = refract_main.get_api()
        rid = C.resolve(api, sel)
        if not rid:
            C.info("%s: bei Refract nicht gefunden" % sel["title"], "red")
            return
        name = "%s S%02dE%02d" % (sel["title"], int(season), int(episode)) if is_ep else sel["title"]
        choice = xbmcgui.Dialog().select("Refract: %s bewerten" % name, LABELS + ["Bewertung entfernen"])
        if choice < 0:
            return
        kind = "episode" if is_ep else sel["kind"]
        args = (int(season), int(episode)) if is_ep else (None, None)
        if choice == len(LABELS):
            api.remove_rating(kind, rid, *args)
            C.info("Bewertung entfernt: %s" % name)
        else:
            api.set_rating(kind, rid, 10 - choice, *args)
            C.info("%s: %d/10 bei Refract gespeichert" % (name, 10 - choice))
    except Exception as error:
        refract_main.log("Kontextmenue Bewerten: %s\n%s" % (error, traceback.format_exc()))
        text = str(error)
        if "403" in text or "SCOPE" in text.upper() or "FORBIDDEN" in text.upper():
            text = "Dem Refract-Key fehlt die Berechtigung 'Bewertungen schreiben'"
        C.info("Fehler: %s" % text, "red")


run()
