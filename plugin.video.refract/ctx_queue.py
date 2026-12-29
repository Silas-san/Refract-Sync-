# -*- coding: utf-8 -*-
"""Kontextmenue 'Als Naechstes abspielen' fuer Titel aus Kodi-Bibliothek, TMDb Helper usw."""
import traceback
import xbmc
import ctx_common as C


def run():
    import main as refract_main
    sel = C.selected_title()
    dbtype = C._lab("ListItem.DBType").lower()
    try:
        tmdb = sel["tmdb"]
        season = episode = ""
        if dbtype == "episode":
            season, episode = C._lab("ListItem.Season"), C._lab("ListItem.Episode")
            tmdb = C._lab("ListItem.UniqueID(tvshow.tmdb)") or C._lab("ListItem.Property(tvshow.tmdb_id)")
        if not (tmdb or "").isdigit():
            tmdb = refract_main.tmdb_id_by_title("movie" if dbtype == "movie" else "tv", sel["title"],
                                                 sel["year"] if dbtype != "episode" else "")
        if not tmdb:
            C.info("%s: nicht erkannt" % sel["title"], "red")
            return
        refract_main.queue_add("movie" if dbtype == "movie" else "episode", tmdb, sel["title"], season, episode)
    except Exception as error:
        refract_main.log("Kontextmenue Reihenfolge: %s\n%s" % (error, traceback.format_exc()))
        C.info("Konnte nicht eingereiht werden (siehe Log)", "red")


if __name__ == "__main__":
    run()
