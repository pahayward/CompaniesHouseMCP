"""Map UI server: uvicorn map_app:app --port 8001   then open http://localhost:8001

Serves the static front end in web/ and a small JSON API over map.db / companies.db.
Independent of the MCP server and of api.py.
"""
import os
import re

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import bands
import companies_db
import map_db
import webfind
from postcode import norm_pc

HERE = os.path.dirname(os.path.abspath(__file__))
CH_URL = "https://find-and-update.company-information.service.gov.uk/company/"
NUMBER_RE = re.compile(r"^[A-Z]{0,2}\d{5,8}$")
MAX_SIC_TOKENS = 400   # a selection is stored as the fewest section/division/code tokens, far below this

app = FastAPI(title="Companies map")


@app.exception_handler(map_db.MapNotBuilt)
async def _not_built(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=503)


def _ids(raw, n, name):
    """'0,2' -> (0, 2). Empty/absent -> None (no restriction). 'none' -> () (nothing selected)."""
    if raw is None or raw.strip() == "":
        return None
    if raw.strip().lower() == "none":
        return ()
    try:
        ids = sorted({int(x) for x in raw.split(",")})
    except ValueError:
        raise HTTPException(422, f"{name}: expected comma-separated integers")
    if any(i < 0 or i >= n for i in ids):
        raise HTTPException(422, f"{name}: ids must be between 0 and {n - 1}")
    return tuple(ids)


def _sic(raw):
    """Industry tokens ('J,62,62012,_') -> code ranges. Absent -> None (no restriction); 'none' -> ()."""
    if raw is None or raw.strip() == "":
        return None
    if raw.strip().lower() == "none":
        return ()
    tokens = [t.strip() for t in raw.split(",")]
    if len(tokens) > MAX_SIC_TOKENS:
        raise HTTPException(422, f"sic: at most {MAX_SIC_TOKENS} comma-separated tokens")
    try:
        return bands.sic_ranges(tokens)
    except ValueError as e:
        raise HTTPException(422, f"sic: {e}. Use section letters, 2-digit divisions, 5-digit codes or _")


def _filters(size, ltype, sic, active, hide_crowded):
    return map_db.Filters(_ids(size, map_db.NSIZE, "size"), _ids(ltype, map_db.NLTYPE, "type"),
                          _sic(sic), active, hide_crowded)


@app.get("/api/map/legend")
def legend():
    """Band names and colours, the industry tree, and build metadata for the footer."""
    return {"legend": bands.legend(), "industry": map_db.industry(), "meta": map_db.meta(),
            "levels": list(map_db.LEVEL_STARTS), "websites": webfind.info()}


@app.get("/api/map/points")
def points(bbox: str = Query(..., description="west,south,east,north"),
           zoom: float = Query(..., ge=0, le=24),
           size: str | None = None, type: str | None = Query(None, alias="type"), sic: str | None = Query(None, max_length=4000),
           active: bool = False, hide_crowded: bool = False, colour: str = "size"):
    try:
        w, s, e, n = (float(x) for x in bbox.split(","))
    except ValueError:
        raise HTTPException(422, "bbox must be west,south,east,north")
    if not (w < e and s < n):
        raise HTTPException(422, "bbox must have west < east and south < north")
    box = (max(w, -180.0), max(s, -90.0), min(e, 180.0), min(n, 90.0))
    return map_db.points(box, zoom, _filters(size, type, sic, active, hide_crowded), colour)


@app.get("/api/map/place/{code}/companies")
def place_companies(code: str, size: str | None = None, type: str | None = Query(None, alias="type"),
                    sic: str | None = Query(None, max_length=4000), active: bool = False,
                    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    r = map_db.companies_at(code, _filters(size, type, sic, active, False), limit, offset)
    if r is None:
        raise HTTPException(404, "Not a valid UK postcode")
    return r


@app.get("/api/map/place/{code}/websites")
def place_websites(code: str, numbers: str = Query(..., max_length=4000, description="comma-separated company numbers"),
                   tier: str = Query("local", pattern="^(local|live)$")):
    """Websites for companies at one postcode (see webfind.py).

    tier=local is instant: the downloaded OpenStreetMap and Overture databases. tier=live asks the public
    Overpass API, which is slow and often unavailable, so the front end sends only the companies the local
    tier could not match, after the list has rendered. Only the postcode's coordinates leave the machine."""
    wanted = list(dict.fromkeys(n.strip().upper() for n in numbers.split(",") if NUMBER_RE.match(n.strip().upper())))[:200]
    loc = map_db.locate(code)
    if not wanted or not loc:
        return {"status": "no_location" if not loc else "ok", "tier": tier, "results": {}, "sources": []}
    names = {n: c["name"] for n in wanted if (c := companies_db.get(n))}
    try:
        results, sources = webfind.find_websites(names, loc[0], loc[1], norm_pc(code), tier)
    except webfind.Unavailable as e:
        return {"status": "unavailable", "tier": tier, "reason": str(e), "results": {}, "sources": []}
    return {"status": "ok", "tier": tier, "results": results, "sources": sources}


@app.get("/api/company/{number}")
def company(number: str):
    r = companies_db.get(number)
    if not r:
        raise HTTPException(404, "Company not found")
    r["size"] = bands.SIZE[bands.size_of(r["accounts_category"])][0]
    r["ch_url"] = CH_URL + r["number"]
    try:
        r["location"] = map_db.locate(r["postcode"])
    except map_db.MapNotBuilt:
        r["location"] = None
    return r


@app.get("/api/search")
def search(q: str = Query(..., min_length=2), limit: int = Query(8, ge=1, le=25)):
    """Find a postcode (or the start of one) or a company by name or number.

    Every result has a `kind`: "postcode" results come first (at most 5) and carry the place's coordinates;
    "company" results carry the coordinates of the postcode they are registered at, so the map can fly to them.
    """
    q = q.strip()
    try:
        out = map_db.find_postcodes(q, limit=min(5, limit))
    except map_db.MapNotBuilt:
        out = []
    found = []
    if NUMBER_RE.match(q.upper().replace(" ", "")):
        exact = companies_db.get(q)
        if exact:
            found.append(exact)
    seen = {c["number"] for c in found}
    found += [c for c in companies_db.search(q, limit) if c["number"] not in seen]
    for c in found[:max(limit - len(out), 1)]:
        try:
            loc = map_db.locate(c["postcode"])
        except map_db.MapNotBuilt:
            loc = None
        out.append({"kind": "company", "number": c["number"], "name": c["name"], "status": c["status"],
                    "postcode": c["postcode"], "post_town": c["post_town"],
                    "lat": loc[0] if loc else None, "lng": loc[1] if loc else None})
    return out


# Static front end last, so it never shadows the API routes.
app.mount("/", StaticFiles(directory=os.path.join(HERE, "web"), html=True), name="web")
