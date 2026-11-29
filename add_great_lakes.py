#!/usr/bin/env python3
"""
add_great_lakes.py - puts the Great Lakes back into the United States Minor Outlying Islands map.

The globe backdrop in that map (the <g class="um-back"> group) was drawn from backdrop.json, which is one solid land mask
with no lakes in it, so North America had no Great Lakes. This projects great_lakes.geojson into the map's coordinates,
merges the lakes into one clean shape (they overlap: Green Bay sits inside Lake Michigan), and adds it to the backdrop path.
That path uses fill-rule="evenodd", so each lake shape punches a hole in the land.

Usage:   python3 add_great_lakes.py great_lakes.geojson maps/svg-united-states-minor-outlying-islands.js [more map files...]
Needs:   pip install numpy pillow contourpy        (contourpy comes with matplotlib)
Safe to re-run: a file that already has the lakes is skipped. Keep a backup anyway.

The globe is an orthographic projection centred on 131W, 17.5N, radius 7650, centre (8000, 8000) in a 16000x16000 viewBox
(worked out by fitting the backdrop path; median error 0.4 units).
"""
import json, re, sys
import numpy as np
from PIL import Image, ImageDraw
import contourpy

LON0, LAT0, R, CX, CY = -131.0, 17.5, 7650.0, 8000.0, 8000.0
SCALE = 3          # raster supersampling when merging the lakes (3 pixels per map unit)
TOL = 0.45         # line simplification tolerance, map units
MIN_AREA = 2.0     # drop shapes smaller than this (map units squared): specks and pin-prick islands

def project(pts):
    a = np.asarray(pts, float); lon = np.radians(a[:, 0] - LON0); lat = np.radians(a[:, 1]); p0 = np.radians(LAT0)
    x = CX + R * np.cos(lat) * np.sin(lon)
    y = CY - R * (np.cos(p0) * np.sin(lat) - np.sin(p0) * np.cos(lat) * np.cos(lon))
    return np.column_stack([x, y])

def simplify(pts, tol):
    """Douglas-Peucker on a closed ring."""
    pts = np.asarray(pts, float)
    if len(pts) < 5: return pts
    keep = np.zeros(len(pts), bool); keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1: continue
        a, b = pts[i], pts[j]; seg = pts[i + 1:j]; ab = b - a; n = np.hypot(*ab)
        d = np.hypot(*(seg - a).T) if n == 0 else np.abs(ab[0] * (seg[:, 1] - a[1]) - ab[1] * (seg[:, 0] - a[0])) / n
        k = int(np.argmax(d))
        if d[k] > tol: keep[i + 1 + k] = True; stack += [(i, i + 1 + k), (i + 1 + k, j)]
    return pts[keep]

def ring_area(p): return 0.5 * abs(np.dot(p[:, 0], np.roll(p[:, 1], -1)) - np.dot(p[:, 1], np.roll(p[:, 0], -1)))

def lake_path(geojson_file):
    feats = json.load(open(geojson_file, encoding="utf-8"))["features"]
    lakes = []
    for f in feats:
        g = f["geometry"]; polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
        lakes.append([[project(r) for r in poly] for poly in polys])
    allp = np.vstack([r for L in lakes for poly in L for r in poly]); mn = allp.min(0) - 3; mx = allp.max(0) + 3
    W, H = int((mx[0] - mn[0]) * SCALE) + 2, int((mx[1] - mn[1]) * SCALE) + 2
    union = np.zeros((H, W), bool)
    to_px = lambda r: [tuple(v) for v in (r - mn) * SCALE]
    for L in lakes:                                   # one lake at a time: fill the outline, then put its islands back
        for poly in L:
            im = Image.new("L", (W, H), 0); d = ImageDraw.Draw(im)
            d.polygon(to_px(poly[0]), fill=1)
            for hole in poly[1:]:
                if ring_area(hole) * SCALE * SCALE >= 1: d.polygon(to_px(hole), fill=0)
            union |= np.array(im, bool)               # overlapping lakes simply merge
    gen = contourpy.contour_generator(z=union.astype(float), line_type=contourpy.LineType.Separate)
    d_parts, kept = [], 0
    for line in gen.lines(0.5):
        ring = line / SCALE + mn                      # back to map units
        ring = simplify(ring, TOL)
        if len(ring) < 4 or ring_area(ring) < MIN_AREA: continue
        pts = np.rint(ring[:-1] if np.allclose(ring[0], ring[-1]) else ring).astype(int)
        keep = np.ones(len(pts), bool); keep[1:] = np.any(np.diff(pts, axis=0) != 0, axis=1)
        pts = pts[keep]
        if len(pts) < 3: continue
        s = "M%d %d" % tuple(pts[0]) + "".join("l%d %d" % tuple(b - a) for a, b in zip(pts[:-1], pts[1:])) + "z"
        d_parts.append(s); kept += 1
    return "".join(d_parts), kept

def patch(map_file, lakes_d):
    t = open(map_file, encoding="utf-8").read()
    if "data-lakes" in t: print("  %s: already has the lakes, skipped" % map_file); return
    m = re.search(r'(<g class=\\"um-back\\".*?<path )(d=\\")([^"\\]*)(\\")', t, re.S)
    if not m: sys.exit("  %s: couldn't find the um-back backdrop path (expected an <svg> string with <g class=\"um-back\">)" % map_file)
    new = t[:m.start()] + m.group(1) + 'data-lakes=\\"great-lakes\\" ' + m.group(2) + m.group(3) + lakes_d + m.group(4) + t[m.end():]
    open(map_file, "w", encoding="utf-8").write(new)
    print("  %s: added the Great Lakes (+%d characters)" % (map_file, len(lakes_d)))

if __name__ == "__main__":
    if len(sys.argv) < 3: sys.exit(__doc__)
    d, n = lake_path(sys.argv[1]); print("lake shapes (lakes + islands):", n, "| path length:", len(d))
    for f in sys.argv[2:]: patch(f, d)
