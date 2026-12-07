"""ApproachManager departure charts (SIDs) straight from the nav database, same look as the approach plates (plate_gen.py):
header, comms, initial climb / top altitude strip, plan view on DEM terrain with every runway and enroute transition,
transition list and notes. The route starts at the departure end of the runway.

    python plates/sid_gen.py KEGE APRES2 KEGE KREMM ...    airport / SID pairs -> out/plates/<APT>_SID-<SID>.pdf + .png
                                                           and library/charts/<APT>_SID-<SID>.pdf (app's Charts tab)
    options: --top 15000 (top altitude from the real chart; the nav data has none)   --out DIR

Coding: data/e_dfd_PMDG.s3db (Navigraph). Heading legs (CA/VA/VI/VM) are drawn to an estimated length; DF legs straight.
"""
import argparse, math, pathlib, re, sys
import numpy as np
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.colors import ListedColormap, BoundaryNorm
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from plate_gen import (DB, FAA, AIRAC, TCOL, W, H, GREY, ROOT, Frame, arc_pts, hold_pts, plen, alt_text, comms, wrap, Labels,
                       plan_terrain)

NUMW = "ZERO ONE TWO THREE FOUR FIVE SIX SEVEN EIGHT NINE TEN".split()
HEADING = {"CA", "VA", "FA", "VI", "CI", "VM", "FM", "VR", "CR", "VD", "CD"}


def load(apt, sid):
    rows = DB.execute("select * from tbl_sids where airport_identifier=? and procedure_identifier=? order by route_type, "
                      "transition_identifier, seqno", (apt, sid)).fetchall()
    if not rows:
        raise SystemExit(f"{apt} {sid}: not in the nav database")
    routes = {}
    for r in rows:
        routes.setdefault((r["route_type"], r["transition_identifier"] or ""), []).append(r)
    return routes


def title_of(sid, rnav):
    m = re.fullmatch(r"([A-Z]+)(\d*)", sid)
    name, n = (m[1], int(m[2])) if m and m[2] else (sid, None)
    return f"{name}{' ' + NUMW[n] if n is not None and n < len(NUMW) else ''} {'RNAV ' if rnav else ''}DEPARTURE"


def intercept(p, hdg_mag, fix, crs_mag, fr):
    """where a heading from p meets the course line through fix (CF inbound course), or None"""
    a, b = math.radians(hdg_mag + fr.mv), math.radians(crs_mag + fr.mv)
    d1, d2 = (math.sin(a), math.cos(a)), (math.sin(b), math.cos(b))
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < 1e-6: return None
    t = ((fix[0] - p[0]) * d2[1] - (fix[1] - p[1]) * d2[0]) / den
    return (p[0] + d1[0] * t, p[1] + d1[1] * t) if 0.3 < t < 15 else None


def paths(routes, fr, rws, elev):
    """segments dict(pts, leg, kind: runway / common / enroute), fixes {ident: xy}, DER of each runway transition"""
    F, segs, ders = {}, [], {}
    for rs in routes.values():
        for r in rs:
            if r["waypoint_identifier"]: F[r["waypoint_identifier"]] = fr.xy(r["waypoint_latitude"], r["waypoint_longitude"])
    for (rt, tr), rs in sorted(routes.items()):
        kind = "runway" if tr.startswith("RW") or rt in "1245F" and tr.startswith("RW") else "enroute" if rt in "36SV" and tr else "common"
        if tr.startswith("RW"):
            rw = next((x for x in rws if x["runway_identifier"] == tr), None) or next((x for x in rws if x["runway_identifier"].startswith(tr[:4])), None)
            if rw is None: continue
            th = fr.xy(rw["runway_latitude"], rw["runway_longitude"]); a = math.radians(rw["runway_true_bearing"])
            cur = (th[0] + rw["runway_length"] / 6076 * math.sin(a), th[1] + rw["runway_length"] / 6076 * math.cos(a)); ders[tr] = cur
        else:
            cur = None
        for i, r in enumerate(rs):
            pt, fx = r["path_termination"], F.get(r["waypoint_identifier"]) if r["waypoint_identifier"] else None
            if pt == "IF" or (cur is None and fx):
                cur = fx; continue
            if cur is None: continue
            if pt == "RF" and r["center_waypoint"] and fx:
                c = fr.xy(r["center_waypoint_latitude"], r["center_waypoint_longitude"]); pts = arc_pts(c, cur, fx, r["turn_direction"] or "L")
            elif pt in ("HM", "HF", "HA") and fx:
                ln = (r["route_distance_holding_distance_time"] or 4) if r["distance_time"] != "T" else (r["route_distance_holding_distance_time"] or 1) * 3.3
                segs.append(dict(pts=hold_pts(fx, fr, r["magnetic_course"] or 0, r["turn_direction"] or "R", ln), leg=r, kind=kind, hold=True)); continue
            elif pt in HEADING and r["magnetic_course"] is not None:
                nxt = rs[i + 1] if i + 1 < len(rs) else None
                end = None
                if pt in ("VI", "CI") and nxt and nxt["waypoint_identifier"] in F and nxt["magnetic_course"] is not None:
                    end = intercept(cur, r["magnetic_course"], F[nxt["waypoint_identifier"]], nxt["magnetic_course"], fr)
                if end is None:
                    d = max(1.0, min(4.0, ((r["altitude1"] or elev + 1000) - elev) / 300)) if pt in ("CA", "VA", "FA") else 3.0
                    end = fr.along(cur, r["magnetic_course"], d)
                segs.append(dict(pts=[cur, end], leg=r, kind=kind, open=pt in ("VM", "FM"))); cur = end; continue
            elif fx:
                pts = [cur, fx]
            else:
                continue
            segs.append(dict(pts=pts, leg=r, kind=kind)); cur = pts[-1]
    return F, segs, ders


def leg_text(r):
    pt, crs, f = r["path_termination"], r["magnetic_course"], r["waypoint_identifier"]
    at = alt_text(dict(alt=r["altitude1"], alt2=r["altitude2"], altd=r["altitude_description"])) if r["altitude1"] else None
    turn = {"L": "LEFT turn ", "R": "RIGHT turn "}.get(r["turn_direction"] or "", "")
    if pt in ("CA", "VA", "FA"): s = f"climb on {'heading' if pt[0] == 'V' else 'track'} {crs:03.0f}°" + (f" to {r['altitude1']}'" if r["altitude1"] else "")
    elif pt in ("VI", "CI"): s = f"{turn}{'heading' if pt[0] == 'V' else 'track'} {crs:03.0f}° to intercept"
    elif pt == "DF": s = f"{turn}direct {f}"
    elif pt == "CF": s = f"track {crs:03.0f}° to {f}"
    elif pt in ("TF", "RF"): s = f"{'RF ' + ('right' if r['turn_direction'] == 'R' else 'left') + ' to ' if pt == 'RF' else 'to '}{f}"
    elif pt in ("VM", "FM"): s = f"fly {crs:03.0f}° for vectors"
    elif pt in ("HM", "HA", "HF"): s = f"hold at {f}"
    else: return None
    if at and pt not in ("CA", "VA", "FA"): s += f" ({at.lower().replace('at or above', 'at/above')})"
    if r["speed_limit"]: s += f" [max {r['speed_limit']} kt]"
    return s


def chart(apt, sid, out, top=None):
    routes = load(apt, sid)
    A = DB.execute("select * from tbl_airports where airport_identifier=?", (apt,)).fetchone()
    rws = DB.execute("select * from tbl_runways where airport_identifier=?", (apt,)).fetchall()
    mv = round(((rws[0]["runway_true_bearing"] - rws[0]["runway_magnetic_bearing"] + 180) % 360) - 180, 1)
    elev = A["elevation"]; fr = Frame(A["airport_ref_latitude"], A["airport_ref_longitude"], mv)
    F, segs, ders = paths(routes, fr, rws, elev)
    legs = [r for rs in routes.values() for r in rs]
    rnav = all(r["path_termination"] in ("IF", "TF", "RF", "DF", "CF", "HM", "HF", "HA") for r in legs if r["route_type"] not in "1")
    enroute = sorted({tr for (rt, tr) in routes if tr and not tr.startswith("RW")})
    common_end = next((rs[-1]["waypoint_identifier"] for (rt, tr), rs in routes.items() if tr.startswith("RW")), None)
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 6.5})
    fig = plt.figure(figsize=(W, H), dpi=300)
    def box(x, y, w, h, lw=0.8): fig.patches.append(Rectangle((x / W, y / H), w / W, h / H, transform=fig.transFigure, fill=False, lw=lw, color="k"))
    def vline(x, y0, y1): fig.lines.append(plt.Line2D([x / W, x / W], [y0 / H, y1 / H], transform=fig.transFigure, color="k", lw=0.6))
    def t(x, y, s, **k): fig.text(x / W, y / H, s, **k)
    box(0.25, 0.25, 5.0, 8.0, 1.2)
    fa = FAA.get(apt, {}); iata = A["iata_ata_designator"] or fa.get("faa") or ""
    t(0.32, 8.08, f"{apt}/{iata}" if iata and iata != apt else apt, fontsize=11, fontweight="bold", va="center")
    t(0.32, 7.92, (fa.get("name") or A["airport_name"] or "")[:30], fontsize=6.5, va="center")
    place = f"{fa['city']}, {fa['state']}" if fa else (A["airport_name"] or "")
    t(5.18, 8.08, place, fontsize=min(9.0, 9.0 * 21 / max(len(place), 1)), fontweight="bold", ha="right", va="center")
    title = title_of(sid, rnav)
    t(5.18, 7.92, title, fontsize=min(9.0, 9.0 * 17 / max(len(title), 1)), fontweight="bold", ha="right", va="center")   # clear of the centre block
    t(2.6, 8.15, "ApproachManager", fontsize=7.5, fontweight="bold", ha="center", va="center")
    t(2.6, 8.03, f"{'RNAV ' if rnav else ''}SID   ·   AIRAC {AIRAC}", fontsize=5.6, ha="center", va="center")
    t(2.6, 7.91, "SIMULATION USE ONLY", fontsize=6.5, ha="center", va="center", fontweight="bold", color="#b00000")
    box(0.25, 7.58, 5.0, 0.26); cm = comms(apt) or [("Frequencies", "not in database")]; w = 5.0 / len(cm)
    for i, (n, f) in enumerate(cm):
        x = 0.25 + i * w
        if i: vline(x, 7.58, 7.84)
        t(x + w / 2, 7.76, n[:44], ha="center", fontsize=5.3); t(x + w / 2, 7.64, f, ha="center", fontsize=min(8.0, 8.0 * 12 * w / max(len(f), 1)), fontweight="bold")
    # initial climb (runway transitions) + top altitude
    box(0.25, 6.78, 5.0, 0.80)
    climbs = []
    for (rt, tr), rs in sorted(routes.items()):
        if tr.startswith("RW"):
            s = ", then ".join(x for x in (leg_text(r) for r in rs) if x)
            climbs.append(f"Rwy {tr[2:]}: {s[:1].upper() + s[1:]}.")
    if enroute: climbs.append(f"Then on the assigned transition.")
    t(0.32, 7.49, "INITIAL CLIMB", fontsize=6.3, fontweight="bold")
    ln = [l for c in climbs for l in wrap(c, 112)][:6]
    for i, l in enumerate(ln): t(0.32, 7.38 - i * 0.095, l, fontsize=5.5)
    vline(4.35, 6.78, 7.58); t(4.8, 7.47, "TOP ALTITUDE", fontsize=6.0, fontweight="bold", ha="center")
    t(4.8, 7.18, f"{top}'" if top else "As assigned", fontsize=9 if top else 6.5, fontweight="bold", ha="center", va="center")
    t(4.8, 6.9, "(from the chart)" if top else "(not in nav data)", fontsize=4.6, ha="center", color="#555")
    # plan view
    PX, PY, PW, PH = 0.27, 1.28, 4.96, 5.46
    ax = fig.add_axes([PX / W, PY / H, PW / W, PH / H]); ax.set_xticks([]); ax.set_yticks([])
    for s in ax.spines.values(): s.set_linewidth(0.8)
    pts = [q for s in segs for q in s["pts"]] + list(ders.values())
    xs, ys = [q[0] for q in pts], [q[1] for q in pts]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    span = max((max(xs) - min(xs)) * PH / PW, max(ys) - min(ys)) * 1.15 + 2.0
    yl = (cy - span / 2, cy + span / 2); xr = span * PW / PH
    ax.set_xlim(cx - xr / 2, cx + xr / 2); ax.set_ylim(*yl); ax.set_aspect("equal", adjustable="box")
    x0, x1 = ax.get_xlim(); k = (x1 - x0) / (PW * 72)
    T0 = plan_terrain(fr.lat0, fr.lon0, [x0 - 0.5, x1 + 0.5, yl[0] - 0.5, yl[1] + 0.5], [0], res_nm=max(0.02, span / 600), field_ft=elev, npeaks=300)
    relief = float(np.percentile(T0["elev"], 99.5)) - elev
    step = 500 if relief < 2200 else 1000 if relief < 4500 else 2000
    base = math.ceil((elev + step * 0.4) / step) * step; LEVELS = [base + i * step for i in range(4)]
    TER = np.where(T0["water"], 5, np.digitize(T0["elev"], LEVELS))
    ax.imshow(TER, extent=[T0["x"][0], T0["x"][-1], T0["y"][0], T0["y"][-1]], origin="lower", cmap=ListedColormap(TCOL),
              norm=BoundaryNorm(np.arange(-0.5, 6.5, 1), 6), interpolation="nearest", zorder=0.5)
    ax.contour(T0["x"], T0["y"], np.where(T0["water"], np.nan, T0["elev"]), levels=LEVELS, colors="#b46a3c", linewidths=0.35, zorder=0.6)
    for r in rws:
        th = fr.xy(r["runway_latitude"], r["runway_longitude"]); a = math.radians(r["runway_true_bearing"]); ln_ = r["runway_length"] / 6076
        ax.plot([th[0], th[0] + ln_ * math.sin(a)], [th[1], th[1] + ln_ * math.cos(a)], color="k", lw=3.0, solid_capstyle="butt", zorder=4)
    style = dict(runway=dict(color="k", lw=1.5), common=dict(color="k", lw=1.3), enroute=dict(color="k", lw=0.9, ls=(0, (6, 2))))
    for s in segs:
        ax.plot(*zip(*s["pts"]), zorder=3, **style[s["kind"]])
        if len(s["pts"]) >= 2 and not s.get("hold"):
            a_, b_ = s["pts"][-2], s["pts"][-1]
            ax.annotate("", xy=b_, xytext=(b_[0] - (b_[0] - a_[0]) * 0.001, b_[1] - (b_[1] - a_[1]) * 0.001),
                        arrowprops=dict(arrowstyle="-|>", color="k", lw=0.6, mutation_scale=7), zorder=3)
    lab = Labels(ax, k, [s["pts"] for s in segs])
    sb = 1 if span < 10 else 2 if span < 22 else 5 if span < 50 else 10
    sx = x1 - 0.12 / PW * xr
    ax.plot([sx - sb, sx], [yl[0] + 0.16 / PH * span] * 2, color="k", lw=0.8, zorder=9)
    ax.text(sx - sb / 2, yl[0] + 0.2 / PH * span, f"{sb} NM", ha="center", fontsize=5.5, zorder=9, bbox=dict(fc="white", ec="none", pad=0.5))
    lab.block((sx - sb - 4 * k, yl[0], x1, yl[0] + 0.3 / PH * span))
    nx = x1 - 0.2 / PW * xr
    ax.annotate("", xy=(nx, yl[1] - 0.12 / PH * span), xytext=(nx, yl[1] - 0.42 / PH * span), arrowprops=dict(arrowstyle="-|>", lw=0.7, color="k"), zorder=9)
    ax.text(nx, yl[1] - 0.1 / PH * span, "N", ha="center", va="bottom", fontsize=6, fontweight="bold", zorder=9)
    lab.block((nx - 8 * k, yl[1] - 0.45 / PH * span, x1, yl[1]))
    done = set()
    for s in segs:
        r = s["leg"]; p_ = s["pts"]
        if s.get("hold") or plen(p_) < 0.5 / PW * xr: continue
        key = (round(p_[0][0], 2), round(p_[-1][0], 2))
        if key in done: continue
        done.add(key)
        if r["path_termination"] == "RF":
            m = p_[len(p_) // 2]; lab.fix(m[0], m[1], f"RF {plen(p_):.1f}")
        else:
            crs = r["magnetic_course"] if r["magnetic_course"] is not None else fr.mag(p_[0], p_[-1])
            lab.along(p_[0], p_[-1], f"{crs:03.0f}°" + ("" if r["path_termination"] in HEADING else f"  {plen(p_):.1f}"))
    info = {}
    for r in legs:
        f = r["waypoint_identifier"]
        if not f or f not in F: continue
        d = info.setdefault(f, dict(alt=None, spd=None, code=None))
        d["alt"] = d["alt"] or (alt_text(dict(alt=r["altitude1"], alt2=r["altitude2"], altd=r["altitude_description"])) if r["altitude1"] else None)
        if r["speed_limit"]: d["spd"] = f"MAX {r['speed_limit']} KT"
    for tr in enroute:
        last = routes[next(k_ for k_ in routes if k_[1] == tr)][-1]["waypoint_identifier"]
        if last in info: info[last]["code"] = f"({sid}.{tr})"
    for f, d in info.items():
        sub = "\n".join(x for x in (d["code"], d["spd"], d["alt"]) if x) or None
        lab.fix(*F[f], f, sub)
    for f in info: ax.plot(*F[f], marker=(4, 1, 45), color="k", ms=6, mfc="white", mew=0.8, zorder=10)
    for tr, q in ders.items(): lab.fix(*q, f"DER {tr[2:]}")
    seen = []
    for q in T0["peaks"]:
        if not (x0 + 0.05 * xr < q[0] < x1 - 0.05 * xr and yl[0] + 0.05 * span < q[1] < yl[1] - 0.05 * span): continue
        b = (q[0] - 2 * k, q[1] - 3 * k, q[0] + 26 * k, q[1] + 8 * k)
        if lab.cost(b) > 0 or any(math.dist(q[:2], o[:2]) < 0.15 * span for o in seen): continue
        seen.append(q); lab.block(b)
        if len(seen) == 6: break
    for px_, py_, h_ in seen:
        ax.plot(px_, py_, "k.", ms=3, zorder=8); ax.text(px_ + 3 * k, py_ + 2 * k, f"{h_}'", fontsize=5.2, zorder=8)
    ax.text(x1 - 0.04 / PW * xr, yl[0] + 0.03 / PH * span, "Terrain: Copernicus GLO-30 DEM", fontsize=4.0, ha="right", color="#777", zorder=8,
            bbox=dict(fc="white", ec="none", pad=0.3))
    # transitions + notes
    box(0.25, 0.25, 5.0, 1.0)
    lines = []
    for tr in enroute:
        rs = routes[next(k_ for k_ in routes if k_[1] == tr)]
        lines.append(f"{tr} TRANSITION ({sid}.{tr}): " + ", ".join(x for x in (leg_text(r) for r in rs if r["path_termination"] != "IF") if x) + ".")
    lines += [f"Special departure: no public FAA chart (d-TPP). Coding: Navigraph AIRAC {AIRAC}. Heading legs are drawn to an estimated length.",
              "Use of a special procedure normally requires specific authorization. Not for real-world navigation."]
    ln = [l for x in lines for l in wrap(x, 118)][:9]
    for i, l in enumerate(ln): t(0.32, 1.16 - i * 0.098, l, fontsize=5.1)
    out = pathlib.Path(out); out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out.with_suffix(".pdf")); fig.savefig(out.with_suffix(".png"), dpi=150); plt.close(fig)
    return out.with_suffix(".pdf")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pairs", nargs="+"); ap.add_argument("--top", type=int); ap.add_argument("--out", default=str(ROOT / "out" / "plates"))
    a = ap.parse_args()
    import shutil
    lib = ROOT / "library" / "charts"; lib.mkdir(parents=True, exist_ok=True)
    for apt, sid in zip(a.pairs[::2], a.pairs[1::2]):
        pdf = chart(apt, sid, pathlib.Path(a.out) / f"{apt}_SID-{sid}", a.top)
        shutil.copy2(pdf, lib / pdf.name)   # the app's Charts tab lists library/charts/<APT>_SID-<SID>.pdf as a departure
        print(f"{apt} {sid:7} -> {pdf}  (+ library/charts/{pdf.name})")


if __name__ == "__main__":
    main()
