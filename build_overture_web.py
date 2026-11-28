"""Build overture_web.db: Overture Maps places that have a website, for webfind.py lookups.

    python build_overture_web.py [--release 2026-10-21.0] [--out overture_web.db] [--source GLOB]

Reads the Overture "places" theme straight from its public store; only the parts that fall in Great
Britain and Northern Ireland are fetched (about 210 MB). Needs duckdb (`pip install duckdb`). Takes a
few minutes and writes roughly 0.3 to 0.5 GB. Without --release it uses the newest release it finds.

Places are kept when they have a name, a usable website, are not marked closed, and sit in the UK or
the Crown Dependencies. The postcode in the place's address is stored so a company can match on
postcode as well as on distance.

Data (c) Overture Maps Foundation. These places are mostly CDLA-Permissive-2.0, with some Apache-2.0
and CC0 sources: keep the attribution.
"""
import argparse
import datetime
import os
import re
import sys
import time
import urllib.request

import webfind
from postcode import norm_pc

BUCKET = "overturemaps-us-west-2"
# A generous box around Great Britain, Northern Ireland and the Crown Dependencies. Places in the
# Republic of Ireland or France that fall inside it are dropped by the country filter.
X0, X1, Y0, Y1 = -8.7, 2.0, 49.8, 60.9
COUNTRIES = ("GB", "GG", "JE", "IM")


def latest_release():
    url = f"https://{BUCKET}.s3.amazonaws.com/?list-type=2&prefix=release/&delimiter=/"
    with urllib.request.urlopen(url, timeout=30) as r:
        found = re.findall(r"<Prefix>release/([^<]+)/</Prefix>", r.read().decode())
    if not found:
        sys.exit("Could not list Overture releases; pass --release.")
    return sorted(found)[-1]


def query(source):
    src = source.replace("'", "''")
    countries = ",".join(f"'{c}'" for c in COUNTRIES)
    return f"""
        SELECT names.primary, brand.names.primary, websites, addresses[1].postcode,
               (bbox.xmin + bbox.xmax) / 2 AS lng, (bbox.ymin + bbox.ymax) / 2 AS lat
        FROM read_parquet('{src}')
        WHERE bbox.xmin BETWEEN {X0} AND {X1} AND bbox.ymin BETWEEN {Y0} AND {Y1}
          AND len(websites) > 0 AND names.primary IS NOT NULL
          AND coalesce(operating_status, 'open') = 'open'
          AND coalesce(addresses[1].country, 'GB') IN ({countries})"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--release", help="Overture release, e.g. 2026-10-21.0 (default: newest)")
    ap.add_argument("--out", default=webfind.DB_PATHS["overture"])
    ap.add_argument("--source", help="parquet glob to read instead of the public store (for tests)")
    args = ap.parse_args()
    try:
        import duckdb
    except ImportError:
        sys.exit("duckdb is not installed. Run: pip install duckdb")

    release = args.release or ("local" if args.source else latest_release())
    source = args.source or f"s3://{BUCKET}/release/{release}/theme=places/type=place/*"
    print(f"Reading Overture places {release}" + ("" if args.source else " (this fetches about 210 MB)"))
    con = duckdb.connect()
    if source.startswith("s3://"):
        con.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
    cur = con.execute(query(source))

    seen = kept = 0
    t0 = time.time()

    def rows():
        nonlocal seen, kept
        while chunk := cur.fetchmany(100_000):
            for name, brand, sites, pc, lng, lat in chunk:
                seen += 1
                url = next((u for u in (webfind.clean_url(s) for s in sites) if u), None)
                if url:
                    kept += 1
                    yield lat, lng, norm_pc(pc), url, tuple(dict.fromkeys(n for n in (name, brand) if n)), None
            print(f"  {seen:,} places read, {kept:,} kept ({time.time() - t0:.0f}s)")

    n = webfind.write_db(args.out, rows(), {
        "built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"),
        "data_date": release.split(".")[0] if re.match(r"\d{4}-\d\d-\d\d", release) else "",
        "sources": f"Overture Maps places {release}"})
    print(f"\nWrote {args.out} ({os.path.getsize(args.out) / 1e6:.0f} MB): {n:,} places with a website.")


if __name__ == "__main__":
    main()
