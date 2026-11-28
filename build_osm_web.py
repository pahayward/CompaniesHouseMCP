"""Build osm_web.db: every OpenStreetMap place with a name and a website, for webfind.py lookups.

    python build_osm_web.py OSM_GB_261112/great-britain-261112.osm.pbf [more.osm.pbf ...] [--out osm_web.db]

Get extracts from https://download.geofabrik.de/europe/ . Great Britain is about 2.2 GB; Northern
Ireland comes in ireland-and-northern-ireland (about 0.4 GB, it includes the Republic). Needs pyosmium
(`pip install osmium`). Takes a few minutes and writes well under 1 GB.

Nodes (points) are stored at their own location. Ways (buildings, outlines) are stored at their first
node, which is within a few tens of metres of the building: plenty for a 120 m search. Relations
(large multipolygons) are skipped. The addr:postcode tag, when present, lets a place match on postcode.
Data is (c) OpenStreetMap contributors, ODbL.
"""
import argparse
import datetime
import os
import sys
import time

import webfind
from postcode import norm_pc

WEB_KEYS = webfind.URL_TAGS


def scan(osmium, path):
    """{'node/1': (lat, lng, postcode, url, names, ref)} for tagged places in one extract."""
    t0 = time.time()
    rows, ways = {}, {}
    # The key filter runs in C++, so Python only ever sees the small tagged subset of the file.
    pass1 = osmium.FileProcessor(path, osmium.osm.NODE | osmium.osm.WAY).with_filter(osmium.filter.KeyFilter(*WEB_KEYS))
    for o in pass1:
        tags = dict(o.tags)
        got = webfind.place_from_tags(tags)
        if not got:
            continue
        pc = norm_pc(tags.get("addr:postcode"))
        if o.is_node():
            if o.location.valid():
                rows[f"node/{o.id}"] = (o.location.lat, o.location.lon, pc, got[0], got[1])
        elif len(o.nodes):
            ways[f"way/{o.id}"] = (o.nodes[0].ref, pc, got[0], got[1])
    print(f"  pass 1: {len(rows):,} nodes and {len(ways):,} ways with a website and a name ({time.time() - t0:.0f}s)")

    need = {w[0] for w in ways.values()}
    if need:   # second look at the nodes, only for the ids that start a wanted way
        t0 = time.time()
        locs = {n.id: (n.location.lat, n.location.lon)
                for n in osmium.FileProcessor(path, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(need))
                if n.location.valid()}
        for key, (ref, pc, url, names) in ways.items():
            if ref in locs:
                rows[key] = (*locs[ref], pc, url, names)
        print(f"  pass 2: placed {sum(k.startswith('way/') for k in rows):,} of {len(ways):,} ways ({time.time() - t0:.0f}s)")
    return {k: (*v, webfind.OSM_URL + k) for k, v in rows.items()}


def header_timestamp(osmium, path):
    try:
        reader = osmium.io.Reader(path)
        try:
            return reader.header().get("osmosis_replication_timestamp") or ""
        finally:
            reader.close()
    except Exception:   # a missing header is cosmetic
        return ""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pbf", nargs="+", help="OpenStreetMap .osm.pbf extract(s)")
    ap.add_argument("--out", default=webfind.DB_PATHS["osm"])
    args = ap.parse_args()
    try:
        import osmium
    except ImportError:
        sys.exit("pyosmium is not installed. Run: pip install osmium")
    for p in args.pbf:
        if not os.path.exists(p):
            sys.exit(f"{p} not found")

    places, stamps = {}, []
    for p in args.pbf:
        print(f"Reading {p}")
        for key, row in scan(osmium, p).items():
            places.setdefault(key, row)   # extracts should not overlap; keep the first if they do
        stamps.append(header_timestamp(osmium, p))

    n = webfind.write_db(args.out, ((lat, lng, pc, url, names, ref) for lat, lng, pc, url, names, ref in places.values()), {
        "built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"),
        "data_date": max((s for s in stamps if s), default="")[:10],
        "sources": ", ".join(os.path.basename(p) for p in args.pbf)})
    print(f"\nWrote {args.out} ({os.path.getsize(args.out) / 1e6:.0f} MB): {n:,} places with a website.")


if __name__ == "__main__":
    main()
