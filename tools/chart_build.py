"""Build JSON for procedures that only exist on a chart, from a short text spec (one file can hold several procedures).
Usage: python tools/chart_build.py specs/kbur.txt build/build_kbur.json

Spec:
  PROC KBUR R15-V "RNAV Visual 15" va=3.25 tch=52      procedure; va = descent angle to the runway, tch = crossing height
  T TWACK                                              transition (legs follow)
  F                                                    final approach (legs follow)
  TWACK IF 5000+ max210                                leg: FIX PT [course] [distance] [altitude] [flags]
  AZKBN TF 126 2.2 4100+                               3 digits = magnetic course, a decimal = distance (NM)
  SQIRL RF R 3.8 400                                   RF: turn L/R then arc length; centre solved from the fixes
                                                       (in=NNN / out=NNN: course into / out of the arc, if not the
                                                       legs either side)
  A course read off the drawing (not printed) is marked with ? (312?) and an RF that depends on one with "soft":
  both count for little in the fit. Altitudes: 5000+ at or above, 5000- at or below, 5000 at, 6000/3500 between. Flags: FAF, max210 / at180 (speed), fo (fly-over).
  The final ends at the runway (RWxx TF crs dist, altitude = threshold + tch). An "M" segment after it holds a charted
  missed approach (legs continue from the runway: RF R 4.1 in=151, TF, HM L 067 8.0 ...); without one a VM on runway
  heading is added (RNAV Visual charts have no missed approach procedure).
Fix positions: Navigraph (terminal, enroute, VOR) -> FAA NASR -> placed from the chart course/distance (from the previous
or next known fix). Every course/distance is checked against the fix positions; misfits and placed fixes are flagged.
"""
import sys, json, math, re, sqlite3, shlex

spec, out = sys.argv[1:3]
c = sqlite3.connect("data/e_dfd_PMDG.s3db"); c.row_factory = sqlite3.Row
nasr = json.load(open("data/nasr.json"))


def parse(text):
    procs, cur, seg = [], None, None
    for line in text.splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        w = shlex.split(line)
        if w[0] == "PROC":
            cur = dict(airport=w[1], ident=w[2], name=w[3], opts=dict(x.split("=") for x in w[4:]), segs=[]); procs.append(cur)
        elif w[0] in ("T", "F", "M"):
            seg = dict(trans=w[1] if w[0] == "T" else None, missed=w[0] == "M", legs=[]); cur["segs"].append(seg)
        else:
            L = dict(fix=w[0], pt=w[1], crs=None, dist=None, alt=None, alt2=None, altd=None, spd=None, faf=False, fo=False, turn=None, soft=False)
            for t in w[2:]:
                if t in ("L", "R") and L["pt"] in ("RF", "HM", "HF"): L["turn"] = t
                elif t == "FAF": L["faf"] = True
                elif t == "fo": L["fo"] = True
                elif t.startswith(("in=", "out=")): L["cin" if t[0] == "i" else "cout"] = int(t.split("=")[1])
                elif t.startswith("max"): L["spd"], L["spdd"] = int(t[3:]), "-"
                elif t.startswith("at") and t[2:].isdigit(): L["spd"], L["spdd"] = int(t[2:]), "@"
                elif "/" in t: a, b = t.split("/"); L["alt"], L["alt2"], L["altd"] = int(a), int(b), "B"
                elif re.fullmatch(r"\d+\.\d+", t): L["dist"] = float(t)
                elif re.fullmatch(r"\d{3}\??", t) and int(t[:3]) <= 360: L["crs"], L["soft"] = int(t[:3]), L["soft"] or t.endswith("?")
                elif t == "soft": L["soft"] = True
                elif re.fullmatch(r"\d+[+-]?", t): L["alt"], L["altd"] = int(t.rstrip("+-")), (t[-1] if t[-1] in "+-" else None)
                else: sys.exit(f"{w[0]}: can't read '{t}'")
            seg["legs"].append(L)
    return procs


def known(f, apt, ref):
    r = c.execute("select waypoint_latitude la,waypoint_longitude lo,id from tbl_terminal_waypoints where waypoint_identifier=? and region_code=?"
                  " and coalesce(waypoint_name,'') not like '%(CUSTOM)'", (f, apt)).fetchone()
    if r: return dict(lat=r["la"], lon=r["lo"], add=False, ref=f"tbl_terminal_waypoints|{r['id']}", src="Navigraph")
    best = None
    for q, t in [("select waypoint_latitude la,waypoint_longitude lo,id from tbl_enroute_waypoints where waypoint_identifier=?", "tbl_enroute_waypoints"),
                 ("select vor_latitude la,vor_longitude lo,id from tbl_vhfnavaids where vor_identifier=?", "tbl_vhfnavaids")]:
        for r in c.execute(q, (f,)):
            d = dist((r["la"], r["lo"]), ref)
            if d < 60 and (best is None or d < best[0]): best = (d, dict(lat=r["la"], lon=r["lo"], add=False, ref=f"{t}|{r['id']}", src="Navigraph"))
    for x in nasr.get(f, []):
        d = dist((x["lat"], x["lon"]), ref)
        if best is None and d < 60: best = (d, dict(lat=x["lat"], lon=x["lon"], add=True, src="NASR"))
    return best[1] if best else None


def dist(p, q):
    return math.hypot((p[0] - q[0]) * 60, (p[1] - q[1]) * 60 * math.cos(math.radians(q[0])))


def rf_courses(P, s, i, need_out=True):
    """Course into and out of the RF at s["legs"][i]: in = the leg before (or in=NNN), out = the next leg after the arc's
    end fix, in this segment or (end of a transition) in the final approach (or out=NNN)."""
    L = s["legs"][i]
    prev = s["legs"][i - 1] if i > 1 else {}
    cin = L.get("cin") or prev.get("crs") or prev.get("tan")   # tan: end course of an RF just before
    cout = L.get("cout")
    if cout is None:
        nxt = s["legs"][i + 1:i + 2] or [g for t in P["segs"] if t["trans"] is None for j, g in enumerate(t["legs"])
                                         if j and t["legs"][j - 1]["fix"] == L["fix"]][:1]
        cout = nxt[0]["crs"] if nxt else None
    if cin is None or (cout is None and need_out): sys.exit(f"RF to {L['fix']}: give in=NNN / out=NNN")
    return cin, cout


def build(P, placed, collect=False):
    apt = P["airport"]; o = P["opts"]
    rwy = next(L["fix"] for s in P["segs"] for L in s["legs"] if L["fix"].startswith("RW"))
    rw = c.execute("select * from tbl_runways where airport_identifier=? and runway_identifier=?", (apt, rwy)).fetchone()
    mv = round(((rw["runway_true_bearing"] - rw["runway_magnetic_bearing"] + 180) % 360) - 180, 1)
    ref = (rw["runway_latitude"], rw["runway_longitude"]); CL = math.cos(math.radians(ref[0]))
    xy = lambda v: ((v["lon"] - ref[1]) * 60 * CL, (v["lat"] - ref[0]) * 60)
    ll = lambda p: dict(lat=ref[0] + p[1] / 60, lon=ref[1] + p[0] / 60 / CL)
    mag = lambda p, q: (math.degrees(math.atan2(q[0] - p[0], q[1] - p[1])) - mv) % 360
    fixes = {rwy: dict(lat=ref[0], lon=ref[1], add=False, ref=f"tbl_runways|{rw['id']}", src="Navigraph")}
    for s in P["segs"]:
        for L in s["legs"]:
            if L["fix"] not in fixes and (v := placed.get(L["fix"]) or known(L["fix"], apt, ref)): fixes[L["fix"]] = v
    # Unknown fixes: least-squares fit to every printed leg. A TF gives course + distance; an RF gives its chord, which
    # follows from the course into the arc, the course out of it (tangent) and the arc length.
    def vec(crs, d):
        a = math.radians(crs + mv); return d * math.sin(a), d * math.cos(a)
    edges = []
    for s in P["segs"]:
        for i, L in enumerate(s["legs"]):
            if not i or L["dist"] is None: continue
            a = s["legs"][i - 1]["fix"]
            if L["pt"] == "TF" and L["crs"] is not None:
                edges.append((a, L["fix"], *vec(L["crs"], L["dist"]), f"TF {L['crs']:03d} {L['dist']}", 0.1 if L["soft"] else 1))
            elif L["pt"] == "RF" and not (a in fixes and L["fix"] in fixes):
                cin, cout = rf_courses(P, s, i)
                th = ((cout - cin) % 360 if L["turn"] == "R" else (cin - cout) % 360)
                R = L["dist"] / math.radians(th); ch = 2 * R * math.sin(math.radians(th) / 2)
                mid = cin + (th / 2 if L["turn"] == "R" else -th / 2)
                edges.append((a, L["fix"], *vec(mid, ch), f"RF {cin:03.0f}->{cout:03.0f} {L['dist']}", 0.1 if L["soft"] else 1))
    if collect:
        return edges, fixes, xy, ll
    unk = sorted({f for e in edges for f in e[:2] if f not in fixes})
    if unk:
        import numpy as np
        ix = {f: k for k, f in enumerate(unk)}; A, b = [], []
        for a, q, dx, dy, _, w in edges:
            if a not in ix and q not in ix: continue
            for comp, dv in ((0, dx), (1, dy)):
                row = np.zeros(2 * len(unk)); rhs = dv
                if q in ix: row[2 * ix[q] + comp] += 1
                else: rhs -= xy(fixes[q])[comp]
                if a in ix: row[2 * ix[a] + comp] -= 1
                else: rhs += xy(fixes[a])[comp]
                A.append(row); b.append(rhs)
        sol, *_ = np.linalg.lstsq(np.array(A), np.array(b), rcond=None)
        if np.linalg.matrix_rank(np.array(A)) < 2 * len(unk): sys.exit(f"{apt} {P['ident']}: not enough legs to place {unk}")
        for f, k in ix.items():
            fixes[f] = dict(**ll((sol[2 * k], sol[2 * k + 1])), add=True, src="placed from chart")
        for a, q, dx, dy, lab, w in edges:
            if a in ix or q in ix:
                p, r = xy(fixes[a]), xy(fixes[q]); err = math.hypot(r[0] - p[0] - dx, r[1] - p[1] - dy)
                if err > 0.1: print(f"  fit {a}->{q} ({lab}): off by {err:.2f} NM   <-- CHECK")
    miss = [L["fix"] for s in P["segs"] for L in s["legs"] if L["fix"] not in fixes]
    if miss: sys.exit(f"{apt} {P['ident']}: no position for {miss}")
    thr = rw["landing_threshold_elevation"]; tch = int(o.get("tch", rw["threshold_crossing_height"] or 50))
    va = float(o["va"]) if "va" in o else None
    legs, notes = [], []
    last = 0   # seq of the last final-approach leg: a missed approach ("M" segment) carries on from it
    for s in P["segs"]:
        rt = "A" if s["trans"] else "R"; mis = s.get("missed")
        for i, L in enumerate(s["legs"]):
            f = L["fix"]; prv = s["legs"][i - 1]["fix"] if i else (rwy if mis else None)
            desc = "E" if mis else "E  A" if rt == "A" and i == 0 else "E  I" if i == 0 else "E  F" if L["faf"] else "E"
            if mis and L["pt"] in ("HM", "HF"): desc = "EE H"
            g = dict(route_type=rt, trans=s["trans"], seq=last + (i + 1) * 10 if mis else (i + 1) * 10, fix=f, pt=L["pt"], desc=desc, turn=L["turn"], crs=L["crs"],
                     dist=L["dist"], dt=None, altd=L["altd"], alt=L["alt"], alt2=L["alt2"], va=None, radius=None, center=None,
                     spd=L["spd"], spdd=L.get("spdd"))
            if L["fo"]: g["desc"] = g["desc"][0] + "Y" + g["desc"][2:]
            if f == rwy:
                g.update(desc="GY M", alt=thr + tch, altd=None, va=-va if va else None)
            if prv and L["pt"] == "TF":
                p, q = xy(fixes[prv]), xy(fixes[f]); cc, dd = mag(p, q), math.dist(p, q)
                bad = (L["crs"] is not None and abs((cc - L["crs"] + 180) % 360 - 180) > 2) or (L["dist"] and abs(dd - L["dist"]) > 0.15)
                notes.append(f"  {prv:>5}->{f:<5} {cc:5.1f} {dd:4.2f}  chart {L['crs']} {L['dist']}" + ("   <-- CHECK" if bad else ""))
                if g["crs"] is None: g["crs"] = round(cc)
                if g["dist"] is None: g["dist"] = round(dd, 1)
            if L["pt"] == "RF":
                s0, e = xy(fixes[prv]), xy(fixes[f])
                t = math.radians(rf_courses(P, s, i, False)[0] + mv); n = (math.cos(t), -math.sin(t)) if L["turn"] == "R" else (-math.cos(t), math.sin(t))
                d = (e[0] - s0[0], e[1] - s0[1]); R = (d[0] ** 2 + d[1] ** 2) / (2 * (d[0] * n[0] + d[1] * n[1]))
                C = (s0[0] + R * n[0], s0[1] + R * n[1])
                a0, a1 = math.atan2(s0[1] - C[1], s0[0] - C[0]), math.atan2(e[1] - C[1], e[0] - C[0])
                arc = R * ((a0 - a1) % (2 * math.pi) if L["turn"] == "R" else (a1 - a0) % (2 * math.pi))
                tan = (math.degrees(math.atan2(e[0] - C[0], e[1] - C[1])) + (90 if L["turn"] == "R" else -90) - mv) % 360
                cn = "CF" + f[:3] if "CF" + f[:3] not in fixes else "CF" + f[1:4]
                fixes[cn] = dict(**ll(C), add=True, src="RF centre")
                g.update(radius=round(R, 3), center=cn, crs=round(tan, 1), dist=round(arc, 1)); L["tan"] = tan
                notes.append(f"  RF {prv}->{f}: R {R:.2f} arc {arc:.2f} (chart {L['dist']}) end tangent {tan:.1f}"
                             + ("   <-- CHECK" if L["dist"] and abs(arc - L["dist"]) > 0.2 else ""))
            g["dt"] = "D" if g["dist"] is not None else None
            legs.append(g)
        if rt == "R" and not mis:
            last = legs[-1]["seq"]
    hdg = round(rw["runway_magnetic_bearing"])
    if not any(s.get("missed") for s in P["segs"]):   # no missed approach on the chart: runway heading, then vectors
      legs.append(dict(route_type="R", trans=None, seq=legs[-1]["seq"] + 10, fix=None, pt="VM", desc=None, turn=None, crs=hdg, dist=None,
                     dt=None, altd="+", alt=int(math.ceil((thr + 1500) / 100) * 100), alt2=None, va=None, radius=None, center=None,
                     spd=None, spdd=None))
    for f, v in fixes.items():
        if v["src"] != "Navigraph": notes.append(f"  {f}: {v['src']}")
    return dict(airport=apt, ident=P["ident"], name=P["name"], legs=legs, fixes=fixes, magvar=mv), notes


def solve(procs):
    """One least-squares fit per airport over every procedure's legs, so a fix shared by several charts gets one position."""
    import numpy as np
    known_xy, edges, frame = {}, [], None
    for P in procs:
        e, fx, xy, ll = build(P, {}, collect=True)
        frame = frame or (xy, ll)
        edges += e
        for f, v in fx.items(): known_xy.setdefault(f, frame[0](v))
    unk = sorted({f for e in edges for f in e[:2] if f not in known_xy})
    if not unk: return {}
    ix = {f: k for k, f in enumerate(unk)}; A, b, used = [], [], []
    for a, q, dx, dy, lab, w in edges:
        if a not in ix and q not in ix: continue
        used.append((a, q, dx, dy, lab + (" estimated" if w < 1 else "")))
        for comp, dv in ((0, dx), (1, dy)):
            row = np.zeros(2 * len(unk)); rhs = dv
            if q in ix: row[2 * ix[q] + comp] += 1
            else: rhs -= known_xy[q][comp]
            if a in ix: row[2 * ix[a] + comp] -= 1
            else: rhs += known_xy[a][comp]
            A.append(row * w); b.append(rhs * w)
    A = np.array(A)
    if np.linalg.matrix_rank(A) < 2 * len(unk): sys.exit(f"not enough legs to place {unk}")
    sol, *_ = np.linalg.lstsq(A, np.array(b), rcond=None)
    pos = dict(known_xy, **{f: (sol[2 * k], sol[2 * k + 1]) for f, k in ix.items()})
    seen = set()
    for a, q, dx, dy, lab in used:
        err = math.hypot(pos[q][0] - pos[a][0] - dx, pos[q][1] - pos[a][1] - dy)
        if err > 0.1 and (a, q, lab) not in seen: print(f"  fit {a}->{q} ({lab}): off by {err:.2f} NM   <-- CHECK"); seen.add((a, q, lab))
    return {f: dict(**frame[1](pos[f]), add=True, src="placed from chart") for f in unk}


res = {}
procs = parse(open(spec).read())
placed = {}
for apt in dict.fromkeys(P["airport"] for P in procs):
    placed[apt] = solve([P for P in procs if P["airport"] == apt])
for P in procs:
    b, notes = build(P, placed[P["airport"]])
    res[f"{P['airport']} {P['ident']}"] = b
    print(f"{P['airport']} {P['ident']} ({P['name']}): {len(b['legs'])} legs, magvar {b['magvar']}"); print("\n".join(notes))
json.dump(res, open(out, "w"), indent=1)
print(f"-> {out}")
