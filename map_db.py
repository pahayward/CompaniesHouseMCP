"""Read-only query layer for the map UI (map.db for places, companies.db for company rows)."""
import json
import math
import os
import pathlib
import re
import sqlite3
import threading
from dataclasses import dataclass
from functools import lru_cache

import bands
import companies_db
from postcode import norm_pc

HERE = os.path.dirname(os.path.abspath(__file__))
MAP_DB_PATH = os.environ.get("MAP_DB", os.path.join(HERE, "map.db"))

MAX_PLACES = 6000                  # most places returned for one viewport
LEVEL_STARTS = (7.0, 10.0, 13.5)   # zoom at which district, sector and unit levels begin
SNAP = (1.0, 0.25, 0.05, 0.01)     # bbox snap (degrees) per level, so nearby requests share a cache entry
# SQL for the facets column each "colour by" reads. Industry is stored as a 5-digit code but coloured by section.
COLOUR_COL = {"size": "size", "type": "ltype", "sic": bands.SIC_SECTION_SQL}
NSIZE, NLTYPE = len(bands.SIZE), len(bands.LTYPE)


class MapNotBuilt(RuntimeError):
    pass


_local = threading.local()


def conn():
    db = getattr(_local, "db", None)
    if db is None:
        if not os.path.exists(MAP_DB_PATH):
            raise MapNotBuilt(f"{MAP_DB_PATH} not found. Build it with: python build_geo.py <ONSPD zip>")
        db = sqlite3.connect(pathlib.Path(MAP_DB_PATH).resolve().as_uri() + "?mode=ro", uri=True)
        db.execute("PRAGMA query_only=ON")
        try:
            scheme = db.execute("SELECT value FROM meta WHERE key = 'sic_scheme'").fetchone()
        except sqlite3.Error:
            scheme = None
        if not scheme or scheme[0] != bands.SIC_SCHEME:   # an older build stored industry sections, not codes
            db.close()
            raise MapNotBuilt(f"{MAP_DB_PATH} was built before the industry drill-down existed. "
                              "Rebuild it with: python build_geo.py <ONSPD zip>")
        _local.db = db
    return db


@dataclass(frozen=True)
class Filters:
    """Selected bands per facet. None means 'no restriction' (every band is on).

    size and ltype are tuples of band ids. sic is a tuple of inclusive (low, high) SIC code ranges,
    as made by bands.sic_ranges; the empty tuple means nothing is selected.
    """
    size: tuple = None
    ltype: tuple = None
    sic: tuple = None
    active: bool = False
    hide_crowded: bool = False

    def nothing_selected(self):
        return any(v is not None and len(v) == 0 for v in (self.size, self.ltype, self.sic))

    def _chosen(self):
        """(facet, selection) for each facet that actually restricts anything."""
        for col, ids, n in (("size", self.size, NSIZE), ("ltype", self.ltype, NLTYPE)):
            if ids is not None and len(ids) < n:  # every band selected is the same as no filter
                yield col, ids
        if self.sic is not None and not bands.sic_covers_all(self.sic):
            yield "sic", self.sic

    def facet_sql(self):
        """AND-fragment (leading ' AND ') and params restricting rows of the facets table."""
        parts, args = [], []
        for col, ids in self._chosen():
            if col == "sic":
                clause, a = bands.sic_sql(ids, "sic")
                parts.append(clause)
                args += a
            else:
                parts.append(f"{col} IN ({','.join('?' * len(ids))})")
                args += ids
        if self.active:
            parts.append("active = 1")
        if self.hide_crowded:
            parts.append("crowded = 0")
        return "".join(" AND " + p for p in parts), args

    def company_sql(self):
        """List of WHERE fragments and params restricting rows of the companies table."""
        parts, args = [], []
        for col, ids in self._chosen():
            fn = {"size": bands.size_sql, "ltype": bands.ltype_sql, "sic": bands.sic_sql}[col]
            clause, a = fn(ids)
            parts.append(clause)
            args += a
        if self.active:
            parts.append("status LIKE 'Active%'")
        return parts, args


def level_for_zoom(zoom):
    return sum(zoom >= s for s in LEVEL_STARTS)


def _snap(bbox, level):
    w, s, e, n = bbox
    g = SNAP[level]
    pad = 0.05
    dx, dy = (e - w) * pad, (n - s) * pad
    return (math.floor((w - dx) / g) * g, math.floor((s - dy) / g) * g,
            math.ceil((e + dx) / g) * g, math.ceil((n + dy) / g) * g)


def points(bbox, zoom, f, colour="size"):
    """GeoJSON of places inside `bbox` (west, south, east, north) at the level suited to `zoom`."""
    level = level_for_zoom(zoom)
    if f.nothing_selected():
        return {"type": "FeatureCollection", "features": [], "level": level, "truncated": False, "total": 0}
    return _points(level, _snap(bbox, level), f, colour if colour in COLOUR_COL else "size")


@lru_cache(maxsize=512)
def _points(level, bbox, f, colour):
    w, s, e, n = bbox
    db = conn()
    places = db.execute(
        f"""SELECT p.id, p.code, p.lat, p.lng FROM place_rtree_{int(level)} r JOIN places p ON p.id = r.id
            WHERE r.max_lat >= ? AND r.min_lat <= ? AND r.max_lng >= ? AND r.min_lng <= ?
            ORDER BY p.total DESC LIMIT ?""",
        (s, n, w, e, MAX_PLACES + 1)).fetchall()
    truncated = len(places) > MAX_PLACES
    places = places[:MAX_PLACES]

    col = COLOUR_COL[colour]
    where, args = f.facet_sql()
    rows = db.execute(
        f"""SELECT place_id, {col}, SUM(n) FROM facets
            WHERE place_id IN (SELECT value FROM json_each(?)){where}
            GROUP BY place_id, {col}""",
        [json.dumps([p[0] for p in places])] + args).fetchall()

    tot, best = {}, {}
    for pid, key, cnt in rows:
        tot[pid] = tot.get(pid, 0) + cnt
        if cnt > best.get(pid, (0, None))[0]:
            best[pid] = (cnt, key)

    features, grand = [], 0
    for pid, code, lat, lng in places:
        cnt = tot.get(pid)
        if not cnt:
            continue
        grand += cnt
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [round(lng, 5), round(lat, 5)]},
            "properties": {"code": code, "level": level, "n": cnt, "dom": best[pid][1]},
        })
    return {"type": "FeatureCollection", "features": features, "level": level,
            "truncated": truncated, "total": grand}


def locate(postcode):
    """(lat, lng) of a unit postcode, or None."""
    pc = norm_pc(postcode)
    if not pc:
        return None
    r = conn().execute("SELECT lat, lng FROM places WHERE level = 3 AND code = ?", (pc,)).fetchone()
    return (r[0], r[1]) if r else None


LEVEL_NAMES = ("Postcode area", "Postcode district", "Postcode sector", "Postcode")
# What a typed postcode, or the start of one, can look like: S, EC, S17, S17 3, s173g, EC1V 2NX, ec1v2nx.
_TYPED_PC = re.compile(r"[A-Z]{1,2}|[A-Z]{1,2}[0-9][A-Z0-9]?(?: ?[0-9][A-Z]{0,2})?")
_OUTWARD = re.compile(r"[A-Z]{1,2}[0-9][A-Z0-9]?")
_BEYOND = "￿"   # sorts after every character a postcode can hold, so [p, p + _BEYOND) is "starts with p"


def find_postcodes(text, limit=5):
    """Places whose code starts with what was typed, best first; [] when the text is not postcode-like.

    Handles all four levels (area S, district S17, sector S17 3, unit S17 3GW), upper or lower case, with or
    without the space. A complete postcode nobody is registered at is answered with the nearest place that
    does have companies (its sector, else district, else area) and a note saying so.
    """
    s = " ".join((text or "").upper().split())
    if not _TYPED_PC.fullmatch(s):
        return []
    # Without a space the typing is ambiguous ("S173" is district S17 plus a sector digit, or sector S1 73...):
    # try the text as it is and with a space after each plausible outward code.
    variants = {s}
    if " " not in s:
        variants |= {s[:i] + " " + s[i:] for i in (2, 3, 4) if i < len(s) and s[i].isdigit() and _OUTWARD.fullmatch(s[:i])}
    db = conn()
    found = {}
    for v in variants:
        for level in ((2, 3) if " " in v else (0, 1)):
            rows = db.execute(
                """SELECT level, code, lat, lng, total FROM places
                   WHERE level = ? AND code >= ? AND code < ? ORDER BY total DESC LIMIT ?""",
                (level, v, v + _BEYOND, limit + 5)).fetchall()
            for lv, code, lat, lng, total in rows:
                found[(lv, code)] = {"kind": "postcode", "code": code, "level": lv, "level_name": LEVEL_NAMES[lv],
                                     "n": total, "lat": lat, "lng": lng, "note": None, "_exact": code in variants}
    out = sorted(found.values(), key=lambda r: (not r["_exact"], r["level"], -r["n"]))[:limit]

    unit = norm_pc(s)
    if unit and not any(r["level"] == 3 and r["code"] == unit for r in out):
        district = unit.split(" ")[0]
        area = re.match(r"[A-Z]+", unit).group()
        for lv, code in ((2, unit[:-2]), (1, district), (0, area)):
            r = db.execute("SELECT lat, lng, total FROM places WHERE level = ? AND code = ?", (lv, code)).fetchone()
            if r:
                out.insert(0, {"kind": "postcode", "code": code, "level": lv, "level_name": LEVEL_NAMES[lv], "n": r[2],
                               "lat": r[0], "lng": r[1], "note": f"No companies are registered at {unit}"})
                out = out[:limit]
                break
    for r in out:
        r.pop("_exact", None)
    return out


def companies_at(postcode, f, limit=50, offset=0):
    """Companies registered at one unit postcode, filtered like the map layers.

    Matches the postcode with or without its space; odder spellings that build_geo
    normalised onto the same place are not listed.
    """
    pc = norm_pc(postcode)
    if not pc:
        return None
    where, args = ["postcode IN (?, ?)"], [pc, pc.replace(" ", "")]
    parts, a = f.company_sql()
    where += parts
    args += a
    clause = " AND ".join(where)
    c = companies_db.conn()
    total = c.execute(f"SELECT COUNT(*) FROM companies WHERE {clause}", args).fetchone()[0]
    rows = c.execute(
        f"""SELECT number, name, status, category, accounts_category, incorporated, sic1
            FROM companies WHERE {clause} ORDER BY name LIMIT ? OFFSET ?""",
        args + [limit, offset]).fetchall()
    out = []
    for number, name, status, category, acc, inc, sic1 in rows:
        sid = bands.size_of(acc)
        out.append({"number": number, "name": name, "status": status, "category": category,
                    "incorporated": inc, "size_id": sid, "size": bands.SIZE[sid][0],
                    "industry": sic1, "type_id": bands.ltype_of(category), "sic_id": bands.sic_of(sic1)})
    place = conn().execute("SELECT lat, lng, total FROM places WHERE level = 3 AND code = ?", (pc,)).fetchone()
    return {"postcode": pc, "total": total, "offset": offset, "limit": limit,
            "place_total": place[2] if place else None,
            "lat": place[0] if place else None, "lng": place[1] if place else None,
            "companies": out}


def meta():
    return dict(conn().execute("SELECT key, value FROM meta").fetchall())


def industry():
    """The section > division > code tree for the layer panel, with how many companies are on the map."""
    return bands.industry_tree(conn().execute("SELECT code, label, n FROM sic_codes").fetchall())
