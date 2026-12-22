# -*- coding: utf-8 -*-
"""Gemeinsame Helfer fuer die Kontextmenue-Eintraege 'Refract: Auf Merkliste / Liste setzen'
(Titel aus Kodi-Bibliothek, TMDb Helper, xVAULT usw.)."""
import xbmc
import xbmcgui


def _lab(name):
    try:
        return (xbmc.getInfoLabel(name) or "").strip()
    except Exception:
        return ""


def selected_title():
    """Liest den markierten Titel aus dem Kodi-Menue: Art, TMDB/IMDb-Id, Name, Jahr."""
    dbtype = _lab("ListItem.DBType").lower()
    kind = "movie" if dbtype == "movie" else "show"
    tmdb = (_lab("ListItem.UniqueID(tmdb)") or _lab("ListItem.Property(tmdb_id)")
            or _lab("ListItem.Property(tmdb)")).strip()
    imdb = (_lab("ListItem.UniqueID(imdb)") or _lab("ListItem.IMDBNumber")
            or _lab("ListItem.Property(imdb_id)")).strip()
    title = _lab("ListItem.TVShowTitle") or _lab("ListItem.Title") or _lab("ListItem.Label")
    year = _lab("ListItem.Year")
    return {"kind": kind, "tmdb": tmdb if tmdb.isdigit() else "", "imdb": imdb if imdb.startswith("tt") else "",
            "title": title, "year": year}


def resolve(api, sel):
    """Refract-Id des markierten Titels (ueber TMDB, IMDb, sonst Titelsuche mit Jahr)."""
    rid = None
    for key in ("tmdb", "imdb"):
        if sel.get(key):
            rid = api.resolve_refract_id(key, sel[key], title_type=sel["kind"])
            if rid:
                return rid
    if sel.get("title"):
        want = sel["title"].strip().lower()
        for r in api.search(sel["title"], title_type=sel["kind"])[:10]:
            same_title = (r.get("title") or r.get("name") or "").strip().lower() == want
            same_year = not sel.get("year") or str(r.get("year") or "") == sel["year"]
            if same_title and same_year:
                return (r.get("ids") or {}).get("refract") or r.get("id")
    return None


def info(text, color="lime"):
    xbmcgui.Dialog().notification("Refract", "[COLOR %s]%s[/COLOR]" % (color, text), xbmcgui.NOTIFICATION_INFO, 4000)
