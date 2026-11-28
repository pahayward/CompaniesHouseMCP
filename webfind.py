"""Find a company's website from open data: free, no API key.

Company names are matched against places that carry a website, either within RADIUS_M of the postcode
centre or recorded at the same postcode. Three sources, consulted in this order:

  1. "osm"      osm_web.db       an OpenStreetMap extract       (build_osm_web.py)
  2. "overture" overture_web.db  Overture Maps Places           (build_overture_web.py)
  3. "overpass" the live OpenStreetMap Overpass API, on request (tier="live")

Tiers 1 and 2 are local files: instant, offline, no rate limits. Tier 3 is the public Overpass server,
which is often at capacity and asks automated clients to run their own instance, so it is paced, backs
off after a failure, and is only meant for companies the local sources could not match.

A source's "exact" name match beats an earlier source's "likely" match; otherwise the earlier source
wins. A miss means "not in the open data we have", not "has no website".
"""
import functools
import json
import math
import os
import pathlib
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATHS = {"osm": os.path.join(HERE, "osm_web.db"), "overture": os.path.join(HERE, "overture_web.db")}
LOCAL_ORDER = ("osm", "overture")
LIVE_OSM = os.environ.get("MAP_LIVE_OSM", "1") != "0"   # MAP_LIVE_OSM=0 switches the live tier off

OSM_URL = "https://www.openstreetmap.org/"
OVERPASS = "https://overpass-api.de/api/interpreter"
RADIUS_M = 120          # a unit postcode is a few dozen metres across
TIMEOUT_S = 12
MIN_GAP_S = 1.0         # at most one live request per second
BACKOFF_S = 60          # after a live failure, leave the public server alone for this long
USER_AGENT = "companies-map-prototype/0.1"   # generic on purpose: no personal details leave the machine

NAME_TAGS = ("name", "brand", "operator", "official_name", "alt_name", "name:en")
URL_TAGS = ("website", "contact:website", "url")
# Words that carry no identity, so "Acme Services Ltd" and "Acme" compare equal. Legal suffixes are
# always dropped; generic words are dropped unless that would leave nothing ("The Company Ltd").
_LEGAL = {"ltd", "limited", "llp", "plc", "cic", "lp"}
_GENERIC = {"the", "and", "of", "uk", "co", "company", "group", "holdings", "services", "service",
            "solutions", "trading"}
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}$")
_RANK = {"exact": 0, "likely": 1}

_down_until = 0.0       # time.monotonic() before which no live request is sent
_last_live = 0.0
_pace = threading.Lock()
_tl = threading.local()


class Unavailable(Exception):
    """A source could not be used (live API unreachable or refusing, a damaged or outdated database)."""


# ------------------------------------------------------------------------ name matching
def tokens(name):
    """Lower-case identity words of a business name; accents, apostrophes and punctuation dropped."""
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "")
    words = re.findall(r"[a-z0-9]+", s)
    plain = [w for w in words if w not in _LEGAL]
    return [w for w in plain if w not in _GENERIC] or plain or words


def match_level(company, other):
    """'exact', 'likely' or None for how well two business names agree."""
    a, b = tokens(company), tokens(other)
    if not a or not b:
        return None
    if set(a) == set(b):
        return "exact"
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    if set(small) <= set(big) and (len(small) >= 2 or len(small[0]) >= 6):
        return "likely"       # "acme" inside "acme plumbing": possible, worth a look
    if SequenceMatcher(None, " ".join(a), " ".join(b)).ratio() >= 0.88:
        return "likely"       # spelling or spacing differences
    return None


def clean_url(raw):
    """A safe http(s) URL from a free-text value, or None. Never trust these values."""
    first = str(raw or "").split(";")[0].strip()   # OSM allows several values separated by ';'
    if not first or re.search(r"\s", first):
        return None
    if "://" not in first:
        first = "https://" + first
    try:
        p = urllib.parse.urlsplit(first)
        host = (p.hostname or "").lower()
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not _HOST_RE.match(host):
        return None
    if "@" in p.netloc:   # user:pass@host is a classic disguise for a link to somewhere else
        return None
    return first


def place_from_tags(tags):
    """(url, names) from an OSM element's tags, or None when it has no usable website or no name."""
    url = next((u for u in (clean_url(tags.get(t)) for t in URL_TAGS) if u), None)
    names = tuple(dict.fromkeys(tags[t] for t in NAME_TAGS if tags.get(t)))
    return (url, names) if url and names else None


def best_match(name, places):
    """(level, place, matched_name) for the place whose name agrees best with `name`, or None."""
    best = None
    for p in places:
        for n in p["names"]:
            m = match_level(name, n)
            if m and (best is None or _RANK[m] < _RANK[best[0]]):
                best = (m, p, n)
    return best


# ------------------------------------------------------------------------- local databases
SCHEMA = """
CREATE TABLE places (id INTEGER PRIMARY KEY, lat REAL NOT NULL, lng REAL NOT NULL, postcode TEXT,
                     url TEXT NOT NULL, names TEXT NOT NULL, ref TEXT);
CREATE VIRTUAL TABLE place_rtree USING rtree(id, min_lat, max_lat, min_lng, max_lng);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"""


def write_db(out, rows, meta):
    """Write a source database atomically. `rows` yields (lat, lng, postcode, url, names, ref) where
    names is a tuple of strings; `meta` is a dict of build facts for the footer. Returns the row count."""
    new = out + ".new"
    if os.path.exists(new):
        os.remove(new)
    db = sqlite3.connect(new)
    try:
        db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-300000;" + SCHEMA)
        n = 0
        batch = []
        for lat, lng, pc, url, names, ref in rows:
            n += 1
            batch.append((n, lat, lng, pc, url, "\n".join(x.replace("\n", " ") for x in names), ref))
            if len(batch) >= 50_000:
                db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?)", batch)
                batch.clear()
        db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?)", batch)
        db.execute("INSERT INTO place_rtree SELECT id, lat, lat, lng, lng FROM places")
        db.execute("CREATE INDEX places_postcode ON places(postcode) WHERE postcode IS NOT NULL")
        db.executemany("INSERT INTO meta VALUES (?,?)", [(k, str(v)) for k, v in {**meta, "places": n}.items()])
        db.commit()
    except BaseException:
        db.close()
        os.remove(new)
        raise
    db.close()
    try:
        os.replace(new, out)
    except PermissionError:
        raise SystemExit(f"Cannot replace {out}: it is in use. Stop the map server and move {new} over it.")
    return n


def _conn(key):
    """This thread's read-only connection to a source database, or None when it has not been built."""
    path = DB_PATHS[key]
    if not os.path.exists(path):
        return None
    conns = _tl.__dict__.setdefault("conns", {})
    db = conns.get(path)
    if db is None:
        db = sqlite3.connect(pathlib.Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        db.execute("PRAGMA query_only=ON")
        conns[path] = db
    return db


def close_local():
    """Close this thread's database connections (Windows will not delete a database that is open)."""
    for db in _tl.__dict__.pop("conns", {}).values():
        db.close()


def _local(key, lat, lng, postcode):
    """Places in source `key` within RADIUS_M of (lat, lng) or at `postcode`; None if not built."""
    db = _conn(key)
    if db is None:
        return None
    m_per_deg = 111_320.0
    dlat = RADIUS_M / m_per_deg
    cos = max(math.cos(math.radians(lat)), 0.01)
    dlng = dlat / cos
    try:
        rows = db.execute(
            "SELECT p.lat, p.lng, p.url, p.names, p.ref FROM place_rtree r JOIN places p ON p.id = r.id "
            "WHERE r.min_lat <= ? AND r.max_lat >= ? AND r.min_lng <= ? AND r.max_lng >= ?",
            (lat + dlat, lat - dlat, lng + dlng, lng - dlng)).fetchall()
        rows = [r for r in rows if ((r[0] - lat) * m_per_deg) ** 2 + ((r[1] - lng) * m_per_deg * cos) ** 2 <= RADIUS_M ** 2]
        if postcode:
            rows += db.execute("SELECT lat, lng, url, names, ref FROM places WHERE postcode = ?", (postcode,)).fetchall()
    except sqlite3.Error as e:
        raise Unavailable(f"{os.path.basename(DB_PATHS[key])}: {e}. Rebuild it if it predates the current code.") from e
    return tuple({"url": url, "names": tuple(names.split("\n")), "ref": ref, "source": key}
                 for _, _, url, names, ref in dict.fromkeys(rows))


def info():
    """Which sources are available (their build metadata), for the footer and for diagnosing misses."""
    out = {"live": LIVE_OSM}
    for key in DB_PATHS:
        try:
            db = _conn(key)
            out[key] = dict(db.execute("SELECT key, value FROM meta")) if db is not None else None
        except sqlite3.Error:
            out[key] = None
    return out


# ----------------------------------------------------------------------------- Overpass
def _overpass(lat, lng):
    """Places with a usable website tag near (lat, lng) from the public Overpass API."""
    global _down_until, _last_live
    if not LIVE_OSM:
        raise Unavailable("live lookups are switched off (MAP_LIVE_OSM=0)")
    if time.monotonic() < _down_until:
        raise Unavailable("backing off after a recent failure")
    with _pace:   # one request per MIN_GAP_S, however many threads ask
        wait = _last_live + MIN_GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_live = time.monotonic()
    around = f"(around:{RADIUS_M},{lat},{lng})"
    query = (f"[out:json][timeout:{TIMEOUT_S}];("
             + "".join(f'nwr{around}["{t}"];' for t in URL_TAGS) + ");out tags;")
    req = urllib.request.Request(OVERPASS, data=urllib.parse.urlencode({"data": query}).encode(),
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S + 3) as r:
            elements = json.load(r).get("elements", [])
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:   # HTTPError is a URLError
        _down_until = time.monotonic() + BACKOFF_S
        raise Unavailable(str(e)) from e
    out = []
    for el in elements:
        got = place_from_tags(el.get("tags", {}))
        if got:
            out.append({"url": got[0], "names": got[1], "ref": f"{OSM_URL}{el['type']}/{el['id']}", "source": "overpass"})
    return tuple(out)


@functools.lru_cache(maxsize=512)
def _overpass_cached(lat, lng):   # exceptions are not cached, so a failed lookup can be retried
    return _overpass(lat, lng)


# --------------------------------------------------------------------------------- lookup
def find_websites(companies, lat, lng, postcode=None, tier="local"):
    """Match {number: name} against places near (lat, lng) or at `postcode` (normalised).

    tier "local" consults the downloaded sources in LOCAL_ORDER; tier "live" asks the Overpass API.
    Returns (matches, sources): matches maps number -> {url, match, matched, source, ref}, sources
    lists the sources consulted. Raises Unavailable if a source cannot be used.
    """
    if tier == "live":
        found_in = {"overpass": _overpass_cached(round(lat, 5), round(lng, 5))}
    else:
        found_in = {k: p for k in LOCAL_ORDER if (p := _local(k, lat, lng, postcode)) is not None}
    best = {}
    for places in found_in.values():
        for number, name in companies.items():
            m = best_match(name, places)
            if m and (number not in best or _RANK[m[0]] < _RANK[best[number][0]]):
                best[number] = m   # strictly better only, so an earlier source keeps ties
    return ({n: {"url": p["url"], "match": lvl, "matched": nm, "source": p["source"], "ref": p["ref"]}
             for n, (lvl, p, nm) in best.items()}, list(found_in))
