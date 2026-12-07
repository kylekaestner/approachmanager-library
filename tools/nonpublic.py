"""List approaches in the nav database that have no public FAA chart (d-TPP) - specials, company and
private-airport procedures. Library procedures (our own) are left out.

    python tools/nonpublic.py data/dtpp_Metafile_2611.xml [db] [out.csv]   (also writes library/nonpublic.json for the app)

d-TPP index: https://aeronav.faa.gov/d-tpp/<cycle>/xml_data/d-tpp_Metafile.xml (every published FAA chart,
including types the CIFP leaves out: CAT II/III, PRM, GLS, visuals). Chart names are matched on procedure type,
runway and suffix letter, e.g. "ILS Z OR LOC Z RWY 35R" covers I35RZ and L35RZ, "LOC/DME-E" covers LDME and its
per-runway circling copies L15-E / L33-E.
"""
import collections, csv, json, re, sqlite3, sys, xml.etree.ElementTree as ET
sys.path.insert(0, "."); import approach_manager as am

meta = sys.argv[1]
db = sys.argv[2] if len(sys.argv) > 2 else "data/e_dfd_PMDG.s3db"
out = sys.argv[3] if len(sys.argv) > 3 else "out/nonpublic_approaches.csv"

FAM = [("ILS", "I"), ("LOC BC", "B"), ("LOC", "L"), ("LDA", "X"), ("SDF", "U"), ("RNAV", "RHP"), ("GPS", "RP"),
       ("VOR", "VDS"), ("TACAN", "T"), ("NDB", "NQ"), ("GLS", "J"), ("IGS", "G")]
CIRC = {"RNV": "R", "GPS": "P", "VOR": "V", "VDM": "D", "NDB": "N", "NDM": "Q", "LOC": "L", "LDM": "L",
        "LDA": "X", "SDF": "U", "TCN": "T", "LBC": "B"}

def chart_keys(name):
    """{(type letter, runway or None, suffix or None)} a chart name publishes"""
    n = re.sub(r",\s*CONT\.\d", "", name.upper())
    if n.startswith("COPTER") or ("VISUAL" in n and "RNAV" not in n):
        return set()
    m = re.search(r"RWY\s+(\d{1,2})([LRC]?)", n)
    rwy = (m.group(1).zfill(2) + m.group(2)) if m else None
    keys = set()
    for part in re.split(r"\s+OR\s+", n.split("RWY")[0].strip() if rwy else n):
        if rwy:
            tok = part.split(); suf = tok[-1] if len(tok) > 1 and re.fullmatch(r"[A-Z]", tok[-1]) else None
        else:   # circling: the letter belongs to the whole name ("VOR OR TACAN-A")
            m2 = re.search(r"-([A-Z])(?![A-Z])", n); suf = m2.group(1) if m2 else None
        for word, letters in FAM:
            if word in part:
                keys |= {(l, rwy, suf) for l in letters}
                if word == "LOC BC": break
    return keys

def proc_key(p):
    m = re.fullmatch(r"([A-Z])(\d\d)([LRC-]?)([A-Z]?)", p)
    if m:
        rwy = m.group(2) + (m.group(3) if m.group(3) in "LRC" and m.group(3) else "")
        return m.group(1), rwy, m.group(4) or None
    if len(p) == 4 and p[:3] in CIRC:
        return CIRC[p[:3]], None, p[3]
    return None

charts, mil = collections.defaultdict(set), {}
for ap in ET.parse(meta).getroot().iter("airport_name"):
    keys = set()
    for r in ap.iter("record"):
        if r.findtext("chart_code") == "IAP":
            keys |= chart_keys(r.findtext("chart_name"))
    for ident in {ap.get("icao_ident"), ap.get("apt_ident"), "K" + ap.get("apt_ident")} - {None, ""}:
        charts[ident] |= keys; mil[ident] = ap.get("military")

def public(apt, p):
    k = proc_key(p)
    if k is None: return False
    t, rwy, suf = k; C = charts[apt]
    # exact chart, or a per-runway copy of a circling chart (V08-A <- VOR-A)
    return (t, rwy, suf) in C or bool(rwy and suf and (t, None, suf) in C)

mine = {(p["airport"], p["ident"]) for _, p, _ in am.library()}
us = lambda a: a[0] in "KP" and len(a) == 4 or a[:2] in ("TJ", "TI") or (any(ch.isdigit() for ch in a) and not (len(a) == 4 and a[0] == "C"))
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
procs = collections.defaultdict(set)
for a, p, cat in con.execute("select distinct airport_identifier, procedure_identifier, aircraft_category from tbl_iaps"):
    if us(a):
        procs[(a, p)].add(cat or "")
rows = []
for (a, p), cats in sorted(procs.items()):
    if a not in charts:
        why = "no FAA charts at airport (private/military)"
    elif mil.get(a) == "Y" and not public(a, p):
        why = "military airport, no FAA chart (DoD procedure)"
    elif not public(a, p):
        why = "no matching FAA chart"
    else:
        continue
    rows.append(dict(airport=a, ident=p, category="".join(sorted(cats)) or "NULL (hidden in PMDG)", reason=why))
with open(out, "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(r for r in rows if (r["airport"], r["ident"]) not in mine)   # our own approaches left out
c = collections.Counter(r["reason"] for r in rows)
print(f"{len(procs)} US approaches checked; not public: {len(rows)} -> {out}")
for k, v in c.items(): print(f"  {v:5}  {k}")
# for the Approach Manager app (Hidden specials tab): which procedures have no public FAA chart
(am.LIB / "nonpublic.json").write_text(json.dumps(dict(airac=str(con.execute("select current_airac from tbl_header").fetchone()[0]),
                                                       procs={f"{r['airport']} {r['ident']}": r["reason"] for r in rows}), indent=0))
print(f"  -> {am.LIB / 'nonpublic.json'}")
