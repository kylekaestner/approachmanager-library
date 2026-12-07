"""Approach Manager - desktop window over approach_manager.py.

Shows every nav database on this PC against the approach library and puts the approaches back in after
AIRAC updates. Approaches are added to the library outside the app (with Claude, via approach_manager.py).
Settings live in %APPDATA%\\ApproachManager\\settings.json.
"""
import contextlib, json, os, pathlib, queue, re, shutil, subprocess, sys, threading, tkinter as tk
from tkinter import filedialog, messagebox, ttk

import approach_manager as am
import chart_viewer

SETTINGS = am.SETTINGS
STATE = {"OK": "OK", "MISSING": "missing", "DIFFERENT": "differs", "NA": "n/a"}
SIM = "MSFS default aircraft"   # the grid column for the sim navdata package in Community


def load_settings():
    s = am.settings()
    if not s.get("library"):   # installed app: the library lives in %APPDATA% and is downloaded from the update source
        frozen = getattr(sys, "frozen", False)
        s["library"] = str(SETTINGS.parent / "library" if frozen else pathlib.Path(__file__).resolve().parent / "library")
    return s


def save_settings(s):
    am.save_settings(s)


PALETTES = {
    "light": dict(bg="#fafafa", panel="#ffffff", fg="#1c1c1c", dim="#5f6368", faint="#8a8f96", line="#e3e3e3", zebra="#f7f7f7",
                  accent="#2f6fdb", accent_fg="#ffffff", accent_hover="#255cc0", head="#eaeef2", entry="#ffffff", sel="#dbe8fd",
                  ok=("#e3f4e6", "#1b6e2a"), missing=("#fde4e1", "#b42318"), diff=("#fff1d6", "#9a5b00"),
                  na=("#f0f0f0", "#8a8a8a"), wait=("#f6f6f6", "#9a9a9a"), muted=("#f0f0f0", "#8a8a8a")),   # the original colours
    "dark": dict(bg="#1c1c1c", panel="#202020", fg="#f3f3f3", dim="#b4b4b4", faint="#8a8a8a", line="#383838", zebra="#262626",
                 accent="#4f8ef7", accent_fg="#ffffff", accent_hover="#6aa0f8", head="#2b2b2b", entry="#2b2b2b", sel="#2f4f8f",
                 ok=("#173a24", "#6fdd8b"), missing=("#46201e", "#ff8a80"), diff=("#3f3214", "#f2c14e"),
                 na=("#2a2e36", "#8b939e"), wait=("#23272f", "#8b939e"), muted=("#2a2e36", "#7a828e")),
}
T = dict(PALETTES["light"])
CELL, MUTED = {}, ("", "")


def set_palette(name):
    """Fill T / CELL / MUTED in place for the light or dark palette (the grid and labels read them when they draw)."""
    global MUTED
    T.clear(); T.update(PALETTES[name])
    CELL.update({"OK": (*T["ok"], "✓  OK"), "MISSING": (*T["missing"], "✗  Missing"), "DIFFERENT": (*T["diff"], "≠  Differs"),
                 "NA": (*T["na"], "–  n/a"), "WAIT": (*T["wait"], "checking...")})
    MUTED = T["muted"]


def windows_dark():
    """Windows 'app mode' is dark (Settings > Personalisation > Colours)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


set_palette("light")
NAMES = {"fenix-a320": "Fenix A320", "pmdg-aircraft-736": "PMDG 737-600", "pmdg-aircraft-737": "PMDG 737-700", "pmdg-aircraft-738": "PMDG 737-800",
         "pmdg-aircraft-739": "PMDG 737-900", "pmdg-aircraft-77er": "PMDG 777-200ER", "pmdg-aircraft-77w": "PMDG 777-300ER",
         "pmdg-aircraft-77l": "PMDG 777-200LR", "pmdg-aircraft-77f": "PMDG 777F", "inibuilds-aircraft-a350": "iniBuilds A350",
         "inibuilds-aircraft-a220": "iniBuilds A220", "inibuilds-aircraft-a380": "iniBuilds A380",
         "fss-aircraft-e17x": "FSS E170/E175", "fss-aircraft-e19x": "FSS E190/E195", "aerosoft-crj": "Aerosoft CRJ"}


def friendly(pkg):
    return NAMES.get(pkg, pkg)


def column_name(db):
    return friendly(db["package"]) + (" (MSFS 2020)" if db.get("sim") == "2020" else "") +         (" (built-in navdata - only used if never updated)" if db.get("bundled") else "")


def middle_scroll(w):
    """Middle button on any scrollable widget (list, grid, log): drag = fast scroll (dragging the widget's full height
    covers the whole content, never slower than 3x a normal drag); click without dragging = browser-style autoscroll
    (speed grows with the distance from the click) until the next click or Esc."""
    st = {}
    axes = [a for a in ("y", "x") if hasattr(w, a + "view")]

    def view(a): return getattr(w, a + "view")()
    def size(a): return max(w.winfo_height() if a == "y" else w.winfo_width(), 1)
    def move(a, px):   # scroll by px pixels of the widget's own size, as a fraction of the content
        first, last = view(a); vis = max(last - first, 1e-6)
        getattr(w, a + "view_moveto")(min(max(first + px * vis / size(a), 0.0), 1.0))

    def down(e):
        if st.get("auto"):
            return stop()
        st.update(x=e.x, y=e.y, moved=False, start={a: view(a)[0] for a in axes})
        return "break"
    def drag(e):
        if "start" not in st:
            return
        d = {"x": e.x - st["x"], "y": e.y - st["y"]}
        if not st["moved"] and abs(d["x"]) + abs(d["y"]) <= 6:
            return "break"
        st["moved"] = True
        for a in axes:
            first, last = view(a); vis = max(last - first, 1e-6)
            frac = max(d[a] / size(a), 3 * d[a] * vis / size(a))   # whole height = whole list; at least 3x
            getattr(w, a + "view_moveto")(min(max(st["start"][a] + frac, 0.0), 1.0))
        return "break"
    def up(e):
        if st.pop("start", None) is not None and not st["moved"]:
            st.update(auto=(e.x, e.y), mouse=(e.x, e.y))
            w.configure(cursor="fleur"); w.bind("<Motion>", lambda ev: st.update(mouse=(ev.x, ev.y)), add="+")
            w.bind("<Escape>", lambda ev: stop()); w.focus_set(); tick()
        return "break"
    def tick():
        if not st.get("auto"):
            return
        (ax, ay), (mx, my) = st["auto"], st["mouse"]
        for a, d in (("x", mx - ax), ("y", my - ay)):
            if a in axes and abs(d) > 12:
                move(a, (abs(d) - 12) * 0.25 * (1 if d > 0 else -1))
        st["job"] = w.after(16, tick)
    def stop():
        if st.pop("auto", None):
            w.after_cancel(st.pop("job")); w.configure(cursor=""); w.unbind("<Motion>")
        return "break"
    w.bind("<ButtonPress-2>", down); w.bind("<B2-Motion>", drag); w.bind("<ButtonRelease-2>", up)
    w.bind("<ButtonPress-1>", lambda e: stop() and None, add="+")
    return w


def scrolled_tree(parent, **kw):
    """A Treeview with a vertical scroll bar and middle-button scrolling. Pack/grid tv.box, not tv."""
    box = ttk.Frame(parent)
    tv = ttk.Treeview(box, **kw)
    ys = ttk.Scrollbar(box, orient="vertical", command=tv.yview); tv.configure(yscrollcommand=ys.set)
    tv.grid(row=0, column=0, sticky="nsew"); ys.grid(row=0, column=1, sticky="ns")
    box.rowconfigure(0, weight=1); box.columnconfigure(0, weight=1)
    tv.box = box
    return middle_scroll(tv)


class StatusGrid(ttk.Frame):
    """Approaches (rows) x aircraft (columns), every cell coloured by its own state. Drawn on a Canvas
    because a Treeview can only colour whole rows."""
    LEFT, COL, ROW, HEAD = 240, 136, 36, 74

    def __init__(self, master, on_toggle, on_select, on_cell):
        super().__init__(master)
        self.cv = tk.Canvas(self, background=T["panel"], highlightthickness=1, highlightbackground=T["line"])
        ys = ttk.Scrollbar(self, orient="vertical", command=self.cv.yview)
        xs = ttk.Scrollbar(self, orient="horizontal", command=self.cv.xview)
        self.cv.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.cv.grid(row=0, column=0, sticky="nsew"); ys.grid(row=0, column=1, sticky="ns"); xs.grid(row=1, column=0, sticky="ew")
        self.rowconfigure(0, weight=1); self.columnconfigure(0, weight=1)
        self.callbacks = dict(toggle=on_toggle, select=on_select, cell=on_cell)
        self.hits = []
        self.cv.bind("<Button-1>", self.click)
        self.cv.bind("<MouseWheel>", lambda e: self.cv.yview_scroll(-e.delta // 120, "units"))
        middle_scroll(self.cv)

    def pill(self, x0, y0, x1, y1, fill, r=7):
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1, x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        self.cv.create_polygon(pts, smooth=True, fill=fill, outline="")

    def draw(self, lib, dbs, checked, writable, selected):
        cv, L, W, H, TOP = self.cv, self.LEFT, self.COL, self.ROW, self.HEAD
        cv.delete("all"); self.hits = []
        cv.configure(background=T["panel"], highlightbackground=T["line"])
        bold, small, norm = ("Segoe UI", 9, "bold"), ("Segoe UI", 8), ("Segoe UI", 9)
        right, bottom = L + len(dbs) * W, TOP + len(lib) * H + 32
        for j in range(1, len(lib), 2):  # zebra rows
            cv.create_rectangle(0, TOP + j * H, right, TOP + (j + 1) * H, fill=T["zebra"], outline="")
        cv.create_text(12, TOP - 12, text="Approach", anchor="w", font=bold, fill=T["dim"])
        for i, db in enumerate(dbs):
            x, on = L + i * W, checked(db)
            if i == selected:
                cv.create_rectangle(x + 1, 1, x + W - 1, bottom - 1, outline=T["accent"], width=2)
            cv.create_text(x + W / 2, 15, text=column_name(db), font=bold, fill=T["fg"] if on else T["faint"], width=W - 10)
            cv.create_text(x + W / 2, 33, text=f"AIRAC {db['airac']}", font=small, fill=T["faint"])
            if writable(db):
                cv.create_text(x + W / 2, 54, text=("☑ apply" if on else "☐ apply"), font=norm, fill=T["fg"] if on else T["faint"])
                self.hits.append(((x + W / 2 - 36, 44, x + W / 2 + 36, 64), ("toggle", i)))
            else:
                cv.create_text(x + W / 2, 54, text="read-only", font=small, fill=T["faint"])
            self.hits.append(((x, 0, x + W, TOP), ("select", i)))
        cv.create_line(0, TOP, right, TOP, fill=T["line"])
        for j, (_, p, meta) in enumerate(lib):
            y = TOP + j * H
            cv.create_text(12, y + H / 2 - 7, text=f"{p['airport']} {p['ident']}", anchor="w", font=bold, fill=T["fg"])
            cv.create_text(12, y + H / 2 + 8, text=meta.get("name", ""), anchor="w", font=small, fill=T["dim"])
            for i, db in enumerate(dbs):
                x, state = L + i * W, db["res"][j][0]
                bg, fg, label = CELL[state]
                if not checked(db):
                    bg, fg = MUTED
                self.pill(x + 10, y + 6, x + W - 10, y + H - 6, bg)
                cv.create_text(x + W / 2, y + H / 2, text=label, font=bold, fill=fg)
                self.hits.append(((x, y, x + W, y + H), ("cell", i, j)))
        y = TOP + len(lib) * H
        cv.create_line(0, y, right, y, fill=T["line"])
        cv.create_text(12, y + 16, text="Up to date", anchor="w", font=bold, fill=T["dim"])
        for i, db in enumerate(dbs):
            n = sum(s == "OK" for s, _ in db["res"])
            fg = MUTED[1] if not checked(db) else CELL["OK" if n == len(lib) else "DIFFERENT"][1]
            cv.create_text(L + i * W + W / 2, y + 16, text=f"{n}/{len(lib)}", font=bold, fill=fg)
        cv.configure(scrollregion=(0, 0, right + 4, bottom + 4))

    def click(self, e):
        x, y = self.cv.canvasx(e.x), self.cv.canvasy(e.y)
        for (x0, y0, x1, y1), (kind, *args) in self.hits:  # toggles are listed before their column header
            if x0 <= x <= x1 and y0 <= y <= y1:
                return self.callbacks[kind](*args)


class QueueWriter:
    def __init__(self, q): self.q = q
    def write(self, text): self.q.put(text)
    def flush(self): pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Approach Manager {am.VERSION}");self.geometry("1100x640"); self.minsize(800, 480)
        self.settings = load_settings()
        self.dbs, self.lib, self.rows, self.specials, self.busy, self.logq = [], [], [], [], False, queue.Queue()
        self.pending = []
        sys.stdout = QueueWriter(self.logq)
        def thread_error(a):
            import traceback
            self.logq.put("\nERROR (background) - please send approachmanager.log:\n" +
                          "".join(traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)) + "\n")
        threading.excepthook = thread_error
        self.asked_community = False
        self.apply_theme(first=True)

        # header: title + library on the left, sim status and tools on the right
        top = ttk.Frame(self, padding=(18, 14, 18, 8)); top.pack(fill="x")
        left = ttk.Frame(top); left.pack(side="left")
        tl = ttk.Frame(left); tl.pack(anchor="w")
        ttk.Label(tl, text="Approach Manager", style="Title.TLabel").pack(side="left")
        ttk.Label(tl, text=f"v{am.VERSION}", style="Faint.TLabel").pack(side="left", padx=(8, 0), pady=(8, 0))
        self.lib_var = tk.StringVar()
        ttk.Label(left, textvariable=self.lib_var, style="Dim.TLabel").pack(anchor="w")
        right = ttk.Frame(top); right.pack(side="right")
        self.sim_var = tk.StringVar()
        self.sim_lbl = ttk.Label(right, textvariable=self.sim_var, style="Ok.TLabel"); self.sim_lbl.pack(side="left", padx=(0, 14))
        self.upd_btn = ttk.Button(right, text="Check for updates", command=lambda: self.check_updates(False))
        self.upd_btn.pack(side="left")
        ttk.Button(right, text="Refresh", command=self.refresh).pack(side="left", padx=6)
        ttk.Button(right, text="Settings", command=self.settings_window).pack(side="left")
        ttk.Button(right, text="Diagnostics", command=self.diagnostics).pack(side="left", padx=(6, 0))
        ttk.Button(right, text="AIRAC update help", command=lambda: self.airac_tip(force=True)).pack(side="left", padx=(6, 0))

        # tabs above, the activity log below, with a draggable split
        pw = ttk.Panedwindow(self, orient="vertical"); pw.pack(fill="both", expand=True, padx=18, pady=(4, 14))
        nb = ttk.Notebook(pw); pw.add(nb, weight=5)
        # --- Aircraft tab
        tab = ttk.Frame(nb, padding=10); nb.add(tab, text="Aircraft")
        self.sel = None  # index into self.dbs of the selected aircraft (for Backups...)
        self.grid = StatusGrid(tab, self.toggle_use, self.select_db, self.show_cell)
        self.grid.pack(fill="both", expand=True)
        bar = ttk.Frame(tab); bar.pack(fill="x", pady=(6, 0))
        ttk.Label(bar, text="Click an aircraft name to select it, a cell for details.", style="Dim.TLabel").pack(side="left")
        self.apply_btn = ttk.Button(bar, text="Apply to checked aircraft", style="Accent.TButton", command=lambda: self.apply(False))
        self.apply_btn.pack(side="right")
        self.preview_btn = ttk.Button(bar, text="Preview changes", command=lambda: self.apply(True))
        self.preview_btn.pack(side="right", padx=6)
        ttk.Button(bar, text="Backups...", command=self.backups_window).pack(side="right")
        ttk.Button(bar, text="Remove sim approaches...", command=self.remove_sim).pack(side="right", padx=6)
        # --- Approaches tab
        tab = ttk.Frame(nb, padding=10); nb.add(tab, text="Approaches")
        bar = ttk.Frame(tab); bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="Search airport").pack(side="left")
        self.lib_filter = tk.StringVar()
        e = ttk.Entry(bar, textvariable=self.lib_filter, width=10); e.pack(side="left", padx=4)
        e.bind("<KeyRelease>", lambda ev: self.fill_lib())
        self.lib_count = tk.StringVar(); ttk.Label(bar, textvariable=self.lib_count, style="Dim.TLabel").pack(side="left", padx=10)
        cols = ("proc", "name", "legs", "custom", "source")
        self.lib_tv = scrolled_tree(tab, columns=cols, show="headings", selectmode="browse")
        for c, h, w in zip(cols, ("Procedure", "Name", "Legs", "Custom fixes", "Source"), (110, 170, 50, 90, 560)):
            self.lib_tv.heading(c, text=h, anchor="w", command=lambda c=c: self.sort_tv(self.lib_tv, c))
            self.lib_tv.column(c, width=w, stretch=c == "source", anchor="w")
        self.lib_tv.bind("<Double-1>", lambda e: self.open_plate())
        self.lib_tv.box.pack(fill="both", expand=True)
        bar = ttk.Frame(tab); bar.pack(fill="x", pady=(6, 0))
        ttk.Button(bar, text="Open folder", command=self.open_folder).pack(side="right")
        ttk.Button(bar, text="Save plate as...", command=self.save_plate).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Open plate", command=self.open_plate).pack(side="right", padx=6)
        # --- Charts tab: every chart the app has, searchable by airport
        tab = ttk.Frame(nb, padding=10); nb.add(tab, text="Charts")
        bar = ttk.Frame(tab); bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="Search airport").pack(side="left")
        self.ch_filter = tk.StringVar()
        e = ttk.Entry(bar, textvariable=self.ch_filter, width=10); e.pack(side="left", padx=4)
        e.bind("<KeyRelease>", lambda ev: self.fill_charts())
        self.ch_count = tk.StringVar(); ttk.Label(bar, textvariable=self.ch_count, style="Dim.TLabel").pack(side="left", padx=10)
        cols = ("apt", "chart", "kind", "file")
        self.ch_tv = scrolled_tree(tab, columns=cols, show="headings", selectmode="browse")
        for c, h, w in zip(cols, ("Airport", "Chart", "Type", "File"), (70, 220, 150, 400)):
            self.ch_tv.heading(c, text=h, anchor="w", command=lambda c=c: self.sort_tv(self.ch_tv, c))
            self.ch_tv.column(c, width=w, stretch=c == "file", anchor="w")
        self.ch_tv.bind("<Double-1>", lambda e: self.open_any_chart())
        self.ch_tv.box.pack(fill="both", expand=True)
        bar = ttk.Frame(tab); bar.pack(fill="x", pady=(6, 0))
        ttk.Label(bar, text="ApproachManager charts - simulation use only. Double-click to open (Night mode in the viewer).", style="Dim.TLabel").pack(side="left")
        ttk.Button(bar, text="Save chart as...", command=lambda: self.open_any_chart(save=True)).pack(side="right")
        ttk.Button(bar, text="Open chart", command=self.open_any_chart).pack(side="right", padx=6)
        # --- Hidden specials tab
        tab = ttk.Frame(nb, padding=10); nb.add(tab, text="Hidden specials")
        ttk.Label(tab, style="Dim.TLabel", wraplength=1000, justify="left", text=(
            "Company / special procedures the nav data carries without an aircraft category, so the PMDG FMC hides them "
            "(e.g. KASE LOC 15). Most have no public FAA chart. Mark the ones you want, then Apply on the Aircraft tab; "
            "after an AIRAC update Apply shows them again.")).pack(anchor="w", pady=(0, 6))
        bar = ttk.Frame(tab); bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="Search airport").pack(side="left")
        self.sp_filter = tk.StringVar()
        e = ttk.Entry(bar, textvariable=self.sp_filter, width=10); e.pack(side="left", padx=4)
        e.bind("<KeyRelease>", lambda ev: self.fill_specials())
        self.sp_us = tk.BooleanVar(value=self.settings.get("specials_us_only", True))
        ttk.Checkbutton(bar, text="US airports only", variable=self.sp_us, command=self.toggle_us).pack(side="left", padx=(10, 0))
        self.sp_only = tk.BooleanVar(value=False)
        self.sp_charted = tk.BooleanVar(value=False)
        self.sp_nonpub = tk.BooleanVar(value=self.settings.get("specials_nonpublic_only", True))
        ttk.Checkbutton(bar, text="Only without a public FAA chart", variable=self.sp_nonpub, command=self.toggle_us).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(bar, text="Only marked to show", variable=self.sp_only, command=self.fill_specials).pack(side="left", padx=10)
        self.sp_count = tk.StringVar(); ttk.Label(bar, textvariable=self.sp_count, style="Dim.TLabel").pack(side="left", padx=10)
        cols = ("proc", "name", "legs", "faa", "chart", "state")
        self.sp_tv = scrolled_tree(tab, columns=cols, show="headings", selectmode="extended")
        for c, h, w in zip(cols, ("Procedure", "Name", "Legs", "Public FAA chart", "Our chart", "In the FMC"), (110, 170, 50, 110, 75, 300)):
            self.sp_tv.heading(c, text=h, anchor="w", command=lambda c=c: self.sort_tv(self.sp_tv, c))
            self.sp_tv.column(c, width=w, stretch=c == "state", anchor="w")
        self.sp_tv.bind("<Double-1>", lambda e: self.mark_specials(None))
        self.sp_tv.box.pack(fill="both", expand=True)
        bar = ttk.Frame(tab); bar.pack(fill="x", pady=(6, 0))
        # show/hide on the left; the chart (plate) buttons on the right, as on the Approaches tab
        ttk.Button(bar, text="Show in FMC", command=lambda: self.mark_specials(True)).pack(side="left")
        ttk.Button(bar, text="Hide again", command=lambda: self.mark_specials(False)).pack(side="left", padx=6)
        ttk.Button(bar, text="Show all listed", command=lambda: self.mark_specials(True, every=True)).pack(side="left", padx=(18, 0))
        ttk.Button(bar, text="Hide all listed", command=lambda: self.mark_specials(False, every=True)).pack(side="left", padx=6)
        ttk.Button(bar, text="Save chart as...", command=self.save_chart).pack(side="right")
        ttk.Button(bar, text="Open chart", command=self.open_chart).pack(side="right", padx=6)
        ttk.Checkbutton(bar, text="Only with a chart", variable=self.sp_charted, command=self.fill_specials).pack(side="right", padx=6)

        logf = ttk.Frame(pw, padding=(0, 10, 0, 0)); pw.add(logf, weight=1)
        ttk.Label(logf, text="Activity", style="Strong.TLabel").pack(anchor="w", pady=(0, 4))
        self.log = tk.Text(logf, height=8, wrap="none", font=("Cascadia Mono", 9), state="disabled", relief="flat", borderwidth=0,
                           padx=10, pady=8, background=T["panel"], foreground=T["fg"], insertbackground=T["fg"], highlightthickness=1,
                           highlightbackground=T["line"], highlightcolor=T["line"])
        sb = ttk.Scrollbar(logf, command=self.log.yview); self.log["yscrollcommand"] = sb.set
        middle_scroll(self.log)
        sb.pack(side="right", fill="y"); self.log.pack(fill="both", expand=True)

        self.after(100, self.pump); self.after(200, self.first_run); self.watch_sim()

    # ---------------------------------------------------------------- helpers
    def write(self, text):
        self.log.configure(state="normal"); self.log.insert("end", text); self.log.see("end"); self.log.configure(state="disabled")
        try:   # the log is also kept on disk (am.LOGFILE) so a problem on someone else's PC can be debugged
            f = am.LOGFILE; f.parent.mkdir(parents=True, exist_ok=True)
            if f.exists() and f.stat().st_size > 1_000_000:
                f.write_text(f.read_text(errors="ignore")[-200_000:], encoding="utf-8")
            with open(f, "a", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            pass

    def pump(self):
        try:
            while not self.logq.empty():
                item = self.logq.get()
                try:
                    item() if callable(item) else self.write(item)
                except Exception:   # one failing step must not freeze the app (it used to stop every later update)
                    self.log_error("internal step failed")
        finally:
            self.after(100, self.pump)

    def log_error(self, what):
        import traceback
        try:
            self.write(f"\nERROR ({what}) - please send approachmanager.log:\n{traceback.format_exc()}\n")
        except Exception:
            pass

    def report_callback_exception(self, *exc):   # Tk errors went to stderr, which a windowed app doesn't have
        import traceback
        self.write("\nERROR (window) - please send approachmanager.log:\n" + "".join(traceback.format_exception(*exc)) + "\n")

    def step(self, text):
        """Timestamped progress line, so a log shows exactly where startup stopped."""
        self.write(f"[{__import__('time').strftime('%H:%M:%S')}] {text}\n")

    def theme_name(self):
        a = self.settings.get("appearance", "system")
        return "dark" if a == "dark" or (a == "system" and windows_dark()) else "light"

    def apply_theme(self, first=False):
        """Light / dark (Settings > Appearance): one palette for the ttk widgets, the status grid, tables and the log."""
        set_palette(self.theme_name())
        st = ttk.Style(self)
        try:
            if self.settings.get("ui_style") == "classic": raise ImportError  # Settings > Style: the pre-1.3.33 look
            import sv_ttk   # Sun Valley: the Windows 11 look for ttk, light and dark
        except ImportError:
            sv_ttk = None
        if sv_ttk:
            sv_ttk.set_theme(self.theme_name(), self)
            base = ("Segoe UI", 9)
            st.configure("Dim.TLabel", foreground=T["dim"]); st.configure("Faint.TLabel", foreground=T["faint"])
            st.configure("Strong.TLabel", font=("Segoe UI Semibold", 10))
            st.configure("Title.TLabel", font=("Segoe UI Semibold", 16))
            st.configure("Ok.TLabel", foreground=T["ok"][1], font=("Segoe UI Semibold", 9))
            st.configure("Warn.TLabel", foreground=T["diff"][1], font=("Segoe UI Semibold", 9))
            st.configure("Treeview", rowheight=28); st.configure("Treeview.Heading", font=("Segoe UI Semibold", 9))
            st.configure("TNotebook.Tab", padding=(16, 6))
            for opt, val in (("*Text.background", T["panel"]), ("*Text.foreground", T["fg"]), ("*Text.insertBackground", T["fg"]),
                             ("*Listbox.background", T["entry"]), ("*Listbox.foreground", T["fg"]), ("*Toplevel.background", T["bg"]),
                             ("*TCombobox*Listbox.background", T["entry"]), ("*TCombobox*Listbox.foreground", T["fg"])):
                self.option_add(opt, val)
            self.configure(background=T["bg"])
            if not first:
                if hasattr(self, "log"): self.log.configure(background=T["panel"], foreground=T["fg"], insertbackground=T["fg"])
                self.redraw(); self.watch_sim(once=True)
            return
        if self.theme_name() == "light" and "vista" in st.theme_names():
            # light = the classic Windows look, as before; only dark needs the recolourable clam theme
            st.theme_use("vista")
            for name_, fg_ in (("Dim.TLabel", "#555555"), ("Faint.TLabel", "#777777"), ("Strong.TLabel", "#333333")):
                st.configure(name_, foreground=fg_, background="")
            st.configure("Accent.TButton")
            self.configure(background="SystemButtonFace")
            for opt, val in (("*Text.background", "white"), ("*Text.foreground", "black"), ("*Text.insertBackground", "black"),
                             ("*Listbox.background", "white"), ("*Listbox.foreground", "black"), ("*Toplevel.background", "SystemButtonFace")):
                self.option_add(opt, val)
            if not first:
                if hasattr(self, "log"): self.log.configure(background="white", foreground="black", insertbackground="black")
                self.redraw()
            return
        st.theme_use("clam")
        font = ("Segoe UI", 9)
        st.configure(".", background=T["bg"], foreground=T["fg"], fieldbackground=T["entry"], bordercolor=T["line"], lightcolor=T["bg"],
                     darkcolor=T["bg"], troughcolor=T["bg"], selectbackground=T["sel"], selectforeground=T["fg"], insertcolor=T["fg"], font=font)
        st.configure("TFrame", background=T["bg"]); st.configure("TLabel", background=T["bg"], foreground=T["fg"])
        st.configure("Dim.TLabel", foreground=T["dim"]); st.configure("Faint.TLabel", foreground=T["faint"])
        st.configure("Strong.TLabel", foreground=T["fg"], font=("Segoe UI", 9, "bold"))
        st.configure("TButton", background=T["panel"], foreground=T["fg"], bordercolor=T["line"], padding=(10, 4), relief="flat")
        st.map("TButton", background=[("active", T["head"]), ("pressed", T["sel"])])
        st.configure("Accent.TButton", background=T["accent"], foreground=T["accent_fg"], bordercolor=T["accent"], padding=(12, 4))
        st.map("Accent.TButton", background=[("active", T["accent_hover"]), ("pressed", T["accent_hover"])])
        st.configure("TCheckbutton", background=T["bg"], foreground=T["fg"])
        st.map("TCheckbutton", background=[("active", T["bg"])], indicatorcolor=[("selected", T["accent"]), ("!selected", T["entry"])])
        st.configure("TEntry", fieldbackground=T["entry"], foreground=T["fg"], bordercolor=T["line"], padding=3)
        st.configure("TCombobox", fieldbackground=T["entry"], foreground=T["fg"], background=T["panel"], arrowcolor=T["fg"])
        st.map("TCombobox", fieldbackground=[("readonly", T["entry"])], foreground=[("readonly", T["fg"])])
        st.configure("TNotebook", background=T["bg"], bordercolor=T["line"], tabmargins=(4, 4, 4, 0))
        st.configure("TNotebook.Tab", background=T["bg"], foreground=T["dim"], padding=(14, 5), bordercolor=T["line"])
        st.map("TNotebook.Tab", background=[("selected", T["panel"])], foreground=[("selected", T["fg"])])
        st.configure("Treeview", background=T["panel"], fieldbackground=T["panel"], foreground=T["fg"], rowheight=24, bordercolor=T["line"])
        st.map("Treeview", background=[("selected", T["sel"])], foreground=[("selected", T["fg"])])
        st.configure("Treeview.Heading", background=T["head"], foreground=T["fg"], relief="flat", font=("Segoe UI", 9, "bold"), padding=(6, 4))
        st.map("Treeview.Heading", background=[("active", T["sel"])])
        st.configure("TScrollbar", background=T["head"], troughcolor=T["bg"], arrowcolor=T["dim"], bordercolor=T["bg"])
        self.configure(background=T["bg"])
        for opt, val in (("*Text.background", T["panel"]), ("*Text.foreground", T["fg"]), ("*Text.insertBackground", T["fg"]),
                         ("*Listbox.background", T["entry"]), ("*Listbox.foreground", T["fg"]), ("*Toplevel.background", T["bg"]),
                         ("*TCombobox*Listbox.background", T["entry"]), ("*TCombobox*Listbox.foreground", T["fg"])):
            self.option_add(opt, val)
        if not first:
            if hasattr(self, "log"): self.log.configure(background=T["panel"], foreground=T["fg"], insertbackground=T["fg"])
            if hasattr(self, "grid"): self.redraw()

    def watch_sim(self, once=False):
        def go():
            running = am.msfs_running()
            if hasattr(self, "sim_lbl"):
                self.logq.put(lambda: self.sim_lbl.configure(style="Warn.TLabel" if running else "Ok.TLabel"))
            msg = "MSFS is running - changes load on the next flight" if self.settings.get("apply_while_running") else "MSFS is running - quit it before applying"
            self.logq.put(lambda: self.sim_var.set(("●  " + msg) if running else "●  MSFS not running"))
        threading.Thread(target=go, daemon=True).start()
        if not once:
            self.after(5000, self.watch_sim)

    def roots(self):
        return am.default_roots() + [pathlib.Path(os.path.expandvars(r)) for r in self.settings["extra_roots"]]

    def run(self, work, done=None):
        """Run work() on a thread with print() going to the log window."""
        if self.busy:   # one job at a time; the next one waits its turn (it used to be dropped)
            return self.pending.append((work, done))
        self.busy = True
        for b in (self.apply_btn, self.preview_btn): b.state(["disabled"])
        def go():
            try:
                with contextlib.redirect_stdout(QueueWriter(self.logq)):
                    work()
            except BaseException as e:  # the engine uses SystemExit for errors
                self.logq.put(f"\nERROR: {e}\n")
            self.logq.put(finish)  # Tk may only be touched from the main thread: pump() runs this
        def finish():
            self.busy = False
            for b in (self.apply_btn, self.preview_btn): b.state(["!disabled"])
            try:
                if done: done()
            except Exception:
                self.log_error("after a job")
            finally:
                if self.pending and not self.busy:
                    self.run(*self.pending.pop(0))
        threading.Thread(target=go, daemon=True).start()

    def writable(self, db):
        if db["schema"] == "SIM":
            return db.get("installable", False)
        if db["schema"] == "FENIX":
            return not db.get("readonly")
        return db["schema"] in ("DFD v1", "DFD v2", "FSS", "CRJ") and not db.get("readonly") and re.fullmatch(r"\d{4}", str(db["airac"]))

    def checked(self, db):
        if db.get("bundled"):   # built-in navdata is opt-in: once navdata is updated the aircraft no longer uses it
            return self.writable(db) and str(db["path"]) in self.settings.setdefault("checked_builtin", [])
        return self.writable(db) and str(db["path"]) not in self.settings["unchecked"]

    # ---------------------------------------------------------------- scan
    def refresh(self):
        am.LIB = pathlib.Path(self.settings["library"])
        result = {}
        def work():
            lib = am.library()
            keys = am.load_unhide()
            rows = lib + [(f"special {k}", dict(airport=k.split()[0], ident=k.split()[1]), dict(name=am.proc_name(k.split()[1]) + " (special)"))
                          for k in keys]
            tick = lambda msg: print(f"  [{__import__('time').strftime('%H:%M:%S')}] {msg}")   # scan progress, in the log file too
            tick(f"library: {len(lib)} approaches, {len(keys)} specials; looking for nav databases...")
            dbs = am.all_databases(self.roots(), self.settings)
            tick(f"found {len(dbs)}: " + ", ".join(column_name(d) for d in dbs))
            early = [dict({k: v for k, v in d.items() if k != "con"}, res=[("WAIT", "")] * len(rows)) for d in dbs]
            self.logq.put(lambda: self.show_partial(lib, rows, early))
            specials = []
            com = am.community_dir(self.settings); avail = am.available_sim(self.settings)
            marker = am.installed_sim(com) if com else None
            dbs.append(dict(package=SIM, schema="SIM", airac=(marker or {}).get("version", "not installed"), path=(com / am.SIM_PKG) if com else None,
                            installable=bool(com and avail), avail=avail, con=None,
                            res=[am.sim_state(marker, p) for _, p, _ in lib] + [("NA", "hidden specials only apply to PMDG databases")] * len(keys)))
            for db in dbs:
                if db["schema"] == "SIM":
                    continue
                tick(f"checking {column_name(db)} ({db['path']})")
                db["res"] = am.check_all(db, lib) + ([("NA", "hidden specials are a PMDG feature")] * len(keys) if db["schema"] in ("FENIX", "DFD v2", "FSS", "CRJ")
                                                     else [am.special_state(db, k) for k in keys])
                if not specials and db["schema"] == "DFD v1":  # the list comes from the first PMDG database
                    sc = am.sidecar(db["path"])
                    shown = set(json.loads(sc.read_text()).get("procs", [])) if sc.exists() else set()
                    specials = [(f"{a} {i}", n, False) for a, i, n in am.hidden_specials(db["con"])]
                    specials += [(k, None, True) for k in sorted(shown)]
                db["con"].close()
            result.update(lib=lib, rows=rows, dbs=dbs, specials=sorted(specials))
        self.run(work, lambda: self.show(result))

    def show(self, r):
        if not r:
            return self.step("scan returned nothing (see errors above)")
        self.step(f"scan finished: {len([d for d in r['dbs'] if d['schema'] != 'SIM'])} aircraft databases")
        old = self.dbs[self.sel]["path"] if self.sel is not None and self.sel < len(self.dbs) else None
        self.lib, self.rows, self.dbs, self.specials = r["lib"], r["rows"], r["dbs"], r["specials"]
        self.fill_specials()
        self.sel = next((i for i, db in enumerate(self.dbs) if db["path"] == old), None)
        self.redraw()
        self.fill_lib(); self.fill_charts()
        self.lib_var.set(f"Library {self.settings.get('library_version', 'local')}: {len(self.lib)} approaches")
        todo = [column_name(db) for db in self.dbs if self.checked(db) and any(s not in ("OK", "NA") for s, _ in db["res"])]
        self.write(f"Found {len(self.dbs)} nav databases, {len(self.lib)} approaches in the library"
                   + (f" + {len(self.rows) - len(self.lib)} specials to show" if len(self.rows) > len(self.lib) else "") + ". "
                   + (f"Needs apply: {', '.join(todo)}\n" if todo else "Checked aircraft are up to date.\n"))
        found = [d for d in self.dbs if d["schema"] != "SIM"]
        self.after(400, self.airac_tip)
        for d in (d for d in found if d.get("bundled")):
            self.write(f"NOTE {friendly(d['package'])}: only its built-in navdata (AIRAC {d['airac']}) was found, not an updated one. "
                       "If you updated navdata (Navigraph Hub / EFB tablet), the app can't see that database - click Diagnostics... "
                       "and send the report. The built-in column is unchecked so Apply leaves it alone.\n")
        if not self.asked_community and am.community_dir(self.settings) is None:
            self.asked_community = True
            self.after(300, self.ask_community)
        if not found or am.SCAN_NOTES:   # say where we looked, so a missing add-on can be explained
            com = am.community_dir(self.settings)
            self.write("Searched for aircraft nav databases in:\n" + "".join(
                f"  {r}\n      {am.describe(r)}\n" for r in self.roots()) +
                f"  add-on packages (built-in navdata): {', '.join(str(d) for d in am.package_dirs(self.settings)) or 'none - Community folder not found'}\n"
                f"  MSFS settings files: " + "; ".join(f"{u} [{am.describe(u)}]" for u in am.usercfg_files()) + "\n" +
                ("  (no add-on aircraft with a Navigraph-format nav database found - see Settings / paths to add a folder)\n" if not found else ""))
            for n in am.SCAN_NOTES:
                self.write(f"  {n}\n")

    def remove_sim(self):
        """Default aircraft approaches off: remove the ApproachManager sim package from Community."""
        com = am.community_dir(self.settings)
        if not com or not (com / am.SIM_PKG).exists():
            return messagebox.showinfo("Approach Manager", "The ApproachManager sim package isn't installed - default aircraft already use "
                                       "the sim's own navdata.")
        if am.msfs_running():
            return messagebox.showwarning("Approach Manager", "MSFS is running. Quit to the desktop first.")
        if not messagebox.askyesno("Remove sim approaches", f"Remove the ApproachManager approaches for MSFS default aircraft?\n\n"
                                   f"This deletes {com / am.SIM_PKG}.\nPMDG and other add-on aircraft are not affected.\n\n"
                                   "To put them back later: tick 'MSFS default aircraft' and press Apply."):
            return
        def done():
            self.settings = load_settings()   # remove_sim_package saved sim_removed
            sim = next((d for d in self.dbs if d["schema"] == "SIM"), None)
            if sim and str(sim["path"]) not in self.settings["unchecked"]:
                self.settings["unchecked"].append(str(sim["path"]))   # and leave the column unticked, so Apply skips it
            save_settings(self.settings); self.refresh()
        self.run(lambda: am.remove_sim_package(com), done)

    def ask_community(self):
        """No Community folder found automatically (MSFS settings file not readable / unusual install): ask for it."""
        messagebox.showwarning("Approach Manager", "Approach Manager couldn't find your MSFS Community folder.\n\n"
                               "It's needed to install the sim navdata for default aircraft and to find add-ons' built-in navdata.\n\n"
                               "Please pick your Community folder (the one your add-ons are installed in) in the next window.")
        d = filedialog.askdirectory(title="Select your MSFS Community folder")
        if not d:
            return self.write("Community folder not set - set it any time in Settings / paths.\n")
        if pathlib.Path(d).name.lower() not in ("community", "community2024") and not messagebox.askyesno(
                "Approach Manager", f"{d}\n\nThat folder isn't named 'Community'. Use it anyway?"):
            return self.ask_community()
        self.settings["community"] = str(pathlib.Path(d)); save_settings(self.settings)
        self.write(f"Community folder set: {d}\n"); self.refresh()

    def diagnostics(self):
        """Report for debugging: saved to the Desktop and copied to the clipboard."""
        text = {}
        log = self.log.get("1.0", "end")
        self.write("Building the diagnostics report (up to ~20 seconds)...\n")
        def work():
            try:
                text["t"] = am.diagnostics(self.settings, log)
            except Exception as e:
                text["t"] = f"diagnostics failed: {e!r}\n\n{log}"
            self.logq.put(done)
        def done():
            t = text.get("t") or "diagnostics failed - see the log"
            desk = pathlib.Path(os.path.expanduser("~")) / "Desktop"
            if not desk.is_dir():
                desk = am.SETTINGS.parent
            f = desk / f"ApproachManager-diagnostics-{__import__('time').strftime('%Y%m%d-%H%M%S')}.txt"
            try:
                f.write_text(t, encoding="utf-8")
            except OSError:
                f = None
            self.clipboard_clear(); self.clipboard_append(t)
            messagebox.showinfo("Approach Manager", "Diagnostics report " + (f"saved to:\n{f}\n\n" if f else "") +
                                "It's also on the clipboard - paste it into a message to whoever is helping you.")
            if f:
                os.startfile(f)
        threading.Thread(target=work, daemon=True).start()

    def sort_tv(self, tv, col):
        """Click a column heading to sort by it, click again to reverse (numbers as numbers). col=None re-applies the
        current sort after the table was refilled. The heading shows an arrow on the sorted column."""
        st = getattr(self, "_sort", {}); self._sort = st
        cur = st.get(str(tv))
        if col is None:
            if not cur: return
            col, rev = cur
        else:
            rev = cur[1] ^ True if cur and cur[0] == col else False
        st[str(tv)] = (col, rev)
        def key(v):
            v = str(v); m = re.fullmatch(r"-?\d+(\.\d+)?", v.strip())
            return (0, float(v), "") if m else (1, 0, v.lower())
        rows = [(key(tv.set(i, col)), i) for i in tv.get_children("")]
        for n, (_, i) in enumerate(sorted(rows, reverse=rev)): tv.move(i, "", n)
        for c in tv["columns"]:   # arrow on the sorted heading
            txt = tv.heading(c, "text").rstrip(" ▲▼")
            tv.heading(c, text=txt + ((" ▼" if rev else " ▲") if c == col else ""))

    def fill_charts(self):
        """Charts tab: library approach plates, special-approach charts and departure (SID) charts in library/charts."""
        f = self.ch_filter.get().strip().upper(); lib = pathlib.Path(self.settings["library"])
        rows = []
        for name, p, meta in self.lib:
            if (lib / name / "plate.pdf").exists():
                rows.append((p["airport"], meta.get("name") or am.proc_name(p["ident"]), "Approach (library)", lib / name / "plate.pdf"))
        for pdf in sorted((lib / "charts").glob("*.pdf")) if (lib / "charts").exists() else []:
            apt, _, rest = pdf.stem.partition("_")
            if rest.startswith("SID-"):
                rows.append((apt, f"{rest[4:]} departure", "Departure (SID)", pdf))
            else:
                rows.append((apt, am.proc_name(rest), "Special approach", pdf))
        tv = self.ch_tv; tv.delete(*tv.get_children()); self._charts = {}
        for i, (apt, nm, kind, path) in enumerate(rows):
            if f and not (f in apt or (len(apt) == 4 and apt[1:].startswith(f))):
                continue
            tv.insert("", "end", iid=str(i), values=(apt, nm, kind, path.name)); self._charts[str(i)] = path
        n = len(tv.get_children())
        self.ch_count.set(f"{n} of {len(rows)} charts" if f else f"{len(rows)} charts")
        self.sort_tv(self.ch_tv, None)

    def open_any_chart(self, save=False):
        sel = self.ch_tv.selection()
        if not sel:
            return
        path = self._charts.get(sel[0])
        if path and path.exists():
            self.save_copy(path, path.stem) if save else self.view_chart(path, self.ch_tv.set(sel[0], 'apt') + ' ' + self.ch_tv.set(sel[0], 'chart'))

    def fill_lib(self):
        """Approaches tab: the library, narrowed to airports matching the search box (KSFO, SFO or part of either)."""
        f = self.lib_filter.get().strip().upper()
        lt = self.lib_tv; lt.delete(*lt.get_children()); shown = 0
        for name, p, meta in self.lib:
            apt = p["airport"]
            if f and f not in apt and not (len(apt) == 4 and apt[1:].startswith(f)):
                continue
            add = sum(bool(v.get("add")) for v in p["fixes"].values())
            lt.insert("", "end", iid=name, values=(name.replace("_", " "), meta.get("name", ""), len(p["legs"]), add, meta.get("source", "")))
            shown += 1
        self.lib_count.set(f"{shown} of {len(self.lib)} approaches" if f else f"{len(self.lib)} approaches")
        self.sort_tv(self.lib_tv, None)

    def show_partial(self, lib, rows, dbs):
        if self.dbs:   # a full result is already on screen - keep it until the new one is ready
            return
        self.lib, self.rows, self.dbs = lib, rows, dbs
        self.lib_var.set(f"Library {self.settings.get('library_version', 'local')}: {len(lib)} approaches")
        self.redraw()

    def redraw(self):
        self.grid.draw(self.rows, self.dbs, self.checked, self.writable, self.sel)

    def select_db(self, i):
        self.sel = i; self.redraw()
        db = self.dbs[i]
        lines = [f"\n{column_name(db)}  AIRAC {db['airac']}  {db['schema']}\n  {db['path']}\n"]
        if db["schema"] == "SIM":
            lines = [f"\n{SIM}: sim navdata package '{am.SIM_PKG}' in Community (aircraft that use the sim's own navdata)\n"
                     f"  installed: {db['airac']}   at {db['path'] or 'Community folder not found - see Settings'}\n"
                     f"  available to install: {db['avail'] or 'none yet - Check for updates downloads it'}\n"]
        elif not self.writable(db):
            lines.append("  read-only: " + ("no writer for this database format yet\n" if db["schema"] != "DFD v1"
                                            else f"AIRAC '{db['airac']}' looks altered - restore a backup or reinstall with Navigraph Hub\n"))
        bad = [f"  {name:12} {STATE[s]:8} {d}\n" for (name, _, _), (s, d) in zip(self.rows, db["res"]) if s != "OK"]
        self.write("".join(lines + (bad or ["  all approaches up to date\n"])))

    def show_cell(self, i, j):
        db, (name, p, meta) = self.dbs[i], self.rows[j]
        s, d = db["res"][j]
        why = {"OK": "matches the library", "MISSING": "not in this database - Apply adds it",
               "DIFFERENT": f"{d} - Apply replaces it with the library version"}[s]
        self.write(f"{p['airport']} {p['ident']} ({meta.get('name', '')}) in {column_name(db)}: {why}"
                   + ("" if self.checked(db) else "  [aircraft not checked - Apply skips it]") + "\n")

    def toggle_use(self, i):
        db = self.dbs[i]
        u, p = self.settings.setdefault("checked_builtin", []) if db.get("bundled") else self.settings["unchecked"], str(db["path"])
        u.remove(p) if p in u else u.append(p)
        save_settings(self.settings); self.redraw()

    # ---------------------------------------------------------------- apply
    def apply(self, dry):
        targets = [db for db in self.dbs if self.checked(db)]
        if not targets:
            return messagebox.showinfo("Approach Manager", "No aircraft are checked.")
        if not dry:
            if am.msfs_running() and not self.settings.get("apply_while_running"):
                return messagebox.showwarning("Approach Manager", "MSFS is running. Quit to the desktop first\n"
                                              "(or turn on 'Allow Apply while MSFS is running' in Settings / paths).")
            if any(db["schema"] == "FENIX" for db in targets) and am.fenix_running():
                return messagebox.showwarning("Approach Manager", "The Fenix app is running (" + ", ".join(am.fenix_running()) +
                                              "). Close it first - it keeps its navdata open.")
            names = "\n".join(f"  {column_name(db)}" for db in targets)
            if not messagebox.askyesno("Apply approaches", f"Write the {len(self.lib)} library approaches"
                                       + (f" and show {len(self.rows) - len(self.lib)} hidden specials" if len(self.rows) > len(self.lib) else "")
                                       + f" into:\n\n{names}\n\n"
                                       "Each database is backed up first (last 3 kept)."):
                return
        def work():
            for db in targets:
                try:
                    if db["schema"] == "SIM":
                        print(f"\n{SIM}: install {db['avail']} into Community" + ("   [preview - nothing written]" if dry else ""))
                        if not dry:
                            am.install_sim_package(db["avail"], am.community_dir(self.settings))
                        continue
                    print(f"\n{db['package']}   AIRAC {db['airac']}" + ("   [preview - nothing written]" if dry else ""))
                    if not dry:
                        print(f"  backup: {am.backup(db['path']).name}")
                    if db["schema"] == "FENIX":
                        # apply_fenix opens its own connection; the scan's one belongs to another thread (closing it here raised)
                        am.apply_fenix(db, [x for x in self.lib], dry)
                        continue
                    am.apply_db(db, [x for x in self.lib], dry)
                except (Exception, SystemExit) as e:   # e.g. the sim has this aircraft loaded: the others still go
                    print(f"  {column_name(db)}: not written - {e}")
                db["con"].close()
            print("\nPreview done.\n" if dry else "\nDone. Start a new flight to reload the navdata.\n")
        self.run(work, None if dry else self.refresh)

    # ---------------------------------------------------------------- backups / revert
    def backups_window(self):
        if self.sel is None:
            return messagebox.showinfo("Approach Manager", "Click an aircraft name at the top of the grid first.")
        db = self.dbs[self.sel]
        if db["schema"] == "SIM":
            return messagebox.showinfo("Approach Manager", "The sim package has no backups: Check for updates can always reinstall it.")
        if db["schema"] not in ("DFD v1", "DFD v2", "FENIX", "FSS", "CRJ"):
            return messagebox.showinfo("Approach Manager", "Backups are only made for databases the app writes to (PMDG, iniBuilds, Fenix, FSS, CRJ).")
        win = tk.Toplevel(self); win.title(f"Backups - {column_name(db)}");win.geometry("720x340"); win.transient(self)
        ttk.Label(win, text=f"Current database: AIRAC {db['airac']}   {db['path']}", padding=(10, 8, 10, 4)).pack(anchor="w")
        cols = ("when", "airac", "kind", "file")
        tv = ttk.Treeview(win, columns=cols, show="headings", selectmode="browse")
        for c, h, w in zip(cols, ("Backed up", "AIRAC", "Made by", "File"), (140, 60, 120, 360)):
            tv.heading(c, text=h, anchor="w"); tv.column(c, width=w, stretch=c == "file", anchor="w")
        tv.pack(fill="both", expand=True, padx=10)
        items = {}
        def fill():
            tv.delete(*tv.get_children()); items.clear()
            for i, b in enumerate(am.backups(db["path"])):
                items[str(i)] = b
                tv.insert("", "end", iid=str(i), values=(b["when"], b["airac"] or "unreadable", b["kind"], b["path"].name))
        def restore():
            if not tv.selection():
                return
            b = items[tv.selection()[0]]
            if not b["airac"]:
                return messagebox.showerror("Restore", "That file is not a readable database.", parent=win)
            if am.msfs_running():
                return messagebox.showwarning("Restore", "MSFS is running. Quit to the desktop first.", parent=win)
            warn = (f"\n\nThis backup is AIRAC {b['airac']} but the current database is AIRAC {db['airac']} - "
                    "you would go back to older navdata." if str(b["airac"]) != str(db["airac"]) else "")
            if messagebox.askyesno("Restore", f"Restore {db['package']} to the backup from {b['when']}?{warn}\n\n"
                                   "The current database is backed up first, so this can be undone.", parent=win):
                self.run(lambda: (print(f"\n{db['package']}: restore"), am.restore(db["path"], b["path"])), lambda: (fill(), self.refresh()))
        def backup_now():
            if am.msfs_running():
                return messagebox.showwarning("Back up", "MSFS is running. Quit to the desktop first.", parent=win)
            self.run(lambda: print(f"\n{db['package']}: backed up as {am.backup(db['path']).name}"), fill)
        bar = ttk.Frame(win, padding=10); bar.pack(fill="x")
        ttk.Label(bar, text=f"Kept: the last {am.KEEP_BACKUPS}, plus the first one of each AIRAC (before any changes).",
                  style="Dim.TLabel").pack(side="left")
        ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")
        ttk.Button(bar, text="Restore selected", command=restore).pack(side="right", padx=6)
        ttk.Button(bar, text="Back up now", command=backup_now).pack(side="right")
        fill()

    # ---------------------------------------------------------------- hidden specials tab
    def fill_specials(self):
        tv, f, want = self.sp_tv, self.sp_filter.get().strip().upper(), set(am.load_unhide())
        npf = pathlib.Path(self.settings["library"]) / "nonpublic.json"
        nonpub = json.loads(npf.read_text()).get("procs", {}) if npf.exists() else {}
        mine = {f"{p['airport']} {p['ident']}" for _, p, _ in self.lib}
        tv.delete(*tv.get_children())
        shown = 0
        for key, n, visible in self.specials:
            apt_ = key.split()[0]
            if f and not (key.startswith(f) or f in apt_ or (len(apt_) == 4 and apt_[1:].startswith(f))) or self.sp_only.get() and key not in want:
                continue
            if self.sp_us.get() and not am.is_us(key.split()[0]):
                continue
            if self.sp_nonpub.get() and nonpub and key not in nonpub and key not in mine:
                continue
            if visible:
                state = "shown" if key in want else "shown - Apply hides it again"
            else:
                state = "marked - Apply shows it" if key in want else "hidden"
            if key in mine:
                state = "the library has its own (corrected) version"
            has = self.chart_path(key).exists()
            if self.sp_charted.get() and not has:
                continue
            tv.insert("", "end", iid=key, values=(key, am.proc_name(key.split()[1]), n or "", "none" if key in nonpub else "FAA" if nonpub else "?",
                                                 "yes" if has else "-", state))
            shown += 1
            if shown >= 3000:
                break
        self.sp_count.set(f"{shown} listed of {len(self.specials)}" + (" - type an airport to narrow it" if shown >= 3000 else ""))
        self.sort_tv(self.sp_tv, None)

    def toggle_us(self):
        self.settings["specials_us_only"] = self.sp_us.get(); self.settings["specials_nonpublic_only"] = self.sp_nonpub.get()
        save_settings(self.settings); self.fill_specials()

    def mark_specials(self, show, every=False):
        """Mark the selected specials (or, with every=True, all the filters list) to show in / hide from the PMDG FMC."""
        if every:
            mine = {f"{p['airport']} {p['ident']}" for _, p, _ in self.lib}   # the library has its own version: leave those
            sel = [k for k in self.sp_tv.get_children() if k not in mine]
            if not sel or not messagebox.askyesno("Approach Manager", f"{'Show' if show else 'Hide'} all {len(sel)} listed hidden "
                                                  "specials in the PMDG FMC?\nApply on the Aircraft tab writes the change."):
                return
        else:
            sel = self.sp_tv.selection()
        if not sel:
            return
        items = set(am.load_unhide())
        for k in sel:
            on = (k not in items) if show is None else show
            items.add(k) if on else items.discard(k)
        am.save_unhide(items)
        self.fill_specials()
        for k in sel:
            if self.sp_tv.exists(k): self.sp_tv.selection_add(k)
        self.write(f"{len(items)} hidden specials marked to show. Apply on the Aircraft tab writes the change.\n")
        self.refresh_when_idle()

    def refresh_when_idle(self):
        self.after(300, self.refresh_when_idle) if self.busy else self.refresh()

    # ---------------------------------------------------------------- approaches tab
    def selected_entry(self):
        sel = self.lib_tv.selection()
        return pathlib.Path(self.settings["library"]) / sel[0] if sel else None

    def chart_path(self, key):
        return pathlib.Path(self.settings["library"]) / "charts" / (key.replace(" ", "_") + ".pdf")

    def open_chart(self):
        sel = self.sp_tv.selection()
        if not sel:
            return
        f = self.chart_path(sel[0])
        if f.exists():
            self.view_chart(f, sel[0])
        else:
            messagebox.showinfo("Approach Manager", f"No chart yet for {sel[0]}. Charts are made with plates/plate_gen.py --db.")

    def save_chart(self):
        sel = self.sp_tv.selection()
        if sel and self.chart_path(sel[0]).exists():
            self.save_copy(self.chart_path(sel[0]), sel[0].replace(" ", "_"))
        elif sel:
            messagebox.showinfo("Approach Manager", f"No chart yet for {sel[0]}.")

    def save_plate(self):
        d = self.selected_entry()
        if d is not None and (d / "plate.pdf").exists():
            self.save_copy(d / "plate.pdf", d.name)
        elif d is not None:
            messagebox.showinfo("Approach Manager", f"No plate yet for {d.name}.")

    def save_copy(self, src, name):
        dst = filedialog.asksaveasfilename(title="Save chart", initialfile=f"{name}.pdf", defaultextension=".pdf",
                                           filetypes=[("PDF", "*.pdf")])
        if dst:
            shutil.copy2(src, dst); self.write(f"Saved {name} chart to {dst}\n")

    def open_plate(self):
        d = self.selected_entry()
        if d is None:
            return
        if (d / "plate.pdf").exists():
            self.view_chart(d / "plate.pdf", d.name.replace("_", " "))
        else:
            messagebox.showinfo("Approach Manager", f"No plate yet for {d.name}.")

    def view_chart(self, path, title=None):
        """Open a chart in the built-in viewer (Night mode remembered in settings chart_night); the system PDF viewer
        if PyMuPDF isn't available or the file won't render."""
        if not chart_viewer.available():
            return os.startfile(path)
        def set_night(on):
            self.settings["chart_night"] = on; save_settings(self.settings)
        try:
            chart_viewer.ChartViewer(self, path, title, night_mode=self.settings.get("chart_night", False), on_night=set_night,
                                     save=lambda: self.save_copy(path, pathlib.Path(path).stem if path.name != "plate.pdf" else path.parent.name))
        except Exception as e:
            self.write(f"Chart viewer failed ({e!r}) - opening {pathlib.Path(path).name} in the PDF viewer\n")
            os.startfile(path)

    def airac_tip(self, force=False):
        """Once per AIRAC cycle (after the scan), or from the header button: how to update to the new cycle, with what
        this PC still needs - aircraft on an older cycle (update with Navigraph first) and aircraft that need Apply."""
        cyc, eff = am.airac_cycle()
        if not force and self.settings.get("airac_tip_seen") == cyc:
            return
        real = [d for d in self.dbs if d.get("schema") != "SIM" and not d.get("bundled") and self.checked(d)
                and re.fullmatch(r"\d{4}", str(d.get("airac")))]
        old = [d for d in real if str(d["airac"]) < cyc]
        todo = [d for d in self.dbs if self.checked(d) and d.get("res") and any(st not in ("OK", "NA", "WAIT") for st, _ in d["res"])]
        if not force and not old and not todo:   # already on this cycle with our approaches in: nothing to say
            self.settings["airac_tip_seen"] = cyc; save_settings(self.settings)
            return
        lines = [f"AIRAC {cyc} is in effect since {eff:%d %b %Y}. After every AIRAC update:\n",
                 "1.  Close MSFS (or stay at the main menu).",
                 "2.  Update every aircraft with Navigraph Hub (and the MSFS navdata). FSS E-Jets update inside the aircraft.",
                 "     This replaces each aircraft's database, so your approaches and shown specials are gone.",
                 "3.  Come back here, click Refresh, then 'Apply to checked aircraft' - everything goes back in on top of",
                 "     the new data (a backup is made first; fixes that moved use Navigraph's new position).",
                 "4.  Start a new flight so the aircraft loads the database.\n"]
        if old:
            lines.append("Still on an older cycle (update with Navigraph first):\n   " +
                         "\n   ".join(f"{column_name(d)} - AIRAC {d['airac']}" for d in old))
        if todo:
            lines.append(("\n" if old else "") + "Needs Apply:\n   " + "\n   ".join(column_name(d) for d in todo))
        if not old and not todo:
            lines.append("Right now everything on this PC is on the current cycle and up to date.")
        self.settings["airac_tip_seen"] = cyc; save_settings(self.settings)   # once per cycle; the button shows it again
        messagebox.showinfo(f"AIRAC {cyc}", "\n".join(lines), parent=self)

    def open_folder(self):
        d = self.selected_entry() or pathlib.Path(self.settings["library"])
        os.startfile(d)

    # ---------------------------------------------------------------- updates
    def first_run(self):
        self.write(f"--- Approach Manager {am.VERSION} started {__import__('time').strftime('%Y-%m-%d %H:%M')}\n")
        self.step(f"library folder: {self.settings['library']}")
        self.step("scanning for aircraft...")
        self.refresh()
        lib = pathlib.Path(self.settings["library"])
        if self.settings.get("update_source"):
            empty = not any(lib.glob("*/procedure.json"))
            if empty:
                self.write("No approaches yet - downloading the library...\n")
            self.check_updates(True, quiet=not empty)

    def check_updates(self, auto, quiet=False):
        """The network check runs on its own thread so it never holds up the scan. quiet: startup check that only
        speaks up when there is something new (it still asks before downloading)."""
        src = self.settings.get("update_source")
        if not src:
            if not auto:
                messagebox.showinfo("Approach Manager", "No update source set - open Settings / paths.")
            return
        am.LIB = pathlib.Path(self.settings["library"])
        token = self.settings.get("token")
        if not quiet:
            self.step(f"checking for updates at {src}...")
        def go():
            try:
                u = am.check_update(src, token)
                if not quiet:
                    self.logq.put(f"[{__import__('time').strftime('%H:%M:%S')}] update check done: library {u['version']}, "
                                  f"{len(u['new'])} new / {len(u['changed'])} changed\n")
            except BaseException as e:
                u = None
                import traceback
                self.logq.put(f"Update check failed: {e}\n" + ("" if quiet else traceback.format_exc()))
            self.logq.put(lambda: self.offer_update(u, auto and not quiet, quiet))
        threading.Thread(target=go, daemon=True).start()

    def offer_update(self, u, auto, quiet=False):
        """One dialog for everything new: app version, library changes, sim package. Yes installs all of it -
        library and sim first, then the app's own setup (which closes the app to upgrade it)."""
        if not u:
            return
        n = len(u["new"]) + len(u["changed"]) + len(u["removed"])
        lib_new, app_new = bool(n or u["sim"]), bool(u.get("app"))
        if not lib_new and not app_new:
            # already the same as the release: the label should say so, even though nothing was downloaded
            if self.settings.get("library_version") != u["version"]:
                self.settings["library_version"] = u["version"]; save_settings(self.settings)
                self.lib_var.set(f"Library {u['version']}: {len(self.lib)} approaches")
            if not quiet:
                self.write(f"Everything is up to date: Approach Manager {am.VERSION}, library {u['version']}.\n")
            return
        lines = []
        if app_new:
            lines.append(f"\u2022  Approach Manager {u['app']['version']}  (you have {am.VERSION})")
        if n:
            parts = [f"{len(u['new'])} new" if u["new"] else "", f"{len(u['changed'])} updated" if u["changed"] else "",
                     f"{len(u['removed'])} withdrawn" if u["removed"] else ""]
            lines.append(f"\u2022  Approaches: {', '.join(x for x in parts if x)}  (library {u['version']})")
        if u["sim"]:
            lines.append("\u2022  Sim navdata package for default aircraft")
        silent_lib = auto and not app_new   # first run with an empty library: just download it
        if not silent_lib:
            note = "\n\nThe app closes while its installer runs and reopens when it's done." if app_new else ""
            if not messagebox.askyesno("Approach Manager", "Updates available:\n\n" + "\n".join(lines) + "\n\nInstall now?" + note):
                return
        # an update never writes to Community: the sim package is only downloaded, and goes in with Apply (column ticked),
        # like every other aircraft - a tester's update installed it into Community unasked
        sim_ok = False
        got = {}
        def work():
            if lib_new:
                am.apply_update(u, install_sim=sim_ok)
                if u["sim"]:
                    print(f"  sim package downloaded; tick '{SIM}' and press Apply to install it (MSFS closed, Community folder set).")
            if app_new:
                print(f"  downloading Approach Manager {u['app']['version']}...")
                got["setup"] = am.download_app(u)
                print(f"  starting the installer: {got['setup']}")
        def done():
            if lib_new:
                self.settings["library_version"] = u["version"]; save_settings(self.settings)
            if got.get("setup"):
                subprocess.Popen([str(got["setup"])])   # Inno Setup upgrades in place (it waits for this app to close)
                return self.destroy()
            if lib_new:
                self.write("Now press 'Apply to checked aircraft' to put the approaches into your aircraft.\n")
                self.refresh()
        # updates run on their own thread: they never wait behind a scan (a stuck scan used to block the first download)
        self.step("installing the update...")
        def go():
            try:
                work()
            except BaseException as e:
                import traceback
                self.logq.put(f"\nERROR installing the update: {e}\n{traceback.format_exc()}\n")
            self.logq.put(done)
        threading.Thread(target=go, daemon=True).start()

    # ---------------------------------------------------------------- settings / paths
    def settings_window(self):
        s = self.settings
        win = tk.Toplevel(self); win.title("Settings / paths"); win.geometry("860x580"); win.transient(self)
        frm = ttk.Frame(win, padding=10); frm.pack(fill="both", expand=True)
        auto_com = am.community_dir({**s, "community": ""})
        fields = [("library", "Approach library folder", "dir", ""),
                  ("update_source", "Update source", "text", "github:owner/repo  or a folder"),
                  ("community", "MSFS Community folder", "dir", f"auto: {auto_com or 'not found'}"),
                  ("sdk", "MSFS 2024 SDK folder", "dir", f"auto: {am.sdk_dir({**s, 'sdk': ''}) or 'not installed (optional)'}"),
                  ("fenix_db", "Fenix navdata file (nd.db3)", "text", f"auto: {am.fenix_path({**s, 'fenix_db': ''})}")]
        vars_ = {}
        for r, (k, label, kind, hint) in enumerate(fields):
            ttk.Label(frm, text=label).grid(row=r * 2, column=0, sticky="w", pady=(6, 0))
            v = tk.StringVar(value=s.get(k, "")); vars_[k] = v
            ttk.Entry(frm, textvariable=v, width=78, show="*" if kind == "secret" else "").grid(row=r * 2, column=1, sticky="we", pady=(6, 0))
            if kind == "dir":
                ttk.Button(frm, text="Browse...", command=lambda v=v: v.set(filedialog.askdirectory(initialdir=v.get() or None) or v.get())).grid(row=r * 2, column=2, padx=4)
                ttk.Button(frm, text="Open", command=lambda v=v, k=k: self.open_path(v.get() or (auto_com if k == "community" else ""))).grid(row=r * 2, column=3)
            if hint:
                ttk.Label(frm, text=hint, style="Faint.TLabel").grid(row=r * 2 + 1, column=1, sticky="w")
        r = len(fields) * 2
        show20 = tk.BooleanVar(value=bool(s.get("include_2020")))
        def toggle20():
            s["include_2020"] = show20.get(); save_settings(s); fill(); self.refresh()
        ttk.Checkbutton(frm, text="Also show MSFS 2020 aircraft", variable=show20, command=toggle20).grid(row=r + 3, column=0, sticky="w", pady=(6, 0))
        live = tk.BooleanVar(value=bool(s.get("apply_while_running")))
        def toggle_live():
            s["apply_while_running"] = live.get(); save_settings(s)
        ttk.Checkbutton(frm, text="Allow Apply while MSFS is running (loads on the next flight; an aircraft in use may refuse)",
                        variable=live, command=toggle_live).grid(row=r + 3, column=1, sticky="w", pady=(6, 0))
        spd = tk.BooleanVar(value=bool(s.get("specials_default", True)))
        def toggle_spd():
            s["specials_default"] = spd.get(); save_settings(s); self.refresh()
        ttk.Checkbutton(frm, text="Show special approaches (US, no public FAA chart) in the PMDG by default - until you mark your own",
                        variable=spd, command=toggle_spd).grid(row=r + 4, column=0, columnspan=2, sticky="w")
        apf = ttk.Frame(frm); apf.grid(row=r + 5, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(apf, text="Appearance:").pack(side="left")
        look = tk.StringVar(value={"system": "System", "light": "Light", "dark": "Dark"}[s.get("appearance", "system")])
        cb = ttk.Combobox(apf, textvariable=look, values=("System", "Light", "Dark"), state="readonly", width=9); cb.pack(side="left", padx=6)
        def set_look(_=None):
            s["appearance"] = look.get().lower(); save_settings(s); self.apply_theme()
        cb.bind("<<ComboboxSelected>>", set_look)
        ttk.Label(apf, text="Style:").pack(side="left", padx=(12, 0))
        sty = tk.StringVar(value="Classic" if s.get("ui_style") == "classic" else "Modern")
        cs = ttk.Combobox(apf, textvariable=sty, values=("Modern", "Classic"), state="readonly", width=9); cs.pack(side="left", padx=6)
        def set_style(_=None):
            s["ui_style"] = sty.get().lower(); save_settings(s); self.apply_theme()
            self.write("Style changed - restart the app for every window to pick it up fully.\n")
        cs.bind("<<ComboboxSelected>>", set_style)
        ttk.Label(apf, text="(System follows Windows; restart the app to restyle every window)", style="Faint.TLabel").pack(side="left")
        ttk.Label(frm, text="Extra database folders\n(one per line)").grid(row=r, column=0, sticky="nw", pady=(8, 0))
        roots = tk.Text(frm, height=3, width=60); roots.insert("1.0", "\n".join(s.get("extra_roots", [])))
        roots.grid(row=r, column=1, sticky="we", pady=(8, 0))
        def add_file():
            f = filedialog.askopenfilename(title="Pick an aircraft nav database (e.g. ...\\work\\NavigationData\\e_dfd_PMDG.s3db)",
                                           filetypes=[("Nav database", "*.s3db"), ("All files", "*.*")])
            if f:
                s.setdefault("extra_files", [])
                if f not in s["extra_files"]:
                    s["extra_files"].append(str(pathlib.Path(f)))
                save_settings(s); self.write(f"Nav database added by hand: {f}\n   {am.probe(f)}\n"); fill(); self.refresh()
        def clear_files():
            s["extra_files"] = []; save_settings(s); fill(); self.refresh()
        fb = ttk.Frame(frm); fb.grid(row=r, column=2, columnspan=2, sticky="nw", pady=(8, 0))
        ttk.Button(fb, text="Add nav database file...", command=add_file).pack(anchor="w")
        ttk.Button(fb, text="Clear added files", command=clear_files).pack(anchor="w", pady=(4, 0))
        ttk.Label(frm, text="Paths in use", font=("Segoe UI", 9, "bold")).grid(row=r + 1, column=0, sticky="w", pady=(12, 2))
        tv = ttk.Treeview(frm, columns=("what", "path"), show="headings", height=9)
        tv.heading("what", text="What", anchor="w"); tv.heading("path", text="Path", anchor="w")
        tv.column("what", width=170); tv.column("path", width=600)
        tv.grid(row=r + 2, column=0, columnspan=4, sticky="nsew")
        def fill():
            tv.delete(*tv.get_children())
            for k_, v_ in am.paths_report(self.settings):
                tv.insert("", "end", values=(k_, str(v_)))
        tv.bind("<Double-1>", lambda e: tv.selection() and self.open_path(tv.item(tv.selection()[0])["values"][1]))
        frm.columnconfigure(1, weight=1); frm.rowconfigure(r + 2, weight=1)
        def save():
            for k in vars_:
                s[k] = vars_[k].get().strip()
            if not s["library"]:
                s.pop("library"); s.update(library=load_settings()["library"])
            s["extra_roots"] = [x.strip() for x in roots.get("1.0", "end").splitlines() if x.strip()]
            save_settings(s); am.LIB = pathlib.Path(s["library"]); fill(); self.refresh()
            self.write("Settings saved.\n")
        bar = ttk.Frame(win, padding=10); bar.pack(fill="x")
        ttk.Label(bar, text=f"Settings file: {SETTINGS}   (double-click a path to open it)", style="Faint.TLabel").pack(side="left")
        ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")
        ttk.Button(bar, text="Save", command=save).pack(side="right", padx=6)
        fill()

    def open_path(self, p):
        p = str(p or "")
        if p and os.path.exists(p):
            os.startfile(p)
        else:
            messagebox.showinfo("Approach Manager", f"Not found: {p or '(empty)'}")

if __name__ == "__main__":
    if sys.platform == "win32":  # lets the installer see the app is open (AppMutex in installer\ApproachManager.iss)
        import ctypes
        _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "ApproachManagerRunning")
    try:
        App().mainloop()
    except Exception:  # a windowed exe has no console: show the error instead of vanishing
        import traceback
        tk.Tk().withdraw(); messagebox.showerror("Approach Manager", traceback.format_exc())
