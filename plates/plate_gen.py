"""ApproachManager plates for any approach: a library entry or a procedure straight from the nav database.
Same layout as the hand-made plates (plate_ksun13h.py / plate_hcr.py): header, comms, briefing strip, missed approach
and notes, plan view on DEM terrain, profile, descent table, minimums.

    python plates/plate_gen.py --library                 every library entry without a hand-made plate
    python plates/plate_gen.py --library KTEX_R27-M ...   these library entries
    python plates/plate_gen.py --db KASE L15 KEGE I25 ... these nav-database procedures (airport ident pairs)
    options: --out DIR (default out/plates)   --force (also replace hand-made library plates)

Library plates are copied to library/<entry>/plate.pdf, nav-database ones to library/charts/<APT>_<IDENT>.pdf, where
the Approach Manager app opens and saves them. Airport data (comms, MSA, runways, localizers) comes from
data/e_dfd_PMDG.s3db, city/state from data/faa_airports.json (FAA d-TPP index), terrain from tools/terrain.py.

Minimums are ApproachManager ESTIMATES from terrain (no minimums exist in nav data): straight-in MDA = highest terrain
in the final approach corridor + 250 ft + 50 ft (unknown obstacles), DA = highest terrain within 2 NM of the threshold
+ 200 ft, never below HAT 250 / 200 ft; circling = highest terrain within 1.7 NM of the runways + 350 ft, at least
450 ft above the airport. Visibility from the height above touchdown.
"""
import argparse, json, math, pathlib, re, shutil, sqlite3, sys
import numpy as np
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle, Circle
from matplotlib.colors import ListedColormap, BoundaryNorm
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools")); sys.path.insert(0, str(ROOT))
from terrain import plan_terrain, sample
import approach_manager as am

DB = sqlite3.connect(ROOT / "data" / "e_dfd_PMDG.s3db"); DB.row_factory = sqlite3.Row
AIRAC = DB.execute("select current_airac from tbl_header").fetchone()[0]
FAA = json.loads((ROOT / "data" / "faa_airports.json").read_text()) if (ROOT / "data" / "faa_airports.json").exists() else {}
TCOL = ["#ffffff", "#efe2bf", "#e9c39c", "#e7a57c", "#dc8e66", "#d3ddf7"]
W, H = 5.5, 8.5
COURSE_ONLY = {"CA", "VA", "FA", "VI", "CI", "VM", "FM", "VR", "CR", "CD", "VD", "FC", "FD", "PI"}
GREY = "#555"


# ---------------------------------------------------------------- procedure sources
def from_db(apt, ident):
    rows = DB.execute("select * from tbl_iaps where airport_identifier=? and procedure_identifier=? order by "
                      "case when route_type='A' then 0 else 1 end, transition_identifier, seqno", (apt, ident)).fetchall()
    if not rows:
        raise SystemExit(f"{apt} {ident}: not in the nav database")
    fixes, legs = {}, []
    for r in rows:
        if r["waypoint_identifier"]:
            fixes[r["waypoint_identifier"]] = dict(lat=r["waypoint_latitude"], lon=r["waypoint_longitude"])
        if r["center_waypoint"]:
            fixes[r["center_waypoint"]] = dict(lat=r["center_waypoint_latitude"], lon=r["center_waypoint_longitude"])
        legs.append(dict(route_type="A" if r["route_type"] == "A" else "Z" if r["route_type"] == "Z" else "R",
                         trans=r["transition_identifier"], seq=r["seqno"], fix=r["waypoint_identifier"], pt=r["path_termination"],
                         desc=r["waypoint_description_code"], turn=r["turn_direction"], crs=r["magnetic_course"],
                         dist=r["route_distance_holding_distance_time"], dt=r["distance_time"], altd=r["altitude_description"],
                         alt=r["altitude1"], alt2=r["altitude2"], va=r["vertical_angle"], center=r["center_waypoint"],
                         spd=r["speed_limit"], spdd=r["speed_limit_description"], rnp=r["rnp"],
                         navaid=(r["recommanded_navaid_latitude"], r["recommanded_navaid_longitude"]) if r["recommanded_navaid"] else None))
    cj = am.LIB / "charts" / f"{apt}_{ident}.json"
    return dict(airport=apt, ident=ident, legs=legs, fixes=fixes, magvar=None, name=am.proc_name(ident), special=True,
                chart=json.loads(cj.read_text()) if cj.exists() else {})


def from_library(folder):
    spec = json.loads((folder / "procedure.json").read_text())
    meta = json.loads((folder / "meta.json").read_text()) if (folder / "meta.json").exists() else {}
    p = dict(next(iter(spec.values())))
    p.update(name=meta.get("name") or am.proc_name(p["ident"]), special=False,
             chart=json.loads((folder / "chart.json").read_text()) if (folder / "chart.json").exists() else {})
    return p


# ---------------------------------------------------------------- geometry
class Frame:
    def __init__(self, lat0, lon0, mv):
        self.lat0, self.lon0, self.mv, self.cl = lat0, lon0, mv, math.cos(math.radians(lat0))
    def xy(self, la, lo): return ((lo - self.lon0) * 60 * self.cl, (la - self.lat0) * 60)
    def ll(self, x, y): return (self.lat0 + y / 60, self.lon0 + x / (60 * self.cl))
    def along(self, p, mag, d):
        a = math.radians(mag + self.mv); return (p[0] + d * math.sin(a), p[1] + d * math.cos(a))
    def mag(self, a, b): return (math.degrees(math.atan2(b[0] - a[0], b[1] - a[1])) - self.mv) % 360


def arc_pts(c, s, e, turn, n=40):
    r = math.dist(c, s); a0 = math.atan2(s[1] - c[1], s[0] - c[0]); a1 = math.atan2(e[1] - c[1], e[0] - c[0])
    sw = (a1 - a0) % (2 * math.pi) if turn == "L" else -((a0 - a1) % (2 * math.pi))
    if abs(sw) < 1e-6: sw = 2 * math.pi if turn == "L" else -2 * math.pi
    r1 = math.dist(c, e)
    return [(c[0] + (r + (r1 - r) * i / n) * math.cos(a0 + sw * i / n), c[1] + (r + (r1 - r) * i / n) * math.sin(a0 + sw * i / n)) for i in range(n + 1)]


def hold_pts(F, fr, inbound, turn, length):
    t = math.radians(inbound + fr.mv); u = (math.sin(t), math.cos(t)); side = 1 if turn != "L" else -1
    n = (u[1] * side, -u[0] * side); r = 0.75
    b = (F[0] + 2 * r * n[0], F[1] + 2 * r * n[1]); c1 = (F[0] + r * n[0], F[1] + r * n[1])
    b2 = (b[0] - length * u[0], b[1] - length * u[1]); a2 = (F[0] - length * u[0], F[1] - length * u[1])
    c2 = (c1[0] - length * u[0], c1[1] - length * u[1]); d = "R" if side == 1 else "L"
    return arc_pts(c1, F, b, d, 20) + arc_pts(c2, b2, a2, d, 20) + [F]


def plen(pts): return sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def build_paths(p, fr, elev):
    """segments dict(pts, leg, kind) with kind transition / final (FAF to MAP) / missed"""
    F = {k: fr.xy(v["lat"], v["lon"]) for k, v in p["fixes"].items()}
    routes = {}
    for L in p["legs"]:
        if L["route_type"] != "Z":
            routes.setdefault((L["route_type"], L["trans"] if L["route_type"] == "A" else None), []).append(L)
    final = sorted([L for k, v in routes.items() if k[0] != "A" for L in v], key=lambda L: L["seq"])
    code = lambda L: (L["desc"] or "    ").ljust(4)[3]
    map_i = next((i for i, L in enumerate(final) if (L["fix"] or "").startswith("RW") or code(L) == "M"), len(final) - 1)
    faf_i = next((i for i, L in enumerate(final[:map_i]) if code(L) == "F"), 0)
    segs = []
    for (rt, _), legs in routes.items():
        cur = None
        for L in sorted(legs, key=lambda L: L["seq"]):
            k = final.index(L) if rt != "A" else -1
            kind = "transition" if rt == "A" or k <= faf_i else "final" if k <= map_i else "missed"
            fx = F.get(L["fix"]) if L["fix"] else None; pt = L["pt"]
            if pt == "IF" or (cur is None and fx and pt not in COURSE_ONLY):
                cur = fx; continue
            if cur is None: continue
            if pt == "RF" and L.get("center") in F and fx:
                pts = arc_pts(F[L["center"]], cur, fx, L["turn"] or "L")
            elif pt == "AF" and L.get("navaid") and fx:
                pts = arc_pts(fr.xy(*L["navaid"]), cur, fx, L["turn"] or "L")
            elif pt in ("HM", "HF", "HA") and fx:
                ln = (L["dist"] or 4) if L.get("dt") != "T" else (L["dist"] or 1) * 3.3
                if math.dist(cur, fx) > 0.05: segs.append(dict(pts=[cur, fx], leg=L, kind=kind))
                segs.append(dict(pts=hold_pts(fx, fr, L["crs"] or 0, L["turn"] or "R", ln), leg=L, kind=kind, hold=True))
                cur = fx; continue
            elif pt in COURSE_ONLY and L["crs"] is not None:
                if pt in ("FA", "FC", "FD", "FM", "PI") and fx: cur = fx
                d = L["dist"] if pt in ("FC", "FD") and L["dist"] else \
                    max(1.0, min(4.0, ((L["alt"] or elev + 1000) - elev) / 350)) if pt in ("CA", "VA", "FA") else 2.5
                end = fr.along(cur, L["crs"], d)
                segs.append(dict(pts=[cur, end], leg=L, kind=kind, open=pt in ("VM", "FM", "VI", "CI", "VR", "CR"))); cur = end; continue
            elif fx:
                pts = [cur, fx]
            else:
                continue
            segs.append(dict(pts=pts, leg=L, kind=kind)); cur = pts[-1]
    return F, segs, final, map_i, faf_i


# ---------------------------------------------------------------- text helpers
def alt_text(L, short=False):
    a, a2, d = L.get("alt"), L.get("alt2"), (L.get("altd") or "").strip()
    if not a: return None
    if d == "+": return f"{a}'" if short else f"At or above {a}'"
    if d == "-": return f"At or below {a}'"
    if d == "B" and a2: return f"{a2}'-{a}'"
    return f"{a}'"


def missed_text(legs):
    parts = []
    for L in legs:
        pt, crs, alt = L["pt"], L["crs"], L.get("alt")
        at = f" to {alt}'" if alt else ""
        turn = {"L": "LEFT turn ", "R": "RIGHT turn "}.get(L.get("turn") or "", "")
        if pt in ("CA", "VA", "FA"): s = f"climb on {crs:03.0f}°{at}"
        elif pt in ("VM", "FM"): s = f"fly {crs:03.0f}° for vectors"
        elif pt in ("VI", "CI"): s = f"{turn}to intercept {crs:03.0f}°"
        elif pt == "DF": s = f"{turn}direct {L['fix']}{at}"
        elif pt in ("TF", "CF", "RF", "AF"): s = f"to {L['fix']}" + (f" ({alt_text(L)})" if alt else "")
        elif pt in ("HM", "HA", "HF"):
            parts.append(f"hold at {L['fix']} ({'LT' if L['turn'] == 'L' else 'RT'}, {L['crs']:03.0f}° inbound)"); break
        else: continue
        if not parts or parts[-1] != s: parts.append(s)
    s = ", then ".join(parts)
    return s[:1].upper() + s[1:] + "." if s else "Not in the navigation database - advise ATC."


def comms(apt):
    want = [("ATI", "ATIS"), ("ASO", "ASOS"), ("AWO", "AWOS"), ("APP", "Approach"), ("CTR", "Center"), ("TWR", "Tower"),
            ("CTA", "CTAF"), ("UNI", "UNICOM"), ("GND", "Ground"), ("CLD", "Clearance")]
    rows = DB.execute("select communication_type t, communication_frequency f, callsign c from tbl_airport_communication "
                      "where airport_identifier=? order by communication_frequency", (apt,)).fetchall()
    out, seen = [], set()
    for t, label in want:
        r = next((r for r in rows if r["t"] == t and r["f"] < 200), None)
        if r and not (t in ("ASO", "AWO") and {"ATI"} & seen) and t not in seen:
            out.append((f"{(r['c'] or '').upper()} {label}".strip() if t in ("APP", "CTR", "TWR") else label, f"{r['f']:g}")); seen.add(t)
    return out[:5]


def wrap(s, n):
    lines, cur = [], ""
    for w in s.split():
        if len(cur) + len(w) + 1 > n: lines.append(cur); cur = w
        else: cur = (cur + " " + w).strip()
    return lines + [cur]


# ---------------------------------------------------------------- label placement (keeps labels off the drawn track)
class Labels:
    def __init__(self, ax, k, track):
        self.ax, self.k, self.boxes = ax, k, []
        self.track = []
        for pts in track:   # dense samples along every drawn line
            for i in range(len(pts) - 1):
                n = max(1, int(math.dist(pts[i], pts[i + 1]) / (2 * k)))
                self.track += [(pts[i][0] + (pts[i + 1][0] - pts[i][0]) * j / n, pts[i][1] + (pts[i + 1][1] - pts[i][1]) * j / n) for j in range(n)]
        self.track = np.array(self.track) if self.track else np.zeros((0, 2))
    def size(self, text, fs, bold=False):
        lines = text.split("\n"); return max(len(l) for l in lines) * fs * (0.70 if bold else 0.60) * self.k, len(lines) * fs * 1.35 * self.k
    def cost(self, b):
        xl, yl = self.ax.get_xlim(), self.ax.get_ylim()
        c = sum(max(0, min(b[2], o[2]) - max(b[0], o[0])) * max(0, min(b[3], o[3]) - max(b[1], o[1])) for o in self.boxes) * 6 / (self.k ** 2)   # another label is as bad as the track
        if len(self.track):
            T = self.track; c += 40 * int(((T[:, 0] >= b[0]) & (T[:, 0] <= b[2]) & (T[:, 1] >= b[1]) & (T[:, 1] <= b[3])).sum())
        return c + 1e4 * (max(0, xl[0] - b[0]) + max(0, b[2] - xl[1]) + max(0, yl[0] - b[1]) + max(0, b[3] - yl[1])) / self.k
    def fix(self, x, y, name, sub=None, color="k"):
        """bold fix name with an optional boxed constraint under it, like the hand-made plates"""
        xl, yl = self.ax.get_xlim(), self.ax.get_ylim()
        if not (xl[0] < x < xl[1] and yl[0] < y < yl[1]): return
        wn, hn = self.size(name, 6.2, True); ws, hs = self.size(sub, 5.2) if sub else (0, 0)
        w, h = max(wn, ws + 3 * self.k), hn + (hs + 3 * self.k if sub else 0)
        best = None
        for gap in (5, 10, 18):
            for ang in range(0, 360, 30):
                a = math.radians(ang); g = gap * self.k
                cx = x + math.cos(a) * (g + w / 2); cy = y + math.sin(a) * (g + h / 2)
                b = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2); c = self.cost(b) + gap * 0.3
                if best is None or c < best[0]: best = (c, cx, cy, b)
        _, cx, cy, b = best; self.boxes.append(b)
        self.ax.text(cx, b[3] - hn / 2, name, fontsize=6.2, fontweight="bold", ha="center", va="center", color=color, zorder=9,
                     bbox=dict(boxstyle="square,pad=0.05", fc="white", ec="none", alpha=0.75))
        if sub:
            self.ax.text(cx, b[1] + hs / 2 + 1 * self.k, sub, fontsize=5.2, ha="center", va="center", color=color, zorder=9,
                         bbox=dict(boxstyle="square,pad=0.15", fc="white", ec=color, lw=0.5))
    def along(self, a, b, text, color="k"):
        """course/distance label beside a straight leg, rotated with it, on whichever side is free"""
        ang = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])); rot = ang - 180 if ang > 90 else ang + 180 if ang < -90 else ang
        w, h = self.size(text, 5.4, True); m = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        n = (-math.sin(math.radians(ang)), math.cos(math.radians(ang)))
        best = None
        for side in (1, -1):
            off = (h / 2 + 2.5 * self.k) * side; c_ = (m[0] + n[0] * off, m[1] + n[1] * off)
            ex, ey = abs(math.cos(math.radians(rot))) * w / 2 + abs(math.sin(math.radians(rot))) * h / 2, \
                abs(math.sin(math.radians(rot))) * w / 2 + abs(math.cos(math.radians(rot))) * h / 2
            bb = (c_[0] - ex, c_[1] - ey, c_[0] + ex, c_[1] + ey)
            c = sum(max(0, min(bb[2], o[2]) - max(bb[0], o[0])) * max(0, min(bb[3], o[3]) - max(bb[1], o[1])) for o in self.boxes)
            if best is None or c < best[0]: best = (c, c_, bb)
        _, c_, bb = best; self.boxes.append(bb)
        self.ax.text(*c_, text, fontsize=5.4, rotation=rot, ha="center", va="center", fontweight="bold", color=color, zorder=7,
                     rotation_mode="anchor", bbox=dict(boxstyle="square,pad=0.03", fc="white", ec="none", alpha=0.8))
    def block(self, b): self.boxes.append(b)


# ---------------------------------------------------------------- minimums (estimates from terrain)
def terrain_max(fr, pts, hw, hw_end=None):
    """highest DEM point (ft) within hw NM either side of a polyline; with hw_end the width tapers from hw at the
    first point to hw_end at the last (final approach areas narrow towards the runway)"""
    xs, ys = [], []; total = plen(pts); done = 0.0
    for i in range(len(pts) - 1):
        (x1, y1), (x2, y2) = pts[i], pts[i + 1]; L = math.dist(pts[i], pts[i + 1])
        if L < 1e-6: continue
        n = (-(y2 - y1) / L, (x2 - x1) / L)
        for s in np.linspace(0, 1, max(2, int(L / 0.03))):
            w = hw if hw_end is None else hw + (hw_end - hw) * (done + s * L) / max(total, 1e-6)
            for o in np.linspace(-w, w, max(3, int(2 * w / 0.04))):
                xs.append(x1 + (x2 - x1) * s + n[0] * o); ys.append(y1 + (y2 - y1) * s + n[1] * o)
        done += L
    if not xs: return None
    la, lo = fr.ll(np.array(xs), np.array(ys)); e, _ = sample(la, lo)
    return float(e.max()) * 3.28084


def vis(hat, precision):
    if precision and hat <= 250: return "RVR 24 or 1/2"
    for lim, v in ((300, "1"), (450, "1 1/4"), (600, "1 1/2"), (800, "2"), (1000, "2 1/2")):
        if hat <= lim: return v if not precision else ("RVR 50 or " + v if lim <= 300 else v)
    return "3"


def minimums(p, fr, segs, final, map_i, rw, rws, tdze, elev, fcrs_mag, va):
    up = lambda v, s: int(math.ceil(v / s) * s)
    t0 = p["ident"][0]; out = []
    fpts = [q for s in segs if s["kind"] == "final" for q in s["pts"]]
    straight = rw is not None and final[map_i]["fix"] == rw["runway_identifier"] or (rw is not None and fpts and
               abs(((fcrs_mag or 0) - rw["runway_magnetic_bearing"] + 180) % 360 - 180) <= 30)
    if fpts and straight:
        hw = 0.3 if t0 in "RHP" else 0.5 if t0 in "IJG" else 0.75 if t0 in "LBXU" else 1.0
        tf = terrain_max(fr, fpts, hw, min(hw, 0.3))
        mda = up(max(tdze + 250, tf + 300), 20)
        if t0 in "IJG" or (va and t0 in "RHP"):   # a VPA on a LOC/VOR is only a descent path, not a DA
            near, d = [fpts[-1]], 0.0   # last 2 NM of the final, back from the MAP
            for q in reversed(fpts[:-1]):
                step = math.dist(q, near[-1])
                if d + step >= 2.0:
                    f_ = (2.0 - d) / step if step else 0
                    near.append((near[-1][0] + (q[0] - near[-1][0]) * f_, near[-1][1] + (q[1] - near[-1][1]) * f_)); break
                near.append(q); d += step
            td = terrain_max(fr, near if len(near) > 1 else [near[0], (near[0][0] + 0.01, near[0][1])], 0.3)
            da = up(max(tdze + (200 if t0 in "IJG" else 250), td + 200), 10)
            out.append(("ILS" if t0 == "I" else "GLS" if t0 == "J" else "LNAV/VNAV", "DA(H)", da, da - tdze, vis(da - tdze, True)))
        if t0 not in "JG":
            label = "LOC (GS out)" if t0 == "I" else "LNAV" if t0 in "RHP" else p["name"].split()[0]
            out.append((label, "MDA(H)", mda, mda - tdze, vis(mda - tdze, False)))
    rpts = []
    for r in rws:
        th = fr.xy(r["runway_latitude"], r["runway_longitude"]); a = math.radians(r["runway_true_bearing"]); ln = r["runway_length"] / 6076
        rpts.append([th, (th[0] + ln * math.sin(a), th[1] + ln * math.cos(a))])
    tc = max(terrain_max(fr, r_, 1.7) for r_ in rpts) if rpts else elev
    cmda = up(max([elev + 450, tc + 350] + [m[2] for m in out if m[1] == "MDA(H)"]), 20)   # never below straight-in
    out.append(("CIRCLE-TO-LAND", "MDA(H)", cmda, cmda - elev, vis(cmda - elev, False)))
    return out, bool(fpts and straight)


# ---------------------------------------------------------------- NOT TO SCALE
def not_to_scale(segs, F, c, hx, hy, inner=0.86):
    """Jeppesen-style NOT TO SCALE: walking each transition outwards from where it joins the procedure (and the missed
    approach outwards from the MAP), a leg that would leave the plan view keeps its course but is drawn shorter; its
    label still prints the true distance (s["true_len"]). Everything beyond the first shortened leg goes in a dashed
    box. Edits segs/F in place, returns the boxes [x0, y0, x1, y1]."""
    X0, X1, Y0, Y1 = c[0] - hx * inner, c[0] + hx * inner, c[1] - hy * inner, c[1] + hy * inner
    inside = lambda q: X0 <= q[0] <= X1 and Y0 <= q[1] <= Y1
    minlen = 0.22 * min(hx, hy)
    key = lambda q: (round(q[0], 6), round(q[1], 6))
    def room(b, u):   # distance from b along unit vector u to the inner frame
        t = []
        for lo, hi, bi, ui in ((X0, X1, b[0], u[0]), (Y0, Y1, b[1], u[1])):
            if ui > 1e-9: t.append((hi - bi) / ui)
            elif ui < -1e-9: t.append((lo - bi) / ui)
        return max(0.0, min(t)) if t else 1e9
    def similar(pts, a, b, a2, b2):   # similarity transform taking a->a2, b->b2 (translation, scale, rotation)
        za, zb, za2, zb2 = complex(*a), complex(*b), complex(*a2), complex(*b2)
        if abs(zb - za) < 1e-9:
            return [(q[0] + a2[0] - a[0], q[1] + a2[1] - a[1]) for q in pts]
        m = (zb2 - za2) / (zb - za)
        return [((za2 + (complex(*q) - za) * m).real, (za2 + (complex(*q) - za) * m).imag) for q in pts]
    routes = {}
    for sg in segs:
        L = sg["leg"]
        k = ("A", L.get("trans")) if L["route_type"] == "A" else ("M",) if sg["kind"] == "missed" else ("F",)
        routes.setdefault(k, []).append(sg)
    placed = {}
    for sg in routes.get(("F",), []):   # the final approach is never moved
        for q in (sg["pts"][0], sg["pts"][-1]): placed[key(q)] = q
    boxes_pts = []
    def walk(chain, outward_end):
        """chain in flying order; outward_end 0 = walk from the end backwards (transitions), -1 = forwards (missed)."""
        order = list(reversed(chain)) if outward_end == 0 else chain
        beyond, sc = None, 1.0
        for n_i, sg in enumerate(order):
            pts = sg["pts"]
            if sg.get("hold"):   # a hold just follows its fix
                f = key(pts[0]); n = placed.get(f, pts[0])
                sg["pts"] = [(q[0] + n[0] - pts[0][0], q[1] + n[1] - pts[0][1]) for q in pts]
                if beyond is not None: beyond += sg["pts"]
                continue
            near, far = (pts[-1], pts[0]) if outward_end == 0 else (pts[0], pts[-1])
            near2 = placed.get(key(near), near)
            if key(far) in placed:
                far2 = placed[key(far)]
            else:
                v = (far[0] - near[0], far[1] - near[1]); ln = math.hypot(*v)
                if ln < 1e-9:
                    far2 = near2
                else:
                    u = (v[0] / ln, v[1] / ln); cand = (near2[0] + v[0], near2[1] + v[1])
                    rest = [o for o in order[n_i + 1:] if not o.get("hold")]
                    end = (order[-1]["pts"][0] if outward_end == 0 else order[-1]["pts"][-1]) if rest else far
                    end2 = (cand[0] + end[0] - far[0], cand[1] + end[1] - far[1])
                    # the rest of the chain would leave the frame and has no room left after this leg: start NTS here
                    cramped = rest and not inside(end2) and room(cand, u) < min(len(rest), 2) * minlen * 1.1
                    if inside(cand) and beyond is None and not cramped:
                        far2 = cand
                    else:
                        if beyond is None:   # one scale for this leg and everything beyond it, as on the real plates
                            total = ln + sum(o.get("true_len", 0) for o in order[n_i + 1:] if not o.get("hold"))
                            sc = max(0.05, min(1.0, room(near2, u) * 0.92 / total))
                        lim = min(ln, max(ln * sc, minlen), max(room(near2, u), 0.5 * minlen))
                        far2 = (near2[0] + u[0] * lim, near2[1] + u[1] * lim)
                        sg["nts"] = True
                        if beyond is None:
                            beyond = [far2]; placed[key(far)] = far2
                            sg["pts"] = similar(pts, near, far, near2, far2)
                            continue
                placed[key(far)] = far2
            sg["pts"] = similar(pts, near, far, near2, far2)
            if beyond is not None:
                sg["nts"] = True; beyond += [q for q in sg["pts"]]
        if beyond: boxes_pts.append(beyond)
    for k, chain in routes.items():
        if k[0] == "A": walk(chain, 0)
        elif k[0] == "M": walk(chain, -1)
    for f in F:
        F[f] = placed.get(key(F[f]), F[f])
    boxes, pad = [], 0.06 * min(hx, hy)
    for pts in boxes_pts:
        far = pts[1:] if len(pts) > 1 else pts   # the box starts at the first shortened fix
        xs, ys = [q[0] for q in far], [q[1] for q in far]
        b = [max(c[0] - hx, min(xs) - pad), max(c[1] - hy, min(ys) - pad), min(c[0] + hx, max(xs) + pad), min(c[1] + hy, max(ys) + pad)]
        # like the real plates: the box hangs on the frame - extend it to every edge it is near
        snap = 0.35
        if b[0] - (c[0] - hx) < snap * hx: b[0] = c[0] - hx
        if (c[0] + hx) - b[2] < snap * hx: b[2] = c[0] + hx
        if b[1] - (c[1] - hy) < snap * hy: b[1] = c[1] - hy
        if (c[1] + hy) - b[3] < snap * hy: b[3] = c[1] + hy
        for o in boxes:
            if b[0] < o[2] and o[0] < b[2] and b[1] < o[3] and o[1] < b[3]:
                o[:] = [min(b[0], o[0]), min(b[1], o[1]), max(b[2], o[2]), max(b[3], o[3])]; break
        else:
            boxes.append(b)
    return boxes


# ---------------------------------------------------------------- the plate
def plate(p, out):
    apt = p["airport"]; A = DB.execute("select * from tbl_airports where airport_identifier=?", (apt,)).fetchone()
    rws = DB.execute("select * from tbl_runways where airport_identifier=?", (apt,)).fetchall()
    rwfix = next((L["fix"] for L in p["legs"] if (L["fix"] or "").startswith("RW")), None)
    m_ = re.fullmatch(r"[A-Z](\d\d)([LRC]?).*", p["ident"])
    rwname = rwfix or (f"RW{m_.group(1)}{m_.group(2)}" if m_ else None)
    rw = next((r for r in rws if r["runway_identifier"] == rwname), None)
    ref = rw or rws[0]
    mv = p.get("magvar") if p.get("magvar") is not None else round(((ref["runway_true_bearing"] - ref["runway_magnetic_bearing"] + 180) % 360) - 180, 1)
    elev = A["elevation"]; tdze = rw["landing_threshold_elevation"] if rw else elev
    tch = (rw["threshold_crossing_height"] if rw else None) or 50
    fr = Frame(A["airport_ref_latitude"], A["airport_ref_longitude"], mv)
    F, segs, final, map_i, faf_i = build_paths(p, fr, elev)
    mapL, faf = final[map_i], final[faf_i] if final else None
    t0 = p["ident"][0]
    visual = "visual" in p["name"].lower() or (t0 == "R" and p["ident"].endswith("V"))
    kind = "FMS VISUAL" if visual else {"I": "ILS", "L": "LOC", "B": "LOC BC", "X": "LDA", "R": "RNAV", "H": "RNAV (RNP)",
                                        "P": "GPS", "J": "GLS"}.get(t0, p["name"].split()[0])
    va = next((L["va"] for L in final[:map_i + 1] if L.get("va")), None)
    fseg = [s for s in segs if s["kind"] == "final"]
    fcrs = fseg[-1]["leg"]["crs"] if fseg and fseg[-1]["leg"]["crs"] is not None else \
        fr.mag(fseg[-1]["pts"][-2], fseg[-1]["pts"][-1]) if fseg else None

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 6.5})
    fig = plt.figure(figsize=(W, H), dpi=300)
    def box(x, y, w, h, lw=0.8): fig.patches.append(Rectangle((x / W, y / H), w / W, h / H, transform=fig.transFigure, fill=False, lw=lw, color="k"))
    def vline(x, y0, y1): fig.lines.append(plt.Line2D([x / W, x / W], [y0 / H, y1 / H], transform=fig.transFigure, color="k", lw=0.6))
    def t(x, y, s, **k): fig.text(x / W, y / H, s, **k)
    box(0.25, 0.25, 5.0, 8.0, 1.2)
    # header (as plate_ksun13h.py)
    fa = FAA.get(apt, {})
    iata = A["iata_ata_designator"] or fa.get("faa") or ""
    t(0.32, 8.08, f"{apt}/{iata}" if iata and iata != apt else apt, fontsize=11, fontweight="bold", va="center")
    t(0.32, 7.92, (fa.get("name") or A["airport_name"] or "")[:30], fontsize=6.5, va="center")
    place = f"{fa['city']}, {fa['state']}" if fa else (A["airport_name"] or "")
    t(5.18, 8.08, place, fontsize=min(9.0, 9.0 * 21 / max(len(place), 1)), fontweight="bold", ha="right", va="center")
    C = p.get("chart") or {}   # data transcribed from the real plate (tools/tripkit_chart_data.py) overrides the derived values
    if C.get("tch"): tch = C["tch"]
    title = C.get("title") or (p["name"] if not p.get("special") else am.proc_name(p["ident"]))
    kind = C.get("kind") or kind
    t(5.18, 7.92, title, fontsize=11 if len(title) < 18 else 9, fontweight="bold", ha="right", va="center")
    t(2.6, 8.15, "ApproachManager", fontsize=7.5, fontweight="bold", ha="center", va="center")
    t(2.6, 8.03, f"{kind}   ·   AIRAC {AIRAC}", fontsize=5.6, ha="center", va="center")
    t(2.6, 7.91, "SIMULATION USE ONLY", fontsize=6.5, ha="center", va="center", fontweight="bold", color="#b00000")
    # comms
    box(0.25, 7.58, 5.0, 0.26); cm = C.get("comms") or comms(apt) or [("Frequencies", "not in database")]
    w = 5.0 / len(cm)
    for i, (n, f) in enumerate(cm):
        x = 0.25 + i * w
        if i: vline(x, 7.58, 7.84)
        t(x + w / 2, 7.76, n[:44], ha="center", fontsize=min(5.3, 5.3 * 30 * w / 1.0 / max(len(n), 1) / 1.25) if len(n) > 24 * w else 5.3)
        t(x + w / 2, 7.64, f, ha="center", fontsize=min(8.0, 8.0 * 12 * w / max(len(f), 1)), fontweight="bold")
    # briefing strip
    box(0.25, 7.12, 5.0, 0.46)
    loc = DB.execute("select * from tbl_localizers_glideslopes where airport_identifier=? and runway_identifier=?", (apt, rwname)).fetchone() \
        if rw and t0 in "ILBX" else None
    if loc:
        first = f"{'ILS' if t0 == 'I' else 'LOC'} {loc['llz_identifier']}\n{loc['llz_frequency']:.2f}" + \
                (f"\nGS {loc['gs_angle']:.2f}°" if t0 == "I" and loc["gs_angle"] else "")
    elif visual:
        first = f"FMS VISUAL\nFMS: {p['ident']}"
    else:
        rnp = min([L.get("rnp") or 9 for L in final[:map_i + 1]] + [9])
        first = f"{kind}\nFMS: {p['ident']}" + (f"\nRNP {rnp:g}" if rnp < 9 else "")
    cells = [(first, 0.95, False), (f"Final\nApch Crs\n{fcrs:03.0f}°" if fcrs is not None else "Final\nApch Crs\n-", 0.75, True),
             (f"{faf['fix']}\n{faf['alt']}'" if faf and faf["fix"] and faf.get("alt") else (faf or {}).get("fix") or "FAF\n-", 0.75, True),
             ("Visual Approach\nWeather Minimums\nApply" if visual else "Minimums\nsee below", 1.0, False),
             (f"Apt Elev {elev}'\nTDZE {tdze}'", 0.95, False)]
    if C.get("brief"):
        cells = [(c_, w_, i_ in (1, 2)) for i_, (c_, w_) in enumerate(zip(C["brief"], (0.95, 0.75, 0.75, 1.0, 0.95)))]
    x = 0.25
    for s, w, b in cells:
        t(x + w / 2, 7.35, s, ha="center", va="center", fontsize=6.0, fontweight="bold" if b else "normal"); x += w; vline(x, 7.12, 7.58)
    msa = DB.execute("select * from tbl_airport_msa where airport_identifier=? limit 1", (apt,)).fetchone()
    axm = fig.add_axes([(x + 0.06) / W, 7.15 / H, (5.25 - x - 0.12) / W, 0.40 / H]); axm.add_patch(Circle((0, 0), 1, fill=False, lw=0.7))
    if C.get("msa"):
        axm.text(0, 0.12, C["msa"][0], ha="center", va="center", fontsize=6.3, fontweight="bold")
        axm.text(0, -0.42, C["msa"][1], ha="center", fontsize=4.0)
    elif msa:
        alts = [msa[f"sector_altitude_{i}"] for i in range(1, 6) if msa[f"sector_altitude_{i}"]]
        axm.text(0, 0.12, f"{max(alts) * 100 if max(alts) < 1000 else max(alts)}", ha="center", va="center", fontsize=6.3, fontweight="bold")
        axm.text(0, -0.42, f"MSA {msa['msa_center']}", ha="center", fontsize=4.0)
    axm.set_xlim(-1.1, 1.1); axm.set_ylim(-1.1, 1.1); axm.set_aspect("equal"); axm.axis("off")
    # missed approach + numbered notes (as plate_ksun13h.py)
    box(0.25, 6.42, 5.0, 0.70)
    ml = wrap(C.get("missed") or missed_text(final[map_i + 1:]), 100)
    t(0.32, 7.03, "MISSED APCH:", fontsize=6.3, fontweight="bold"); t(1.12, 7.03, ml[0], fontsize=5.9)
    for i, l in enumerate(ml[1:2]): t(0.32, 6.93, l, fontsize=5.9)
    eq = ["GPS" if t0 in "RHP" or visual else None, "RF" if any(L["pt"] == "RF" for L in p["legs"]) else None]
    eq = " and ".join(e for e in eq if e)
    if C.get("equip"): eq = C["equip"]
    t(0.32, 6.83, (f"{eq}{'' if C.get('equip') else ' required.'}   " if eq else "") + f"Alt Set: INCHES   Trans level: FL 180   Trans alt: {A['transition_altitude'] or 18000}'", fontsize=5.6)
    notes = ["1. Load by name from the FMS navigation database.",
             "2. Use temperature-compensated altitudes when the airport is reported below 0°C.",
             "3. FMS lateral and vertical guidance is advisory only; use only when cleared for a visual approach." if visual else
             f"3. {'VPA ' + format(abs(va), '.2f') + '°, TCH ' + str(tch) + chr(39) + '.' if va else 'Descend to MDA after the FAF; no glidepath in the database.'}",
             "4. Avoid Direct-To a fix that starts an RF leg at large intercept angles." if any(L["pt"] == "RF" for L in p["legs"]) else
             f"4. Fully configured by {faf['fix']}." if faf and faf["fix"] else ""]
    if "notes" in C:
        notes = [f"{i + 1}. {n}" for i, n in enumerate(C["notes"])]
        notes = [l for n in notes for l in wrap(n, 118)][:4]
    for i, n in enumerate([n for n in notes if n]): t(0.32, 6.73 - i * 0.085, n, fontsize=5.1)
    # ---- plan view
    PX, PY, PW, PH = 0.27, 2.98, 4.96, 3.40
    ax = fig.add_axes([PX / W, PY / H, PW / W, PH / H]); ax.set_xticks([]); ax.set_yticks([])
    for s in ax.spines.values(): s.set_linewidth(0.8)
    fin = [q for s in segs if s["kind"] != "missed" and s["leg"]["route_type"] != "A" for q in s["pts"]]
    rwp = [fr.xy(r["runway_latitude"], r["runway_longitude"]) for r in rws]
    anchor = fin[0] if fin else (0, 0)
    R = max(6.0, 1.25 * max((math.dist(anchor, q) for q in fin + rwp), default=6))
    # scale like a real plate: true scale for ~3/4 of the fixes, the far rest goes in NOT TO SCALE boxes
    fd = sorted(math.dist(anchor, q) for f, q in F.items() if not f.startswith(("CF", "RW")))
    if fd:
        R = max(R, 1.08 * fd[min(len(fd) - 1, int(0.75 * len(fd)))])
    core = fin + rwp + [q for s in segs if s["kind"] == "missed" or s["leg"]["route_type"] == "A" for q in s["pts"] if math.dist(anchor, q) < R]
    xs, ys = [q[0] for q in core], [q[1] for q in core]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    span = max((max(xs) - min(xs)) * PH / PW, max(ys) - min(ys)) * 1.22 + 1.2
    yl = (cy - span / 2, cy + span / 2); xr = span * PW / PH
    ax.set_xlim(cx - xr / 2, cx + xr / 2); ax.set_ylim(*yl); ax.set_aspect("equal", adjustable="box")
    x0, x1 = ax.get_xlim(); k = (x1 - x0) / (PW * 72)
    for s_ in segs: s_["true_len"] = plen(s_["pts"])
    nts = not_to_scale(segs, F, (cx, cy), xr / 2, span / 2)
    T0 = plan_terrain(fr.lat0, fr.lon0, [x0 - 0.5, x1 + 0.5, yl[0] - 0.5, yl[1] + 0.5], [0], res_nm=max(0.02, span / 600), field_ft=elev, npeaks=300)
    relief = float(np.percentile(T0["elev"], 99.5)) - elev
    step = 500 if relief < 2200 else 1000 if relief < 4500 else 2000
    base = math.ceil((elev + step * 0.4) / step) * step
    LEVELS = [base + i * step for i in range(4)]
    TER = np.where(T0["water"], 5, np.digitize(T0["elev"], LEVELS))
    ax.imshow(TER, extent=[T0["x"][0], T0["x"][-1], T0["y"][0], T0["y"][-1]], origin="lower", cmap=ListedColormap(TCOL),
              norm=BoundaryNorm(np.arange(-0.5, 6.5, 1), 6), interpolation="nearest", zorder=0.5)
    ax.contour(T0["x"], T0["y"], np.where(T0["water"], np.nan, T0["elev"]), levels=LEVELS, colors="#b46a3c", linewidths=0.35, zorder=0.6)
    for r in rws:
        th = fr.xy(r["runway_latitude"], r["runway_longitude"]); a = math.radians(r["runway_true_bearing"])
        d0 = -(r["displaced_threshold_distance"] or 0) / 6076; ln = r["runway_length"] / 6076
        s0 = (th[0] + d0 * math.sin(a), th[1] + d0 * math.cos(a))
        ax.plot([s0[0], s0[0] + ln * math.sin(a)], [s0[1], s0[1] + ln * math.cos(a)], color="k", lw=3.0, solid_capstyle="butt", zorder=4)
    style = dict(transition=dict(color="k", lw=1.0), final=dict(color="k", lw=1.5), missed=dict(color=GREY, lw=0.9, ls=(0, (4, 2))))
    if (C.get("missed") or "").lower().startswith("no missed"):   # coded runway-heading leg, but the plate has no missed approach
        segs = [s for s in segs if s["kind"] != "missed"]
    for s in segs:
        ax.plot(*zip(*s["pts"]), zorder=3, **style[s["kind"]])
        if s.get("open"):
            ax.annotate("", xy=s["pts"][-1], xytext=s["pts"][-2], arrowprops=dict(arrowstyle="-|>", color=GREY, lw=0.8), zorder=3)
    lab = Labels(ax, k, [s["pts"] for s in segs])
    for bx0, by0, bx1, by1 in nts:   # NOT TO SCALE boxes hide the (wrong-scale) terrain under them
        ax.add_patch(Rectangle((bx0, by0), bx1 - bx0, by1 - by0, fc="white", ec="#555", lw=0.6, ls=(0, (4, 2)), zorder=0.8))
        tw, th = 50 * k, 9 * k   # the label goes in the corner of its box that the track and other labels leave free
        spots = [(bx0 + 3 * k, by0 + 3 * k), (bx1 - tw, by0 + 3 * k), (bx0 + 3 * k, by1 - th), (bx1 - tw, by1 - th)]
        tx, ty = min(spots, key=lambda q: lab.cost((q[0], q[1], q[0] + tw, q[1] + th)) + 0.1 * spots.index(q))
        ax.text(tx, ty, "NOT TO SCALE", fontsize=4.6, color="#333", ha="left", va="bottom", zorder=9)
        lab.block((tx, ty, tx + tw, ty + th))
    # legend + north arrow, then the scale bar, first so labels avoid them. The legend goes in whichever corner is clear of
    # the NOT TO SCALE boxes and the track (it always sat top right and covered the KEGE R07-V JAPEM box)
    lw_, lh_ = 0.55 / PW * xr, 0.17 / PH * span
    bw, bh = 0.95 / PW * xr, 0.45 / PH * span + 4 * lh_ + 20 * k
    def overlap(b, o): return max(0, min(b[2], o[2]) - max(b[0], o[0])) * max(0, min(b[3], o[3]) - max(b[1], o[1]))
    corners = [(x1 - bw, yl[1]), (x0, yl[1]), (x0, yl[0] + bh), (x1 - bw, yl[0] + 0.35 / PH * span + bh)]   # (left, top)
    left, top = min(corners, key=lambda c: lab.cost((c[0], c[1] - bh, c[0] + bw, c[1])) +
                    1e3 * sum(overlap((c[0], c[1] - bh, c[0] + bw, c[1]), n) for n in nts) / k ** 2 + 0.5 * corners.index(c))
    lx, ly = left + bw - 0.12 / PW * xr - lw_, top - 0.45 / PH * span
    for i, (c_, v_) in enumerate(zip(TCOL[4:0:-1], [str(v) for v in LEVELS[::-1]])):
        ax.add_patch(Rectangle((lx, ly - i * lh_), lw_, lh_, fc=c_, ec="#8a4a2a", lw=0.4, zorder=8))
        ax.text(lx + lw_ / 2, ly - i * lh_ + lh_ / 2, v_, fontsize=4.8, ha="center", va="center", zorder=9)
    ax.add_patch(Rectangle((lx, ly - 4 * lh_), lw_, lh_, fc="white", ec="#8a4a2a", lw=0.4, zorder=8))
    ax.text(lx + lw_ / 2, ly - 4 * lh_ - 2 * k, "CONTOUR\nINTERVALS", fontsize=4.2, ha="center", va="top", zorder=9, bbox=dict(fc="white", ec="none", pad=0.4))
    lab.block((lx - 4 * k, ly - 4 * lh_ - 18 * k, left + bw, top))
    nx = lx - 0.18 / PW * xr
    ax.annotate("", xy=(nx, top - 0.12 / PH * span), xytext=(nx, top - 0.42 / PH * span), arrowprops=dict(arrowstyle="-|>", lw=0.7, color="k"), zorder=9)
    ax.text(nx, top - 0.1 / PH * span, "N", ha="center", va="bottom", fontsize=6, fontweight="bold", zorder=9)
    lab.block((nx - 6 * k, top - 0.45 / PH * span, nx + 6 * k, top))
    sb = 1 if span < 10 else 2 if span < 22 else 5 if span < 50 else 10
    sx = x1 - 0.12 / PW * xr
    ax.plot([sx - sb, sx], [yl[0] + 0.16 / PH * span] * 2, color="k", lw=0.8, zorder=9)
    ax.text(sx - sb / 2, yl[0] + 0.2 / PH * span, f"{sb} NM", ha="center", fontsize=5.5, zorder=9, bbox=dict(fc="white", ec="none", pad=0.5))
    lab.block((sx - sb - 4 * k, yl[0], x1, yl[0] + 0.3 / PH * span))
    if visual:   # caution box, as on the hand-made FMS visual plates: the free corner with the least track in it
        cw, ch = 1.6 / PW * xr, 0.55 / PH * span
        corners = [(x0 + 0.06 / PW * xr, yl[0] + 0.06 / PH * span), (x0 + 0.06 / PW * xr, yl[1] - 0.06 / PH * span - ch),
                   (x1 - 0.06 / PW * xr - cw, yl[0] + 0.35 / PH * span)]
        bx, by = min(corners, key=lambda c: lab.cost((c[0], c[1], c[0] + cw, c[1] + ch)))
        ax.add_patch(Rectangle((bx, by), cw, ch, fc="white", ec="k", lw=0.6, zorder=8))
        ax.text(bx + cw / 2, by + ch / 2, "This is NOT an instrument approach;\nit is advisory lateral and vertical\nguidance and SHALL ONLY BE USED\n"
                "when cleared for a visual approach.\nFlightcrew is responsible for\nobstacle and terrain clearance.", fontsize=4.4, ha="center", va="center", zorder=9)
        lab.block((bx, by, bx + cw, by + ch))
    # course / distance beside straight legs, RF lengths at the arc middle
    labelled = set()
    for s in segs:
        L = s["leg"]; pts = s["pts"]
        key = (round(pts[0][0], 2), round(pts[0][1], 2), round(pts[-1][0], 2), round(pts[-1][1], 2))
        if key in labelled: continue   # a leg shared by two transitions gets one label
        labelled.add(key)
        if s.get("hold") or L["pt"] in COURSE_ONLY: continue
        ln_ = plen(pts); col = GREY if s["kind"] == "missed" else "k"
        if ln_ < (0.22 if s.get("nts") else 0.45) / PW * xr: continue
        m = pts[len(pts) // 2]
        if not (x0 < m[0] < x1 and yl[0] < m[1] < yl[1]): continue
        d = L["dist"] if L.get("dist") and L.get("dt") != "T" else s.get("true_len", ln_)
        if L["pt"] in ("RF", "AF"):
            lab.fix(m[0], m[1], f"{'RF' if L['pt'] == 'RF' else 'ARC'} {d:.1f}", color=col)
        else:
            crs = L["crs"] if L["crs"] is not None else fr.mag(pts[0], pts[-1])
            lab.along(pts[0], pts[-1], f"{crs:03.0f}°  {d:.1f}", color=col)
    # fixes
    info = {}
    for L in p["legs"]:
        f = L["fix"]
        if not f or f.startswith("RW") or f not in F: continue
        d = info.setdefault(f, dict(alt=None, spd=None, roles=set(), missed=True))
        d["alt"] = d["alt"] or alt_text(L)
        if L.get("spd"): d["spd"] = f"MAX {L['spd']} KT" if (L.get("spdd") or "-") in "- " else f"{L['spd']} KT"
        c = (L["desc"] or "    ").ljust(4)[3]
        d["roles"] |= {"A": {"IAF"}, "I": {"IF"}, "B": {"IAF", "IF"}, "F": {"FAF"}}.get(c, set())
        if L.get("route_type") == "A" or L in final[:map_i + 1]: d["missed"] = False
    for f, d in info.items():
        sub = "\n".join(x for x in (d["spd"], d["alt"]) if x) or None
        lab.fix(*F[f], f + (f" ({'/'.join(sorted(d['roles']))})" if d["roles"] else ""), sub, color=GREY if d["missed"] else "k")
    for f, d in info.items():
        ax.plot(*F[f], marker=(4, 1, 45), color=GREY if d["missed"] else "k", ms=6, mfc="white", mew=0.8, zorder=10)
    if rwname:
        th = next((fr.xy(r["runway_latitude"], r["runway_longitude"]) for r in rws if r["runway_identifier"] == rwname), None)
        if th: lab.fix(*th, rwname)
    seen = []
    for q in T0["peaks"]:
        if not (x0 + 0.05 * xr < q[0] < x1 - 0.05 * xr and yl[0] + 0.05 * span < q[1] < yl[1] - 0.05 * span): continue
        b = (q[0] - 2 * k, q[1] - 3 * k, q[0] + 26 * k, q[1] + 8 * k)
        if lab.cost(b) > 0 or any(math.dist(q[:2], o[:2]) < 0.15 * span for o in seen): continue
        seen.append(q); lab.block(b)
        if len(seen) == 6: break
    for i, (px_, py_, h_) in enumerate(seen):
        ax.plot(px_, py_, "k.", ms=3, zorder=8)
        ax.text(px_ + 3 * k, py_ + 2 * k, f"{h_}'", fontsize=5.6 if i == 0 else 5.2, fontweight="bold" if i == 0 else "normal", zorder=8)
    ax.text(x1 - 0.04 / PW * xr, yl[0] + 0.03 / PH * span, "Terrain: Copernicus GLO-30 DEM", fontsize=4.0, ha="right", color="#777", zorder=8,
            bbox=dict(fc="white", ec="none", pad=0.3))

    # ---- profile: fixes from two before the FAF to the MAP, NM along track to the MAP
    mins, straight = ([], False) if visual else minimums(p, fr, segs, final, map_i, rw, rws, tdze, elev, fcrs, va)
    ax2 = fig.add_axes([0.27 / W, 1.35 / H, 4.96 / W, 1.58 / H]); ax2.set_xticks([]); ax2.set_yticks([])
    for s_ in ax2.spines.values(): s_.set_linewidth(0.8)
    prof = [s for s in segs if s["leg"]["route_type"] != "A" and s["kind"] != "missed"]
    start_i = 0 if visual or any(L.get("va") for L in final[:faf_i]) else max(0, faf_i - 2)
    prof = [s for s in prof if final.index(s["leg"]) > start_i]
    total = sum(s["true_len"] for s in prof); d = total
    first_fix = final[start_i]
    marks = [(first_fix["fix"], total, first_fix)] if first_fix["fix"] else []
    for s in prof:
        d -= s["true_len"]
        if s["leg"]["fix"]:
            s["leg"]["_crs"] = s["leg"]["crs"] if s["leg"]["crs"] is not None else fr.mag(s["pts"][-2], s["pts"][-1])
            marks.append((s["leg"]["fix"], max(d, 0), s["leg"]))
    at_rw = mapL["fix"] == rwname
    end_alt = tdze + tch if at_rw else (mapL.get("alt") or tdze + 250)
    dmax = max(total, 3.0)
    alts = [L.get("alt") for _, _, L in marks if L.get("alt")] + [end_alt]
    amax = max(alts) if alts else end_alt + 2000
    lo_ = min(tdze, end_alt); span_a = max(amax - lo_, 800)
    ax2.set_xlim(dmax * 1.08 + 0.25, -0.13 * dmax - 0.5); ax2.set_ylim(lo_ - span_a * 0.22, amax + span_a * 0.5)
    yb, yr = ax2.get_ylim()[0], ax2.get_ylim()[1] - ax2.get_ylim()[0]
    # path: from the threshold outwards, each leg at its coded vertical angle (else the FAF/VPA angle inside the FAF,
    # else the fix's own altitude) - the geometric path the FMS flies
    dfaf = next((dd for f, dd, L in marks if L is faf), None) if faf else None
    ang = abs(va) if va else 3.0
    asc = sorted(marks, key=lambda m: m[1]); pathd = {}
    prev_d, prev_a, run_ang = 0.0, end_alt, []
    for f, dd, L in asc:
        if dd <= 0: pathd[f] = end_alt; continue
        near = next((m for m in asc if m[1] == prev_d), None)
        leg = near[2] if near and near[1] > 0 else mapL   # the leg that ends at the nearer fix
        a_ = abs(leg["va"]) if leg.get("va") else (ang if dfaf is not None and dd <= dfaf + 1e-6 else None)
        alt_ = prev_a + (dd - prev_d) * 6076 * math.tan(math.radians(a_)) if a_ else (L.get("alt") or prev_a)
        run_ang.append((prev_d, dd, a_, prev_a, alt_)); pathd[f] = alt_; prev_d, prev_a = dd, alt_
    path = [(0, end_alt)] + [(dd, pathd[f]) for f, dd, L in asc if dd > 0]
    path.sort(key=lambda q: -q[0])
    g = lambda dd: end_alt + dd * 6076 * math.tan(math.radians(ang))
    amax = max([q[1] for q in path] + [amax]); span_a = max(amax - lo_, 800)
    ax2.set_ylim(lo_ - span_a * 0.22, amax + span_a * 0.5); yb, yr = ax2.get_ylim()[0], ax2.get_ylim()[1] - ax2.get_ylim()[0]
    ax2.plot([q[0] for q in path], [q[1] for q in path], color="k", lw=1.6 if va else 1.3, ls="-" if va else (0, (6, 2)), zorder=4)
    ax2.plot([-0.11 * dmax - 0.4, 0], [tdze, tdze], color="k", lw=3, solid_capstyle="butt")
    last = []
    for f, dd, L in marks:
        a_ = pathd.get(f, end_alt)
        close = bool(last) and abs(last[-1][0] - dd) < 0.2 * dmax
        lvl = (last[-1][1] + 1) % 2 if close else 0; last.append((dd, lvl))
        top = a_ + yr * (0.06 + 0.17 * lvl)
        ax2.plot([dd, dd], [yb + yr * 0.1, top], color="k", lw=0.5, zorder=3)
        txt = f + ("\n" + alt_text(L, True) if L.get("alt") else "")
        ax2.text(dd, top, txt, ha="center", va="bottom", fontsize=5.4 if f != (faf or {}).get("fix") else 5.8, fontweight="bold", zorder=5,
                 bbox=dict(fc="white", ec="none", pad=0.5))
        ax2.text(dd, yb + yr * 0.02, f"{dd:.1f}", fontsize=4.8, ha="center", color="#444")
        if L is faf:
            ax2.plot(dd, a_, marker="X", color="k", ms=4.5, zorder=6)
    # segment course / distance along the bottom
    pos = [(dd, L) for _, dd, L in marks]
    for (d1, _), (d2, L2) in zip(pos, pos[1:]):
        if d1 - d2 < 0.13 * dmax: continue
        txt = f"RF {d1 - d2:.1f}" if L2["pt"] == "RF" else f"{L2['_crs']:03.0f}°  {d1 - d2:.1f}" if L2.get("_crs") is not None else f"{d1 - d2:.1f}"
        ax2.text((d1 + d2) / 2, yb + yr * 0.12, txt, fontsize=5.0, ha="center", fontweight="bold")
    # angle along the path: one label per run of equal angle, under the line
    runs = []
    for d0, d1, a_, h0, h1 in run_ang:
        if a_ and runs and runs[-1][2] == a_ and abs(runs[-1][1] - d0) < 1e-6: runs[-1] = (runs[-1][0], d1, a_, runs[-1][3], h1)
        elif a_: runs.append((d0, d1, a_, h0, h1))
    bb = ax2.get_window_extent(); sx = bb.width / (ax2.get_xlim()[0] - ax2.get_xlim()[1]); sy = bb.height / yr
    for d0, d1, a_, h0, h1 in runs:
        if d1 - d0 < 0.15 * dmax: continue
        mx = (d0 + d1) / 2; my = h0 + (h1 - h0) * 0.5
        rot = math.degrees(math.atan2((h1 - h0) * sy, (d1 - d0) * sx))
        below = my - yr * 0.06 > yb + yr * 0.24   # else above the line, clear of the course labels at the bottom
        ax2.text(mx, my - yr * 0.06 if below else my + yr * 0.05, f"{'VPA ' if va else ''}{a_:.2f}°", fontsize=5.6, fontweight="bold",
                 ha="center", va="top" if below else "bottom",
                 rotation=-rot, rotation_mode="anchor", zorder=6)
    ax2.text(-0.06 * dmax - 0.2, tdze - yr * 0.04, f"TDZE {tdze}'", fontsize=4.6, ha="center", va="top")
    if at_rw: ax2.text(-0.06 * dmax - 0.2, tdze + yr * 0.05, f"TCH {tch}'", fontsize=4.8, ha="center", fontweight="bold")
    # DA / MDA line
    if mins and straight and not (C.get("mins") and not C.get("da")):   # published minimums: draw only a charted "da"
        lab_, kind_, v, h_, _ = ("", "DA(H)", C["da"], 0, "") if C.get("da") else mins[0]
        ax2.plot([min(dmax, 2.2), 0], [v, v], color="#b00000", lw=0.8, ls=(0, (3, 2)), zorder=3)
        ax2.text(min(dmax, 2.2), v - yr * 0.02, f"{kind_.split('(')[0]} {v}'", fontsize=4.8, color="#b00000", ha="left", va="top", fontweight="bold")
    # missed approach arrow
    mfirst = next((L for L in final[map_i + 1:] if L.get("alt")), None)
    mturn = next((L for L in final[map_i + 1:] if L.get("turn") and L["pt"] in ("DF", "CF", "TF", "VI", "CI")), None)
    no_missed = (C.get("missed") or "").lower().startswith("no missed") or not final[map_i + 1:]
    if not no_missed: ax2.annotate("", xy=(-0.1 * dmax - 0.35, end_alt + yr * 0.3), xytext=(0, end_alt), arrowprops=dict(arrowstyle="-|>", lw=0.8, color=GREY, ls="--"))
    mt = (f"{mfirst['alt']}'" if mfirst else "Missed") + (f"\n{'RIGHT' if mturn['turn'] == 'R' else 'LEFT'} turn" if mturn else "") + \
         (f"\nto {mturn['fix']}" if mturn and mturn["fix"] else "")
    if not no_missed: ax2.text(-0.07 * dmax - 0.25, end_alt + yr * 0.33, mt, fontsize=4.6, ha="center", va="bottom", color=GREY, fontweight="bold")
    ax2.text(dmax * 0.8, ax2.get_ylim()[1] - yr * 0.04, f"NM to {mapL['fix'] or 'MAP'} along track", fontsize=4.5, color="#444", va="top", ha="center")
    if visual:
        ax2.text(dmax * 0.5, ax2.get_ylim()[1] - yr * 0.05, "ADVISORY GUIDANCE ONLY", fontsize=5.2, fontweight="bold", va="top", ha="left",
                 bbox=dict(boxstyle="square,pad=0.2", fc="white", ec="k", lw=0.5))
    # descent table, equipment
    box(0.25, 0.9, 3.2, 0.42)
    angs = C.get("angles") or [ang]
    t(0.32, 1.22, "Gnd speed-Kts", fontsize=5.6)
    for j, a_ in enumerate(angs[:2]):
        yy = 1.06 - j * 0.12 if len(angs) > 1 else 0.99
        t(0.32, yy, f"{'VPA' if va else 'Descent angle'} {a_:.2f}° (ft/min)", fontsize=5.4)
        gp = math.tan(math.radians(a_)) * 6076
        for i, g_ in enumerate([90, 100, 120, 140, 160]):
            xx = 1.62 + i * 0.37; t(xx, yy, f"{round(g_ * gp / 60 / 10) * 10:.0f}", fontsize=5.8, ha="center")
    for i, g_ in enumerate([90, 100, 120, 140, 160]): t(1.62 + i * 0.37, 1.22, str(g_), fontsize=5.8, ha="center")
    eqbox = "ILS / LOC" if t0 == "I" else "LOC" if t0 in "LBX" else "RNAV GPS" if t0 in "RHP" or visual else kind
    box(3.45, 0.9, 1.8, 0.42)
    t(4.35, 1.11, eqbox + ("\nRF capability required" if any(L["pt"] == "RF" for L in p["legs"]) else ""), fontsize=5.6, ha="center", va="center")
    # minimums
    box(0.25, 0.25, 5.0, 0.65)
    if C.get("mins"):   # published minimums from the real plate
        rows = C["mins"]["rows"]
        t(0.32, 0.81, "WEATHER MINIMUMS" if C["mins"].get("visual") else "MINIMUMS", fontsize=6.3, fontweight="bold", va="center")
        n = len(rows); cw = 5.0 / n
        fig.lines.append(plt.Line2D([0.25 / W, 5.25 / W], [0.73 / H, 0.73 / H], transform=fig.transFigure, color="k", lw=0.5))
        for i, r_ in enumerate(rows):
            xc = 0.25 + i * cw
            if i: vline(xc, 0.25, 0.73)
            if r_["head"] != "WEATHER MINIMUMS":
                t(xc + cw / 2, 0.665, r_["head"], fontsize=5.0 if len(r_["head"]) * 0.05 < cw else 4.3, ha="center", va="center", fontweight="bold")
            t(xc + cw / 2, 0.49 if r_.get("vis") else 0.45, r_["line"], fontsize=min(8.0, 8.0 * cw / max(len(r_["line"]) * 0.075, 0.01)),
              ha="center", va="center", fontweight="bold")
            if r_.get("vis"):
                vv = wrap(r_["vis"], int(cw * 26)); 
                for j, l_ in enumerate(vv[:2]): t(xc + cw / 2, 0.36 - j * 0.075, l_, fontsize=5.2, ha="center", va="center")
    elif visual:
        t(2.75, 0.78, "WEATHER MINIMUMS - Visual Approach Weather Minimums apply", fontsize=7, ha="center", va="center")
        t(2.75, 0.56, "FMS lateral and vertical guidance - advisory only.", fontsize=5.8, ha="center", va="center")
    else:
        t(0.32, 0.81, "MINIMUMS", fontsize=6.3, fontweight="bold", va="center")
        t(5.18, 0.81, "ApproachManager estimate from terrain data - no published minimums in the nav database", fontsize=4.3, ha="right",
          va="center", color="#444")
        n = len(mins); cw = 5.0 / n
        for i, (lbl, kind_, v, hat, vv) in enumerate(mins):
            xc = 0.25 + i * cw
            if i: vline(xc, 0.25, 0.73)
            fig.lines.append(plt.Line2D([0.25 / W, 5.25 / W], [0.73 / H, 0.73 / H], transform=fig.transFigure, color="k", lw=0.5))
            head = (f"STRAIGHT-IN {rwname.replace('RW', 'RWY ')}  ·  {lbl}" if lbl != "CIRCLE-TO-LAND" and rwname else lbl)
            t(xc + cw / 2, 0.665, head, fontsize=5.0 if len(head) < 34 else 4.4, ha="center", va="center", fontweight="bold")
            t(xc + cw / 2, 0.48, f"{kind_} {v}' ({hat}')", fontsize=7.2, ha="center", va="center", fontweight="bold")
            t(xc + cw / 2, 0.33, f"Vis {vv}", fontsize=6.0, ha="center", va="center")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out.with_suffix(".pdf")); fig.savefig(out.with_suffix(".png"), dpi=160); plt.close(fig)
    return out.with_suffix(".pdf")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--library", nargs="*"); ap.add_argument("--db", nargs="*"); ap.add_argument("--out", default=str(ROOT / "out" / "plates"))
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(); out = pathlib.Path(a.out)
    if a.library is not None:
        folders = [am.LIB / n for n in a.library] if a.library else sorted(d.parent for d in am.LIB.glob("*/procedure.json"))
        for d in folders:
            meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
            if meta.get("plate", {}).get("script") and not a.force:
                print(f"{d.name:14} hand-made plate kept ({meta['plate']['script']})"); continue
            pdf = plate(from_library(d), out / d.name)
            shutil.copy2(pdf, d / "plate.pdf")
            meta.setdefault("plate", {})["generator"] = "plates/plate_gen.py"; (d / "meta.json").write_text(json.dumps(meta, indent=1))
            print(f"{d.name:14} -> {pdf.relative_to(ROOT)}")
    if a.db:
        charts = am.LIB / "charts"; charts.mkdir(parents=True, exist_ok=True)
        for apt, ident in zip(a.db[::2], a.db[1::2]):
            pdf = plate(from_db(apt, ident), out / f"{apt}_{ident}")
            shutil.copy2(pdf, charts / f"{apt}_{ident}.pdf")
            print(f"{apt} {ident:7} -> {pdf.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
