"""Generate ApproachManager plates for many nav-database procedures in one run (resumable, one failure doesn't stop it).
Usage: python tools/batch_plates.py specials          hidden US specials with no public FAA chart (= the app's Hidden specials tab) - the usual run
       python tools/batch_plates.py nonpublic         every US approach with no public FAA chart, hidden or not
       python tools/batch_plates.py hidden-us        every US approach Navigraph hides from the FMC (aircraft_category NULL)
       python tools/batch_plates.py list FILE        "APT IDENT" per line
Plates go to out/plates/<APT>_<IDENT>/ and library/charts/<APT>_<IDENT>.pdf (as plate_gen --db). Existing charts and
procedures that have a library entry (own plate) are skipped. Progress + failures: out/batch_plates.log.
"""
import sys, time, json, shutil, sqlite3, pathlib, traceback

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "plates")); sys.path.insert(0, str(ROOT / "tools"))
import approach_manager as am
import plate_gen as pg

def specials_nonpublic():
    """The app's Hidden specials tab with its default filters: hidden (aircraft_category NULL) US approaches that have no
    public FAA chart (library/nonpublic.json, from tools/nonpublic.py)."""
    con = am.open_ro((ROOT / "data" / "e_dfd_PMDG.s3db").resolve())
    nonpub = json.loads((ROOT / "library" / "nonpublic.json").read_text())["procs"]
    return [(a, i) for a, i, _ in am.hidden_specials(con) if am.is_us(a) and f"{a} {i}" in nonpub]


mode = sys.argv[1]
if mode == "specials":
    todo = specials_nonpublic()
elif mode == "nonpublic":   # every US approach with no public FAA chart, hidden or not
    todo = [tuple(k.split()) for k in sorted(json.loads((ROOT / "library" / "nonpublic.json").read_text())["procs"])]
elif mode == "hidden-us":
    c = sqlite3.connect(ROOT / "data" / "e_dfd_PMDG.s3db")
    todo = c.execute("select airport_identifier, procedure_identifier from tbl_iaps where area_code='USA' group by 1,2 "
                     "having sum(aircraft_category is null)=count(*) order by 1,2").fetchall()
else:
    todo = [tuple(l.split()[:2]) for l in pathlib.Path(sys.argv[2]).read_text().splitlines() if l.strip()]
own = {(p["airport"], p["ident"]) for _, p, _ in am.library()}
charts = am.LIB / "charts"; charts.mkdir(parents=True, exist_ok=True)
out = ROOT / "out" / "plates"; log = open(ROOT / "out" / "batch_plates.log", "a", encoding="utf-8")
done = skipped = failed = 0; t0 = time.time()
for k, (apt, ident) in enumerate(todo, 1):
    if (apt, ident) in own or (charts / f"{apt}_{ident}.pdf").exists():
        skipped += 1; continue
    try:
        pdf = pg.plate(pg.from_db(apt, ident), out / f"{apt}_{ident}")
        shutil.copy2(pdf, charts / f"{apt}_{ident}.pdf")
        done += 1
    except Exception as e:
        failed += 1
        log.write(f"FAIL {apt} {ident}: {e!r}\n{traceback.format_exc(limit=2)}\n")
    if k % 10 == 0 or k == len(todo):
        el = time.time() - t0; rate = el / max(done + failed, 1)
        msg = f"{k}/{len(todo)}  made {done}  skipped {skipped}  failed {failed}  {el / 60:.0f} min, ~{rate * (len(todo) - k) / 60:.0f} min left"
        log.write(msg + "\n"); log.flush(); print(msg, flush=True)
print(f"done: made {done}, skipped {skipped}, failed {failed} -> {charts}")
