"""Approach Manager: keeps all custom approaches in library/ and puts them into every nav database on this PC.

    python approach_manager.py scan   [--root DIR ...]   find nav databases, show AIRAC + which library procedures they hold
    python approach_manager.py status [--root DIR ...]   per procedure: OK / DIFFERENT / MISSING in each database
    python approach_manager.py apply [--dry-run] [--only PKG]                 write the library into the PMDG databases
    python approach_manager.py backups pmdg-aircraft-738                       list a database's backups
    python approach_manager.py restore pmdg-aircraft-738 <backup file name>    put one back (current DB is saved first)
    python approach_manager.py list                      the library
    python approach_manager.py specials pmdg-aircraft-738 [--airport KASE]   hidden company/special procedures (no FAA chart)
    python approach_manager.py show KASE L15 [R15-N ...] / hide KASE L15      show them in the PMDG FMC (on the next apply)
    python approach_manager.py paths                     every path the app uses (library, Community, SDK, database roots)
    python approach_manager.py sim [--build [--install]]  sim navdata package for default aircraft (--build starts MSFS!)
    python approach_manager.py sim --remove              take the sim package out of Community again
    python approach_manager.py publish [--build-sim] [--to DIR] [--repo owner/name]   stage/upload a library release
    python approach_manager.py publish --upload          upload the newest staged release again (no rebuild)
    python approach_manager.py update [--check] [--source github:owner/repo|DIR]      pull the latest library release
    python approach_manager.py import-nj KSBA R25-V [--name "RNAV Visual 25"] [--expiring]  decode a NetJets approach into the library
    python approach_manager.py import-build build/build_hcr.json [--source "..."]  copy an existing build JSON into the library

--root replaces the default search roots (use it to test on copies). config.json may add "extra_roots".
scan/status open every database read-only (immutable), so they never modify an aircraft database.
Personal sim use only - see CLAUDE.md / PLAN.md.
"""
import argparse, json, math, os, pathlib, re, shutil, sqlite3, subprocess, sys, time

VERSION = "1.3.36"  # bump before building a new installer (installer\build.ps1)
HERE = pathlib.Path(__file__).resolve().parent
LIB = HERE / "library"  # the desktop app points this at its own library folder
sys.path.insert(0, str(HERE))
import fss_vfs  # FSS E-Jet navdata.vfs reader/writer
import crj_nav  # Aerosoft CRJ text navdata reader/writer
CONFIG = HERE / "config.json"
NJ_CYCLE = "2611"

DFD_V1 = {"tbl_iaps", "tbl_terminal_waypoints", "tbl_header"}            # PMDG (Navigraph DFD v1) - writable
DFD_V2 = {"tbl_pf_iaps", "tbl_pc_terminal_waypoints", "tbl_hdr_header"}  # iniBuilds etc. (DFD v2) - read-only for now


# ---------------------------------------------------------------- library
def library(lib=None):
    """[(folder name, procedure dict, meta dict)] for every library/<APT>_<IDENT>/procedure.json."""
    out = []
    for d in sorted(pathlib.Path(lib or LIB).glob("*/procedure.json")):
        spec = json.loads(d.read_text())
        meta_f = d.parent / "meta.json"
        meta = json.loads(meta_f.read_text()) if meta_f.exists() else {}
        for p in spec.values():
            out.append((d.parent.name, p, meta))
    return out


def save_entry(p, meta, force):
    folder = LIB / f"{p['airport']}_{p['ident']}"
    if (folder / "procedure.json").exists() and not force:
        sys.exit(f"{folder.name} already in the library (use --force to overwrite)")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "procedure.json").write_text(json.dumps({f"{p['airport']} {p['ident']}": p}, indent=1))
    old = json.loads((folder / "meta.json").read_text()) if (folder / "meta.json").exists() else {}
    (folder / "meta.json").write_text(json.dumps({**old, **meta}, indent=1))
    add = [f for f, v in p["fixes"].items() if v.get("add")]
    print(f"{folder.name}: {len(p['legs'])} legs, {len(p['fixes'])} fixes ({len(add)} custom: {', '.join(add) or '-'})")


def cmd_import_nj(a):
    tmp = LIB / f".tmp_{a.airport}_{a.ident}.json"
    LIB.mkdir(exist_ok=True)
    r = subprocess.run([sys.executable, "tools/nj_to_build.py", a.airport, a.ident, str(tmp)] + (["BLE"] if a.expiring else []), cwd=HERE, capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr or r.stdout)
    p = next(iter(json.loads(tmp.read_text()).values())); tmp.unlink()
    save_entry(p, dict(name=a.name or p.get("name") or p["ident"], source=f"Coded procedure data, AIRAC {NJ_CYCLE}" + (" (previous-cycle coding)" if a.expiring else ""),
                       cycle=NJ_CYCLE, chart=a.chart, notes=a.notes or "",
                       plate=dict(magvar=p["magvar"])), a.force)


def cmd_import_build(a):
    spec = json.loads(pathlib.Path(a.file).read_text())
    for key, p in spec.items():
        if a.key and key != a.key:
            continue
        save_entry(p, dict(name=a.name or p.get("name") or p["ident"], source=a.source, cycle=a.cycle, chart=a.chart,
                           notes=a.notes or "", plate=dict(magvar=p["magvar"])), a.force)


# ---------------------------------------------------------------- hidden specials
# Navigraph carries company/special procedures (no public FAA chart, e.g. KASE L15) with aircraft_category NULL,
# so the PMDG FMC hides them. library/unhide.json lists the ones to show; apply sets them to 'J'.
def unhide_file():
    return LIB / "unhide.json"


def load_unhide():
    """Specials to show in the PMDG FMC. Until a user marks or hides any (no unhide.json yet), the default is every US
    approach with no public FAA chart (library/nonpublic.json) - the ones that have plates - unless the setting
    specials_default is off. Marking anything saves the user's own list, starting from this default."""
    f = unhide_file()
    if f.exists():
        return sorted(json.loads(f.read_text()))
    return default_unhide() if settings().get("specials_default", True) else []


def default_unhide():
    f = LIB / "nonpublic.json"
    try:
        procs = json.loads(f.read_text()).get("procs", {}) if f.exists() else {}
    except (OSError, ValueError):
        return []
    return sorted(k for k in procs if is_us(k.split()[0]))


def save_unhide(items):
    LIB.mkdir(exist_ok=True)
    unhide_file().write_text(json.dumps(sorted(set(items)), indent=1))


def sidecar(path):
    """Per-database record of the specials Approach Manager un-hid there: {airac, procs}."""
    return path.with_name(path.name + ".am-unhidden.json")


def hidden_specials(con, airport=None):
    """[(airport, ident, legs, visible)] - procedures whose rows are all NULL (hidden) or that we un-hid (now all 'J')."""
    q = ("select airport_identifier, procedure_identifier, count(*), sum(aircraft_category is null), sum(aircraft_category='J')"
         " from tbl_iaps" + (" where airport_identifier=?" if airport else "") + " group by 1, 2")
    rows = con.execute(q, (airport,) if airport else ()).fetchall()
    return [(a, p, n) for a, p, n, nulls, _ in rows if nulls == n]


def is_us(apt):
    """US airport ident: K/P ICAO (incl. Alaska, Hawaii, Pacific), Puerto Rico / Virgin Islands, or an FAA local id like 04TT."""
    return (len(apt) == 4 and apt[0] in "KP") or apt[:2] in ("TJ", "TI") or \
        (any(c.isdigit() for c in apt) and not (len(apt) == 4 and apt[0] == "C"))


def special_state(db, key):
    """Status of one shown special in a database, like check(): OK = visible in the FMC."""
    apt, ident = key.split()
    if db["schema"] != "DFD v1":
        return "OK", ""
    rows = db["con"].execute("select aircraft_category from tbl_iaps where airport_identifier=? and procedure_identifier=?", (apt, ident)).fetchall()
    if not rows:
        return "MISSING", "not in this AIRAC any more"
    hidden = sum(r[0] is None for r in rows)
    return ("DIFFERENT", "hidden in the FMC (aircraft_category NULL) - Apply shows it") if hidden else ("OK", "")


def apply_unhide(con, path, airac, dry, write):
    want, lib = set(load_unhide()), {f"{p['airport']} {p['ident']}" for _, p, _ in library()}
    sc = sidecar(path)
    old = json.loads(sc.read_text()) if sc.exists() else {}
    done = set(old.get("procs", [])) if str(old.get("airac")) == str(airac) else set()  # a new AIRAC starts hidden again
    for key in sorted(done - want):  # no longer wanted: back to hidden
        apt, ident = key.split()
        write("UPDATE tbl_iaps SET aircraft_category=NULL WHERE airport_identifier=? AND procedure_identifier=? AND aircraft_category='J'", (apt, ident))
        print(f"  {key:12} hidden again"); done.discard(key)
    for key in sorted(want):
        apt, ident = key.split()
        if key in lib:
            print(f"  {key:12} skipped - the library has its own version"); continue
        n = con.execute("select count(*) from tbl_iaps where airport_identifier=? and procedure_identifier=? and aircraft_category is null", (apt, ident)).fetchone()[0]
        if n:
            write("UPDATE tbl_iaps SET aircraft_category='J' WHERE airport_identifier=? AND procedure_identifier=? AND aircraft_category IS NULL", (apt, ident))
            print(f"  {key:12} shown in FMC ({n} legs)"); done.add(key)
        elif not con.execute("select 1 from tbl_iaps where airport_identifier=? and procedure_identifier=?", (apt, ident)).fetchone():
            print(f"  {key:12} not in this database (AIRAC {airac})")
    if not dry:
        sc.write_text(json.dumps(dict(airac=str(airac), procs=sorted(done)), indent=1))


def cmd_specials(a):
    db = pick_db(a); con = open_ro(db["path"]); shown = set(load_unhide())
    sc = sidecar(db["path"]); vis = set(json.loads(sc.read_text()).get("procs", [])) if sc.exists() else set()
    rows = [r for r in hidden_specials(con, a.airport) if a.all or is_us(r[0])]
    rows += [(k.split()[0], k.split()[1], None) for k in sorted(vis) if not a.airport or k.startswith(a.airport + " ")]
    for apt, ident, n in sorted(rows):
        key = f"{apt} {ident}"
        state = "shown" if key in vis else "to show (apply)" if key in shown else "hidden"
        print(f"  {key:12} {proc_name(ident):22} {state}")


def cmd_show_hide(a):
    items = set(load_unhide())
    for k in (f"{a.airport} {i}" for i in a.ident):
        items.add(k) if a.cmd == "show" else items.discard(k)
    save_unhide(items)
    print(f"{len(items)} specials set to show: {', '.join(sorted(items)) or '-'}\nRun apply (with MSFS closed) to write it.")


TYPES = {"I": "ILS", "L": "LOC", "B": "LOC BC", "X": "LDA", "U": "SDF", "R": "RNAV", "H": "RNAV (RNP)", "P": "GPS",
         "V": "VOR", "S": "VOR", "D": "VOR/DME", "N": "NDB", "Q": "NDB/DME", "T": "TACAN", "J": "GLS", "G": "IGS"}
CIRCLING = {"RNV": "RNAV", "VOR": "VOR", "VDM": "VOR/DME", "NDB": "NDB", "NDM": "NDB/DME", "LOC": "LOC", "LDM": "LOC/DME",
            "LDA": "LDA", "GPS": "GPS", "TCN": "TACAN", "LBC": "LOC BC", "SDF": "SDF"}


def airac_cycle(day=None):
    """-> ('2612', effective date) for the AIRAC cycle in force on `day` (default today). Cycles are 28 days apart
    from 1901 = 2019-01-03; the number is YY + the cycle's index within the year of its effective date."""
    import datetime as dt
    day, ref = day or dt.date.today(), dt.date(2019, 1, 3)
    eff = ref + dt.timedelta(days=(day - ref).days // 28 * 28)
    first = ref + dt.timedelta(days=-(-(dt.date(eff.year, 1, 1) - ref).days // 28) * 28)   # first cycle of that year
    return f"{eff.year % 100:02d}{(eff - first).days // 28 + 1:02d}", eff


def proc_name(ident):
    """ARINC approach ident -> chart-style name: L15 'LOC Rwy 15', R15-N 'RNAV N Rwy 15', LDME 'LOC/DME-E', R08RV 'RNAV V Rwy 08R'."""
    m = re.fullmatch(r"([A-Z])(\d\d)([LRC]?)-?([A-Z]?)", ident)
    if m:
        return f"{TYPES.get(m.group(1), m.group(1))}{' ' + m.group(4) if m.group(4) else ''} Rwy {m.group(2)}{m.group(3)}"
    if len(ident) == 4 and ident[:3] in CIRCLING:
        return f"{CIRCLING[ident[:3]]}-{ident[3]}"
    return ident


def cmd_list(a):
    for name, p, meta in library():
        add = sum(bool(v.get("add")) for v in p["fixes"].values())
        print(f"{name:14} {meta.get('name', ''):24} {len(p['legs']):3} legs  {add:2} custom fixes  {meta.get('source', '')}")


# ---------------------------------------------------------------- databases
def lnk_target(f):
    """Target path of a Windows shortcut (.lnk) - just the LinkInfo local path, enough for folder shortcuts."""
    try:
        b = pathlib.Path(f).read_bytes()
        flags = int.from_bytes(b[0x14:0x18], "little"); pos = 0x4C
        if flags & 1:   # HasLinkTargetIDList
            pos += 2 + int.from_bytes(b[pos:pos + 2], "little")
        if not flags & 2:   # no LinkInfo
            return None
        li = b[pos:]; hdr = int.from_bytes(li[4:8], "little")
        def cstr(off, wide=False):
            if wide:
                end = off
                while li[end:end + 2] != b"\0\0": end += 2
                return li[off:end].decode("utf-16-le")
            return li[off:li.index(b"\0", off)].decode("mbcs" if sys.platform == "win32" else "latin-1")
        base = cstr(int.from_bytes(li[0x1C:0x20], "little"), True) if hdr >= 0x24 else cstr(int.from_bytes(li[16:20], "little"))
        suffix = cstr(int.from_bytes(li[24:28], "little"))
        return pathlib.Path(base + suffix) if base else None
    except (OSError, ValueError, IndexError):
        return None


def link_target(p):
    """Target folder of a junction/symlink, read from the link itself (os.readlink) so the link is never traversed.
    None if p is not a link or its target isn't a reachable folder."""
    try:
        st = os.lstat(p)
    except OSError:
        return None
    if not getattr(st, "st_file_attributes", 0) & 0x400:   # FILE_ATTRIBUTE_REPARSE_POINT
        return None
    try:
        t = os.readlink(p)
    except (OSError, ValueError):
        return None
    for pre in ("\\\\?\\UNC\\", "\\\\?\\", "\\??\\"):
        if t.startswith(pre):
            t = ("\\\\" if "UNC" in pre else "") + t[len(pre):]
    t = pathlib.Path(t) if os.path.isabs(t) else (pathlib.Path(p).parent / t)
    try:
        return t if t.is_dir() else None
    except OSError:
        return None


def real_dir(p):
    """A folder as MSFS/Explorer sees it: follows junctions/symlinks, and folder shortcuts (X.lnk standing in for X)."""
    p = pathlib.Path(p)
    t = link_target(p)
    if t is not None:   # junction/symlink: go straight to its target, never through it - Windows refuses to traverse
        return t        # an "untrusted mount point" (error 448), which is how Xbox/Game Pass LocalState links show up
    try:
        if p.is_dir():
            # a shell "folder shortcut": a folder holding target.lnk (+ desktop.ini) - Explorer shows the target's
            # contents under this name, but the files really live at the target
            t = lnk_target(p / "target.lnk") if (p / "target.lnk").exists() else None
            if t and t.is_dir():
                return pathlib.Path(os.path.realpath(t))
            return pathlib.Path(os.path.realpath(p))
    except OSError:
        pass
    lnk = p.with_name(p.name + ".lnk")
    t = lnk_target(lnk) if lnk.exists() else None
    return pathlib.Path(os.path.realpath(t)) if t and t.is_dir() else p


def store_dirs():
    """MS Store / Xbox MSFS app folders (2024: Microsoft.Limitless_8wekyb3d8bbwe, 2020: Microsoft.FlightSimulator_...),
    matched by pattern in case the package name differs on a PC."""
    pk = pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "Packages"
    found = []
    for pat in ("Microsoft.Limitless_*", "*Limitless*", "Microsoft.FlightSimulator_*", "*FlightSimulator*"):
        try:
            found += [d for d in sorted(pk.glob(pat)) if d not in found]
        except OSError:
            pass
    return found or [pk / "Microsoft.Limitless_8wekyb3d8bbwe", pk / "Microsoft.FlightSimulator_8wekyb3d8bbwe"]


def default_roots():
    env = os.environ.get
    roots = [pathlib.Path(env("APPDATA", "")) / "Microsoft Flight Simulator 2024" / "WASM",
             pathlib.Path(env("APPDATA", "")) / "Microsoft Flight Simulator" / "WASM",
             pathlib.Path(env("APPDATA", "")) / "Microsoft Flight Simulator" / "Packages"]   # MSFS 2020 Steam: Packages\<pkg>\work
    for d in store_dirs():   # Store/Xbox: WASM normally in LocalState, some installs use LocalCache; either may be a link
        for sub in ("LocalState", "LocalCache"):
            r = real_dir(d / sub)
            roots += [r / "WASM", r / "packages"] if "flightsimulator_" in d.name.lower() else [r / "WASM"]
    if CONFIG.exists():
        roots += [pathlib.Path(os.path.expandvars(r)) for r in json.loads(CONFIG.read_text()).get("extra_roots", [])]
    return roots


def open_ro(path):
    # immutable=1: no locks, no journal, nothing written - safe even if the sim has the file open
    return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)


SCAN_NOTES = []   # nav databases the last scan could not read, and why (shown in the app's log)


def find_databases(roots):
    """Yield dicts describing every SQLite file under roots that holds Navigraph DFD tables."""
    SCAN_NOTES.clear()
    for root in roots:
        if not root.is_dir():
            continue
        # Add-on nav databases always sit in <aircraft>/work/NavigationData (Steam and Xbox/Store, 2024: WASM/MSFS2024/<pkg>,
        # 2020: Packages/<pkg>) - look exactly there instead of walking folders. Anything elsewhere is for deep_find
        # (Diagnostics / built-in-only installs) or Settings > Add nav database file.
        base = pathlib.Path(os.path.realpath(root))
        try:
            hits = sorted(set(base.glob("*/work/NavigationData/*")) | set(base.glob("*/*/work/NavigationData/*")))
        except OSError:
            continue
        for path in hits:
            fn = path.name
            if ".bak" in fn.lower() or fn.lower().endswith(("-journal", "-wal", "-shm", ".lock")) or not path.is_file():
                continue
            navdb = fn.lower().endswith((".s3db", ".sqlite", ".db"))
            try:
                with open(path, "rb") as fh:
                    if fh.read(16) != b"SQLite format 3\x00":
                        continue
                con = open_ro(path)
                tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
                if DFD_V1 <= tables:
                    schema, airac = "DFD v1", con.execute("select current_airac from tbl_header").fetchone()[0]
                elif DFD_V2 <= tables:
                    schema, airac = "DFD v2", con.execute("select cycle from tbl_hdr_header").fetchone()[0]
                else:
                    con.close(); continue
            except PermissionError:   # MSFS holds the add-on's database open while the aircraft is loaded
                if navdb: SCAN_NOTES.append(f"{path}: in use - close MSFS and press Refresh")
                continue
            except (OSError, sqlite3.Error) as e:
                if navdb: SCAN_NOTES.append(f"{path}: can't read it ({e})")
                continue
            parts = path.relative_to(base).parts
            pkg = parts[parts.index("work") - 1] if "work" in parts else parts[0]
            low = str(path).lower()
            sim = "2020" if ("microsoft flight simulator\\" in low and "2024" not in low) or "flightsimulator_" in low else "2024"
            yield dict(path=path, root=root, package=pkg, schema=schema, airac=airac, con=con, sim=sim)


def legsig(rows):
    return [(rt, tr or "", int(sq), fx or "", pt) for rt, tr, sq, fx, pt in rows]


def check_all(db, lib):
    """check() for every library procedure with one query per table (instead of one per procedure) -> [(state, detail)]."""
    if db["schema"] == "FENIX":
        return check_fenix(db, lib)
    if db["schema"] == "FSS":
        return fss_vfs.check(db["path"], lib)
    if db["schema"] == "CRJ":
        return crj_nav.check(db["path"], lib)
    con = db["con"]; apts = sorted({p["airport"] for _, p, _ in lib})
    if not apts:
        return []
    q = ",".join("?" * len(apts))
    if db["schema"] == "DFD v1":
        sql = ("select airport_identifier,procedure_identifier,route_type,transition_identifier,seqno,waypoint_identifier,path_termination,"
               f"aircraft_category from tbl_iaps where airport_identifier in ({q})")
        wsql = f"select region_code,waypoint_identifier from tbl_terminal_waypoints where region_code in ({q})"
    else:
        sql = ("select airport_identifier,procedure_identifier,route_type,transition_identifier,seqno,waypoint_identifier,path_termination,"
               f"'J' from tbl_pf_iaps where airport_identifier in ({q})")
        wsql = f"select region_code,waypoint_identifier from tbl_pc_terminal_waypoints where region_code in ({q})"
    rows = {}
    for r in con.execute(sql, apts):
        rows.setdefault((r[0], r[1]), []).append(r[2:])
    wpts = set(con.execute(wsql, apts).fetchall())
    out = []
    for _, p, _ in lib:
        rs = rows.get((p["airport"], p["ident"]))
        if not rs:
            out.append(("MISSING", "")); continue
        want = sorted(legsig((L["route_type"], L["trans"], L["seq"], L["fix"], L["pt"]) for L in p["legs"]))
        problems = []
        if sorted(legsig(r[:5] for r in rs)) != want:
            problems.append(f"{len(rs)} legs vs {len(want)} in library (other/older coding)")
        if any(r[5] != "J" for r in rs):
            problems.append("rows without aircraft_category J (hidden in FMC)")
        lost = [f for f, v in p["fixes"].items() if v.get("add") and (p["airport"], f) not in wpts]
        if lost:
            problems.append("custom fixes missing: " + ", ".join(lost))
        out.append(("DIFFERENT", "; ".join(problems)) if problems else ("OK", ""))
    return out


def check(db, p):
    """Compare one library procedure with what a database holds -> (state, detail)."""
    if db["schema"] == "FSS":
        return fss_vfs.check(db["path"], [(None, p, None)], db.setdefault("vfs", fss_vfs.read(db["path"])))[0]
    if db["schema"] == "CRJ":
        return crj_nav.check(db["path"], [(None, p, None)])[0]
    con, apt, ident = db["con"], p["airport"], p["ident"]
    want = sorted(legsig((L["route_type"], L["trans"], L["seq"], L["fix"], L["pt"]) for L in p["legs"]))
    if db["schema"] == "DFD v1":
        rows = con.execute("select route_type,transition_identifier,seqno,waypoint_identifier,path_termination,aircraft_category"
                           " from tbl_iaps where airport_identifier=? and procedure_identifier=?", (apt, ident)).fetchall()
        wpt = "select 1 from tbl_terminal_waypoints where region_code=? and waypoint_identifier=?"
    else:
        rows = [r + ("J",) for r in con.execute("select route_type,transition_identifier,seqno,waypoint_identifier,path_termination"
                                                " from tbl_pf_iaps where airport_identifier=? and procedure_identifier=?", (apt, ident))]
        wpt = "select 1 from tbl_pc_terminal_waypoints where region_code=? and waypoint_identifier=?"
    if not rows:
        return "MISSING", ""
    problems = []
    if sorted(legsig(r[:5] for r in rows)) != want:
        problems.append(f"{len(rows)} legs vs {len(want)} in library (other/older coding)")
    if any(r[5] != "J" for r in rows):
        problems.append("rows without aircraft_category J (hidden in FMC)")
    lost = [f for f, v in p["fixes"].items() if v.get("add") and not con.execute(wpt, (apt, f)).fetchone()]
    if lost:
        problems.append("custom fixes missing: " + ", ".join(lost))
    return ("DIFFERENT", "; ".join(problems)) if problems else ("OK", "")


def package_dirs(s=None):
    """Folders MSFS installs add-ons into: Community, Community2024 and the Official ones, under InstalledPackagesPath."""
    com = community_dir(s)
    if not com:
        return []
    base = com.parent
    out = []
    for d in [com, base / "Community", base / "Community2024"] + sorted(base.glob("Official*/*")):
        if d.is_dir() and os.path.normcase(str(d)) not in {os.path.normcase(str(x)) for x in out}:
            out.append(d)
    return out


def find_bundled(skip=(), s=None):
    """The navdata an add-on ships inside its own package (PMDG: <pkg>/Config_*/NavData/*.s3db, an old AIRAC).
    The aircraft uses it until Navigraph Hub or the EFB tablet installs a new cycle into WASM/.../work - so it is only
    listed for packages without a WASM database (skip). Writable only in Community folders (Official = marketplace)."""
    seen = set(skip)
    for d in package_dirs(s):
        # one listing of the add-on folder, then only PMDG packages are opened: globbing */Config_* across thousands
        # of Community/Official packages took minutes on a cold drive (the app looked hung at startup)
        try:
            pkgs = [e.path for e in os.scandir(d) if e.name.lower().startswith("pmdg-") and e.is_dir()]
        except OSError:
            continue
        for f in sorted(x for pk in pkgs for x in pathlib.Path(pk).glob("Config_*/NavData/*.s3db")):
            pkg = f.parts[len(d.parts)]
            if pkg in seen or ".bak" in f.name.lower():
                continue
            try:
                con = open_ro(f)
                tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
                if not DFD_V1 <= tables:
                    con.close(); continue
                airac = con.execute("select current_airac from tbl_header").fetchone()[0]
            except sqlite3.Error:
                continue
            seen.add(pkg)
            yield dict(path=f, root=d, package=pkg, schema="DFD v1", airac=airac, con=con, bundled=True,
                       readonly=not d.name.lower().startswith("community"))


def deep_roots(s=None):
    """Wider places an updated add-on database can end up (Navigraph Hub / EFB tablet on unusual installs)."""
    env = os.environ.get
    out = [pathlib.Path(env("APPDATA", "")) / n for n in ("Microsoft Flight Simulator 2024", "Microsoft Flight Simulator", "Navigraph")]
    out += [real_dir(d / x) for d in store_dirs() for x in ("LocalState", "LocalCache")]
    seen, res = set(), []
    for d in out:
        try:
            k = os.path.normcase(str(d))
            if k not in seen and d.is_dir():
                seen.add(k); res.append(d)
        except OSError:
            pass
    return res


def deep_find(s=None, limit_s=15):
    """Search deep_roots for add-on nav databases in a work/NavigationData folder (the updated, in-use copy).
    -> [path]. Slow-ish (walks AppData), so it only runs when the normal search found nothing but built-in navdata."""
    t0, hits = time.time(), []
    for root in deep_roots(s):
        for dirpath, dirs, files in os.walk(root):
            if time.time() - t0 > limit_s:
                return hits
            low = dirpath.lower()
            dirs[:] = [d for d in dirs if d.lower() not in ("cache", "caches", "temp", "inetcache", "crashdumps", "thumbnails",
                                                             "packages", "official", "official2020", "official2024", "onestore",
                                                             "community", "community2024", "streamedpackages", "scenery")]
            if "navigationdata" in low or "navdata" in low:
                hits += [pathlib.Path(dirpath) / f for f in files if f.lower().endswith(".s3db") and ".bak" not in f.lower()]
    return hits


def unlink_path(f):
    """Rewrite a path that passes through a junction (e.g. Xbox ...\\Packages\\<app>\\LocalState -> X:\\WpSystem\\...)
    to the junction's target, so it can be opened even when Windows blocks traversing the junction."""
    f = pathlib.Path(f)
    for i in range(len(f.parts) - 1, 0, -1):
        t = link_target(pathlib.Path(*f.parts[:i + 1]))
        if t is not None:
            return t.joinpath(*f.parts[i + 1:])
    return f


def file_databases(files):
    """Nav database files the user added by hand (Settings / paths > Add nav database file...)."""
    for f in map(unlink_path, files):
        try:
            con = open_ro(f)
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
            if not DFD_V1 <= tables:
                con.close(); SCAN_NOTES.append(f"{f}: not a Navigraph DFD v1 database"); continue
            airac = con.execute("select current_airac from tbl_header").fetchone()[0]
        except (OSError, sqlite3.Error) as e:
            SCAN_NOTES.append(f"{f}: added by hand but can't be opened ({e})"); continue
        pkg = f.parts[f.parts.index("work") - 1] if "work" in f.parts else f.parent.name
        yield dict(path=f, root=f.parent, package=pkg, schema="DFD v1", airac=airac, con=con, sim="2024", found_by="added by hand")


def find_fss(roots):
    """FSS E-Jets: their own navdata.vfs in the add-on's work folder (2024 keeps them under WASM/MSFS2020/<pkg>)."""
    out, seen = [], set()
    for root in roots:
        try:
            hits = sorted(root.glob("*/*/work/navdata.vfs")) if root.is_dir() else []
        except OSError:
            continue
        for f in hits:
            k = os.path.normcase(str(f))
            if k in seen:
                continue
            seen.add(k); airac = fss_vfs.cycle(f); low = str(f).lower()
            if airac is None:
                SCAN_NOTES.append(f"{f}: can't read it - close MSFS and press Refresh"); continue
            sim = "2020" if ("microsoft flight simulator\\" in low and "2024" not in low) or "flightsimulator_" in low else "2024"
            out.append(dict(path=f, root=root, package=f.parent.parent.name, schema="FSS", airac=airac, con=fss_vfs.NoCon(), sim=sim))
    return out


def find_crj(roots):
    """Aerosoft CRJ: text navdata in <pkg>/work/Data/NavData (the database path is its Waypoints.txt)."""
    out, seen = [], set()
    for root in roots:
        try:
            hits = sorted(root.glob("*/aerosoft-crj*/work/Data/NavData/Waypoints.txt")) if root.is_dir() else []
        except OSError:
            continue
        for f in hits:
            k = os.path.normcase(str(f))
            if k not in seen:
                seen.add(k); low = str(f).lower()
                sim = "2020" if ("microsoft flight simulator\\" in low and "2024" not in low) or "flightsimulator_" in low else "2024"
                out.append(dict(path=f, root=root, package=f.parents[3].name, schema="CRJ", airac=crj_nav.cycle(f.parent) or "?", con=fss_vfs.NoCon(), sim=sim))
    return out


def all_databases(roots, s=None):
    s = s or settings()
    dbs = list(find_databases(roots)) + find_fss(roots) + find_crj(roots)
    known = {os.path.normcase(str(d["path"])) for d in dbs}
    for d in file_databases([f for f in s.get("extra_files", []) if os.path.normcase(str(unlink_path(f))) not in known]):
        dbs.append(d)
    have = {d["package"] for d in dbs if d.get("sim") != "2020"}   # built-in navdata found below is the 2024 add-on's
    bundled = list(find_bundled(have, s))
    if bundled and not any(not d.get("bundled") and d["package"].startswith("pmdg") for d in dbs):
        # only built-in navdata found: the updated database is somewhere unusual - look for it
        extra = {f.parent.parent.parent for f in deep_find(s) if f.parent.name.lower() == "navigationdata" and f.parent.parent.name.lower() == "work"}
        more = [d for d in find_databases(sorted(extra)) if d["package"] not in have]
        for d in more:
            d["package"] = d["path"].parts[d["path"].parts.index("work") - 1] if "work" in d["path"].parts else d["package"]
            d["found_by"] = "deep search"
        dbs += more; have |= {d["package"] for d in more}
        bundled = [b for b in bundled if b["package"] not in have] + [b for b in bundled if b["package"] in have and b["con"].close()]
    if not s.get("include_2020"):   # MSFS 2020 installs are hidden unless Settings > "Also show MSFS 2020 aircraft"
        for d in dbs:
            if d.get("sim") == "2020":
                d["con"].close()
        dbs = [d for d in dbs if d.get("sim") != "2020"]
    fx = find_fenix(s)
    return dbs + bundled + ([fx] if fx else [])


def fix_layout(path):
    """A package's layout.json lists every file's size; after editing a file inside a package, keep its entry in step."""
    for parent in path.parents:
        lay = parent / "layout.json"
        if lay.exists():
            L = json.loads(lay.read_text())
            rel = path.relative_to(parent).as_posix()
            for e in L.get("content", []):
                if e.get("path") == rel:
                    e["size"] = path.stat().st_size
            lay.write_text(json.dumps(L, indent=2))
            return lay


def get_dbs(a):
    roots = [pathlib.Path(r) for r in a.root] if a.root else default_roots()
    dbs = list(find_databases(roots)) if a.root else all_databases(roots)
    print("Search roots:")
    for r in roots:
        print(f"  {'found  ' if r.is_dir() else 'absent '} {r}")
    if not dbs:
        print("No Navigraph-format databases found.")
    return dbs


def short(db):
    return str(db["path"].relative_to(db["root"]))


def cmd_scan(a):
    lib, dbs = library(), get_dbs(a)
    for db in dbs:
        res = [check(db, p) for _, p, _ in lib]
        n = {s: sum(r[0] == s for r in res) for s in ("OK", "DIFFERENT", "MISSING")}
        note = ""
        print(f"\n{db['package']}   AIRAC {db['airac']}   {db['schema']}{note}\n  {short(db)}")
        if not re.fullmatch(r"\d{4}", str(db["airac"])):
            print(f"  WARNING: AIRAC '{db['airac']}' is not a real cycle - tbl_header looks altered; PMDG may refuse this "
                  "database. Restore it from a backup or reinstall the AIRAC with Navigraph Hub.")
        print(f"  library: {n['OK']}/{len(lib)} OK, {n['DIFFERENT']} different, {n['MISSING']} missing")
        present = [name for (name, _, _), r in zip(lib, res) if r[0] != "MISSING"]
        print(f"  present: {', '.join(present) or '-'}")


def cmd_status(a):
    lib, dbs = library(), get_dbs(a)
    needs = set()
    for name, p, meta in lib:
        print(f"\n{name}  {meta.get('name', '')}")
        for db in dbs:
            state, detail = check(db, p)
            if state != "OK" and db["schema"] == "DFD v1":
                needs.add(db["package"])
            print(f"  {state:9} {db['package']:28} AIRAC {db['airac']}  {detail}")
    for key in load_unhide():
        print(f"\n{key}  {proc_name(key.split()[1])} (hidden special, set to show)")
        for db in dbs:
            state, detail = special_state(db, key)
            if state != "OK" and db["schema"] == "DFD v1":
                needs.add(db["package"])
            print(f"  {state:9} {db['package']:28} AIRAC {db['airac']}  {detail}")
    if needs:
        print(f"\nNeeds 'apply' (missing or different procedures, e.g. after an AIRAC update): {', '.join(sorted(needs))}")


# ---------------------------------------------------------------- apply (PMDG / DFD v1 writer)
TAG = "(CUSTOM)"
KEEP_BACKUPS = 3
FIXTABLES = {"tbl_terminal_waypoints": ("waypoint_latitude", "waypoint_longitude", "waypoint_identifier"),
             "tbl_enroute_waypoints": ("waypoint_latitude", "waypoint_longitude", "waypoint_identifier"),
             "tbl_vhfnavaids": ("vor_latitude", "vor_longitude", "vor_identifier"),
             "tbl_runways": ("runway_latitude", "runway_longitude", "runway_identifier")}


def msfs_running():
    try:
        # CREATE_NO_WINDOW: from the windowed app, tasklist would otherwise flash a console every few seconds
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.lower()
    except OSError:
        return False
    return [e for e in ("flightsimulator2024.exe", "flightsimulator.exe") if f'"{e}"' in out]


def nm(a, b):
    return math.hypot((a[0] - b[0]) * 60, (a[1] - b[1]) * 60 * math.cos(math.radians(a[0])))


def resolve(con, apt, f, v):
    """Find fix f in THIS database. -> (lat, lon, ref or None). Our own (CUSTOM) rows never count as official."""
    lib = (v["lat"], v["lon"])
    cands = []
    if v.get("ref"):
        t, i = v["ref"].split("|", 1)
        la, lo, _ = FIXTABLES[t]
        extra = " and coalesce(waypoint_name,'') not like '%(CUSTOM)'" if t == "tbl_terminal_waypoints" else ""
        cands += [(r[0], r[1], v["ref"]) for r in con.execute(f"select {la},{lo} from {t} where id=?{extra}", (i,))]
    if not cands:  # look it up by ident (new AIRAC may have renumbered ids, or Navigraph now has a fix we added ourselves)
        for t, (la, lo, ident) in FIXTABLES.items():
            where = {"tbl_terminal_waypoints": " and region_code=? and coalesce(waypoint_name,'') not like '%(CUSTOM)'",
                     "tbl_runways": " and airport_identifier=?"}.get(t, "")
            args = (f, apt) if where else (f,)
            cands += [(r[0], r[1], f"{t}|{r[2]}") for r in con.execute(f"select {la},{lo},id from {t} where {ident}=?{where}", args)]
        cands = [c for c in cands if nm(lib, c[:2]) < 5]
    if not cands:
        return lib[0], lib[1], None
    return min(cands, key=lambda c: nm(lib, c[:2]))


def ref_region(con, ref, default):
    """ICAO region code (e.g. K5) of the row a 'table|id' reference points at - fixes are identified by ident + region."""
    try:
        t, i = ref.split("|", 1)
        r = con.execute(f"select icao_code from {t} where id=?", (i,)).fetchone()
        return (r[0] or default) if r else default
    except (ValueError, sqlite3.Error):
        return default


def airport_region(con, apt):
    r = con.execute("select icao_code from tbl_airports where airport_identifier=?", (apt,)).fetchone()
    return (r[0] if r and r[0] else "K2")


def backup(path, protect=None):
    bak = path.with_name(f"{path.name}.bak-am-{time.strftime('%Y%m%d-%H%M%S')}")
    while bak.exists():  # two backups in the same second
        time.sleep(1); bak = path.with_name(f"{path.name}.bak-am-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, bak)
    ours = sorted(path.parent.glob(f"{path.name}.bak-am-*"))  # only prune our own backups
    keep = set(ours[-KEEP_BACKUPS:]) | {protect}
    first = {}  # also keep the first backup of each AIRAC: the database before Approach Manager ever touched it
    for b in sorted(backups(path), key=lambda x: x["when"]):
        if b["kind"] == "Approach Manager" and b["airac"]:
            first.setdefault(b["airac"], b["path"])
    keep |= set(first.values())
    for old in ours:
        if old not in keep:
            old.unlink()
    return bak


def backups(path):
    """Every backup of a database, newest first: [dict(path, when, airac, kind)] - ours (.bak-am-*) and older .bak-* files."""
    out = []
    for b in path.parent.glob(f"{path.name}.bak*"):
        m = re.search(r"(\d{8})-(\d{6})", b.name)  # copy2 keeps the DB's mtime, so the name holds the backup time
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.strptime("".join(m.groups()), "%Y%m%d%H%M%S")) if m else \
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(b.stat().st_mtime))
        try:
            if path.suffix == ".vfs" or path.name == "Waypoints.txt":
                cyc = fss_vfs.cycle(b) if path.suffix == ".vfs" else crj_nav.cycle(path.parent)
                out.append(dict(path=b, when=when, airac=cyc, kind="Approach Manager" if ".bak-am-" in b.name else "earlier script"))
                continue
            con = open_ro(b)
            try:
                airac = con.execute("select current_airac from tbl_header").fetchone()[0]
            except sqlite3.Error:
                try:   # DFD v2 (iniBuilds)
                    airac = con.execute("select cycle from tbl_hdr_header").fetchone()[0]
                except sqlite3.Error:   # a Fenix database keeps its cycle in config
                    airac = dict(con.execute("select * from config").fetchall()).get("CycleName")
            con.close()
        except sqlite3.Error:
            airac = None  # not a readable DFD database - can't be restored
        out.append(dict(path=b, when=when, airac=airac, kind="Approach Manager" if ".bak-am-" in b.name else "earlier script"))
    return sorted(out, key=lambda x: x["when"], reverse=True)


def restore(path, bak):
    """Put a backup back. The current database is backed up first, so a restore can be undone too."""
    if msfs_running():
        raise SystemExit("MSFS is running - quit to the desktop first.")
    if path.name == "Waypoints.txt":   # text navdata: Restore takes everything of ours out again
        crj_nav.apply(path, [], False)
        return print("  all Approach Manager approaches removed from the CRJ")
    if path.suffix == ".vfs":
        if not fss_vfs.cycle(bak):
            raise SystemExit(f"{bak.name} is not an E-Jet navdata file")
        fss_vfs.sidecar(path).unlink(missing_ok=True)   # the backup may hold other approaches than the record says
    else:
        con = open_ro(bak)
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        if not (DFD_V1 <= tables or DFD_V2 <= tables or FENIX_TABLES <= tables):
            raise SystemExit(f"{bak.name} is not a Navigraph or Fenix database")
        con.close()
    saved = backup(path, protect=bak)
    shutil.copy2(bak, path)
    print(f"  current database saved as {saved.name}\n  restored {bak.name}")


def resolve_v2(con, apt, f, v):
    """Find fix f in a DFD v2 database (iniBuilds) -> (lat, lon, ref_table code, icao region) or (lat, lon, None, None).
    v2 has no row ids: a leg names its fix by ident + region + table code (PC terminal, EA enroute, D VOR, PG runway)."""
    lib = (v["lat"], v["lon"]); cands = []
    for code, sql, args in [
            ("PG", "select runway_latitude, runway_longitude, icao_code from tbl_pg_runways where airport_identifier=? and runway_identifier=?", (apt, f)),
            ("PC", "select waypoint_latitude, waypoint_longitude, icao_code from tbl_pc_terminal_waypoints where region_code=? and waypoint_identifier=?"
                   " and coalesce(waypoint_name,'') not like '%(CUSTOM)'", (apt, f)),
            ("EA", "select waypoint_latitude, waypoint_longitude, icao_code from tbl_ea_enroute_waypoints where waypoint_identifier=?", (f,)),
            ("D ", "select navaid_latitude, navaid_longitude, icao_code from tbl_d_vhfnavaids where navaid_identifier=?", (f,))]:
        cands += [(r[0], r[1], code, r[2]) for r in con.execute(sql, args) if r[0] is not None]
    cands = [c for c in cands if nm(lib, c[:2]) < 5]
    if not cands:
        return lib[0], lib[1], None, None
    return min(cands, key=lambda c: nm(lib, c[:2]))


class V2Index:
    """resolve_v2() for every fix the library needs, from one scan per table (DFD v2 has no indexes either)."""
    TABLES = [("PG", "select runway_latitude, runway_longitude, icao_code, airport_identifier, runway_identifier, '' from tbl_pg_runways"
                     " where runway_identifier in ({q})"),
              ("PC", "select waypoint_latitude, waypoint_longitude, icao_code, region_code, waypoint_identifier, waypoint_name"
                     " from tbl_pc_terminal_waypoints where waypoint_identifier in ({q})"),
              ("EA", "select waypoint_latitude, waypoint_longitude, icao_code, '', waypoint_identifier, '' from tbl_ea_enroute_waypoints"
                     " where waypoint_identifier in ({q})"),
              ("D ", "select navaid_latitude, navaid_longitude, icao_code, '', navaid_identifier, '' from tbl_d_vhfnavaids"
                     " where navaid_identifier in ({q})")]

    def __init__(self, con, lib):
        self.rows = {}
        idents = sorted({f for _, p, _ in lib for f in p["fixes"]})
        if not idents:
            return
        for code, sql in self.TABLES:
            for la, lo, icao, scope, f, name in con.execute(sql.format(q=",".join("?" * len(idents))), idents):
                if la is None or (code == "PC" and (name or "").endswith(TAG)):
                    continue
                self.rows.setdefault(f, []).append((la, lo, code, icao, scope))

    def resolve(self, apt, f, v):
        lib = (v["lat"], v["lon"])
        cands = [r[:4] for r in self.rows.get(f, []) if (r[2] not in ("PG", "PC") or r[4] == apt) and nm(lib, r[:2]) < 5]
        if not cands:
            return lib[0], lib[1], None, None
        return min(cands, key=lambda c: nm(lib, c[:2]))


def apply_db_v2(db, lib, dry):
    """Write the library into a Navigraph DFD v2 database (iniBuilds A220/A350/A380): tbl_pf_iaps + our own fixes in
    tbl_pc_terminal_waypoints (named '<ident> (CUSTOM)'). Same rules as the PMDG writer: tbl_hdr_header is never touched.
    Everything is read up front (one scan per table) and deleted in bulk - the tables have no indexes."""
    path = db["path"]
    con = db["con"] = open_ro(path) if dry else sqlite3.connect(path)
    cols = lambda t: {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
    icols, wcols = cols("tbl_pf_iaps"), cols("tbl_pc_terminal_waypoints")
    header = con.execute("select * from tbl_hdr_header").fetchall()

    def write(sql, args=()):
        if not dry:
            con.execute(sql, args)

    def insert(t, row, have):
        row = {k: v for k, v in row.items() if k in have}
        verb = "INSERT OR IGNORE" if t == "tbl_pc_terminal_waypoints" else "INSERT"
        write(f"{verb} INTO {t} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))

    qs = lambda n: ",".join("?" * n)
    vx = V2Index(con, lib)
    states = dict(zip([(p["airport"], p["ident"]) for _, p, _ in lib], check_all(db, lib)))
    gone_lib = withdrawn_procs(lib)
    apts_all = sorted({p["airport"] for _, p, _ in lib} | {k.split()[0] for k in gone_lib})
    old, apt_info, tmpl = {}, {}, {}
    if apts_all:
        q = qs(len(apts_all))
        for a, i, *leg in con.execute("select airport_identifier, procedure_identifier, route_type, transition_identifier, seqno, "
                                      f"waypoint_identifier, path_termination from tbl_pf_iaps where airport_identifier in ({q})", apts_all):
            old.setdefault((a, i), []).append(tuple(leg))
        apt_info = {r[0]: r[1:] for r in con.execute(f"select airport_identifier, icao_code, area_code, magnetic_variation, transition_altitude from tbl_pa_airports "
                                                     f"where airport_identifier in ({q})", apts_all)}
        for a, *t in con.execute(f"select region_code, continent, country, datum_code from tbl_pc_terminal_waypoints where region_code in ({q}) "
                                 "and coalesce(waypoint_name,'') not like '%(CUSTOM)'", apts_all):
            tmpl.setdefault(a, tuple(t))

    plans = []
    for _, p, _ in lib:
        apt, ident = p["airport"], p["ident"]
        if apt not in apt_info:
            print(f"  {apt} {ident:6} skipped - airport not in this database"); continue
        no_rw = [f for f, v in p["fixes"].items() if f.startswith("RW") and vx.resolve(apt, f, v)[2] is None]
        if no_rw:
            print(f"  {apt} {ident:6} skipped - runway {', '.join(no_rw)} is not in this database (AIRAC {db['airac']})"); continue
        icao = apt_info[apt][0] or "K2"
        fx, added, notes = {}, [], []
        for f, v in p["fixes"].items():
            la, lo, code, reg = vx.resolve(apt, f, v)
            if code is None:
                code, reg = "PC", icao; added.append((f, la, lo))
            elif nm((v["lat"], v["lon"]), (la, lo)) > 0.05:
                notes.append(f"{f} moved {nm((v['lat'], v['lon']), (la, lo)):.2f} NM from library position (using this database's)")
            fx[f] = (la, lo, code, reg or icao)
        plans.append((p, icao, fx, added, notes))

    gone = []
    for key, wp in gone_lib.items():
        k = tuple(key.split())
        want = sorted(legsig((L["route_type"], L["trans"], L["seq"], L["fix"], L["pt"]) for L in wp["legs"]))
        if k in old and sorted(legsig(old[k])) == want:
            gone.append(k)
    kill = [f"{p['airport']}|{p['ident']}" for p, *_ in plans] + [f"{a}|{i}" for a, i in gone]
    if kill:
        write(f"DELETE FROM tbl_pf_iaps WHERE airport_identifier || '|' || procedure_identifier IN ({qs(len(kill))})", kill)
    # our own fixes at these airports: all removed here, the ones still needed are added again below
    if apts_all:
        write(f"DELETE FROM tbl_pc_terminal_waypoints WHERE waypoint_name LIKE ? AND region_code IN ({qs(len(apts_all))})", [f"%{TAG}"] + apts_all)

    inserted = set()   # a custom fix shared by several approaches at one airport goes in once
    for p, icao, fx, added, notes in plans:
        apt, ident = p["airport"], p["ident"]
        area, magvar = apt_info[apt][1] or "USA", apt_info[apt][2]
        t = tmpl.get(apt, ("NORTH AMERICA", "UNITED STATES", "NAR"))
        for f, la, lo in [x for x in added if (apt, x[0]) not in inserted]:
            inserted.add((apt, f))
            insert("tbl_pc_terminal_waypoints", dict(area_code=area, continent=t[0], country=t[1], datum_code=t[2], icao_code=icao,
                   magnetic_variation=magvar, region_code=apt, waypoint_identifier=f, waypoint_latitude=round(la, 8),
                   waypoint_longitude=round(lo, 8), waypoint_name=f"{f} {TAG}", waypoint_type="C"), wcols)
        rw_seq = min([L["seq"] for L in p["legs"] if L["route_type"] == "R" and L["fix"] and
                      (L["fix"].startswith("RW") or (L["desc"] or "").ljust(4)[3] == "M")] or [10 ** 6])
        for L in p["legs"]:
            final = L["route_type"] == "R"; missed = final and L["seq"] > rw_seq
            w = fx.get(L["fix"]) if L["fix"] else None
            row = dict(area_code=area, airport_identifier=apt, procedure_identifier=ident, route_type=L["route_type"],
                       transition_identifier=L["trans"], seqno=L["seq"], waypoint_identifier=L["fix"],
                       waypoint_icao_code=w[3] if w else None, waypoint_latitude=round(w[0], 8) if w else None,
                       waypoint_longitude=round(w[1], 8) if w else None, waypoint_ref_table=w[2] if w else None,
                       waypoint_description_code=L["desc"].ljust(4) if L["desc"] else None,   # fixed width, as Navigraph's rows
                       turn_direction=L["turn"], rnp=(1.0 if (not final or missed) else 0.3),
                       path_termination=L["pt"], course=L["crs"], course_flag="M" if L["crs"] is not None else None,
                       distance_time=L["dist"], route_distance_holding_distance_time=L["dt"],   # v2 swaps these two vs v1
                       altitude_description=L["altd"], altitude1=L["alt"], altitude2=L.get("alt2"), vertical_angle=L["va"],
                       transition_altitude=(apt_info[apt][3] or 18000) if L["seq"] == 10 else None, speed_limit=L.get("spd"),
                       speed_limit_description=L.get("spdd"), gnss_fms_indication="B", ctl="N")
            if L["pt"] == "RF":
                cw = fx[L["center"]]
                row.update(arc_radius=L["radius"], center_waypoint=L["center"], center_waypoint_icao_code=cw[3],
                           center_waypoint_latitude=round(cw[0], 8), center_waypoint_longitude=round(cw[1], 8), center_waypoint_ref_table=cw[2])
            insert("tbl_pf_iaps", row, icols)
        state = states.get((apt, ident), ("MISSING", ""))[0]; old_n = len(old.get((apt, ident), []))
        what = "re-written (was OK)" if state == "OK" else f"replaced {old_n} existing rows" if old_n else "added"
        print(f"  {apt} {ident:6} {len(p['legs']):2} legs {what}; custom fixes: {', '.join(f for f, _, _ in added) or '-'}")
        for n in notes:
            print(f"      note: {n}")
    for a, i in gone:
        print(f"  {a} {i:6} removed (withdrawn from the library)")
    if con.execute("select * from tbl_hdr_header").fetchall() != header:
        con.rollback(); raise SystemExit("tbl_hdr_header changed - rolled back")
    if not dry:
        con.commit()
        print(f"  integrity: {con.execute('pragma quick_check').fetchone()[0]}")
    con.close()


class FixIndex:
    """Every fix row the library could need, read with ONE scan per table. The Navigraph tables have no indexes, so a
    query per fix scanned 100k+ rows each time (Apply took ~20 s per aircraft)."""
    def __init__(self, con, lib):
        self.by_ident, self.by_ref = {}, {}
        idents = sorted({f for _, p, _ in lib for f in p["fixes"]})
        ids = sorted({v["ref"].split("|", 1)[1] for _, p, _ in lib for v in p["fixes"].values() if v.get("ref")})
        if not idents:
            return
        qi, qd = ",".join("?" * len(idents)), ",".join("?" * len(ids))
        for t, (la, lo, ident) in FIXTABLES.items():
            scope = {"tbl_terminal_waypoints": "region_code", "tbl_runways": "airport_identifier"}.get(t, "''")
            name = "waypoint_name" if t == "tbl_terminal_waypoints" else "''"
            sql = f"select {la},{lo},{ident},id,icao_code,{scope},{name} from {t} where {ident} in ({qi})" + (f" or id in ({qd})" if ids else "")
            for la_, lo_, f, i, icao, sc, nam in con.execute(sql, idents + ids):
                row = (la_, lo_, f"{t}|{i}", icao, sc, (nam or "").endswith(TAG))
                self.by_ref[row[2]] = row
                self.by_ident.setdefault(f, []).append(row)

    def resolve(self, apt, f, v):
        """As resolve(): (lat, lon, ref or None); our own (CUSTOM) rows never count as official."""
        lib = (v["lat"], v["lon"])
        r = self.by_ref.get(v.get("ref"))
        cands = [r[:3]] if r and not r[5] else []
        if not cands:
            for r in self.by_ident.get(f, []):
                t = r[2].split("|", 1)[0]
                if t in ("tbl_terminal_waypoints", "tbl_runways") and r[4] != apt or r[5]:
                    continue
                cands.append(r[:3])
            cands = [c for c in cands if nm(lib, c[:2]) < 5]
        if not cands:
            return lib[0], lib[1], None
        return min(cands, key=lambda c: nm(lib, c[:2]))

    def region(self, ref, default):
        r = self.by_ref.get(ref)
        return (r[3] or default) if r else default


def withdrawn_procs(lib):
    """library/withdrawn.json: approaches taken out of the library, with the coding we used to write -> {key: procedure}.
    Apply removes them from an aircraft only where the database still holds exactly that coding (so an official
    procedure with the same name is never touched)."""
    f = LIB / "withdrawn.json"
    mine = {f"{p['airport']} {p['ident']}" for _, p, _ in lib}
    try:
        return {k: v for k, v in json.loads(f.read_text()).items() if k not in mine} if f.exists() else {}
    except (OSError, ValueError):
        return {}


def apply_db(db, lib, dry):
    if db["schema"] == "DFD v2":
        return apply_db_v2(db, lib, dry)
    if db["schema"] == "FSS":
        return fss_vfs.apply(db["path"], lib, dry)
    if db["schema"] == "CRJ":
        return crj_nav.apply(db["path"], lib, dry)
    path = db["path"]
    con = db["con"] = open_ro(path) if dry else sqlite3.connect(path)
    cols = lambda t: {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
    icols, wcols = cols("tbl_iaps"), cols("tbl_terminal_waypoints")
    header = con.execute("select * from tbl_header").fetchall()

    def write(sql, args=()):
        if not dry:
            con.execute(sql, args)

    def insert(t, row, have):
        row = {k: v for k, v in row.items() if k in have}
        write(f"INSERT INTO {t} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))

    def qs(n):
        return ",".join("?" * n)

    # everything this run needs, read up front with one scan per table (no indexes - see FixIndex)
    idx = FixIndex(con, lib)
    states = dict(zip([(p["airport"], p["ident"]) for _, p, _ in lib], check_all(db, lib)))
    gone_lib = withdrawn_procs(lib)
    apts_all = sorted({p["airport"] for _, p, _ in lib} | {k.split()[0] for k in gone_lib})
    old = {}
    if apts_all:
        for a, i, *leg in con.execute("select airport_identifier, procedure_identifier, route_type, transition_identifier, seqno, "
                                      f"waypoint_identifier, path_termination from tbl_iaps where airport_identifier in ({qs(len(apts_all))})", apts_all):
            old.setdefault((a, i), []).append(tuple(leg))
    ainfo = {r[0]: r[1:] for r in con.execute("select airport_identifier, icao_code, area_code, transition_altitude from tbl_airports "
                                              f"where airport_identifier in ({qs(len(apts_all))})", apts_all)} if apts_all else {}
    regions = {a: v[0] for a, v in ainfo.items()}

    plans = []
    for _, p, _ in lib:
        apt, ident = p["airport"], p["ident"]
        # an older AIRAC (e.g. an add-on's built-in navdata) may not have the runway yet (KGUC 24 -> 25): skip that approach
        no_rw = [f for f, v in p["fixes"].items() if f.startswith("RW") and idx.resolve(apt, f, v)[2] is None]
        if no_rw:
            print(f"  {apt} {ident:6} skipped - runway {', '.join(no_rw)} is not in this database (AIRAC {header[0][3]})")
            continue
        icao = regions.get(apt) or "K2"
        refs, pos, regs, added, notes = {}, {}, {}, [], []
        for f, v in p["fixes"].items():
            la, lo, ref = idx.resolve(apt, f, v)
            if ref is None:
                ref = f"tbl_terminal_waypoints|{apt}{icao}{f}"; added.append((f, la, lo))
                regs[f] = icao
            else:
                d = nm((v["lat"], v["lon"]), (la, lo))
                if d > 0.05:
                    notes.append(f"{f} moved {d:.2f} NM from library position (using this database's)")
                if v.get("add"):
                    notes.append(f"{f} is now an official fix - using it instead of adding our own")
                regs[f] = idx.region(ref, icao)
            refs[f], pos[f] = ref, (la, lo)
        plans.append((p, icao, refs, pos, regs, added, notes))

    # withdrawn approaches: remove them where the database still holds exactly what we wrote
    gone = []
    for key, wp in gone_lib.items():
        k = tuple(key.split())
        want = sorted(legsig((L["route_type"], L["trans"], L["seq"], L["fix"], L["pt"]) for L in wp["legs"]))
        if k in old and sorted(legsig(old[k])) == want:
            gone.append(k)

    # one DELETE for every procedure we rewrite or remove, one for the custom fixes we re-add
    kill = [f"{p['airport']}|{p['ident']}" for p, *_ in plans] + [f"{a}|{i}" for a, i in gone]
    if kill:
        write(f"DELETE FROM tbl_iaps WHERE airport_identifier || '|' || procedure_identifier IN ({qs(len(kill))})", kill)
    readd = sorted({f"{p['airport']}|{f}" for p, _, _, _, _, added, _ in plans for f, _, _ in added})
    if readd:
        write(f"DELETE FROM tbl_terminal_waypoints WHERE waypoint_name LIKE ? AND region_code || '|' || waypoint_identifier IN ({qs(len(readd))})",
              [f"%{TAG}"] + readd)

    new_refs, done, inserted = set(), set(), set()
    for p, icao, refs, pos, regs, added, notes in plans:
        apt, ident = p["airport"], p["ident"]
        for f, la, lo in [x for x in added if (apt, x[0]) not in inserted]:
            inserted.add((apt, f))
            insert("tbl_terminal_waypoints", dict(area_code=ainfo.get(apt, ("", "USA"))[1] or "USA", region_code=apt, icao_code=icao, waypoint_identifier=f,
                   waypoint_name=f"{f} {TAG}", waypoint_type="C", waypoint_latitude=round(la, 8),
                   waypoint_longitude=round(lo, 8), id=f"{apt}{icao}{f}"), wcols)
        new_refs |= set(refs.values())
        rw_seq = min([L["seq"] for L in p["legs"] if L["route_type"] == "R" and L["fix"] and
                      (L["fix"].startswith("RW") or (L["desc"] or "").ljust(4)[3] == "M")] or [10 ** 6])
        for L in p["legs"]:
            final = L["route_type"] == "R"
            missed = final and L["seq"] > rw_seq
            fp = pos.get(L["fix"]) if L["fix"] else None
            row = dict(area_code=ainfo.get(apt, ("", "USA"))[1] or "USA", airport_identifier=apt, procedure_identifier=ident, route_type=L["route_type"],
                       transition_identifier=L["trans"], seqno=L["seq"], waypoint_icao_code=regs.get(L["fix"], icao) if L["fix"] else None,
                       waypoint_identifier=L["fix"], waypoint_latitude=round(fp[0], 8) if fp else None,
                       waypoint_longitude=round(fp[1], 8) if fp else None, waypoint_description_code=L["desc"],
                       turn_direction=L["turn"], rnp=(1.0 if (not final or missed) else 0.3), path_termination=L["pt"],
                       magnetic_course=L["crs"], route_distance_holding_distance_time=L["dist"], distance_time=L["dt"],
                       altitude_description=L["altd"], altitude1=L["alt"], vertical_angle=L["va"],
                       transition_altitude=(ainfo.get(apt, (0, 0, 18000))[2] or 18000) if L["seq"] == 10 else None, speed_limit=L.get("spd"),
                       speed_limit_description=L.get("spdd"), aircraft_category="J", id=refs.get(L["fix"]))
            if L["pt"] == "RF":
                cp = pos[L["center"]]
                row.update(arc_radius=L["radius"], center_waypoint=L["center"], center_waypoint_latitude=round(cp[0], 8),
                           center_waypoint_longitude=round(cp[1], 8), center_id=refs[L["center"]])
            insert("tbl_iaps", row, icols)
        done.add((apt, ident))
        state = states.get((apt, ident), ("MISSING", ""))[0]
        old_n = len(old.get((apt, ident), []))
        what = "re-written (was OK)" if state == "OK" else f"replaced {old_n} existing rows" if old_n else "added"
        print(f"  {apt} {ident:6} {len(p['legs']):2} legs {what}; custom fixes: {', '.join(f for f, _, _ in added) or '-'}")
        for n in notes:
            print(f"      note: {n}")
    for a, i in gone:
        done.add((a, i))
        print(f"  {a} {i:6} removed (withdrawn from the library)")

    # remove (CUSTOM) fixes at our airports that no procedure uses any more (e.g. the old KSBA CF25A-C)
    apts = sorted({a for a, _ in done})
    if apts:
        q = qs(len(apts))
        used = set(new_refs)
        for t in ("tbl_iaps", "tbl_sids", "tbl_stars"):
            for a, ident, i, c in con.execute(f"select airport_identifier,procedure_identifier,id,center_id from {t} where airport_identifier in ({q})", apts):
                if t != "tbl_iaps" or (a, ident) not in done:
                    used |= {i, c}
        orphans = [(r[0], r[1]) for r in con.execute(f"select id,waypoint_identifier from tbl_terminal_waypoints where region_code in ({q}) "
                                                     "and waypoint_name like '%(CUSTOM)'", apts) if f"tbl_terminal_waypoints|{r[0]}" not in used]
        if orphans:
            write(f"DELETE FROM tbl_terminal_waypoints WHERE waypoint_name LIKE ? AND id IN ({qs(len(orphans))})", [f"%{TAG}"] + [w for w, _ in orphans])
            print(f"  removed unused custom fixes: {', '.join(i for _, i in orphans)}")
    apply_unhide(con, path, header[0][3], dry, write)
    if con.execute("select * from tbl_header").fetchall() != header:
        con.rollback(); raise SystemExit("tbl_header changed - rolled back")  # never touch tbl_header
    if not dry:
        con.commit()
        ok = con.execute("pragma quick_check").fetchone()[0]
        print(f"  integrity: {ok}")
    con.close()
    if not dry and db.get("bundled"):
        lay = fix_layout(path)
        print(f"  built-in navdata edited: {lay.name if lay else 'no layout.json found'} updated")


def cmd_apply(a):
    running = msfs_running()
    if running and not a.dry_run:
        sys.exit(f"MSFS is running ({', '.join(running)}). Quit to desktop first, then run apply again.")
    lib, dbs = library(), get_dbs(a)
    for db in dbs:
        if db["schema"] == "FENIX":
            if a.only and not any(o in db["package"] for o in a.only):
                continue
            if fenix_running() and not a.dry_run:
                print(f"\nFenix A320: skipped - the Fenix app is running ({', '.join(fenix_running())})"); continue
            print(f"\nFenix A320   AIRAC {db['airac']}   {db['path']}" + ("   [DRY RUN - nothing written]" if a.dry_run else ""))
            db["con"].close()
            if not a.dry_run:
                print(f"  backup: {backup(db['path']).name}")
            apply_fenix(db, lib, a.dry_run); continue
        if db["schema"] not in ("DFD v1", "DFD v2", "FSS", "CRJ"):
            print(f"\n{db['package']}: {db['schema']} - skipped (no writer for this format yet)"); continue
        if a.only and not any(o in db["package"] for o in a.only):
            continue
        if not re.fullmatch(r"\d{4}", str(db["airac"])):
            print(f"\n{db['package']}: AIRAC '{db['airac']}' looks altered - skipped"); continue
        print(f"\n{db['package']}   AIRAC {db['airac']}   {short(db)}" + ("   [DRY RUN - nothing written]" if a.dry_run else ""))
        db["con"].close()
        if not a.dry_run:
            print(f"  backup: {backup(db['path']).name}")
        apply_db(db, lib, a.dry_run)
    if not a.dry_run:
        print("\nDone. Start a new flight to reload the navdata.")


def pick_db(a):
    dbs = [d for d in get_dbs(a) if a.aircraft in d["package"]]
    if len(dbs) != 1:
        sys.exit(f"'{a.aircraft}' matches {len(dbs)} databases: {', '.join(d['package'] for d in dbs) or '-'}")
    dbs[0]["con"].close()
    return dbs[0]


def cmd_backups(a):
    db = pick_db(a)
    for b in backups(db["path"]):
        print(f"  {b['when']}  AIRAC {b['airac'] or '?':5} {b['kind']:17} {b['path'].name}")


def cmd_restore(a):
    db = pick_db(a)
    bak = db["path"].with_name(a.backup)
    if not bak.exists():
        sys.exit(f"no backup {a.backup} next to {db['path']}")
    restore(db["path"], bak)


# ---------------------------------------------------------------- Fenix A320 (its own SQLite navdata, outside the sim)
# C:\\ProgramData\\Fenix\\Navdata\\nd.db3, updated by Navigraph Hub. Tables: Airports, Runways, Waypoints (+ WaypointLookup:
# ident, ICAO region, id), Terminals (one row per procedure; Proc '3' = approach, Name = ARINC ident), TerminalLegs (Type A/R,
# Transition, TrackCode = path terminator, WptID, Course, Distance, Alt, Vnav, CenterID ...) and TerminalLegsEx (fly-over,
# speed limit). Alt codes: "09500A" at or above, "09000" at, "09000B" at or below, "06000B03500A" between, "MAP" on the
# missed approach point; Vnav = descent angle (positive). A runway threshold leg has no WptID, just its position.
FENIX_TABLES = {"Terminals", "TerminalLegs", "TerminalLegsEx", "Waypoints", "WaypointLookup", "Airports", "Runways", "config"}
FENIX_PKG = "fenix-a320"


def fenix_path(s=None):
    s = s or settings()
    return pathlib.Path(s.get("fenix_db") or pathlib.Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "Fenix" / "Navdata" / "nd.db3")


def find_fenix(s=None):
    f = fenix_path(s)
    try:
        if not f.is_file():
            return None
        con = open_ro(f)
        if not FENIX_TABLES <= {r[0] for r in con.execute("select name from sqlite_master where type='table'")}:
            con.close(); return None
        airac = dict(con.execute("select * from config").fetchall()).get("CycleName", "?")
    except (OSError, sqlite3.Error) as e:
        SCAN_NOTES.append(f"{f}: Fenix navdata can't be read ({e}) - close the Fenix app and press Refresh")
        return None
    return dict(path=f, root=f.parent, package=FENIX_PKG, schema="FENIX", airac=airac, con=con, sim="2024")


def fenix_running():
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.lower()
    except OSError:
        return []
    return sorted({l.split(",")[0].strip('"') for l in out.splitlines() if "fenix" in l})


def fenix_alt(L, final_map):
    """Library altitude -> Fenix Alt code."""
    if final_map:
        return "MAP"
    a, a2, d = L.get("alt"), L.get("alt2"), (L.get("altd") or "").strip()
    if a is None:
        return None
    if d == "+": return f"{a:05d}A"
    if d == "-": return f"{a:05d}B"
    if d == "B" and a2: return f"{max(a, a2):05d}B{min(a, a2):05d}A"
    return f"{a:05d}"


def fenix_region(con, airport_id):
    """ICAO region (K1..K7) Fenix files this airport's fixes under: the commonest one among its own procedures."""
    r = con.execute("select l.Country, count(*) from TerminalLegs t join Terminals tm on tm.ID=t.TerminalID "
                    "join WaypointLookup l on l.ID=t.WptID where tm.AirportID=? group by 1 order by 2 desc limit 1", (airport_id,)).fetchone()
    return r[0] if r else "K2"


def fenix_fix(con, ident, lat, lon):
    """Existing Fenix waypoint id for ident nearest to (lat, lon), within 5 NM - or None."""
    best = None
    for wid, la, lo in con.execute("select w.ID, w.Latitude, w.Longtitude from WaypointLookup l join Waypoints w on w.ID=l.ID "
                                   "where l.Ident=?", (ident,)):
        d = nm((lat, lon), (la, lo))
        if d < 5 and (best is None or d < best[0]):
            best = (d, wid)
    return best[1] if best else None


def check_fenix(db, lib):
    con = db["con"]; out = []
    for _, p, _ in lib:
        t = con.execute("select t.ID from Terminals t join Airports a on a.ID=t.AirportID where a.ICAO=? and t.Name=? and t.Proc='3'",
                        (p["airport"], p["ident"])).fetchone()
        if not t:
            out.append(("MISSING", "")); continue
        have = [(r[0], r[1] or "", r[2]) for r in con.execute("select Type, Transition, TrackCode from TerminalLegs where TerminalID=? order by ID", t)]
        want = [(L["route_type"], L["trans"] or "", L["pt"]) for L in fenix_order(p)]
        out.append(("OK", "") if have == want else ("DIFFERENT", f"{len(have)} legs vs {len(want)} in library (other/older coding)"))
    return out


def fenix_order(p):
    """Transitions first (in library order), then the final approach + missed approach - the order Fenix stores legs in."""
    return [L for L in p["legs"] if L["route_type"] == "A"] + [L for L in p["legs"] if L["route_type"] != "A"]


def apply_fenix(db, lib, dry):
    path = db["path"]
    con = open_ro(path) if dry else sqlite3.connect(path)
    def write(sql, args=()):
        if not dry:
            return con.execute(sql, args)
    nxt = lambda t: (con.execute(f"select max(ID) from {t}").fetchone()[0] or 0) + 1
    # read up front (WaypointLookup has no index on Ident: one query per fix scanned it every time)
    idents = sorted({f for _, p, _ in lib for f in p["fixes"]})
    wpts = {}
    if idents:
        for ident_, wid_, la_, lo_ in con.execute("select l.Ident, w.ID, w.Latitude, w.Longtitude from WaypointLookup l join Waypoints w on w.ID=l.ID "
                                                  f"where l.Ident in ({','.join('?' * len(idents))})", idents):
            wpts.setdefault(ident_, []).append((wid_, la_, lo_))
    def fix_id(f, la, lo):
        c = [(nm((la, lo), (a, b)), w) for w, a, b in wpts.get(f, [])]
        c = [x for x in c if x[0] < 5]
        return min(c)[1] if c else None
    region_of = {}
    def region(aid):
        if aid not in region_of:
            region_of[aid] = fenix_region(con, aid)
        return region_of[aid]
    # withdrawn approaches: remove them where the navdata still holds exactly the legs we wrote
    for key, wp in withdrawn_procs(lib).items():
        apt_, ident_ = key.split()
        for (tid,) in con.execute("select t.ID from Terminals t join Airports a on a.ID=t.AirportID where a.ICAO=? and t.Name=? and t.Proc='3'",
                                  (apt_, ident_)).fetchall():
            have = [(r[0], r[1] or "", r[2]) for r in con.execute("select Type, Transition, TrackCode from TerminalLegs where TerminalID=? order by ID", (tid,))]
            if have == [(L["route_type"], L["trans"] or "", L["pt"]) for L in fenix_order(wp)]:
                write("delete from TerminalLegsEx where ID in (select ID from TerminalLegs where TerminalID=?)", (tid,))
                write("delete from TerminalLegs where TerminalID=?", (tid,))
                write("delete from Terminals where ID=?", (tid,))
                print(f"  {apt_} {ident_:6} removed (withdrawn from the library)")
    for _, p, _ in lib:
        apt, ident = p["airport"], p["ident"]
        a = con.execute("select ID from Airports where ICAO=?", (apt,)).fetchone()
        if not a:
            print(f"  {apt} {ident:6} skipped - airport not in the Fenix navdata"); continue
        aid = a[0]
        rwfix = next((L["fix"] for L in p["legs"] if (L["fix"] or "").startswith("RW")), None)
        m = re.fullmatch(r"[A-Z](\d\d)([LRC]?).*", ident)
        rwy = (rwfix[2:] if rwfix else (m.group(1) + m.group(2) if m else None))
        rw = con.execute("select ID, Latitude, Longtitude from Runways where AirportID=? and Ident=?", (aid, rwy)).fetchone() if rwy else None
        if rwfix and not rw:
            print(f"  {apt} {ident:6} skipped - runway {rwfix} is not in this Fenix navdata"); continue
        reg = region(aid)
        ids, added = {}, []
        for f, v in p["fixes"].items():
            if f.startswith("RW"):
                continue
            wid = fix_id(f, v["lat"], v["lon"])
            if wid is None:   # our own fix: add it (named "(CUSTOM)" so it is recognisable)
                wid = nxt("Waypoints")
                write("insert into Waypoints (ID, Ident, Collocated, Name, Latitude, Longtitude, NavaidID) values (?,?,?,?,?,?,?)",
                      (wid, f, 0, f"{f} (CUSTOM)", round(v["lat"], 8), round(v["lon"], 8), None))
                write("insert into WaypointLookup (Ident, Country, ID) values (?,?,?)", (f, reg, wid))
                wpts.setdefault(f, []).append((wid, v["lat"], v["lon"]))   # reused by later approaches at this airport
                added.append(f)
            ids[f] = wid
        old = con.execute("select ID from Terminals where AirportID=? and Name=? and Proc='3'", (aid, ident)).fetchall()
        for (tid,) in old:
            write("delete from TerminalLegsEx where ID in (select ID from TerminalLegs where TerminalID=?)", (tid,))
            write("delete from TerminalLegs where TerminalID=?", (tid,))
            write("delete from Terminals where ID=?", (tid,))
        tid = nxt("Terminals")
        full = f"{ident} " + (proc_name(ident).upper() if not proc_name(ident).startswith(ident) else ident)
        write("insert into Terminals (ID, AirportID, Proc, ICAO, FullName, Name, Rwy, RwyID, IlsID) values (?,?,?,?,?,?,?,?,?)",
              (tid, aid, "3", apt, full[:30], ident, rwy, rw[0] if rw else None, None))
        legs = fenix_order(p)
        fin = [L for L in legs if L["route_type"] != "A"]
        map_i = next((i for i, L in enumerate(fin) if L["fix"] and (L["fix"].startswith("RW") or (L.get("desc") or "").ljust(4)[3] == "M")), None)
        lid = nxt("TerminalLegs")
        for L in legs:
            f = L["fix"]; is_map = map_i is not None and L is fin[map_i]
            if f and f.startswith("RW"):
                wid, la, lo = None, rw[1], rw[2]
            elif f:
                wid, la, lo = ids.get(f), p["fixes"][f]["lat"], p["fixes"][f]["lon"]
            else:
                wid = la = lo = None
            cen = L.get("center"); cv = p["fixes"].get(cen) if cen else None
            desc = L.get("desc") or ""
            write("insert into TerminalLegs (ID, TerminalID, Type, Transition, TrackCode, WptID, WptLat, WptLon, TurnDir, NavID, NavLat, NavLon,"
                  " NavBear, NavDist, Course, Distance, Alt, Vnav, CenterID, CenterLat, CenterLon, WptDescCode) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (lid, tid, "A" if L["route_type"] == "A" else "R", L["trans"] if L["route_type"] == "A" else "", L["pt"], wid,
                   round(la, 8) if la is not None else None, round(lo, 8) if lo is not None else None, L.get("turn"),
                   None, None, None, None, None, L.get("crs"), L.get("dist"), fenix_alt(L, is_map),
                   abs(L["va"]) if L.get("va") else None, ids.get(cen) if cen else None,
                   round(cv["lat"], 8) if cv else None, round(cv["lon"], 8) if cv else None, desc or None))
            spd = L.get("spd")
            write("insert into TerminalLegsEx (ID, IsFlyOver, SpeedLimit, SpeedLimitDescription) values (?,?,?,?)",
                  (lid, 1 if desc.ljust(2)[1] == "Y" else 0, spd, ("A" if L.get("spdd") == "+" else "B") if spd else None))
            lid += 1
        print(f"  {apt} {ident:6} {len(legs):2} legs " + ("replaced" if old else "added") + f"; custom fixes: {', '.join(added) or '-'}")
    if not dry:
        con.commit()
        print(f"  integrity: {con.execute('pragma quick_check').fetchone()[0]}")
    con.close()


# ---------------------------------------------------------------- settings (shared with the desktop app)
SETTINGS = pathlib.Path(os.environ.get("APPDATA", ".")) / "ApproachManager" / "settings.json"
DEFAULTS = pathlib.Path(getattr(sys, "_MEIPASS", HERE)) / "defaults.json"   # shipped inside the exe: default update source (written by installer\build.ps1)


def settings():
    s = json.loads(SETTINGS.read_text(encoding="utf-8-sig")) if SETTINGS.exists() else {}   # -sig: PowerShell writes a BOM
    d = json.loads(DEFAULTS.read_text()) if DEFAULTS.exists() else {}
    for k, v in d.items():
        s.setdefault(k, v)
    s.setdefault("extra_roots", []); s.setdefault("unchecked", [])
    return s


def save_settings(s):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(s, indent=1))


def usercfg_files():
    env = os.environ.get
    out = [pathlib.Path(env("APPDATA", "")) / "Microsoft Flight Simulator 2024" / "UserCfg.opt"]   # Steam
    for d in store_dirs():                                                                         # MS Store / Xbox
        if "flightsimulator_" not in d.name.lower():   # 2020's UserCfg points at the 2020 packages
            out += [real_dir(d / "LocalCache") / "UserCfg.opt", real_dir(d / "LocalState") / "UserCfg.opt"]
    return out


def describe(path):
    """'found' / 'absent (... exists up to X)' / 'NO ACCESS: ...' - for the search log, so a missing folder is explained."""
    path = pathlib.Path(path)
    try:
        os.stat(path)
        if path.is_dir():
            os.listdir(path)
        return "found"
    except PermissionError as e:
        return f"NO ACCESS ({e.strerror}) - Windows blocks reading it"
    except OSError:
        for parent in path.parents:
            try:
                if parent.is_dir():
                    return f"absent - exists up to {parent}"
            except OSError:
                pass
        return "absent"


def community_dir(s=None):
    """Settings override, else InstalledPackagesPath from MSFS 2024's UserCfg.opt + \\Community."""
    s = s or settings()
    if s.get("community") and pathlib.Path(s["community"]).is_dir():
        return pathlib.Path(s["community"])
    for f in usercfg_files():
        try:
            m = re.search(r'^InstalledPackagesPath\s+"([^"]+)"', f.read_text(errors="ignore"), re.M) if f.exists() else None
        except OSError:
            m = None
        if m and (pathlib.Path(m.group(1)) / "Community").is_dir():   # only a folder that really exists counts
            return pathlib.Path(m.group(1)) / "Community"
    return None


def sdk_dir(s=None):
    s = s or settings()
    for d in (s.get("sdk"), os.environ.get("MSFS2024_SDK"), r"C:\MSFS 2024 SDK"):
        if d and (pathlib.Path(d) / "Tools" / "bin" / "fspackagetool.exe").exists():
            return pathlib.Path(d)
    return None


def paths_report(s=None):
    s = s or settings()
    rows = [("Library", LIB), ("Settings file", SETTINGS), ("Update source", s.get("update_source") or "-"),
            ("Community folder", community_dir(s) or "not found - set it in Settings"),
            ("MSFS 2024 SDK", sdk_dir(s) or "not installed (only needed to build the sim package)"),
            ("Sim package project", sim_project(s))]
    rows += [("Database search root", r) for r in default_roots() + [pathlib.Path(os.path.expandvars(x)) for x in s.get("extra_roots", [])]]
    rows += [("Database added by hand", f) for f in s.get("extra_files", [])]
    rows += [("Fenix A320 navdata", fenix_path(s))]
    return rows


LOGFILE = SETTINGS.parent / "approachmanager.log"   # the app's log window, kept on disk (last ~1 MB) for debugging


def diagnostics(s=None, log_text="", budget=25):
    """One text report for debugging someone else's PC: versions, every search path and why it was (not) found,
    the databases found, scan notes, settings (token removed) and the recent log."""
    import platform
    s = s or settings()
    L = [f"Approach Manager {VERSION} diagnostics - {time.strftime('%Y-%m-%d %H:%M:%S')}",
         f"Windows: {platform.platform()}   Python {platform.python_version()}   frozen: {getattr(sys, 'frozen', False)}",
         f"APPDATA={os.environ.get('APPDATA')}   LOCALAPPDATA={os.environ.get('LOCALAPPDATA')}",
         f"MSFS running: {msfs_running() or 'no'}", "", "== Paths"]
    L += [f"  {k:22} {v}" for k, v in paths_report(s)]
    L += ["", "== Database search folders"]
    roots = default_roots() + [pathlib.Path(os.path.expandvars(x)) for x in s.get("extra_roots", [])]
    L += [f"  {r}\n      {describe(r)}" for r in roots]
    L += ["", "== Path probe (what Windows reports for each step towards the add-on databases)"]
    for d in store_dirs():
        chain = [d, d / "LocalState", d / "LocalState" / "WASM", d / "LocalState" / "WASM" / "MSFS2024"]
        L += [f"  {c}\n      {probe(c)}" for c in chain]
    for f in s.get("extra_files", []):
        L += [f"  {f}  (added by hand)\n      {probe(f)}"]
    L += ["", "== MSFS store/xbox app folders (each entry: folder / junction / shortcut -> target)"]
    for d in store_dirs():
        L.append(f"  {d}  [{describe(d)}]")
        try:
            for e in sorted(os.scandir(d), key=lambda e: e.name):
                fs = os.path.join(e.path, "target.lnk")
                kind = "shortcut -> " + str(lnk_target(e.path)) if e.name.lower().endswith(".lnk") else \
                    ("folder shortcut -> " + str(lnk_target(fs))) if e.is_dir() and os.path.exists(fs) else \
                    ("junction/symlink -> " + str(link_target(e.path) or (os.readlink(e.path) if hasattr(os, "readlink") else "?"))) if (e.is_symlink() or getattr(os.path, "isjunction", lambda x: False)(e.path)) else \
                    "folder" if e.is_dir() else "file"
                L.append(f"      {e.name:28} {kind}")
        except OSError as e:
            L.append(f"      (can't list: {e})")
    L += ["", "== MSFS settings files (UserCfg.opt)"]
    for u in usercfg_files():
        st = describe(u); line = f"  {u}  [{st}]"
        if st == "found":
            try:
                m = re.search(r'^InstalledPackagesPath\s+"([^"]+)"', u.read_text(errors="ignore"), re.M)
                line += f"  InstalledPackagesPath={m.group(1) if m else 'not in file'}"
            except OSError as e:
                line += f"  (can't read: {e})"
        L.append(line)
    com = community_dir(s)
    t_start = time.time()
    over = lambda: time.time() - t_start > budget
    L += ["", "== Deep search for add-on nav databases (AppData, MSFS app folders)"]
    try:
        t = time.time(); found = deep_find(s, limit_s=10)
        L.append(f"  (took {time.time() - t:.1f}s)")
        for f in found:
            try:
                c = open_ro(f); a = c.execute("select current_airac from tbl_header").fetchone()[0]; c.close()
            except Exception as e:
                a = f"unreadable ({e})"
            L.append(f"  AIRAC {a}  {f}")
    except Exception as e:
        L.append(f"  failed: {e!r}")
    L += ["", "== Folder trees"]
    for top in ([] if over() else store_dirs() + [pathlib.Path(os.environ.get("APPDATA", "")) / "Microsoft Flight Simulator 2024"]):
        base = len(top.parts)
        try:
            for dirpath, dirs, _ in os.walk(top):
                depth = len(pathlib.Path(dirpath).parts) - base
                if depth >= 4:
                    dirs[:] = []; continue
                L.append("  " + "  " * depth + (pathlib.Path(dirpath).name if depth else str(top)))
        except OSError as e:
            L.append(f"  {top}: {e}")
    L += ["", f"== Community folder: {com or 'NOT FOUND'}" + (f"  [{describe(com)}]" if com else "")]
    L += [f"  add-on folder: {d}" for d in package_dirs(s)]
    L += ["", "== Nav databases found"]
    try:
        t = time.time(); dbs = all_databases(roots, s)
        L.append(f"  (scan took {time.time() - t:.1f}s; whole report so far {time.time() - t_start:.1f}s)")
        for d in dbs:
            L.append(f"  {d['package']:28} AIRAC {d['airac']}  {d['schema']}{'  built-in' if d.get('bundled') else ''}"
                     f"{'  (deep search)' if d.get('found_by') else ''}"
                     f"{'  read-only' if d.get('readonly') else ''}  {d['path']}")
            d["con"].close()
    except Exception as e:
        L.append(f"  scan failed: {e!r}")
    L += [f"  note: {n}" for n in SCAN_NOTES] or []
    marker = installed_sim(com) if com else None
    L += ["", f"== Sim package: installed {marker.get('version') if marker else 'no'}; available {available_sim(s) or 'none'}"]
    L += ["", f"== Library: {LIB}  ({len(library())} approaches)"]
    safe = {k: ("<hidden>" if "token" in k and v else v) for k, v in s.items()}
    L += ["", "== Settings", json.dumps(safe, indent=1, default=str)]
    L += ["", "== Log", log_text.strip() or (LOGFILE.read_text(errors="ignore")[-20000:] if LOGFILE.exists() else "(empty)")]
    return "\n".join(L) + "\n"


def probe(path):
    """Everything Windows says about one path: attributes, link (reparse) tag, and the error each kind of access gives."""
    path = pathlib.Path(path); out = []
    try:
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0); tag = getattr(st, "st_reparse_tag", 0)
        out.append(f"lstat ok attrs=0x{attrs:x}" + (f" REPARSE tag=0x{tag:x}" if attrs & 0x400 else ""))
    except OSError as e:
        out.append(f"lstat ERR {type(e).__name__} errno={e.errno} winerror={getattr(e, 'winerror', None)} {e.strerror}")
    try:
        os.stat(path); out.append("stat ok")
    except OSError as e:
        out.append(f"stat ERR {type(e).__name__} winerror={getattr(e, 'winerror', None)} {e.strerror}")
    if path.suffix.lower() == ".s3db":
        try:
            with open(path, "rb") as fh: fh.read(16)
            out.append("read ok")
        except OSError as e:
            out.append(f"read ERR winerror={getattr(e, 'winerror', None)} {e.strerror}")
    else:
        try:
            out.append(f"list ok ({len(os.listdir(path))} entries)")
        except OSError as e:
            out.append(f"list ERR winerror={getattr(e, 'winerror', None)} {e.strerror}")
    return "; ".join(out)


def cmd_diag(a):
    print(diagnostics())


def cmd_paths(a):
    for k, v in paths_report():
        print(f"  {k:22} {v}")


# ---------------------------------------------------------------- sim navdata package (default aircraft)
SIM_PKG = "approachmanager-navdata"
OLD_SIM_PKGS = ["kyle-ksba-rnav-visual-25"]   # hand-made packages the ApproachManager package replaces
SIM_MARKER = "approachmanager.json"           # inside the built package: library version + hash of every procedure in it
SIM_FORMAT = 3   # bump when the XML the sim gets changes for unchanged procedures (2 = real ICAO regions, not all K2;
                 # 3 = "at" altitudes carry altitudeDescriptor="A" so avionics/VNAV see them):
                 # it is part of each procedure's hash, so every app sees the rebuilt package as newer


def sim_hash(p):
    return proc_hash(dict(p, _sim_format=SIM_FORMAT))


def sim_project(s=None):
    s = s or settings()
    return pathlib.Path(s.get("sim_project") or (SETTINGS.parent / "simpkg"))


def proc_hash(p):
    return __import__("hashlib").sha1(json.dumps(p, sort_keys=True).encode()).hexdigest()[:16]


def sim_xml(entries, con):
    """MSFS 2024 SDK navdata XML per airport: {apt: xml}. entries = [(name, procedure, meta)]; con = any DFD v1 database
    (airport reference point). Rules bglcomp enforces (from tools/simxml.py): approach fixType never RUNWAY (use the FAF),
    no altitudeDescriptor for "at", TF legs need course + distance, DF legs need flyOver."""
    by_apt, skipped = {}, []
    for name, p, _ in entries:
        by_apt.setdefault(p["airport"], []).append((name, p))
    out = {}
    for apt, procs in sorted(by_apt.items()):
        r = con.execute("select airport_ref_latitude,airport_ref_longitude,elevation from tbl_airports where airport_identifier=?", (apt,)).fetchone()
        if not r:
            skipped += [f"{n}: airport not in the nav database" for n, _ in procs]; continue
        icao = airport_region(con, apt)
        X = ['<?xml version="1.0" encoding="utf-8"?>', '<!-- ApproachManager - personal sim use only. -->',
             '<FSData version="9.0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="bglcomp.xsd">',
             f'  <Airport ident="{apt}" regionCode="{icao}" lat="{r[0]}" lon="{r[1]}" alt="{r[2]}F">']
        waypoints = {}
        body = []
        for name, p in procs:
            try:
                body += _sim_approach(p, waypoints, con, icao)
            except ValueError as e:
                skipped.append(f"{name}: {e}")
        X += [f'    <Waypoint waypointType="NAMED" waypointRegion="{icao}" waypointIdent="{f}" lat="{v[0]:.8f}" lon="{v[1]:.8f}"/>'
              for f, v in sorted(waypoints.items())]
        X += body + ["  </Airport>", "</FSData>"]
        if body:
            out[apt] = "\n".join(X) + "\n"
    return out, skipped


def _sim_approach(p, waypoints, con, icao):
    F, MV = p["fixes"], p["magvar"]
    def freg(f):   # region the sim knows the fix by: our own fixes get the airport's, existing ones their own
        v = F.get(f)
        return icao if not v or v.get("add") or not v.get("ref") else ref_region(con, v["ref"], icao)
    def ftype(f):
        if f.startswith("RW"): return "RUNWAY"
        v = F.get(f)
        if not v or v.get("add"): return "TERMINAL_WAYPOINT"
        return {"tbl_vhfnavaids": "VOR", "tbl_enroute_waypoints": "WAYPOINT", "tbl_terminal_waypoints": "TERMINAL_WAYPOINT",
                "tbl_runways": "RUNWAY"}[v["ref"].split("|")[0]]
    def cd(a, b):
        p1, p2 = math.radians(F[a]["lat"]), math.radians(F[b]["lat"]); dl = math.radians(F[b]["lon"] - F[a]["lon"])
        brg = math.degrees(math.atan2(math.sin(dl) * math.cos(p2), math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)))
        return (brg - MV) % 360, 2 * 3440.065 * math.asin(math.sqrt(math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))
    for f, v in F.items():
        if v.get("add"): waypoints[f] = (v["lat"], v["lon"])
    def leg(L, prev, missed):
        a = {"type": L["pt"]}
        if L["pt"] == "DF": a["flyOver"] = "FALSE"
        if L["fix"]: a.update(fixType=ftype(L["fix"]), fixRegion=freg(L["fix"]), fixIdent=L["fix"])
        if L.get("turn") in ("L", "R"): a["turnDirection"] = L["turn"]
        crs, dist = L.get("crs"), L.get("dist")
        if L["pt"] == "TF" and (crs is None or dist is None) and prev: crs, dist = cd(prev, L["fix"])
        if crs is not None: a["magneticCourse"] = f"{crs:.1f}"
        if dist is not None:
            if L.get("dt") == "T": a["time"] = f"{dist:.1f}"
            else: a["distance"] = f"{dist:.1f}N"
        if L["pt"] == "RF": a.update(arcCenterFixType="TERMINAL_WAYPOINT", arcCenterFixRegion=freg(L["center"]), arcCenterFixIdent=L["center"], arcRadius=f'{L["radius"]:.3f}N')
        if L.get("alt") is not None:
            d_ = (L.get("altd") or "").strip()
            a["altitudeDescriptor"] = d_ if d_ in ("+", "-", "B", "C", "G", "H", "I", "J", "V") else "A"   # "A" = at
            a["altitude1"] = f'{L["alt"]}F'
        if L.get("spd"): a.update(speedLimit=str(L["spd"]), speedLimitDescriptor=L.get("spdd") or "-")
        if L.get("va") is not None: a["verticalAngle"] = f'{L["va"]:.2f}'
        d = (L.get("desc") or "").ljust(4)
        if d[3] == "A": a["isIAF"] = "TRUE"
        if d[3] in "BI": a["isIF"] = "TRUE"
        if d[3] == "F": a["isFAF"] = "TRUE"
        if d[3] == "M" and L["fix"]: a["isMAP"] = "TRUE"
        a["requiredNavigationPerformance"] = "1.0N" if (L["route_type"] == "A" or missed) else "0.3N"
        return "<Leg " + " ".join(f'{k}="{v}"' for k, v in a.items()) + "/>"
    fin = [L for L in p["legs"] if L["route_type"] == "R"]
    ri = next((i for i, L in enumerate(fin) if L["fix"] and L["fix"].startswith("RW")), None)
    if ri is None:   # MAP is a named fix (LP/LNAV to a MAP before the runway, or a circling approach)
        ri = next((i for i, L in enumerate(fin) if L["fix"] and (L.get("desc") or "").ljust(4)[3] == "M"), None)
    if ri is None:
        raise ValueError("no missed approach point in the coding")
    faf = next((L for L in fin[:ri] if L.get("desc") and L["desc"].ljust(4)[3] == "F"), fin[0])
    ident = p["ident"]
    m = re.fullmatch(r"[A-Z](\d\d)([LRC]?)-?([A-Z]?)", ident)
    if m:   # straight-in: runway from the ident (R05 -> 5, R26RG -> 26 RIGHT G)
        num, side, suffix = m.group(1).lstrip("0"), m.group(2), m.group(3)
    else:   # circling (RNVA, VDMB...): runway 0, the letter is the suffix
        num, side, suffix = "0", "", ident[-1]
    desig = {"L": "LEFT", "R": "RIGHT", "C": "CENTER"}.get(side, "NONE")
    miss_alt = max([L.get("alt") or 0 for L in fin[ri + 1:]] or [0]) or 3000
    X = [f'    <Approach type="RNAV" runway="{num}" designator="{desig}"' + (f' suffix="{suffix}"' if suffix and suffix != "-" else "") +
         f' gpsOverlay="FALSE" fixType="{ftype(faf["fix"])}" fixRegion="{freg(faf["fix"])}" fixIdent="{faf["fix"]}" altitude="{faf.get("alt") or 0}F"'
         f' heading="{round(fin[ri].get("crs") or 0)}" missedAltitude="{miss_alt}F" lnav="TRUE">']
    def block(tag, ls, missed=False, ind="      ", prev=None):
        # prev carries over into the missed approach: a TF right after the MAP (or after a CA) still needs course + distance
        o = [f"{ind}<{tag}>"]
        for L in ls:
            x = leg(L, prev, missed)
            if L["pt"] == "TF" and ("magneticCourse" not in x or ("distance" not in x and "time" not in x)):
                raise ValueError(f"TF leg to {L['fix']} has no course/distance (bglcomp rejects it)")
            o.append(ind + "  " + x)
            if L["fix"]: prev = L["fix"]
        return o + [f"{ind}</{tag}>"]
    map_fix = fin[ri]["fix"]
    X += block("ApproachLegs", fin[:ri + 1]) + block("MissedApproachLegs", fin[ri + 1:], True, prev=map_fix)
    trans = {}
    for L in p["legs"]:
        if L["route_type"] == "A": trans.setdefault(L["trans"], []).append(L)
    for tn, tl in trans.items():
        X.append(f'      <Transition transitionType="FULL" fixType="{ftype(tn)}" fixRegion="{freg(tn)}" fixIdent="{tn}" '
                 f'altitude="{next((L["alt"] for L in tl if L.get("alt")), 0)}F" name="{tn}">')
        X += block("TransitionLegs", tl, ind="        ") + ["      </Transition>"]
    return X + ["    </Approach>"]


def write_sim_project(proj, entries, con, version):
    """SDK project for the one ApproachManager navdata package: <proj>/approachmanager-navdata.xml, PackageDefinitions\\,
    PackageSources\\navdata\\<apt>.xml. Validated against bglcomp.xsd when lxml + the schema are available."""
    xmls, skipped = sim_xml(entries, con)
    nav = proj / "PackageSources" / "navdata"
    if nav.exists():
        shutil.rmtree(nav)
    nav.mkdir(parents=True); (proj / "PackageDefinitions").mkdir(exist_ok=True)
    for apt, x in xmls.items():
        (nav / f"{apt.lower()}_am.xml").write_text(x, encoding="utf-8")
    (proj / f"{SIM_PKG}.xml").write_text(f'''<?xml version="1.0" encoding="utf-8"?>
<Project Version="2" Name="{SIM_PKG}" FolderName="Packages" MetadataFolderName="PackagesMetadata">
    <OutputDirectory>.</OutputDirectory>
    <TemporaryOutputDirectory>_PackageInt</TemporaryOutputDirectory>
    <Packages>
        <Package>PackageDefinitions\\{SIM_PKG}.xml</Package>
    </Packages>
</Project>
''')
    (proj / "PackageDefinitions" / f"{SIM_PKG}.xml").write_text(f'''<?xml version="1.0" encoding="utf-8"?>
<AssetPackage Version="{version}">
	<ItemSettings>
		<ContentType>SCENERY</ContentType>
		<Title>ApproachManager navdata</Title>
		<Manufacturer>ApproachManager</Manufacturer>
		<Creator>ApproachManager</Creator>
	</ItemSettings>
	<Flags>
		<VisibleInStore>false</VisibleInStore>
		<CanBeReferenced>false</CanBeReferenced>
	</Flags>
	<PackageOrderHint>CUSTOM_NAVDATA_PATCH</PackageOrderHint>
	<AssetGroups>
		<AssetGroup Name="navdata">
			<Type Version="0">BGL</Type>
			<Flags>
				<FSXCompatibility>false</FSXCompatibility>
			</Flags>
			<AssetDir>PackageSources\\navdata\\</AssetDir>
			<OutputDir>scenery\\approachmanager\\navdata\\</OutputDir>
		</AssetGroup>
	</AssetGroups>
</AssetPackage>
''')
    errors = []
    xsd = next((x for x in (HERE / "data" / "bglcomp.xsd", HERE / "bglcomp.xsd") if x.exists()), None)
    if xsd is None and sdk_dir():
        xsd = sdk_dir() / "Tools" / "bin" / "bglcomp.xsd"
    try:
        from lxml import etree
        schema = etree.XMLSchema(etree.parse(str(xsd))) if xsd else None
    except ImportError:
        schema = None
    if schema is not None:
        for f in nav.glob("*.xml"):
            if not schema.validate(etree.parse(str(f))):
                errors.append(f"{f.name}: {schema.error_log.last_error}")
    return dict(airports=sorted(xmls), skipped=skipped, errors=errors, validated=schema is not None)


def build_sim_package(proj, entries, version, sdk=None):
    """Run the SDK packager. NOTE: fspackagetool starts MSFS 2024 to compile and waits for it - the sim must not already
    be running. Writes the ApproachManager marker into the built package. -> package folder."""
    sdk = sdk or sdk_dir()
    if not sdk:
        raise SystemExit("MSFS 2024 SDK not found (Settings > SDK folder). Only needed to build the sim package.")
    if msfs_running():
        raise SystemExit("MSFS is running - quit it first; the SDK packager starts its own copy to build.")
    tool = sdk / "Tools" / "bin" / "fspackagetool.exe"
    r = subprocess.run([str(tool), str(proj / f"{SIM_PKG}.xml"), "-rebuild", "-nopause"], cwd=proj, capture_output=True, text=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    pkg = proj / "Packages" / SIM_PKG
    built = {b.stem.split("_")[0].upper() for b in (pkg / "scenery").rglob("*.bgl")} if pkg.exists() else set()
    if not built:
        raise SystemExit(f"package build failed:\n{(r.stdout or '')[-2000:]}{(r.stderr or '')[-1000:]}")
    sources = {f.stem.split("_")[0].upper() for f in (proj / "PackageSources" / "navdata").glob("*.xml")}
    failed = sorted(sources - built)
    # the marker lists only procedures that really compiled, so the app shows the others as missing
    (pkg / SIM_MARKER).write_text(json.dumps(dict(version=version, failed=failed, procs={
        f"{p['airport']} {p['ident']}": sim_hash(p) for _, p, _ in entries if p["airport"] in built}), indent=1))
    if failed:
        rpt = proj / "_PackageInt" / "_RPTErrors.xml"
        print(f"  NOT compiled by the SDK: {', '.join(failed)}" + (f"  (details: {rpt})" if rpt.exists() else ""))
    return pkg


def available_sim(s=None):
    """The newest built sim package on this PC: from the last update download, or this PC's own SDK build."""
    pk = [p for p in (SETTINGS.parent / "sim_cache" / SIM_PKG, sim_project(s) / "Packages" / SIM_PKG) if (p / SIM_MARKER).exists()]
    return max(pk, key=lambda p: json.loads((p / SIM_MARKER).read_text())["version"]) if pk else None


def installed_sim(community=None):
    community = community or community_dir()
    f = community / SIM_PKG / SIM_MARKER if community else None
    return json.loads(f.read_text()) if f and f.exists() else None


def sim_state(marker, p):
    if marker is None:
        return "MISSING", "ApproachManager sim package not installed in Community"
    h = marker["procs"].get(f"{p['airport']} {p['ident']}")
    if h is None:
        return "MISSING", "not in the installed sim package"
    return ("OK", "") if h == sim_hash(p) else ("DIFFERENT", "installed sim package has an older version")


def install_sim_package(pkg, community=None, retire_old=True):
    """Copy a built package into Community (replacing ours). Old hand-made packages are moved, not deleted, to
    %APPDATA%\\ApproachManager\\retired_packages."""
    community = community or community_dir()
    if not community or not community.exists():
        raise SystemExit("Community folder not found - set it in Settings.")
    if msfs_running():
        raise SystemExit("MSFS is running - quit it before installing the sim package.")
    dst = community / SIM_PKG
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(pkg, dst)
    print(f"  sim package installed: {dst}")
    s = settings()
    if s.pop("sim_removed", None):
        save_settings(s)
    if retire_old:
        for old in OLD_SIM_PKGS:
            if (community / old).exists():
                keep = SETTINGS.parent / "retired_packages"; keep.mkdir(parents=True, exist_ok=True)
                shutil.move(str(community / old), str(keep / f"{old}-{time.strftime('%Y%m%d-%H%M%S')}"))
                print(f"  old package {old} moved out of Community to {keep}")


def remove_sim_package(community=None):
    """Take the ApproachManager sim package out of Community: default aircraft go back to the sim's own navdata.
    The downloaded copy (sim_cache) stays, so Apply can put it back. Remembered in settings (sim_removed) so updates
    and Apply don't quietly reinstall it."""
    community = community or community_dir()
    if not community:
        raise SystemExit("Community folder not found - set it in Settings.")
    if msfs_running():
        raise SystemExit("MSFS is running - quit it before removing the sim package (the sim locks its files).")
    dst = community / SIM_PKG
    if dst.exists():
        shutil.rmtree(dst)
        print(f"  removed {dst} - default aircraft use the sim's own navdata again (start a new flight)")
    else:
        print(f"  nothing to remove: {dst} is not there")
    s = settings(); s["sim_removed"] = True; save_settings(s)


def cmd_sim(a):
    if a.remove:
        return remove_sim_package()
    lib = library(); s = settings(); proj = sim_project(s)
    db = next((d for d in find_databases([pathlib.Path(r) for r in a.root] if a.root else default_roots()) if d["schema"] == "DFD v1"), None)
    con = db["con"] if db else open_ro(HERE / "data" / "e_dfd_PMDG.s3db")
    version = time.strftime("1.%Y%m%d.%H%M")
    res = write_sim_project(proj, lib, con, version)
    print(f"sim navdata XML for {len(res['airports'])} airports -> {proj}" + ("" if res["validated"] else "  (not validated: lxml or bglcomp.xsd missing)"))
    for x in res["skipped"] + res["errors"]:
        print(f"  {x}")
    if res["errors"]:
        sys.exit("schema errors - not building")
    if a.build:
        pkg = build_sim_package(proj, lib, version)
        print(f"built {pkg}")
        if a.install:
            install_sim_package(pkg)


# ---------------------------------------------------------------- distribution: publish / update
# A release = manifest.json + library.zip (+ sim.zip, the built sim package). Sources: "github:owner/repo" (latest
# release; private repos need a token in Settings) or a folder path. Entries an update installed are listed in
# library/.managed.json, so later updates can remove what was withdrawn without touching the user's own entries.
def _entry_hash(folder):
    h = __import__("hashlib").sha1()
    for f in sorted(folder.rglob("*")):
        if f.is_file():
            h.update(f.relative_to(folder).as_posix().encode()); h.update(f.read_bytes())
    return h.hexdigest()[:16]


def library_manifest(lib=None):
    lib = pathlib.Path(lib or LIB)
    entries = {d.name: _entry_hash(d) for d in sorted(lib.iterdir()) if (d / "procedure.json").exists()}
    extra = [n for n in ("charts", "nonpublic.json", "withdrawn.json") if (lib / n).exists()]
    return dict(format=1, entries=entries, extra=extra)


def cmd_publish(a):
    """Stage a release (and upload it to GitHub with --repo). Building the sim package starts MSFS (see build_sim_package)."""
    import zipfile
    s = settings(); version = time.strftime("%Y.%m.%d.%H%M")
    if a.upload:   # upload an already staged release (default: the newest one) without rebuilding anything
        root = SETTINGS.parent / "publish"
        stage = pathlib.Path(a.upload) if a.upload != "latest" else max((d for d in root.iterdir() if (d / "manifest.json").exists()), default=None)
        if not stage or not (stage / "manifest.json").exists():
            sys.exit("no staged release to upload")
        man = json.loads((stage / "manifest.json").read_text())
        if man.get("sim", {}).get("failed"):
            sys.exit(f"{stage.name}: sim package missing {', '.join(man['sim']['failed'])} - fix and publish again")
        return gh_release(a.repo or s.get("publish_repo"), publish_token(s), man["version"], stage)
    stage = pathlib.Path(a.to or (SETTINGS.parent / "publish" / version)); stage.mkdir(parents=True, exist_ok=True)
    man = library_manifest(); man.update(version=version, app_min=VERSION, created=time.strftime("%Y-%m-%d %H:%M"))
    with zipfile.ZipFile(stage / "library.zip", "w", zipfile.ZIP_DEFLATED) as z:
        for name in list(man["entries"]) + man["extra"]:
            src = LIB / name
            for f in ([src] if src.is_file() else src.rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(LIB).as_posix())
    pkg = sim_project(s) / "Packages" / SIM_PKG
    if a.build_sim:
        db = next((d for d in find_databases(default_roots()) if d["schema"] == "DFD v1"), None)
        con = db["con"] if db else open_ro(HERE / "data" / "e_dfd_PMDG.s3db")
        res = write_sim_project(sim_project(s), library(), con, time.strftime("1.%Y%m%d.%H%M"))
        if res["errors"]:
            sys.exit("sim XML schema errors:\n" + "\n".join(res["errors"]))
        pkg = build_sim_package(sim_project(s), library(), time.strftime("1.%Y%m%d.%H%M"))
    if (pkg / SIM_MARKER).exists() and json.loads((pkg / SIM_MARKER).read_text()).get("failed") and not a.allow_failed:
        sys.exit(f"sim package is missing {', '.join(json.loads((pkg / SIM_MARKER).read_text())['failed'])} (SDK compile errors) - not publishing")
    if (pkg / SIM_MARKER).exists():
        shutil.make_archive(str(stage / "sim"), "zip", pkg.parent, SIM_PKG)
        man["sim"] = json.loads((pkg / SIM_MARKER).read_text())
    else:
        print("  no built sim package - release has no sim.zip (use --build-sim)")
    setup = HERE / "dist" / f"ApproachManager-Setup-{VERSION}.exe"   # the app itself rides along, so installs can upgrade
    if setup.exists():
        shutil.copy2(setup, stage / setup.name)
        man["app"] = dict(version=VERSION, installer=setup.name)
    else:
        print(f"  {setup.name} not built - release has no installer (run installer/build.ps1 first)")
    (stage / "manifest.json").write_text(json.dumps(man, indent=1))
    print(f"release {version}: {len(man['entries'])} approaches" + (", sim package" if "sim" in man else "") + f" -> {stage}")
    repo = (s.get("publish_repo") or "") if a.repo is None else a.repo   # --repo "" = stage only, never upload
    if repo:
        gh_release(repo, publish_token(s), version, stage)


def publish_token(s):
    """Settings, then GITHUB_TOKEN - also the one saved with setx, which an already-open terminal/VS Code doesn't see yet."""
    t = s.get("publish_token") or os.environ.get("GITHUB_TOKEN")
    if not t and sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                t = winreg.QueryValueEx(k, "GITHUB_TOKEN")[0]
        except OSError:
            t = None
    return t


def _gh(method, url, token, data=None, ctype="application/json", accept="application/vnd.github+json"):
    import urllib.request
    req = urllib.request.Request(url, data=data, method=method, headers={"Accept": accept, "User-Agent": "ApproachManager",
                                                                         **({"Authorization": f"Bearer {token}"} if token else {}),
                                                                         **({"Content-Type": ctype} if data is not None else {})})
    with urllib.request.urlopen(req, timeout=120) as r:
        body = r.read()
    return json.loads(body) if accept.endswith("json") and body else body


def gh_release(repo, token, version, stage):
    if not token:
        raise SystemExit("GitHub token needed to publish (Settings > publish token, or GITHUB_TOKEN)")
    import urllib.error, base64
    api = f"https://api.github.com/repos/{repo}"
    try:
        _gh("GET", f"{api}/commits?per_page=1", token)
    except urllib.error.HTTPError as e:
        if e.code != 409:   # 409 = empty repository: a release needs a commit to tag
            raise SystemExit(f"GitHub: {e.code} {e.read().decode(errors='ignore')[:300]}")
        readme = "# Approach Manager library\n\nApproach library releases for the Approach Manager app (flight simulation use only).\n"
        _gh("PUT", f"{api}/contents/README.md", token,
            json.dumps(dict(message="Initial commit", content=base64.b64encode(readme.encode()).decode())).encode())
        print("  empty repository - added README.md as the first commit")
    try:
        rel = _gh("POST", f"{api}/releases", token,
                  json.dumps(dict(tag_name=f"library-{version}", name=f"Approach library {version}", body="ApproachManager library update")).encode())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"GitHub refused the release: {e.code} {e.read().decode(errors='ignore')[:400]}")
    up = rel["upload_url"].split("{")[0]
    for f in ["manifest.json", "library.zip", "sim.zip"] + sorted(x.name for x in stage.glob("ApproachManager-Setup-*.exe")):
        if (stage / f).exists():
            _gh("POST", f"{up}?name={f}", token, (stage / f).read_bytes(), ctype="application/octet-stream")
            print(f"  uploaded {f}")
    print(f"published to github.com/{repo} as library-{version}")


def fetch_release(source, token=None):
    """-> (manifest, get(name) -> bytes) for the latest release in a folder or 'github:owner/repo'."""
    if source.startswith("github:") and not token:
        # public repo: the release's direct download links - not the REST API, which allows only 60 calls/hour per PC
        import urllib.request, urllib.error
        repo = source.split(":", 1)[1].strip()
        def get(n):
            try:
                req = urllib.request.Request(f"https://github.com/{repo}/releases/latest/download/{n}", headers={"User-Agent": "ApproachManager"})
                with urllib.request.urlopen(req, timeout=120) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                raise
        man = get("manifest.json")
        if man is None:
            raise SystemExit(f"no library release published on github.com/{repo} yet (or the repo is private - add a token in Settings)")
        return json.loads(man), get
    if source.startswith("github:"):
        repo = source.split(":", 1)[1].strip()
        try:
            rel = _gh("GET", f"https://api.github.com/repos/{repo}/releases/latest", token)
        except __import__("urllib.error").error.HTTPError as e:
            if e.code == 404:
                raise SystemExit(f"no library release published on github.com/{repo} yet (or the repo is private - add a token in Settings)")
            raise
        assets = {x["name"]: x["url"] for x in rel.get("assets", [])}
        get = lambda n: _gh("GET", assets[n], token, accept="application/octet-stream") if n in assets else None
    else:
        folder = pathlib.Path(os.path.expandvars(source))
        if not (folder / "manifest.json").exists():   # a publish folder holding several versions: take the newest
            subs = sorted(d for d in folder.iterdir() if (d / "manifest.json").exists()) if folder.is_dir() else []
            if not subs:
                raise SystemExit(f"no manifest.json in {folder}")
            folder = subs[-1]
        get = lambda n: (folder / n).read_bytes() if (folder / n).exists() else None
    return json.loads(get("manifest.json")), get


def check_update(source, token=None, lib=None):
    """-> dict(version, new, changed, removed, sim) without changing anything."""
    lib = pathlib.Path(lib or LIB)
    man, get = fetch_release(source, token)
    local = library_manifest(lib)["entries"] if lib.exists() else {}
    managed = set(json.loads((lib / ".managed.json").read_text())) if (lib / ".managed.json").exists() else set()
    new = [n for n in man["entries"] if n not in local]
    changed = [n for n, h in man["entries"].items() if n in local and local[n] != h]
    removed = [n for n in managed if n not in man["entries"] and n in local]
    # the sim package only needs downloading when the copy we already have (downloaded or installed) is older - updates
    # don't install it into Community any more, so comparing with Community alone offered it on every check
    have = [m for m in (installed_sim(), json.loads((SETTINGS.parent / "sim_cache" / SIM_PKG / SIM_MARKER).read_text())
                        if (SETTINGS.parent / "sim_cache" / SIM_PKG / SIM_MARKER).exists() else None) if m]
    sim = "sim" in man and not any(m.get("procs") == man["sim"].get("procs") for m in have)
    app = man.get("app") if newer(man.get("app", {}).get("version", "0"), VERSION) else None
    return dict(version=man.get("version"), new=new, changed=changed, removed=removed, sim=sim, app=app, manifest=man, get=get)


def newer(a, b):
    v = lambda x: tuple(int(n) for n in re.findall(r"\d+", str(x)))
    return v(a) > v(b)


def download_app(u):
    """Save the newer app's installer to %TEMP% -> path. Running it upgrades the app in place."""
    import tempfile
    data = u["get"](u["app"]["installer"])
    if not data:
        raise SystemExit("the release lists a new app version but has no installer attached")
    f = pathlib.Path(tempfile.gettempdir()) / u["app"]["installer"]
    f.write_bytes(data)
    return f


def apply_update(u, lib=None, install_sim=True):
    """Install a checked update: library entries (new/changed/withdrawn), then the sim package into Community."""
    import io, zipfile, tempfile
    lib = pathlib.Path(lib or LIB); lib.mkdir(parents=True, exist_ok=True)
    if (lib.parent / "approach_manager.py").exists() and (lib.parent / "tools").is_dir():
        # the project's own library (the publisher's PC): it is the source of releases and usually NEWER than the last
        # one - an update put a withdrawn approach back and replaced 243 new plates with the release's 20
        print("  library: this is the project library releases are made from - left as it is (publish to share it)")
        u = dict(u, new=[], changed=[], removed=[], manifest=dict(u["manifest"], extra=[]))
    if u["new"] or u["changed"] or u["removed"] or any(not (lib / e).exists() for e in u["manifest"].get("extra", [])):
        z = zipfile.ZipFile(io.BytesIO(u["get"]("library.zip")))
        for name in u["new"] + u["changed"] + u["manifest"].get("extra", []):
            if (lib / name).is_dir() and name != "charts":   # charts: merged, so plates made on this PC stay
                shutil.rmtree(lib / name)
            for m in z.namelist():
                if m == name or m.startswith(name + "/"):
                    z.extract(m, lib)
        for name in u["removed"]:
            shutil.rmtree(lib / name, ignore_errors=True)
        print(f"  library: {len(u['new'])} new, {len(u['changed'])} updated, {len(u['removed'])} withdrawn")
    managed = set(json.loads((lib / ".managed.json").read_text())) if (lib / ".managed.json").exists() else set()
    (lib / ".managed.json").write_text(json.dumps(sorted((managed - set(u["removed"])) | set(u["manifest"]["entries"])), indent=0))
    if u["sim"]:
        data = u["get"]("sim.zip")
        if data:   # kept in sim_cache, so Apply can (re)install it into Community later
            cache = SETTINGS.parent / "sim_cache"
            shutil.rmtree(cache, ignore_errors=True); cache.mkdir(parents=True)
            zipfile.ZipFile(io.BytesIO(data)).extractall(cache)
            if install_sim and not settings().get("sim_removed"):   # the user took it out: keep it out
                install_sim_package(cache / SIM_PKG)
    print(f"  up to date with library {u['version']}. Apply writes it into the PMDG databases.")


def cmd_update(a):
    s = settings(); src = a.source or s.get("update_source")
    if not src:
        sys.exit("no update source - set it in Settings or pass --source (github:owner/repo or a folder)")
    u = check_update(src, s.get("token"))
    print(f"library {u['version']}: {len(u['new'])} new, {len(u['changed'])} changed, {len(u['removed'])} withdrawn"
          + (", sim package newer" if u["sim"] else "") + (f"; app {u['app']['version']} available (you have {VERSION})" if u["app"] else ""))
    if not a.check:
        apply_update(u, install_sim=not a.no_sim)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c, f in (("scan", cmd_scan), ("status", cmd_status)):
        s = sub.add_parser(c); s.add_argument("--root", action="append", help="search here instead of the default roots"); s.set_defaults(fn=f)
    s = sub.add_parser("apply"); s.add_argument("--root", action="append"); s.add_argument("--dry-run", action="store_true")
    s.add_argument("--only", action="append", help="only packages containing this, e.g. pmdg-aircraft-73"); s.set_defaults(fn=cmd_apply)
    for c, f in (("backups", cmd_backups), ("restore", cmd_restore)):
        s = sub.add_parser(c); s.add_argument("aircraft", help="package, e.g. pmdg-aircraft-738"); s.add_argument("--root", action="append")
        if c == "restore":
            s.add_argument("backup", help="backup file name, from 'backups'")
        s.set_defaults(fn=f)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    sub.add_parser("paths").set_defaults(fn=cmd_paths)
    sub.add_parser("diag", help="debug report: paths, databases, settings, log").set_defaults(fn=cmd_diag)
    s = sub.add_parser("sim", help="sim navdata package for default aircraft"); s.add_argument("--root", action="append")
    s.add_argument("--build", action="store_true", help="run the SDK packager (starts MSFS)"); s.add_argument("--install", action="store_true")
    s.add_argument("--remove", action="store_true", help="take the sim package out of Community (default aircraft back to stock)")
    s.set_defaults(fn=cmd_sim)
    s = sub.add_parser("publish", help="stage a library release (+ upload to GitHub)"); s.add_argument("--to"); s.add_argument("--repo")
    s.add_argument("--build-sim", action="store_true", help="rebuild the sim package first (runs MSFS's compiler in the background)")
    s.add_argument("--upload", nargs="?", const="latest", help="only upload a staged release (default: the newest)")
    s.add_argument("--allow-failed", action="store_true", help="publish even if some airports did not compile"); s.set_defaults(fn=cmd_publish)
    s = sub.add_parser("update", help="pull the latest library release"); s.add_argument("--source"); s.add_argument("--check", action="store_true")
    s.add_argument("--no-sim", action="store_true"); s.set_defaults(fn=cmd_update)
    s = sub.add_parser("specials", help="hidden company/special procedures in one database")
    s.add_argument("aircraft"); s.add_argument("--airport"); s.add_argument("--all", action="store_true", help="all countries, not just US airports")
    s.add_argument("--root", action="append"); s.set_defaults(fn=cmd_specials)
    for c in ("show", "hide"):
        s = sub.add_parser(c, help=f"{c} hidden specials in the PMDG FMC (takes effect on apply)")
        s.add_argument("airport"); s.add_argument("ident", nargs="+"); s.set_defaults(fn=cmd_show_hide)
    for c, f in (("import-nj", cmd_import_nj), ("import-build", cmd_import_build)):
        s = sub.add_parser(c)
        if c == "import-nj":
            s.add_argument("airport"); s.add_argument("ident")
            s.add_argument("--expiring", action="store_true", help="also take procedures only in the expiring cycle (Collins flag E)")
        else:
            s.add_argument("file"); s.add_argument("--key", help='only this procedure, e.g. "KHCR R22-H"')
            s.add_argument("--source", required=True); s.add_argument("--cycle", default=NJ_CYCLE)
        for o in ("--name", "--chart", "--notes"):
            s.add_argument(o)
        s.add_argument("--force", action="store_true"); s.set_defaults(fn=f)
    a = ap.parse_args()
    os.chdir(HERE)  # the tools use project-relative paths
    a.fn(a)


if __name__ == "__main__":
    main()
