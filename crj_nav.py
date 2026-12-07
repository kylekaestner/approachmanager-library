"""Aerosoft CRJ navdata (decoded 2026-11-04): plain text under <pkg>/work/Data/NavData.
Proc/<ICAO>.txt holds blocks separated by a blank line: SID, STAR, then per approach APPTR,<ident>,<rwy>,<trans> and
FINAL,<ident>,<rwy>,<type>,<legs up to the MAP>. One leg per line, the fix's name and position are in the line.
RF legs name their centre fix, which must be in Waypoints.txt (ident,lat,lon,region,flag; sorted by ident).
apply() keeps am-crj.json: what we added, and the original blocks of approaches we replaced.
"""
import bisect, json, math, pathlib, re

SPD = {"-": 1, "+": 2, "@": 3}


def altc(L):
    if L.get("alt") is None:
        return 0, 0, 0
    d = (L.get("altd") or "").strip()
    code = {"+": 2, "H": 2, "J": 2, "-": 3, "B": 4}.get(d, 1)
    return code, L["alt"], (L.get("alt2") or 0) if code == 4 else 0


def tail(L, rnp, timed=None):
    """altitude, speed, flags, ... rnp - the end of every leg line."""
    c, a, a2 = altc(L)
    spd = L.get("spd") or 0
    desc = (L.get("desc") or "").ljust(4)
    flag = {"A": 1, "B": 1, "C": 1, "D": 1, "F": 2, "M": 3}.get(desc[3], 0)
    f = [c, a, a2, SPD.get(L.get("spdd"), 1) if spd else 0, spd, 0, flag, 1 if desc[1] == "Y" else 0]
    if timed is not None:
        f.append(timed)
    return ",".join(map(str, f)) + "," + (f"{rnp:.2f}" if rnp else " ")


def line(L, pos, nxt_crs=None, rnp=None):
    """One leg. pos: position of each fix by ident, L: a library leg."""
    pt = L["pt"]; f = L.get("fix"); turn = {"L": 1, "R": 2}.get(L.get("turn"), 0)
    ll = f"{f},{pos[f][0]:.6f},{pos[f][1]:.6f}" if f else ""
    crs = L.get("crs") or 0.0; dist = L.get("dist") or 0.0
    if pt == "IF":
        return f"IF,{ll}, ,0.0,0.0,{tail(L, rnp)}"
    if pt == "TF":
        return f"TF,{ll},{turn}, ,0.0,0.0,{crs:.1f},{dist:.1f},{tail(L, rnp)}"
    if pt == "DF":
        return f"DF,{ll},{turn}, ,0.0,0.0,{tail(L, rnp)}"
    if pt == "RF":
        return f"RF,{ll},{turn},{L['center']},{(crs if nxt_crs is None else nxt_crs):.1f},{L.get('radius') or 0.0:.1f},{tail(L, rnp)}"
    if pt == "CA":
        return f"CA,{turn},{crs:.1f},{tail(L, rnp)}"
    if pt == "VM":
        return f"VM,0,0,{turn},{crs:.1f},{tail(L, rnp)}"
    if pt in ("HM", "HF"):
        t = L.get("dt") == "T"
        return f"{pt},{ll},{turn}, ,0.0,0.0,{crs:.1f},{dist * 60 if t else dist:.1f},{tail(L, rnp, 1 if t else None)}"
    raise ValueError(pt)


def bearing(a, b, magvar):
    dy = b[0] - a[0]; dx = (b[1] - a[1]) * math.cos(math.radians(a[0]))
    return (math.degrees(math.atan2(dx, dy)) - magvar) % 360


def lines(legs, pos, magvar, rnps):
    """Leg lines of one block; an RF line carries the course on to the next fix."""
    out = []
    for i, L in enumerate(legs):
        n = next((x["fix"] for x in legs[i + 1:i + 2] if x.get("fix")), None)
        nc = bearing(pos[L["fix"]], pos[n], magvar) if L["pt"] == "RF" and n else None
        out.append(line(L, pos, nc, rnps[i]))
    return out


def blocks_of(p):
    """Library procedure -> [block text] (APPTR blocks in name order, then FINAL)."""
    ident = p["ident"]; legs = p["legs"]; pos = {f: (v["lat"], v["lon"]) for f, v in p["fixes"].items()}
    mv = p.get("magvar") or 0
    m = re.fullmatch(r"[A-Z](\d\d[LRC]?)-?[A-Z]?", ident)
    rw = m[1] if m else "ALL"
    final = [L for L in legs if L["route_type"] != "A"]
    mi = next((i for i, L in enumerate(final) if L["fix"] and (L["fix"].startswith("RW") or (L.get("desc") or "").ljust(4)[3] == "M")), len(final) - 1)
    rn = lambda L, r: None if L["pt"] in ("IF", "CA", "VM", "HM", "HF") else r
    out = []; trans = {}
    for L in legs:
        if L["route_type"] == "A":
            trans.setdefault(L["trans"], []).append(L)
    for t in sorted(trans):
        out.append("\r\n".join([f"APPTR,{ident},{rw},{t}"] + lines(trans[t], pos, mv, [rn(L, 1.0) for L in trans[t]])))
    r = [rn(L, 0.3 if i <= mi else 1.0) for i, L in enumerate(final)]
    out.append("\r\n".join([f"FINAL,{ident},{rw},G,{mi + 1}"] + lines(final, pos, mv, r)))
    return out


def name_of(block):
    h = block.split("\r\n", 1)[0].split(",")
    return h[1] if h[0] in ("APPTR", "FINAL") else None


def cycle(root):
    try:
        return json.loads((pathlib.Path(root) / "cycle.json").read_text()).get("cycle", "?")
    except (OSError, ValueError):
        return None


def read_blocks(f):
    return [b.strip("\r\n") for b in f.read_bytes().decode("latin1").split("\r\n\r\n") if b.strip()] if f.exists() else []


def write_blocks(f, bs):
    if not bs:   # an airport file only we had made
        return f.unlink(missing_ok=True)
    f.write_bytes("".join(b.strip("\r\n") + "\r\n\r\n" for b in bs).encode("latin1"))


def order(bs, new=()):
    """SIDs and STARs as they are, then approaches by ident, each one's APPTR blocks before its FINAL."""
    head = [b for b in bs if name_of(b) is None]
    app = [b for b in bs if name_of(b) is not None]
    seen = {}
    for x in app:   # idents stay in the file's own order, new ones go in by name; blocks of one ident stay together
        seen.setdefault(name_of(x), []).append(x)
    names = list(seen)
    for n in list(seen):   # our approaches were appended at the end: move each to its place by name
        if n in new:
            names.remove(n); names.insert(next((i for i, m in enumerate(names) if m > n), len(names)), n)
    return head + [x for n in names for x in sorted(seen[n], key=lambda b: b.startswith("FINAL"))]


def apply(wpt, lib, dry):
    """wpt: the Waypoints.txt path. Removes what the sidecar says we added, then writes the library."""
    root = pathlib.Path(wpt).parent; proc = root / "Proc"; side = root / "am-crj.json"
    old = json.loads(side.read_text()) if side.exists() else {}
    if old.get("cycle") != cycle(root):
        old = {}   # a new AIRAC replaced the data: nothing of ours is in it
    by = {}
    for _, p, _ in lib:
        by.setdefault(p["airport"], []).append(p)
    for a in old.get("procs", {}):
        by.setdefault(a, [])
    apts = (root / "Airports.txt").read_bytes()
    text = pathlib.Path(wpt).read_bytes().decode("latin1").split("\r\n")
    ours = set(old.get("lines", []))
    text = [l for l in text if l and l not in ours]
    region = {}
    for l in text:
        w = l.split(",")
        if len(w) > 3 and w[3].strip():
            region.setdefault(w[0], w[3])
    done, orig, fixes = {}, {}, {}
    for apt, ps in sorted(by.items()):
        f = proc / f"{apt}.txt"
        if ps and f"\nA,{apt},".encode() not in apts:
            print(f"  {apt}: not in this navdata - skipped"); continue
        bs = read_blocks(f)
        gone = set(old.get("procs", {}).get(apt, []))
        bs = [b for b in bs if name_of(b) not in gone] + old.get("orig", {}).get(apt, [])
        for p in ps:
            ident = p["ident"]
            orig_here = [b for b in bs if name_of(b) == ident]
            if orig_here:
                orig.setdefault(apt, []).extend(orig_here)
                bs = [b for b in bs if name_of(b) != ident]
            bs += blocks_of(p); done.setdefault(apt, []).append(ident)
            new = [n for n, v in p["fixes"].items() if v.get("add")]
            reg = next((region[n] for n, v in p["fixes"].items() if not v.get("add") and n in region), "K2")
            for n in new:
                fixes[n] = (p["fixes"][n]["lat"], p["fixes"][n]["lon"], reg)
            print(f"  {apt} {ident:6} {len(p['legs']):2} legs written; custom fixes: {', '.join(new) or '-'}")
        if not dry:
            write_blocks(f, order(bs, {p["ident"] for p in ps} | set(old.get("orig", {}).get(apt, []) and [name_of(x) for x in old["orig"][apt]])))
    # our own fixes in Waypoints.txt (RF centres need them): old ones out, current ones in, sorted by ident
    add = sorted(f"{n},{v[0]:.6f},{v[1]:.6f},{v[2]},1" for n, v in fixes.items())
    if not dry:
        keys = [l.split(",", 1)[0] for l in text]
        for l in add:
            i = bisect.bisect_right(keys, l.split(",", 1)[0]); keys.insert(i, l.split(",", 1)[0]); text.insert(i, l)
        pathlib.Path(wpt).write_bytes(("\r\n".join(text) + "\r\n").encode("latin1"))
        side.write_text(json.dumps(dict(cycle=cycle(root), procs=done, orig=orig, lines=add), indent=0))
    print(f"  {sum(map(len, done.values()))} approaches, {len(add)} custom fixes")


def check(wpt, lib):
    """[(state, detail)] per library procedure."""
    root = pathlib.Path(wpt).parent; cache = {}; res = []
    for _, p, _ in lib:
        apt = p["airport"]
        if apt not in cache:
            cache[apt] = read_blocks(root / "Proc" / f"{apt}.txt")
        mine = [b for b in cache[apt] if name_of(b) == p["ident"]]
        if not mine:
            res.append(("MISSING", "")); continue
        n = sum(b.count("\r\n") for b in mine)
        res.append(("OK", "") if n == len(p["legs"]) else ("DIFFERENT", f"{n} legs vs {len(p['legs'])} in library"))
    return res
