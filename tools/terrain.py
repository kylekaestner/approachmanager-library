"""Terrain for plate plan views from real elevation data (Copernicus GLO-30, 1 arc-second, worldwide).

    from tools.terrain import plan_terrain
    T = plan_terrain(lat0, lon0, ext=[x0, x1, y0, y1], levels=[7000, 8000, 9000, 10000], field_ft=5637)

ext is in NM east/north of (lat0, lon0), the same frame the plate scripts use (x = dlon*60*cos(lat0), y = dlat*60).
Returns dict: x, y (grid axes, NM), elev (ft, smoothed), cls (0 = below levels[0] ... len(levels)),
water (bool), peaks [(x, y, ft)] highest first.
Tiles are downloaded once into data/dem/ (public AWS bucket, no account).
Copernicus is a surface model (trees and buildings included), like the source data behind most charts' terrain.

    python tools/terrain.py KHCR 40.48 -111.43    download + print elevation stats around a point
"""
import math, pathlib, sys, urllib.request
import numpy as np
from scipy import ndimage
import tifffile

DEM = pathlib.Path(__file__).resolve().parent.parent / "data" / "dem"
URL = "https://copernicus-dem-30m.s3.amazonaws.com/{n}/{n}.tif"
FT = 3.28084


def tile_name(lat, lon):
    return (f"Copernicus_DSM_COG_10_{'N' if lat >= 0 else 'S'}{abs(lat):02d}_00_"
            f"{'E' if lon >= 0 else 'W'}{abs(lon):03d}_00_DEM")


def load_tile(lat, lon):
    """(elev m, water mask, lat of row 0 centre, lon of col 0 centre, dlat, dlon) or None for open sea."""
    n = tile_name(lat, lon); f = DEM / f"{n}.tif"
    if not f.exists():
        DEM.mkdir(parents=True, exist_ok=True)
        try:
            urllib.request.urlretrieve(URL.format(n=n), f)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None  # no tile = ocean
            raise
    with tifffile.TiffFile(f) as tf:
        pg = tf.pages[0]; z = pg.asarray().astype(np.float32)
        sx, sy = pg.tags["ModelPixelScaleTag"].value[:2]; tp = pg.tags["ModelTiepointTag"].value
        point = (getattr(pg, "geotiff_tags", None) or {}).get("GTRasterTypeGeoKey") in (2, "RasterPixelIsPoint")
    lon0, lat0 = tp[3], tp[4]
    if not point:
        lon0 += sx / 2; lat0 -= sy / 2
    # lakes/reservoirs are flattened to one height in Copernicus: large perfectly flat patches = water
    flat = (ndimage.maximum_filter(z, 5) - ndimage.minimum_filter(z, 5)) < 0.01
    lab, k = ndimage.label(flat)
    size = ndimage.sum(flat, lab, range(1, k + 1))
    water = np.isin(lab, 1 + np.nonzero(size > 150)[0])  # > ~0.1 km2
    return z, water, lat0, lon0, sy, sx


def sample(lat, lon):
    """Bilinear elevation (m) and nearest-neighbour water mask at arrays of lat/lon."""
    elev = np.zeros(lat.shape, np.float32); water = np.zeros(lat.shape, bool)
    for la in range(math.floor(lat.min()), math.floor(lat.max()) + 1):
        for lo in range(math.floor(lon.min()), math.floor(lon.max()) + 1):
            m = (np.floor(lat) == la) & (np.floor(lon) == lo)
            if not m.any():
                continue
            t = load_tile(la, lo)
            if t is None:
                water[m] = True; continue
            z, w, lat0, lon0, dlat, dlon = t
            r = (lat0 - lat[m]) / dlat; c = (lon[m] - lon0) / dlon
            elev[m] = ndimage.map_coordinates(z, [r, c], order=1, mode="nearest")
            water[m] = ndimage.map_coordinates(w.astype(np.uint8), [r, c], order=0, mode="nearest").astype(bool)
    return elev, water


def plan_terrain(lat0, lon0, ext, levels, field_ft=None, res_nm=0.02, smooth_nm=0.06, peak_nm=1.5, npeaks=6):
    cl = math.cos(math.radians(lat0))
    x = np.arange(ext[0], ext[1] + res_nm / 2, res_nm); y = np.arange(ext[2], ext[3] + res_nm / 2, res_nm)
    X, Y = np.meshgrid(x, y)
    raw, water = sample(lat0 + Y / 60, lon0 + X / (60 * cl))
    raw = raw * FT
    elev = ndimage.gaussian_filter(raw, smooth_nm / res_nm)  # charts show generalised terrain, not every gully
    cls = np.digitize(elev, levels)
    # spot heights: local maxima of the smoothed surface, labelled with the raw summit height
    win = max(3, int(peak_nm / res_nm) | 1)
    top = (elev == ndimage.maximum_filter(elev, win)) & ~water
    edge = int(win // 4)
    top[:edge] = top[-edge:] = False; top[:, :edge] = top[:, -edge:] = False  # skip maxima cut off by the frame
    if field_ft is not None:
        top &= elev > field_ft + 500
    peaks = []
    for i, j in zip(*np.nonzero(top)):
        sl = (slice(max(i - 3, 0), i + 4), slice(max(j - 3, 0), j + 4))
        k = np.unravel_index(np.argmax(raw[sl]), raw[sl].shape)
        ii, jj = sl[0].start + k[0], sl[1].start + k[1]
        peaks.append((float(x[jj]), float(y[ii]), int(round(raw[ii, jj]))))
    peaks.sort(key=lambda p: -p[2])
    return dict(x=x, y=y, elev=elev, cls=cls, water=water, peaks=peaks[:npeaks])


if __name__ == "__main__":
    name, lat, lon = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
    T = plan_terrain(lat, lon, [-8, 8, -8, 8], [0])
    e = T["elev"]
    print(f"{name}: elevation {e.min():.0f}-{e.max():.0f} ft within 8 NM, water {T['water'].mean():.1%}")
    for p in T["peaks"]:
        print(f"  peak {p[2]}' at {p[0]:+.1f} E {p[1]:+.1f} N NM")
