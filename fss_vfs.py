"""FSS E-Jet navdata.vfs: read/write approaches. Decoded 2026-11-04 by comparing with the same AIRAC's Navigraph DB.

File: u32 index size; index entries (u32 len, path, u32 offset, u32 size) sorted by path; data (offsets count from the
end of the index). Paths: A/<region>/<apt> airport (with its SIDs, STARs, approaches), W/<region>/<id> enroute fix,
w/<region>.<apt>/<id> terminal fix, V/.. VOR, N/.. NDB, R/<region>.<apt>/RWxx runway. No checksums.
Every record starts with its 8-byte id = base-37 number (' '=0, 0-9=1-10, A-Z=11-36) of ident(5) region(2) airport(4)
type(1 digit: 4 enroute, 14 terminal, 8 VOR, 9 NDB, 15 runway, 6 airport, 21 approach).
Legs hold fix ids + lat/lon, never names: the FMS gets the name back from the id.
Approach list inside A/: u8 count, then per approach 37-byte header, missed group, final group, transitions.
"""
import json, math, os, pathlib, re, struct

AL = " 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
PT = {"IF": 0x0a, "CA": 0x0d, "CF": 0x0e, "DF": 0x0f, "TF": 0x10, "RF": 0x17, "VM": 0x1d, "HM": 0x1e, "HF": 0x20}
NAN = struct.pack("<f", float("nan"))[:2] and b"\x00\x00\xc0\x7f"
NAND = b"\x00\x00\x00\x00\x00\x00\xf8\x7f"
FT = 0.3048
NM = 1852.0
KT = 1852.0 / 3600   # speeds are stored in m/s
TIGHT_RF = 2.0       # NM: an approach with an RF this tight gets RNP 0.10 on the E-Jet (Kyle, e.g. KASE R33-J)


def S(s):
    return struct.pack("<I", len(s)) + s.encode("latin1")


def f32(v):
    return NAN if v is None else struct.pack("<f", v)


def fix_id(ident, region, apt, kind):
    v = 0
    for c in ident.ljust(5)[:5] + region.ljust(2)[:2] + (apt or "").ljust(4)[:4]:
        v = v * 37 + AL.index(c)
    return struct.pack("<Q", v * 37 + kind)


def decode_id(h8):
    v = struct.unpack("<Q", h8)[0]; dg = []
    while v:
        v, r = divmod(v, 37); dg.append(r)
    dg = [0] * (12 - len(dg)) + dg[::-1]
    s = "".join(AL[x] for x in dg[:-1])
    return s[:5].strip(), s[5:7].strip(), s[7:].strip(), dg[-1]


def vfs_name(ident):
    """Navigraph ident -> FSS procedure name: R01LZ -> R01L-Z; R08-Z, R10 and RNVA stay as they are."""
    return ident[:4] + "-" + ident[4] if re.fullmatch(r"[A-Z]\d\d[LRC][A-Z]", ident) else ident


def course(c):
    """Stored in -180..180."""
    if c is None:
        return None
    return c - 360 if c > 180 else c


def fixblock(f):
    return f["id"] + struct.pack("<dd", f["lat"], f["lon"])


def leg(L, trans, proc, apt):
    """One leg. L: pt, fix (dict id/lat/lon or None), turn, crs, dist (NM), dt, altd, alt, alt2, va, rnp, spd, desc,
    flyover, center (dict or None)."""
    pt = L["pt"]; desc = (L.get("desc") or "").ljust(4)
    turn = {"L": 1, "R": 2}.get(L.get("turn"), 0)
    b = bytes([3, PT[pt], 0, 1 if desc[1] == "Y" else 0, turn])
    b += f32(L["spd"] * KT if L.get("spd") else None)
    altd = L.get("altd")
    code = 0 if L.get("alt") is None else {"+": 2, "H": 2, "J": 2, "-": 3, "B": 4}.get(altd, 1)
    b += bytes([code]) + f32(None if L.get("alt") is None else L["alt"] * FT) + f32(None if L.get("alt2") is None else L["alt2"] * FT)
    fl = [0] * 5; i = {"A": 0, "C": 0, "D": 0, "B": 1, "I": 2, "F": 2, "M": 3}.get(desc[3])
    if i is not None:
        fl[i] = 1
    b += bytes(fl) + f32(L.get("rnp") or 0.0) + f32(L.get("va"))
    dist = (L.get("dist") or 0.0) * NM
    crs = course(L.get("crs"))
    # a runway fix also carries its threshold elevation (double, m)
    tail = lambda f: fixblock(f) + f.get("elev", bytes(8)) + bytes(8) + NAND * 3
    if pt in ("IF", "DF"):
        b += f32(None if L.get("dist") is None else dist) + f32(crs) + tail(L["fix"])
    elif pt in ("TF", "CF"):
        b += NAN + f32(dist) + NAN + b"\0" + NAN + f32(crs) + tail(L["fix"])
    elif pt == "RF":
        b += bytes([turn]) + f32(dist) + NAN + NAN + tail(L["fix"]) + fixblock(L["center"]) + bytes(8)
    elif pt == "CA":
        b += f32(crs)
    elif pt == "VM":
        b += f32(crs) + bytes(8) + NAND * 3
    elif pt in ("HM", "HF"):
        timed = L.get("dt") == "T"   # holds: leg time in seconds, or a distance
        b += bytes([0, turn]) + NAN + f32((L.get("dist") or 0) * 60 if timed else None) + f32(0.0 if timed else dist) + bytes([1 if timed else 0]) + NAN + f32(crs) + tail(L["fix"])
    else:
        raise ValueError(pt)
    return b + S(trans) + S(proc) + S(apt)


# ---------------------------------------------------------------- the file
class NoCon:
    """Stands in for a database connection: this format has none to close."""
    def close(self):
        pass


def read(path):
    b = pathlib.Path(path).read_bytes()
    isz = struct.unpack_from("<I", b, 0)[0]; p = 4; idx = {}
    while p < isz:
        n = struct.unpack_from("<I", b, p)[0]
        idx[b[p + 4:p + 4 + n].decode("latin1")] = struct.unpack_from("<II", b, p + 4 + n); p += 12 + n
    return dict(b=b, base=isz, idx=idx)


def rec(v, k):
    o, s = v["idx"][k]
    return v["b"][v["base"] + o:v["base"] + o + s]


def cycle(path):
    """AIRAC of a navdata.vfs (or a backup of it), from its cycle.json entry."""
    try:
        return json.loads(rec(read(path), "cycle.json")).get("cycle", "?")
    except (OSError, KeyError, ValueError, struct.error):
        return None


def write(path, v, changed, added, removed):
    """Rewrite the file: changed {path: bytes}, added {path: bytes}, removed {path}. Keeps the record order, index sorted."""
    b, base, idx = v["b"], v["base"], v["idx"]
    order = [k for k in sorted(idx, key=lambda k: idx[k][0]) if k not in removed]
    data, pos, offs = [], 0, {}
    for k in order + sorted(set(added) - set(idx)):
        d = changed.get(k) or added.get(k)
        if d is None:
            o, n = idx[k]; d = b[base + o:base + o + n]
        data.append(d); offs[k] = (pos, len(d)); pos += len(d)
    names = sorted(offs, key=lambda k: k.encode("latin1"))
    ix = b"".join(S(k) + struct.pack("<II", *offs[k]) for k in names)
    tmp = pathlib.Path(str(path) + ".am-tmp")
    with open(tmp, "wb") as f:
        f.write(struct.pack("<I", len(ix) + 4)); f.write(ix)
        for d in data:
            f.write(d)
    os.replace(tmp, path)


# ---------------------------------------------------------------- approach lists inside an airport record
def _str(d, p):
    n = struct.unpack_from("<I", d, p)[0]
    return d[p + 4:p + 4 + n].decode("latin1"), p + 4 + n


def _group(d, p, proc, apt):
    name, q = _str(d, p + 1)
    n = d[q]; q += 1; legs = 0
    tail = S(name) + S(proc) + S(apt)
    for _ in range(n):
        q = d.index(tail, q) + len(tail); legs += 1
    t = S(proc) + S(apt)
    if d[q:q + len(t)] != t:
        raise ValueError(f"{apt} {proc}: group {name} does not end where expected")
    return legs, q + len(t)


def walk(d, apt):
    """-> (start of the first approach, end of the last, [(name, start, end, legs)]) or None if the airport has no list."""
    m = re.search(rb"\x01\x0d\x04\x00\x00\x00MApp", d)
    if not m:
        return None
    st = m.start() - 37; p = st; out = []
    for _ in range(d[st - 1]):
        s0 = p; p += 37
        gname, q = _str(d, p + 2)
        tl = S(gname); proc, _ = _str(d, d.index(tl, q + 1) + len(tl))
        p += 1; n, p = _group(d, p, proc, apt); legs = n
        p += 2; p += 1 + 8 * d[p]; p += 1
        n, p = _group(d, p, proc, apt); legs += n
        p += 2; nt = d[p]; p += 1
        for _ in range(nt):
            n, p = _group(d, p, proc, apt); legs += n; p += 29
        out.append((proc, s0, p, legs))
    return st, p, out


class Skip(Exception):
    pass


def fix_names(idx):
    """ident -> paths of every fix with that ident."""
    names = {}
    for k in idx:
        if k[:2] in ("W/", "w/", "V/", "v/", "N/", "n/"):
            names.setdefault(k.rsplit("/", 1)[1], []).append(k)
    return names


def nm(a, b):
    return math.hypot((a[0] - b[0]) * 60, (a[1] - b[1]) * 60 * math.cos(math.radians(a[0])))


def locate(v, names, f, val, apt, reg):
    """A library fix -> dict(id, lat, lon[, elev]) from this file, or None when it isn't in it."""
    if f.startswith("RW"):
        k = f"R/{reg}.{apt}/{f}"
        if k not in v["idx"]:
            raise Skip(f"runway {f} is not in this navdata")
        r = rec(v, k); la, lo = struct.unpack_from("<dd", r, 8)
        return dict(id=r[:8], lat=la, lon=lo, elev=r[24:32])
    best = None
    for k in names.get(f, []):
        if k[0] in "wnv" and f".{apt}/" not in k:
            continue
        r = rec(v, k); la, lo = struct.unpack_from("<dd", r, 8); dist = nm((val["lat"], val["lon"]), (la, lo))
        if dist < 5 and (best is None or dist < best[0]):
            best = (dist, dict(id=r[:8], lat=la, lon=lo))
    return best[1] if best else None


def custom_record(v, f, val, apt, reg):
    """A terminal fix record for one of our own fixes: id, position, then the rest copied from a neighbour."""
    t = v.setdefault("tmpl", {}).get((reg, apt))
    if t is None:
        t = v["tmpl"][reg, apt] = next((k for k in v["idx"] if k.startswith(f"w/{reg}.{apt}/")), None) or next(k for k in v["idx"] if k.startswith(f"W/{reg}/"))
    return fix_id(f, reg, apt, 14) + struct.pack("<dd", val["lat"], val["lon"]) + rec(v, t)[24:]


def approach(p, fx, reg):
    """Library procedure -> (FSS name, the bytes of the whole approach)."""
    apt, ident = p["airport"], p["ident"]; proc = vfs_name(ident)
    legs = p["legs"]; final = [L for L in legs if L["route_type"] != "A"]
    mi = next((i for i, L in enumerate(final) if L["fix"] and (L["fix"].startswith("RW") or (L.get("desc") or "").ljust(4)[3] == "M")), None)
    if mi is None:
        raise Skip("no missed approach point")
    faf = next((L for L in final[:mi] if (L.get("desc") or "").ljust(4)[3] == "F"), None) or (final[mi - 1] if mi else final[mi])
    mp = final[mi]
    m = re.fullmatch(r"[A-Z](\d\d)([LRC]?)-?([A-Z]?)", ident)
    rw, side, sfx = (int(m[1]), ord(m[2]) if m[2] else 0, ord(m[3]) if m[3] else 0) if m else (0, 0, 0)
    rwb = bytes([rw, side])

    tight = lambda ls: any(L["pt"] == "RF" and (L.get("radius") or 9) <= TIGHT_RF for L in ls)
    t_app = tight(legs)

    def L2(L, rnp):
        return dict(L, fix=fx.get(L["fix"]), center=fx.get(L.get("center")), rnp=rnp)

    def group(t, name, ls, rnp):
        return bytes([t]) + S(name) + bytes([len(ls)]) + b"".join(leg(L2(L, rnp), name, proc, apt) for L in ls) + S(proc) + S(apt)

    m_ft = lambda L: None if L.get("alt") is None else L["alt"] * FT
    base = ident.split("-")[0] if "-" in ident else (ident[:4] if vfs_name(ident) != ident else ident)
    out = fix_id(base, "", apt, 21) + bytes([3, rw, side, 10, sfx, 1, 0, 1, 0]) + fx[faf["fix"]]["id"]
    out += f32(course(mp.get("crs"))) + f32(m_ft(faf)) + f32(m_ft(mp))
    out += b"\x01" + group(0x0d, "MApp", final[mi + 1:], 0.1 if tight(final[mi + 1:]) else 1.0) + rwb + b"\x01" + fx[mp["fix"]]["id"]
    out += b"\x01" + group(0x0c, "Final", final[:mi + 1], 0.1 if t_app else 0.3) + rwb
    trans = {}
    for L in legs:
        if L["route_type"] == "A":
            trans.setdefault(L["trans"], []).append(L)
    out += bytes([len(trans)])
    for t in sorted(trans):
        out += group(0x0b, t, trans[t], 0.1 if tight(trans[t]) else 1.0) + bytes(29)
    return proc, out


def sidecar(path):
    return pathlib.Path(str(path) + ".am.json")


def apply(path, lib, dry, withdrawn=()):
    """Write the library into a navdata.vfs. A sidecar lists what we added, so a re-apply replaces it and an approach
    that left the library goes away. Airports without an approach list can't take new ones (location unknown)."""
    v = read(path); idx = v["idx"]
    side = sidecar(path)
    old = json.loads(side.read_text()) if side.exists() else {}
    if old.get("cycle") != json.loads(rec(v, "cycle.json")).get("cycle"):
        old = {}   # a new AIRAC replaced the file: nothing of ours is in it
    ours = set(old.get("fixes", []))
    names = fix_names([k for k in idx if k not in ours])   # our own fixes never count as official ones
    A = {k.split("/")[2]: k for k in idx if k.startswith("A/")}
    by = {}
    for _, p, _ in lib:
        by.setdefault(p["airport"], []).append(p)
    for a in old.get("procs", {}):
        by.setdefault(a, [])
    changed, added, done = {}, {}, {}
    for apt, ps in sorted(by.items()):
        if apt not in A:
            print(f"  {apt}: not in this navdata - skipped"); continue
        reg = A[apt].split("/")[1]; d = rec(v, A[apt]); w = walk(d, apt)
        if w is None:
            print(f"  {apt}: no approach list in the E-Jet data - {len(ps)} approach(es) skipped"); continue
        st, end, out = w
        blocks = {n: d[s:e] for n, s, e, _ in out}
        for n in old.get("procs", {}).get(apt, []):
            blocks.pop(n, None)
        for p in ps:
            try:
                fx, new = {}, []
                for f, val in p["fixes"].items():
                    x = locate(v, names, f, val, apt, reg)
                    if x is None:
                        path_ = f"w/{reg}.{apt}/{f}"
                        added[path_] = custom_record(v, f, val, apt, reg); new.append(f)
                        x = dict(id=added[path_][:8], lat=val["lat"], lon=val["lon"])
                    fx[f] = x
                name, blk = approach(p, fx, reg)
            except Skip as e:
                print(f"  {apt} {p['ident']:6} skipped - {e}"); continue
            blocks[name] = blk; done.setdefault(apt, []).append(name)
            print(f"  {apt} {name:7} {len(p['legs']):2} legs written; custom fixes: {', '.join(new) or '-'}")
        if len(blocks) > 127:
            raise SystemExit(f"{apt}: too many approaches")
        changed[A[apt]] = d[:st - 1] + bytes([len(blocks)]) + b"".join(blocks[k] for k in sorted(blocks)) + d[end:]
    removed = {k for k in old.get("fixes", []) if k not in added}
    if not dry:
        write(path, v, changed, added, removed)
        side.write_text(json.dumps(dict(cycle=json.loads(rec(v, "cycle.json")).get("cycle"), procs=done, fixes=sorted(added)), indent=0))
        chk = read(path)
        for k in changed:
            apt = k.split("/")[2]
            if walk(rec(chk, k), apt) is None:
                raise SystemExit(f"{apt}: written record does not read back")
        print(f"  verified: {len(changed)} airports read back, {len(chk['idx'])} index entries")


def check(path, lib, v=None):
    """[(state, detail)] per library procedure."""
    v = v or read(path); A = {k.split("/")[2]: k for k in v["idx"] if k.startswith("A/")}; cache = {}; res = []
    for _, p, _ in lib:
        apt = p["airport"]
        if apt not in cache:
            cache[apt] = walk(rec(v, A[apt]), apt) if apt in A else None
        w = cache[apt]
        if w is None:
            res.append(("NA", "this airport has no approach list in the E-Jet data")); continue
        have = {n: legs for n, _, _, legs in w[2]}; name = vfs_name(p["ident"])
        if name not in have:
            res.append(("MISSING", ""))
        else:
            res.append(("OK", "") if have[name] == len(p["legs"]) else ("DIFFERENT", f"{have[name]} legs vs {len(p['legs'])} in library"))
    return res
