"""Check the generated sim navdata XML against Navigraph and the library (the KPWK-type problems).
Usage: python tools/check_simxml.py [navdata folder]   (default: %APPDATA%\\ApproachManager\\simpkg\\PackageSources\\navdata)

Per airport: airport region = Navigraph's; every leg's fixRegion = the region of that fix (our own fixes: the
airport's; Navigraph fixes: their icao_code); every altitude has an altitudeDescriptor; altitudes and speed limits
in the XML = those in the library (per approach).
"""
import os, sys, json, math, sqlite3, pathlib
import xml.etree.ElementTree as ET

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(os.environ["APPDATA"]) / "ApproachManager" / "simpkg" / "PackageSources" / "navdata")
c = sqlite3.connect("data/e_dfd_PMDG.s3db")
lib = {}
for f in pathlib.Path("library").glob("*/procedure.json"):
    if f.parent.name.startswith("_"): continue
    for p in json.loads(f.read_text()).values():
        lib.setdefault(p["airport"], []).append(p)


def nav_region(apt, ident, ftype, ref):
    if ftype == "RUNWAY":
        return c.execute("select icao_code from tbl_airports where airport_identifier=?", (apt,)).fetchone()[0]
    r = c.execute("select icao_code from tbl_terminal_waypoints where waypoint_identifier=? and region_code=?", (ident, apt)).fetchone()
    if r: return r[0]
    best = None
    for q in ("select icao_code, waypoint_latitude, waypoint_longitude from tbl_enroute_waypoints where waypoint_identifier=?",
              "select icao_code, vor_latitude, vor_longitude from tbl_vhfnavaids where vor_identifier=?",
              "select icao_code, ndb_latitude, ndb_longitude from tbl_enroute_ndbnavaids where ndb_identifier=?"):
        try:
            for code, la, lo in c.execute(q, (ident,)):
                d = math.hypot(la - ref[0], (lo - ref[1]) * math.cos(math.radians(ref[0])))
                if best is None or d < best[0]: best = (d, code)
        except sqlite3.Error:
            pass
    return best[1] if best else None


problems = n_legs = 0
for f in sorted(root.glob("*.xml")):
    for ap in ET.parse(f).getroot().iter("Airport"):
        apt = ap.get("ident"); ref = (float(ap.get("lat")), float(ap.get("lon")))
        bad = []
        real = c.execute("select icao_code from tbl_airports where airport_identifier=?", (apt,)).fetchone()
        if real and ap.get("regionCode") != real[0]: bad.append(f"airport region {ap.get('regionCode')} (Navigraph {real[0]})")
        ours = {w.get("waypointIdent"): w.get("waypointRegion") for w in ap.iter("Waypoint")}
        for w, r in ours.items():
            if r != ap.get("regionCode"): bad.append(f"own fix {w} region {r}")
        xml_alts, xml_spds = 0, 0
        for leg in ap.iter("Leg"):
            n_legs += 1
            fid, ft, fr = leg.get("fixIdent"), leg.get("fixType"), leg.get("fixRegion")
            if fid:
                want = ours.get(fid) or nav_region(apt, fid, ft, ref)
                if want is None: bad.append(f"{fid}: not in Navigraph and not defined in the file")
                elif fr != want: bad.append(f"{fid}: fixRegion {fr}, should be {want}")
            if leg.get("altitude1"):
                xml_alts += 1
                if not (leg.get("altitudeDescriptor") or "").strip(): bad.append(f"{fid or leg.get('type')}: altitude without descriptor")
            if leg.get("speedLimit"): xml_spds += 1
        # library totals for this airport
        procs = lib.get(apt, [])
        lib_alts = sum(1 for p in procs for L in p["legs"] if L.get("alt") is not None)
        lib_spds = sum(1 for p in procs for L in p["legs"] if L.get("spd"))
        n_app = sum(1 for _ in ap.iter("Approach"))
        if n_app != len(procs): bad.append(f"{n_app} approaches in XML, {len(procs)} in library")
        if xml_alts != lib_alts: bad.append(f"altitudes: XML {xml_alts}, library {lib_alts}")
        if xml_spds != lib_spds: bad.append(f"speed limits: XML {xml_spds}, library {lib_spds}")
        problems += len(bad)
        print(f"{apt}: " + ("OK" if not bad else "; ".join(bad[:6]) + (f" (+{len(bad) - 6} more)" if len(bad) > 6 else "")))
print(f"{n_legs} legs checked, {problems} problems")
