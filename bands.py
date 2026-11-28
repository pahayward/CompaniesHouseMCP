"""Size / legal-type / industry bands shared by the map builder and the map API.

The bulk file has no headcount or turnover, so "size" is the *kind of accounts* a company files.
Edit the tables below to change how raw Companies House values are grouped. Both the
build step (Python side, `size_of` etc.) and the live queries (SQL side, `size_sql` etc.) read
the same tables, so they cannot drift apart.

Rebuild map.db after changing a mapping (the facets are stored as small integers).
"""
import colorsys
import re

# --------------------------------------------------------------------------- size
# id -> (label, colour, hint, raw accounts_category values). The last band is also the
# catch-all for any category not listed anywhere.
SIZE = [
    ("Micro", "#3b82f6", "Micro-entity accounts: the smallest filing tier",
     ["MICRO ENTITY"]),
    ("Small", "#10b981", "Small-company accounts (full, abridged or audit-exempt)",
     ["SMALL", "TOTAL EXEMPTION SMALL", "TOTAL EXEMPTION FULL",
      "UNAUDITED ABRIDGED", "AUDITED ABRIDGED", "PARTIAL EXEMPTION"]),
    ("Medium", "#f59e0b", "Medium-sized company accounts",
     ["MEDIUM"]),
    ("Large / group", "#ef4444", "Full or group accounts, and subsidiaries using audit/filing exemptions",
     ["FULL", "GROUP", "AUDIT EXEMPTION SUBSIDIARY", "FILING EXEMPTION SUBSIDIARY"]),
    ("Dormant", "#94a3b8", "Dormant-company accounts",
     ["DORMANT"]),
    ("No accounts yet", "#a855f7", "No accounts filed yet (often new companies), or type not available",
     ["NO ACCOUNTS FILED", "ACCOUNTS TYPE NOT AVAILABLE"]),
]
SIZE_OTHER = len(SIZE) - 1

# ---------------------------------------------------------------------- legal type
# id -> (label, colour, hint, raw category values). The last entry is the catch-all.
LTYPE = [
    ("Private limited company", "#3b82f6", "Private Limited Company",
     ["Private Limited Company"]),
    ("Limited by guarantee", "#14b8a6", "Private company limited by guarantee (no share capital)",
     ["PRI/LTD BY GUAR/NSC (Private, limited by guarantee, no share capital)",
      "PRI/LBG/NSC (Private, Limited by guarantee, no share capital, use of 'Limited' exemption)"]),
    ("Limited partnership", "#f59e0b", "Limited and Scottish partnerships",
     ["Limited Partnership", "Scottish Partnership"]),
    ("LLP", "#ef4444", "Limited liability partnership",
     ["Limited Liability Partnership"]),
    ("Community interest (CIC)", "#a855f7", "Community interest company",
     ["Community Interest Company"]),
    ("Charitable (CIO)", "#22c55e", "Charitable incorporated organisations (England/Wales and Scotland)",
     ["Charitable Incorporated Organisation", "Scottish Charitable Incorporated Organisation"]),
    ("PLC", "#0ea5e9", "Public limited company",
     ["Public Limited Company", "Old Public Company"]),
    ("Overseas entity", "#ec4899", "Overseas entity registered in the UK",
     ["Overseas Entity"]),
    ("Other", "#94a3b8", "Registered societies, unlimited companies, royal charter, ICVCs and the rest",
     []),
]
LTYPE_OTHER = len(LTYPE) - 1

# ------------------------------------------------------------------------ industry
# SIC 2007 has three levels the map can drill through: section (A-U) > division (two digits) > code
# (five digits, as Companies House prints them). Only the first SIC code of a company counts. Only valid
# 5-digit SIC 2007 codes are used; the old 4-digit SIC 2003 codes mean something different, and
# "None Supplied" / 99999 (dormant) carry no industry, so those all land in the last group.
#
# map.db stores the code itself as an integer (62012; 0 for "no usable industry"). A section, a division
# and a single code are then all numeric ranges, which is how filters are expressed (see sic_ranges).
SIC_SCHEME = "code5"   # written to map.db's meta so an older map.db (section ids) is not misread
SIC_NONE_CODE = 0

DIVISIONS = {
    1: "Crop and animal production, hunting and related service activities", 2: "Forestry and logging",
    3: "Fishing and aquaculture", 5: "Mining of coal and lignite", 6: "Extraction of crude petroleum and natural gas",
    7: "Mining of metal ores", 8: "Other mining and quarrying", 9: "Mining support service activities",
    10: "Manufacture of food products", 11: "Manufacture of beverages", 12: "Manufacture of tobacco products",
    13: "Manufacture of textiles", 14: "Manufacture of wearing apparel", 15: "Manufacture of leather and related products",
    16: "Manufacture of wood and of products of wood and cork, except furniture", 17: "Manufacture of paper and paper products",
    18: "Printing and reproduction of recorded media", 19: "Manufacture of coke and refined petroleum products",
    20: "Manufacture of chemicals and chemical products",
    21: "Manufacture of basic pharmaceutical products and preparations", 22: "Manufacture of rubber and plastic products",
    23: "Manufacture of other non-metallic mineral products", 24: "Manufacture of basic metals",
    25: "Manufacture of fabricated metal products, except machinery", 26: "Manufacture of computer, electronic and optical products",
    27: "Manufacture of electrical equipment", 28: "Manufacture of machinery and equipment n.e.c.",
    29: "Manufacture of motor vehicles, trailers and semi-trailers", 30: "Manufacture of other transport equipment",
    31: "Manufacture of furniture", 32: "Other manufacturing", 33: "Repair and installation of machinery and equipment",
    35: "Electricity, gas, steam and air conditioning supply", 36: "Water collection, treatment and supply", 37: "Sewerage",
    38: "Waste collection, treatment and disposal; materials recovery", 39: "Remediation and other waste management services",
    41: "Construction of buildings", 42: "Civil engineering", 43: "Specialised construction activities",
    45: "Wholesale and retail trade and repair of motor vehicles", 46: "Wholesale trade, except motor vehicles",
    47: "Retail trade, except motor vehicles", 49: "Land transport and transport via pipelines", 50: "Water transport",
    51: "Air transport", 52: "Warehousing and support activities for transportation", 53: "Postal and courier activities",
    55: "Accommodation", 56: "Food and beverage service activities", 58: "Publishing activities",
    59: "Film, video, television, sound recording and music publishing", 60: "Programming and broadcasting activities",
    61: "Telecommunications", 62: "Computer programming, consultancy and related activities", 63: "Information service activities",
    64: "Financial service activities, except insurance and pension funding",
    65: "Insurance, reinsurance and pension funding", 66: "Activities auxiliary to financial services and insurance",
    68: "Real estate activities", 69: "Legal and accounting activities",
    70: "Head offices and management consultancy", 71: "Architectural and engineering activities; technical testing",
    72: "Scientific research and development", 73: "Advertising and market research",
    74: "Other professional, scientific and technical activities", 75: "Veterinary activities",
    77: "Rental and leasing activities", 78: "Employment activities", 79: "Travel agency, tour operator and reservation services",
    80: "Security and investigation activities", 81: "Services to buildings and landscape activities",
    82: "Office administrative and business support activities", 84: "Public administration and defence; social security",
    85: "Education", 86: "Human health activities", 87: "Residential care activities",
    88: "Social work activities without accommodation", 90: "Creative, arts and entertainment activities",
    91: "Libraries, archives, museums and other cultural activities", 92: "Gambling and betting activities",
    93: "Sports, amusement and recreation activities", 94: "Activities of membership organisations",
    95: "Repair of computers and personal and household goods", 96: "Other personal service activities",
    97: "Households as employers of domestic personnel", 98: "Households producing goods and services for own use",
    99: "Extraterritorial organisations and bodies",
}

_SECTIONS = [
    ("A", "Agriculture, forestry and fishing", [(1, 3)]),
    ("B", "Mining and quarrying", [(5, 9)]),
    ("C", "Manufacturing", [(10, 33)]),
    ("D", "Electricity, gas, steam and air conditioning", [(35, 35)]),
    ("E", "Water supply, sewerage and waste management", [(36, 39)]),
    ("F", "Construction", [(41, 43)]),
    ("G", "Wholesale and retail trade; motor vehicle repair", [(45, 47)]),
    ("H", "Transportation and storage", [(49, 53)]),
    ("I", "Accommodation and food service", [(55, 56)]),
    ("J", "Information and communication", [(58, 63)]),
    ("K", "Financial and insurance", [(64, 66)]),
    ("L", "Real estate", [(68, 68)]),
    ("M", "Professional, scientific and technical", [(69, 75)]),
    ("N", "Administrative and support services", [(77, 82)]),
    ("O", "Public administration and defence", [(84, 84)]),
    ("P", "Education", [(85, 85)]),
    ("Q", "Human health and social work", [(86, 88)]),
    ("R", "Arts, entertainment and recreation", [(90, 93)]),
    ("S", "Other service activities", [(94, 96)]),
    ("T", "Households as employers / own use", [(97, 98)]),
    ("U", "Extraterritorial organisations", [(99, 99)]),
]
SIC_NONE = len(_SECTIONS)  # id of "no usable industry"
SIC_NONE_LABEL = "Dormant, none supplied or legacy code"


def _hsl(h, s, l):
    r, g, b = colorsys.hls_to_rgb(h, l, s)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


SIC = [(f"{k} · {name}", _hsl(i / len(_SECTIONS), 0.65, 0.5 if i % 2 else 0.42),
        f"SIC 2007 section {k}", [d for lo, hi in rng for d in range(lo, hi + 1)])
       for i, (k, name, rng) in enumerate(_SECTIONS)]
SIC.append((SIC_NONE_LABEL, "#94a3b8", "Dormant (99999), 'None Supplied' or old 4-digit SIC 2003 code", []))

_DIVISION_TO_SIC = {d: i for i, (_, _, _, divs) in enumerate(SIC) for d in divs}
_SIZE_TO_ID = {c: i for i, b in enumerate(SIZE) for c in b[3]}
_LTYPE_TO_ID = {c: i for i, b in enumerate(LTYPE) for c in b[3]}

# ------------------------------------------------------------- raw value -> band id


def size_of(accounts_category):
    return _SIZE_TO_ID.get((accounts_category or "").strip(), SIZE_OTHER)


def ltype_of(category):
    return _LTYPE_TO_ID.get((category or "").strip(), LTYPE_OTHER)


_SIC_TEXT = re.compile(r"[0-9]{5} - ")


def sic_code(sic_text):
    """Integer 5-digit SIC 2007 code of a Companies House SIC string ("62012 - Business and ..."), or 0
    (SIC_NONE_CODE) for none / dormant (99999) / legacy 4-digit / a division SIC 2007 does not have."""
    text = sic_text or ""
    if not _SIC_TEXT.match(text) or text.startswith("99999"):
        return SIC_NONE_CODE
    code = int(text[:5])
    return code if code // 1000 in DIVISIONS else SIC_NONE_CODE


def section_of_code(code):
    """Section id (an index into SIC) of an integer SIC code."""
    return _DIVISION_TO_SIC[code // 1000] if code else SIC_NONE


def sic_of(sic_text):
    return section_of_code(sic_code(sic_text))


def is_active(status):
    return (status or "").startswith("Active")


# SQL equivalent of sic_code(), usable in a WHERE or GROUP BY over the companies table.
_KNOWN_DIVISIONS = ",".join(f"'{d:02d}'" for d in sorted(DIVISIONS))
SIC_CODE_SQL = ("CASE WHEN sic1 GLOB '[0-9][0-9][0-9][0-9][0-9] - *' AND sic1 NOT LIKE '99999%' "
                f"AND substr(sic1,1,2) IN ({_KNOWN_DIVISIONS}) THEN CAST(substr(sic1,1,5) AS INTEGER) ELSE 0 END")
# Section id of the integer code held in the facets table's `sic` column (for "colour by industry").
SIC_SECTION_SQL = (f"CASE WHEN sic = 0 THEN {SIC_NONE} "
                   + " ".join(f"WHEN sic < {(rng[-1][1] + 1) * 1000} THEN {i}" for i, (_, _, rng) in enumerate(_SECTIONS))
                   + f" ELSE {SIC_NONE} END")
ACTIVE_SQL = "CASE WHEN status LIKE 'Active%' THEN 1 ELSE 0 END"

# ------------------------------------------------- band ids -> SQL on `companies`


def _in(col, values):
    return f"{col} IN ({','.join('?' * len(values))})", list(values)


def size_sql(ids):
    """WHERE fragment (clause, params) selecting companies in the given size band ids."""
    explicit = [c for i in ids for c in SIZE[i][3]]
    parts, args = [], []
    if explicit:
        c, a = _in("accounts_category", explicit)
        parts.append(c)
        args += a
    if SIZE_OTHER in ids:  # the last band also takes every category not listed in any band
        every = [c for b in SIZE for c in b[3]]
        parts.append(f"accounts_category NOT IN ({','.join('?' * len(every))})")
        args += every
    return _or(parts), args


def ltype_sql(ids):
    explicit = [c for i in ids for c in LTYPE[i][3]]
    parts, args = [], []
    if explicit:
        c, a = _in("category", explicit)
        parts.append(c)
        args += a
    if LTYPE_OTHER in ids:
        every = [c for b in LTYPE for c in b[3]]
        parts.append(f"category NOT IN ({','.join('?' * len(every))})")
        args += every
    return _or(parts), args


_SECTION_RANGE = {k: (rng[0][0] * 1000, rng[-1][1] * 1000 + 999) for k, _, rng in _SECTIONS}


def sic_ranges(tokens):
    """Industry tokens -> merged, sorted tuple of inclusive (low, high) integer code ranges.

    A token is a section letter ("J"), a two-digit division ("62"), a five-digit code ("62012") or "_" for
    companies with no usable industry. Raises ValueError for anything else.
    """
    out = []
    for t in tokens:
        if t == "_":
            out.append((SIC_NONE_CODE, SIC_NONE_CODE))
        elif t in _SECTION_RANGE:
            out.append(_SECTION_RANGE[t])
        elif t.isascii() and t.isdigit() and len(t) == 2 and int(t) in DIVISIONS:
            out.append((int(t) * 1000, int(t) * 1000 + 999))
        elif t.isascii() and t.isdigit() and len(t) == 5 and int(t) // 1000 in DIVISIONS:
            out.append((int(t), int(t)))
        else:
            raise ValueError(f"unknown industry token {t!r}")
    merged = []
    for lo, hi in sorted(out):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return tuple(merged)


def sic_covers_all(ranges):
    """True when `ranges` take in every section and the "no industry" bucket, i.e. no restriction."""
    need = [(SIC_NONE_CODE, SIC_NONE_CODE)] + list(_SECTION_RANGE.values())
    return all(any(a <= lo and hi <= b for a, b in ranges) for lo, hi in need)


def sic_sql(ranges, col=SIC_CODE_SQL):
    """WHERE fragment (clause, params) selecting codes inside the ranges. `col` is an expression
    yielding the integer code: the default reads a companies row, "sic" reads the facets table."""
    if not ranges:
        return "0", []
    return ("(" + " OR ".join(f"{col} BETWEEN ? AND ?" for _ in ranges) + ")",
            [v for r in ranges for v in r])


def industry_tree(codes):
    """Section > division > code tree for the layer panel, from (code, label, count) rows."""
    by_division = {}
    for code, label, n in sorted(codes):
        by_division.setdefault(code // 1000, []).append({"id": code, "label": label, "n": n})
    sections = []
    for i, (key, name, _) in enumerate(_SECTIONS):
        divisions = [{"code": f"{d:02d}", "label": DIVISIONS[d], "n": sum(c["n"] for c in by_division[d]),
                      "codes": by_division[d]} for d in SIC[i][3] if d in by_division]
        if divisions:
            sections.append({"key": key, "label": name, "colour": SIC[i][1],
                             "n": sum(d["n"] for d in divisions), "divisions": divisions})
    return {"sections": sections, "none": {"label": SIC_NONE_LABEL, "colour": SIC[SIC_NONE][1]}}


def _or(parts):
    return "(" + " OR ".join(parts) + ")" if parts else "0"


def legend():
    """What the front end needs to draw the layer panel."""
    def dump(rows):
        return [{"id": i, "label": r[0], "colour": r[1], "hint": r[2]} for i, r in enumerate(rows)]
    return {"size": dump(SIZE), "type": dump(LTYPE), "sic": dump(SIC)}
