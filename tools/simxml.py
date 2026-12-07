"""Build-JSON -> MSFS 2024 SDK navdata XML (one file per airport).
Usage: python tools/simxml.py build/build_x.json sim_navdata/kxxx_custom.xml
Compiler rules learned the hard way (bglcomp accepts these, the schema alone does not tell you):
  * Approach fixType may NOT be RUNWAY -> reference the FAF instead.
  * Never write altitudeDescriptor=" "; omit it for an "at" altitude.
  * Every TF leg needs magneticCourse + distance (computed here if missing).
  * DF legs need flyOver.
"""
import sys, json, math, sqlite3
spec = json.load(open(sys.argv[1])); out = sys.argv[2]
c = sqlite3.connect("data/e_dfd_PMDG.s3db")
X = ['<?xml version="1.0" encoding="utf-8"?>', '<!-- Personal sim use only. -->',
     '<FSData version="9.0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="bglcomp.xsd">']
airport_open = None
for key, p in spec.items():
    apt, F, MV = p["airport"], p["fixes"], p["magvar"]
    la, lo, el = c.execute("select airport_ref_latitude,airport_ref_longitude,elevation from tbl_airports where airport_identifier=?", (apt,)).fetchone()
    def ftype(f):
        if f.startswith("RW"): return "RUNWAY"
        v = F.get(f)
        if not v or v["add"]: return "TERMINAL_WAYPOINT"
        return {"tbl_vhfnavaids": "VOR", "tbl_enroute_waypoints": "WAYPOINT", "tbl_terminal_waypoints": "TERMINAL_WAYPOINT", "tbl_runways": "RUNWAY"}[v["ref"].split("|")[0]]
    def cd(a, b):
        A, B = (F[a]["lat"], F[a]["lon"]), (F[b]["lat"], F[b]["lon"]); p1, p2 = map(math.radians, (A[0], B[0])); dl = math.radians(B[1] - A[1])
        brg = math.degrees(math.atan2(math.sin(dl) * math.cos(p2), math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)))
        return (brg - MV) % 360, 2 * 3440.065 * math.asin(math.sqrt(math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))
    def leg(L, prev, missed):
        a = {"type": L["pt"]}
        if L["pt"] == "DF": a["flyOver"] = "FALSE"
        if L["fix"]: a.update(fixType=ftype(L["fix"]), fixRegion="K2", fixIdent=L["fix"])
        if L["turn"] in ("L", "R"): a["turnDirection"] = L["turn"]
        crs, dist = L["crs"], L["dist"]
        if L["pt"] == "TF" and (crs is None or dist is None) and prev: crs, dist = cd(prev, L["fix"])
        if crs is not None: a["magneticCourse"] = f"{crs:.1f}"
        if dist is not None:
            if L.get("dt") == "T": a["time"] = f"{dist:.1f}"
            else: a["distance"] = f"{dist:.1f}N"
        if L["pt"] == "RF": a.update(arcCenterFixType="TERMINAL_WAYPOINT", arcCenterFixRegion="K2", arcCenterFixIdent=L["center"], arcRadius=f'{L["radius"]:.3f}N')
        if L["alt"] is not None:
            if L["altd"] in ("+", "-"): a["altitudeDescriptor"] = L["altd"]
            a["altitude1"] = f'{L["alt"]}F'
        if L.get("spd"): a.update(speedLimit=str(L["spd"]), speedLimitDescriptor=L.get("spdd") or "-")
        if L["va"] is not None: a["verticalAngle"] = f'{L["va"]:.2f}'
        d = (L["desc"] or "").ljust(4)
        if d[3] == "A": a["isIAF"] = "TRUE"
        if d[3] in "BI": a["isIF"] = "TRUE"
        if d[3] == "F": a["isFAF"] = "TRUE"
        if d[3] == "M" and L["fix"] and L["fix"].startswith("RW"): a["isMAP"] = "TRUE"
        a["requiredNavigationPerformance"] = "1.0N" if (L["route_type"] == "A" or missed) else "0.3N"
        return "<Leg " + " ".join(f'{k}="{v}"' for k, v in a.items()) + "/>"
    if airport_open != apt:
        if airport_open: X.append("  </Airport>")
        X.append(f'  <Airport ident="{apt}" regionCode="K2" lat="{la}" lon="{lo}" alt="{el}F">'); airport_open = apt
    for f, v in F.items():
        if v["add"]: X.append(f'    <Waypoint waypointType="NAMED" waypointRegion="K2" waypointIdent="{f}" lat="{v["lat"]:.8f}" lon="{v["lon"]:.8f}"/>')
    legs = p["legs"]; fin = [L for L in legs if L["route_type"] == "R"]
    ri = next(i for i, L in enumerate(fin) if L["fix"] and L["fix"].startswith("RW"))
    faf = next((L for L in fin[:ri] if L["desc"] and L["desc"].ljust(4)[3] == "F"), fin[0])
    ident = p["ident"]; rwy = fin[ri]["fix"][2:]; num = rwy[:2].lstrip("0"); side = rwy[2:]
    suffix = ident[4] if len(ident) > 4 else ""
    desig = {"L": "LEFT", "R": "RIGHT", "C": "CENTER"}.get(side, "NONE")
    miss_alt = max([L["alt"] or 0 for L in fin[ri + 1:]] or [0]) or 3000
    X.append(f'    <Approach type="RNAV" runway="{num}" designator="{desig}"' + (f' suffix="{suffix}"' if suffix and suffix != "-" else "") +
             f' gpsOverlay="FALSE" fixType="TERMINAL_WAYPOINT" fixRegion="K2" fixIdent="{faf["fix"]}" altitude="{faf["alt"] or 0}F"'
             f' heading="{round(fin[ri]["crs"] or 0)}" missedAltitude="{miss_alt}F" lnav="TRUE">')
    def block(tag, ls, missed=False, ind="      "):
        o = [f"{ind}<{tag}>"]; prev = None
        for L in ls:
            o.append(ind + "  " + leg(L, prev, missed))
            if L["fix"]: prev = L["fix"]
        return o + [f"{ind}</{tag}>"]
    X += block("ApproachLegs", fin[:ri + 1]); X += block("MissedApproachLegs", fin[ri + 1:], True)
    trans = {}
    for L in legs:
        if L["route_type"] == "A": trans.setdefault(L["trans"], []).append(L)
    for tn, tl in trans.items():
        X.append(f'      <Transition transitionType="FULL" fixType="{ftype(tn)}" fixRegion="K2" fixIdent="{tn}" altitude="{next((L["alt"] for L in tl if L["alt"]), 0)}F" name="{tn}">')
        X += block("TransitionLegs", tl, ind="        "); X.append("      </Transition>")
    X.append("    </Approach>")
X += ["  </Airport>", "</FSData>"]
open(out, "w").write("\n".join(X) + "\n"); print("wrote", out)
