"""In-app chart viewer for Approach Manager: renders a plate PDF with PyMuPDF, with a Night mode.

Night mode recolours the render instead of inverting it: brightness is flipped (white paper -> dark grey, black lines ->
light grey) while each pixel's colour offset is kept, so terrain stays tan/green, magenta stays magenta, red stays red.
Needs pymupdf (+ numpy for Night). available() says whether the viewer can run; otherwise the app opens the system viewer.
"""
import importlib.util, os, pathlib, tkinter as tk
from tkinter import ttk

fitz = np = None   # loaded on first use (load()), so the app's startup never waits on PyMuPDF / numpy


def load():
    global fitz, np
    if fitz is None:
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz
    if np is None:
        try:
            import numpy as np
        except ImportError:
            pass

BG_NIGHT, FG_NIGHT, CHROMA = 24, 222, 0.8   # night paper, night ink (0-255), how much colour is kept
MAX_PIXELS = 36_000_000                     # zoom cap (a letter page at ~9x fit)
WHEEL = 120                                 # pixels per mouse-wheel notch


def available():
    return fitz is not None or any(importlib.util.find_spec(m) for m in ("pymupdf", "fitz"))


def night(rgb):
    """rgb: HxWx3 uint8 array -> night colours (brightness flipped into BG..FG, hue/chroma kept)."""
    a = rgb.astype(np.float32)
    y = a @ np.array([0.299, 0.587, 0.114], np.float32)
    ny = BG_NIGHT + (255.0 - y) * ((FG_NIGHT - BG_NIGHT) / 255.0)
    out = ny[..., None] + (a - y[..., None]) * CHROMA
    return np.clip(out, 0, 255).astype(np.uint8)


class ChartViewer(tk.Toplevel):
    """One window per chart. Mouse wheel scrolls, Ctrl+wheel or +/- zooms, drag pans, F fits, N toggles Night."""

    def __init__(self, master, path, title=None, night_mode=False, on_night=None, save=None):
        load()
        super().__init__(master)
        self.path, self.on_night, self.save = pathlib.Path(path), on_night, save
        self.doc = fitz.open(str(self.path))
        self.page_no, self.zoom, self.fit_scale, self.photo, self._after = 0, 1.0, 1.0, None, None
        self.night = tk.BooleanVar(value=bool(night_mode and np is not None))
        self.title(f"{title or self.path.stem} - Approach Manager")
        r = self.doc[0].rect
        h = min(int(self.winfo_screenheight() * 0.88), 1100)
        self.geometry(f"{int(h * r.width / r.height) + 40}x{h}")
        self.minsize(420, 400)

        bar = ttk.Frame(self, padding=(8, 6)); bar.pack(fill="x")
        ttk.Checkbutton(bar, text="Night", variable=self.night, command=self.toggle_night,
                        state="normal" if np is not None else "disabled").pack(side="left")
        ttk.Button(bar, text="−", width=3, command=lambda: self.set_zoom(self.zoom / 1.25)).pack(side="left", padx=(12, 2))
        self.zlabel = ttk.Label(bar, width=6, anchor="center"); self.zlabel.pack(side="left")
        ttk.Button(bar, text="+", width=3, command=lambda: self.set_zoom(self.zoom * 1.25)).pack(side="left", padx=2)
        ttk.Button(bar, text="Fit", command=lambda: self.set_zoom(1.0)).pack(side="left", padx=2)
        if len(self.doc) > 1:
            ttk.Button(bar, text="◀", width=3, command=lambda: self.goto(self.page_no - 1)).pack(side="left", padx=(12, 2))
            self.plabel = ttk.Label(bar, width=8, anchor="center"); self.plabel.pack(side="left")
            ttk.Button(bar, text="▶", width=3, command=lambda: self.goto(self.page_no + 1)).pack(side="left", padx=2)
        ttk.Button(bar, text="Open in PDF viewer", command=lambda: os.startfile(self.path)).pack(side="right")
        if save:
            ttk.Button(bar, text="Save as...", command=save).pack(side="right", padx=6)

        box = ttk.Frame(self); box.pack(fill="both", expand=True)
        self.cv = tk.Canvas(box, highlightthickness=0, background="#5a5a5a")
        ys = ttk.Scrollbar(box, orient="vertical", command=self.cv.yview)
        xs = ttk.Scrollbar(box, orient="horizontal", command=self.cv.xview)
        self.cv.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.cv.grid(row=0, column=0, sticky="nsew"); ys.grid(row=0, column=1, sticky="ns"); xs.grid(row=1, column=0, sticky="ew")
        box.rowconfigure(0, weight=1); box.columnconfigure(0, weight=1)

        cv = self.cv
        cv.configure(xscrollincrement=1, yscrollincrement=1)   # scroll "units" = pixels
        self.auto = None   # autoscroll anchor (x, y) while middle-click autoscroll is on
        cv.bind("<Configure>", lambda e: self.schedule())
        cv.bind("<ButtonPress-1>", lambda e: self.stop_auto() or cv.scan_mark(e.x, e.y))
        cv.bind("<B1-Motion>", lambda e: cv.scan_dragto(e.x, e.y, gain=1))
        cv.bind("<ButtonPress-2>", self.middle_down)
        cv.bind("<B2-Motion>", self.middle_drag)
        cv.bind("<ButtonRelease-2>", self.middle_up)
        cv.bind("<MouseWheel>", lambda e: cv.yview_scroll(-e.delta // 120 * WHEEL, "units"))
        cv.bind("<Shift-MouseWheel>", lambda e: cv.xview_scroll(-e.delta // 120 * WHEEL, "units"))
        cv.bind("<Control-MouseWheel>", lambda e: self.set_zoom(self.zoom * (1.2 if e.delta > 0 else 1 / 1.2), e))
        cv.bind("<Double-Button-1>", lambda e: self.set_zoom(1.0 if self.zoom > 1.01 else 2.0, e))
        for k, f in (("<plus>", 1.25), ("<equal>", 1.25), ("<KP_Add>", 1.25), ("<minus>", 0.8), ("<KP_Subtract>", 0.8)):
            self.bind(k, lambda e, f=f: self.set_zoom(self.zoom * f))
        self.bind("<f>", lambda e: self.set_zoom(1.0))
        self.bind("<n>", lambda e: (self.night.set(not self.night.get()), self.toggle_night()) if np is not None else None)
        self.bind("<Next>", lambda e: self.goto(self.page_no + 1))
        self.bind("<Prior>", lambda e: self.goto(self.page_no - 1))
        self.bind("<Escape>", lambda e: self.stop_auto() if self.auto else self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.focus_set()

    def destroy(self):
        try:
            self.stop_auto(); self.doc.close()
        finally:
            super().destroy()

    # middle button: drag = fast pan; click without dragging = browser-style autoscroll until the next click
    def middle_down(self, e):
        if self.auto:
            return self.stop_auto()
        self._mid = (e.x, e.y, False)
        self.cv.scan_mark(e.x, e.y)

    def middle_drag(self, e):
        x, y, moved = self._mid
        if moved or abs(e.x - x) + abs(e.y - y) > 6:
            self._mid = (x, y, True)
            self.cv.scan_dragto(e.x, e.y, gain=3)

    def middle_up(self, e):
        if not getattr(self, "_mid", (0, 0, True))[2]:   # a click, not a drag
            self.auto = (e.x, e.y)
            self.cv.configure(cursor="fleur")
            self.cv.bind("<Motion>", lambda ev: setattr(self, "_mouse", (ev.x, ev.y)))
            self._mouse = self.auto
            self.auto_step()

    def auto_step(self):
        if not self.auto:
            return
        (ax, ay), (mx, my) = self.auto, self._mouse
        speed = lambda d: 0 if abs(d) < 12 else int((abs(d) - 12) * 0.35 + 1) * (1 if d > 0 else -1)
        self.cv.xview_scroll(speed(mx - ax), "units"); self.cv.yview_scroll(speed(my - ay), "units")
        self._auto_job = self.after(16, self.auto_step)

    def stop_auto(self):
        if self.auto:
            self.auto = None
            self.after_cancel(self._auto_job)
            self.cv.unbind("<Motion>"); self.cv.configure(cursor="")

    def toggle_night(self):
        if self.on_night:
            self.on_night(self.night.get())
        self.render()

    def goto(self, n):
        if 0 <= n < len(self.doc) and n != self.page_no:
            self.page_no, self.zoom = n, 1.0
            self.render()

    def schedule(self):   # re-fit after resizing settles
        if self._after:
            self.after_cancel(self._after)
        self._after = self.after(120, self.render)

    def set_zoom(self, z, ev=None):
        r = self.doc[self.page_no].rect
        zmax = max(1.0, (MAX_PIXELS / (r.width * r.height)) ** 0.5 / max(self.fit_scale, 1e-6))
        z = min(max(z, 1.0), zmax)
        if abs(z - self.zoom) < 1e-6:
            return
        cv = self.cv   # keep the point under the mouse (or the view centre) in place
        px, py = (ev.x, ev.y) if ev is not None else (cv.winfo_width() / 2, cv.winfo_height() / 2)
        x0, y0 = cv.canvasx(px), cv.canvasy(py)
        ratio = z / self.zoom
        self.zoom = z
        self.render()
        w, h = self.img_size
        if w > 0 and h > 0:
            cv.xview_moveto(max(0.0, (x0 * ratio - px) / w))
            cv.yview_moveto(max(0.0, (y0 * ratio - py) / h))

    def render(self):
        self._after = None
        cv = self.cv
        vw, vh = max(cv.winfo_width(), 50), max(cv.winfo_height(), 50)
        page = self.doc[self.page_no]
        r = page.rect
        self.fit_scale = min((vw - 16) / r.width, (vh - 16) / r.height)
        s = self.fit_scale * self.zoom
        pix = page.get_pixmap(matrix=fitz.Matrix(s, s), alpha=False, colorspace=fitz.csRGB)
        if self.night.get() and np is not None:
            a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[..., :3]
            data = f"P6 {pix.width} {pix.height} 255 ".encode() + night(a).tobytes()
        else:
            data = pix.tobytes("ppm")
        self.photo = tk.PhotoImage(data=data)
        w, h = pix.width, pix.height
        self.img_size = (w, h)
        cv.delete("all")
        cv.configure(background="#101010" if self.night.get() else "#5a5a5a")
        ox, oy = max(0, (vw - w) // 2), max(0, (vh - h) // 2)   # centred while it fits
        cv.create_image(ox, oy, image=self.photo, anchor="nw")
        cv.configure(scrollregion=(0, 0, max(w, vw), max(h, vh)))
        self.zlabel.configure(text=f"{self.zoom * 100:.0f}%")
        if len(self.doc) > 1:
            self.plabel.configure(text=f"{self.page_no + 1} / {len(self.doc)}")
