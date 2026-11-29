#!/usr/bin/env python3
"""
add_lakes_to_national.py - puts the big lakes into the COARSE national layers (svg-usa.lo.js and svg-usa.js).

Why: the national layers come from the Census cartographic boundary file, which only cuts out the ocean and the Great Lakes.
Every other lake (Great Salt Lake, Lake Okeechobee, Tahoe, Pontchartrain ...) is filled in as land inside its counties. Your
state maps DO have those lakes, and they reach the national map through detail/<state>.js, but only once you zoom in far
enough for the detail to load. This copies them into the coarse layers so they show at the whole-US view too.

How: for every county, the script compares the coarse shape with the detail shape (both are in the same national units).
Where the detail has lost real area (default: at least 20 square km, i.e. a big lake or bay), the coarse shape is replaced
by the detail outline, simplified to that layer's tolerance. That handles both kinds of lake:
  - a lake inside one county is a HOLE in the detail shape,
  - a lake that touches county lines (Okeechobee, Great Salt Lake) is a NOTCH in each county around it.
Counties that did not lose area are left exactly as they are.

It also adds fill-rule="evenodd" to every county path, which the detail shapes need for their holes and islands.

  pip install numpy
  python3 add_lakes_to_national.py --detail maps/detail --lo maps/svg-usa.lo.js --full maps/svg-usa.js --out lakes-out

Then copy lakes-out/svg-usa.lo.js and lakes-out/svg-usa.js over the ones in maps/ and bump MAP_VERSION (script.js and counties.html).
The originals are never touched. Read lakes-report.txt first: it lists every county that was replaced and by how much.

Tuning:
  --min-km2 20      how much area a county must lose before its coarse shape is replaced (raise it if too many counties change)
  --lo-tol 10 --full-tol 0.8   simplification in map units (about 1 km and 75 m), same as build_national.py
  --lo-min-area 400 --full-min-area 3   smallest ring kept (map units squared; every county keeps its biggest ring)
Re-run it after every rebuild of the national files or the detail files (it starts from whatever is in --lo and --full).
"""
import argparse, glob, json, os, re, sys
import numpy as np

NUM = re.compile(r"-?\d+\.?\d*(?:e-?\d+)?")
CANVAS_KM = 4664.314      # width of the national canvas in km (lower 48 + 25 km padding each side, cb_2025); km/unit = this / viewBox width


# ---------------------------------------------------------------- paths
def parse_d(d):
    """'M x y l dx dy ... z M ...' (also h v H V L m) -> list of (N,2) float arrays (open rings)."""
    rings = []; cur = None; x = y = 0.0
    for cmd, args in re.findall(r"([MmLlHhVvZz])([^MmLlHhVvZz]*)", d):
        v = [float(n) for n in NUM.findall(args)]
        if cmd in "Zz":
            if cur is not None and len(cur) > 2: rings.append(np.array(cur))
            cur = None; continue
        if cmd in "Mm":
            if cur is not None and len(cur) > 2: rings.append(np.array(cur))
            x, y = (v[0], v[1]) if cmd == "M" else (x + v[0], y + v[1]); cur = [(x, y)]; v = v[2:]; cmd = "L" if cmd == "M" else "l"
        if cur is None: cur = [(x, y)]
        if not v: continue
        if cmd == "l":
            c = np.cumsum(np.array(v).reshape(-1, 2), axis=0) + (x, y); cur += map(tuple, c); x, y = c[-1]
        elif cmd == "L":
            c = np.array(v).reshape(-1, 2); cur += map(tuple, c); x, y = c[-1]
        elif cmd in "hH":
            for dx in v: x = x + dx if cmd == "h" else dx; cur.append((x, y))
        elif cmd in "vV":
            for dy in v: y = y + dy if cmd == "v" else dy; cur.append((x, y))
    if cur is not None and len(cur) > 2: rings.append(np.array(cur))
    return rings

def ring_area(a): return 0.5 * abs(float(np.dot(a[:, 0], np.roll(a[:, 1], -1)) - np.dot(a[:, 1], np.roll(a[:, 0], -1))))

def pip(px, py, r):
    """1 if the point is inside the ring (crossing-number test)."""
    x, y = r[:, 0], r[:, 1]; x2, y2 = np.roll(x, -1), np.roll(y, -1)
    c = (y > py) != (y2 > py)
    with np.errstate(divide="ignore", invalid="ignore"):
        xi = (x2 - x) * (py - y) / (y2 - y) + x
    return int(np.count_nonzero(c & (px < xi))) & 1

def evenodd_area(rings, small=20.0):
    """Area of a path drawn with fill-rule evenodd (outer rings add, holes subtract, islands in holes add ...). Rings under `small` are ignored."""
    items = [(ring_area(r), r) for r in rings]; items = sorted([t for t in items if t[0] >= small], key=lambda t: -t[0])
    if not items: return 0.0
    bb = np.array([[r[:, 0].min(), r[:, 0].max(), r[:, 1].min(), r[:, 1].max()] for _, r in items]); tot = 0.0
    for i, (a, r) in enumerate(items):
        p = (r[0] + r[1]) / 2.0; depth = 0
        if i:
            cand = np.nonzero((bb[:i, 0] <= p[0]) & (bb[:i, 1] >= p[0]) & (bb[:i, 2] <= p[1]) & (bb[:i, 3] >= p[1]))[0]
            depth = sum(pip(p[0], p[1], items[j][1]) for j in cand)
        tot += a if depth % 2 == 0 else -a
    return tot

def dp(P, tol):
    n = len(P); keep = np.zeros(n, bool); keep[0] = keep[-1] = True; stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2: continue
        a = P[i]; dx, dy = P[j] - a; seg = P[i + 1:j]; L2 = dx * dx + dy * dy
        d = np.hypot(seg[:, 0] - a[0], seg[:, 1] - a[1]) if L2 == 0 else np.abs(dx * (seg[:, 1] - a[1]) - dy * (seg[:, 0] - a[0])) / np.sqrt(L2)
        k = int(d.argmax())
        if d[k] > tol: m = i + 1 + k; keep[m] = True; stack += [(i, m), (m, j)]
    return P[keep]

def simplify_ring(P, tol):
    if len(P) <= 5: return P
    m = int(np.argmax(np.hypot(*(P - P[0]).T)))
    return np.vstack([dp(P[:m + 1], tol)[:-1], dp(np.vstack([P[m:], P[:1]]), tol)[:-1]])

def path_of(a):
    a = np.rint(a).astype(np.int64); keep = np.ones(len(a), bool); keep[1:] = np.any(a[1:] != a[:-1], axis=1); a = a[keep]
    if len(a) < 3: return ""
    d = np.diff(a, axis=0).ravel().tolist()
    return "M%d %d" % (a[0, 0], a[0, 1]) + "l" + " ".join(map(str, d)) + "z"

def simplified_d(rings, tol, min_area):
    rs = sorted(rings, key=lambda r: -ring_area(r)); out = []
    for k, r in enumerate(rs):
        if k and ring_area(r) < min_area: continue
        s = path_of(simplify_ring(r, tol))
        if s: out.append(s)
    return "".join(out)


# ---------------------------------------------------------------- files
WRAP = re.compile(r'\]\s*=\s*("(?:[^"\\]|\\.)*")\s*;?\s*$', re.S)
PATH_TAG = re.compile(r'<path\b[^>]*?class="county"[^>]*?/>')

def read_map(path):
    t = open(path, encoding="utf-8").read(); m = WRAP.search(t)
    if not m: sys.exit("%s: not a map file (expected (window.__stateMaps = ...)[name] = \"<svg ...>\";)" % path)
    return t, m, json.loads(m.group(1))

def county_paths(svg):
    out = {}
    for tag in PATH_TAG.findall(svg):
        i = re.search(r'\sid="([^"]+)"', tag); d = re.search(r'\sd="([^"]*)"', tag)
        if i and d: out[i.group(1)] = d.group(1)
    return out

def rewrite(svg, replace):
    """Add fill-rule=evenodd to every county path, and swap in the new d for the ids in `replace`."""
    def cb(m):
        tag = m.group(0); i = re.search(r'\sid="([^"]+)"', tag)
        if i and i.group(1) in replace:
            tag = re.sub(r'(\sd=")[^"]*(")', lambda mm: mm.group(1) + replace[i.group(1)] + mm.group(2), tag, count=1)
        if "fill-rule=" not in tag: tag = tag.replace(' d="', ' fill-rule="evenodd" d="', 1)
        return tag
    return PATH_TAG.sub(cb, svg)

def read_detail(path):
    t = open(path, encoding="utf-8").read(); m = re.search(r"\]\s*=\s*(\{.*\})\s*;?\s*$", t, re.S)
    return json.loads(m.group(1)) if m else {}


def main():
    ap = argparse.ArgumentParser(description="Put the big lakes into the coarse national layers")
    ap.add_argument("--detail", default="maps/detail"); ap.add_argument("--lo", default="maps/svg-usa.lo.js"); ap.add_argument("--full", default="maps/svg-usa.js")
    ap.add_argument("--out", default="lakes-out"); ap.add_argument("--min-km2", type=float, default=20.0)
    ap.add_argument("--lo-tol", type=float, default=10.0); ap.add_argument("--full-tol", type=float, default=0.8)
    ap.add_argument("--lo-min-area", type=float, default=400.0); ap.add_argument("--full-min-area", type=float, default=3.0)
    ap.add_argument("--canvas-km", type=float, default=CANVAS_KM)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True); report = []
    log = lambda *s: (print(*s), report.append(" ".join(str(x) for x in s)))
    files = sorted(f for f in glob.glob(os.path.join(a.detail, "*.js")) if os.path.basename(f) != "index.js")
    if not files: sys.exit("No detail/*.js files found in %s" % a.detail)
    t_lo, m_lo, svg_lo = read_map(a.lo); t_fu, m_fu, svg_fu = read_map(a.full)
    vb = [float(v) for v in re.search(r'viewBox="([^"]+)"', svg_fu).group(1).split()]
    km = a.canvas_km / vb[2]; k2 = km * km
    log("national map viewBox width %g -> %.5f km per unit; replacing counties that lose >= %g km2 in the detail" % (vb[2], km, a.min_km2))
    coarse = county_paths(svg_fu); small = 20.0
    found = {}; checked = 0
    for f in files:
        det = read_detail(f)
        for cid, d in det.items():
            if cid not in coarse: continue
            B = parse_d(d); A = parse_d(coarse[cid])
            if not A or not B: continue
            checked += 1
            deficit = (evenodd_area(A, small) - evenodd_area(B, small)) * k2
            if deficit >= a.min_km2: found[cid] = (deficit, B, os.path.basename(f)[:-3])
    log("compared %d counties from %d detail files; %d lose at least %g km2 (that is where the lakes are)" % (checked, len(files), len(found), a.min_km2))
    for cid, (df, B, st) in sorted(found.items(), key=lambda kv: -kv[1][0])[:80]:
        log("   %-28s %-16s %8.0f km2 of water" % (cid, st, df))
    if len(found) > 80: log("   ... and %d more" % (len(found) - 80))
    if len(found) > 300: log("   NOTE: that is a lot of counties. If many are coastal, raise --min-km2 so only the big lakes qualify.")
    for name, t, m, svg, tol, ma in (("svg-usa.lo.js", t_lo, m_lo, svg_lo, a.lo_tol, a.lo_min_area), ("svg-usa.js", t_fu, m_fu, svg_fu, a.full_tol, a.full_min_area)):
        rep = {cid: simplified_d(B, tol, ma) for cid, (df, B, st) in found.items()}
        new_svg = rewrite(svg, rep)
        out = t[:m.start(1)] + json.dumps(new_svg) + t[m.end(1):]
        open(os.path.join(a.out, name), "w", encoding="utf-8").write(out)
        log("%-14s %.2f MB -> %.2f MB  (%d county shapes replaced, fill-rule=evenodd added to every county)" % (name, len(t) / 1e6, len(out) / 1e6, len(rep)))
    open(os.path.join(a.out, "lakes-report.txt"), "w", encoding="utf-8").write("\n".join(report) + "\n")
    log("wrote %s/  (originals untouched). Check lakes-report.txt, copy the two .js files into maps/, bump MAP_VERSION." % a.out)

if __name__ == "__main__":
    main()
