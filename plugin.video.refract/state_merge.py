# -*- coding: utf-8 -*-
"""Sicheres Speichern der Season-Liste, wenn Dienst und Menue gleichzeitig arbeiten.

Ein langer Abgleich laedt die Liste, arbeitet Minuten und speichert dann. Ohne Zusammenfuehren wuerden
Eingaben aus dieser Zeit ("Als DUB bestaetigen", "Kein DUB", ...) ueberschrieben. merge() ist ein
Drei-Wege-Vergleich: Stand beim Laden (base), eigener Stand (mine), Stand auf der Platte (disk).
"""
import copy


class SavedList(list):
    base = None


def tracked(data, base=None):
    out = SavedList(data)
    out.base = copy.deepcopy(list(data) if base is None else list(base))
    return out


def key(entry):
    if entry.get("_al_id"):
        return "al:%s" % entry["_al_id"]
    ids = entry.get("ids") or {}
    return "id:%s:%s" % (entry.get("type"), ids.get("tmdb") or ids.get("refract") or entry.get("title"))


def merge(base, mine, disk):
    b = {key(x): x for x in base}
    d = {key(x): x for x in disk}
    out, seen = [], set()
    for x in mine:
        k = key(x)
        seen.add(k)
        if k in b and k not in d:
            continue                                  # waehrenddessen von dir geloescht
        if k in d:
            old = b.get(k, {})
            for field in set(old) | set(d[k]):
                if d[k].get(field) != old.get(field):  # inzwischen anderswo geaendert: dieser Wert gilt
                    if field in d[k]:
                        x[field] = d[k][field]
                    else:
                        x.pop(field, None)
        out.append(x)
    out.extend(y for k, y in d.items() if k not in seen and k not in b)      # inzwischen neu dazugekommen
    return out
