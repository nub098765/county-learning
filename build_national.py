#!/usr/bin/env python3
"""
build_national.py - ONE map of all the US counties (lower 48 + DC, with Alaska and Hawaii as insets).

STAGE 1 of the national-map project: builds the always-loaded national layer from the Census cartographic boundary file.
Needs only numpy (no geopandas / shapely / pyproj): it reads the shapefile and does the Albers projection itself.

  pip install numpy
  python3 build_national.py cb_2025_us_county_500k.zip --script script.js --manifest maps/manifest.js

  --script / --manifest   the game's own county lists, so each county gets the game's id and name (e.g. "washington-al").
                          Without them, ids fall back to "c<GEOID>".
  --out DIR               where to write (default ./national-out)
  --width N               viewBox width in units (default 48000; 1 unit is about 0.1 km, the Census file's own resolution)
  --lo-tol / --full-tol   simplification in units (default 10 and 0.8: about 1 km and 75 m)
  --ak-scale              Alaska inset size relative to the lower 48 (default 0.33)

Outputs (in --out):
  svg-usa.lo.js / svg-usa.js   the coarse and the full-detail map, in the same wrapper format as maps/svg-<state>.js
  usa-preview.html             open it in a browser: hover, zoom, drag, switch detail, click a state to make it "playable"
  usa-report.txt               id matching, sizes, anything that needs a look

How the shapes are simplified: every county outline is cut into pieces ("arcs") wherever 3 or more counties/coast meet,
and each piece shared by two counties is simplified ONCE, so neighbouring counties always keep exactly the same border
(no gaps or slivers between counties, even at coarse settings).
"""
import argparse, glob, html, json, os, re, struct, sys, unicodedata, zipfile
from jameson.restore_farmington import parts
import numpy as np

# ---------------------------------------------------------------- shapefile reader
def read_zip(zpath):
    z = zipfile.ZipFile(zpath); names = z.namelist()
    shp = next(n for n in names if n.endswith(".shp")); dbf = next(n for n in names if n.endswith(".dbf"))
    return read_shp(z.read(shp)), read_dbf(z.read(dbf))
def read_shp(b):
    shape_type = struct.unpack("<i", b[32:36])[0]; assert shape_type == 5, "expected polygon shapefile"
    pos, out = 100, []
    while pos < len(b):
        _, clen = struct.unpack(">ii", b[pos:pos+8]); pos += 8; rec = b[pos:pos+clen*2]; pos += clen*2
        t = struct.unpack("<i", rec[:4])[0]
        if t == 0: out.append([]); continue
        nparts, npts = struct.unpack("<ii", rec[36:44])
        parts = list(struct.unpack("<%di" % nparts, rec[44:44+4*nparts])) + [npts]
        pts = np.frombuffer(rec, dtype="<f8", count=npts*2, offset=44+4*nparts).reshape(npts, 2)
        out.append([pts[parts[i]:parts[i+1]].copy() for i in range(nparts)])   # list of rings (outer rings clockwise, holes counter-clockwise)
    return out
def read_dbf(b):
    n, hlen, rlen = struct.unpack("<xxxxIHH", b[:12]); fields, p = [], 32
    while b[p] != 0x0D:
        name = b[p:p+11].split(b"\0")[0].decode("ascii"); ln = b[p+16]; fields.append((name, ln)); p += 32
    rows = []
    for i in range(n):
        r = b[hlen + i*rlen: hlen + (i+1)*rlen]; o = 1; d = {}
        for name, ln in fields: d[name] = r[o:o+ln].decode("utf-8", "replace").strip(); o += ln
        rows.append(d)
    return rows

# ---------------------------------------------------------------- Albers equal-area projection (GRS80)
A_GRS80, F_GRS80 = 6378137.0, 1/298.257222101
E2 = 2*F_GRS80 - F_GRS80**2; E = E2**0.5
def _m(phi): s = np.sin(phi); return np.cos(phi)/np.sqrt(1 - E2*s*s)
def _q(phi):
    s = np.sin(phi); return (1 - E2)*(s/(1 - E2*s*s) - (1/(2*E))*np.log((1 - E*s)/(1 + E*s)))
class Albers:
    """Albers equal-area conic on GRS80 (what EPSG:5070 / 3338 / ESRI:102007 are). Returns metres."""
    def __init__(self, lat1, lat2, lat0, lon0):
        p1, p2, p0 = np.radians([lat1, lat2, lat0]); self.lon0 = lon0
        m1, m2, q0, q1, q2 = _m(p1), _m(p2), _q(p0), _q(p1), _q(p2)
        self.n = (m1*m1 - m2*m2)/(q2 - q1); self.C = m1*m1 + self.n*q1
        self.rho0 = A_GRS80*np.sqrt(self.C - self.n*q0)/self.n
    def __call__(self, lonlat):
        a = np.asarray(lonlat, float); dl = (a[:, 0] - self.lon0 + 180.0) % 360.0 - 180.0     # wraps the antimeridian (Aleutians)
        rho = A_GRS80*np.sqrt(self.C - self.n*_q(np.radians(a[:, 1])))/self.n; th = self.n*np.radians(dl)
        return np.column_stack([rho*np.sin(th), self.rho0 - rho*np.cos(th)])
CONUS = Albers(29.5, 45.5, 23.0, -96.0)     # EPSG:5070
ALASKA = Albers(55.0, 65.0, 50.0, -154.0)   # EPSG:3338
HAWAII = Albers(8.0, 18.0, 13.0, -157.0)    # ESRI:102007

# ---------------------------------------------------------------- topology-preserving simplification

def dp_keep(P, tol, force=()):
    """Douglas-Peucker: boolean mask of the points to keep (ends always kept)."""
    n = len(P); keep = np.zeros(n, bool); keep[0] = keep[-1] = True
    for f in force: keep[f] = True
    if n < 3: return keep
    stack = [(0, n - 1)] if not force else None
    if stack is None:
        marks = sorted({0, n - 1, *force}); stack = list(zip(marks[:-1], marks[1:]))
    while stack:
        i, j = stack.pop()
        if j - i < 2: continue
        a = P[i]; dx, dy = P[j] - a; seg = P[i + 1:j]; L2 = dx * dx + dy * dy
        d = np.hypot(seg[:, 0] - a[0], seg[:, 1] - a[1]) if L2 == 0 else np.abs(dx * (seg[:, 1] - a[1]) - dy * (seg[:, 0] - a[0])) / np.sqrt(L2)
        k = int(d.argmax())
        if d[k] > tol:
            m = i + 1 + k; keep[m] = True; stack.append((i, m)); stack.append((m, j))
    return keep

class Topology:
    """All rings of all counties, cut into arcs at junctions so a border shared by two counties is ONE arc."""
    def __init__(self, rings_ll, rings_xy_of_vertex_fn):
        # rings_ll: list of (N,2) lon/lat arrays (closed, first==last). Vertices at identical lon/lat are the same vertex.
        sizes = [len(r) for r in rings_ll]; allp = np.vstack(rings_ll)
        uniq, inv = np.unique(allp, axis=0, return_inverse=True); inv = inv.reshape(-1)
        self.uniq = uniq; self.nv = len(uniq)
        self.rings = []; pos = 0
        for s in sizes:
            ids = inv[pos:pos + s]; pos += s
            ids = ids[:-1] if ids[0] == ids[-1] else ids
            keep = np.ones(len(ids), bool); keep[1:] = ids[1:] != ids[:-1]            # drop repeated points
            ids = ids[keep]
            if len(ids) > 1 and ids[0] == ids[-1]: ids = ids[:-1]
            self.rings.append(ids)
        # distinct undirected edges -> vertex degree
        K = np.int64(self.nv + 1); keys = []
        for r in self.rings:
            if len(r) < 2: continue
            b = np.roll(r, -1).astype(np.int64); a = r.astype(np.int64); keys.append(np.minimum(a, b) * K + np.maximum(a, b))
        ek = np.unique(np.concatenate(keys)); u = ek // K; v = ek % K
        self.deg = np.bincount(u, minlength=self.nv) + np.bincount(v, minlength=self.nv)
        self.xy = rings_xy_of_vertex_fn(uniq)                                           # projected+laid out coordinates per vertex
        self._cut()

    def _cut(self):
        self.arcs = {}                 # canonical key -> vertex id array
        self.ring_arcs = []            # per ring: list of (key, reversed?) ; or ("loop", key, rot)
        for r in self.rings:
            L = len(r)
            if L < 3: self.ring_arcs.append([]); continue
            J = np.nonzero(self.deg[r] != 2)[0]
            pieces = []
            if len(J) == 0:
                s = int(np.argmin(r)); rr = np.roll(r, -s)                               # canonical start = lowest vertex id
                if L > 2 and rr[-1] < rr[1]: rr = np.concatenate([rr[:1], rr[1:][::-1]])   # canonical direction
                arc = np.concatenate([rr, rr[:1]]); pieces.append(self._store(arc))
            else:
                rr = np.concatenate([r, r[:1]]); J = list(J) + [J[0] + L]
                rr2 = np.concatenate([r, r])
                for a, b in zip(J[:-1], J[1:]): pieces.append(self._store(rr2[a:b + 1]))
            self.ring_arcs.append(pieces)

    def _store(self, arc):
        f = arc.astype(np.int32).tobytes(); b = arc[::-1].astype(np.int32).tobytes()
        if f <= b: key, rev = f, False
        else: key, rev = b, True
        if key not in self.arcs: self.arcs[key] = arc[::-1].copy() if rev else arc.copy()
        return (key, rev)

    def simplify(self, tol):
        """-> per ring: (M,2) float array of simplified points (open ring). Every shared arc is simplified exactly once."""
        simp = {}
        for key, ids in self.arcs.items():
            P = self.xy[ids]
            if len(ids) < 3: simp[key] = P; continue
            force = ()
            if ids[0] == ids[-1] and len(ids) > 3:                                      # closed loop: also keep the farthest point
                d = np.hypot(*(P - P[0]).T); force = (int(d.argmax()),)
            keep = dp_keep(P, tol, force); simp[key] = P[keep]
        self.simp = simp
        out = []
        for pieces in self.ring_arcs:
            if not pieces: out.append(None); continue
            parts = []
            for key, rev in pieces:
                A = simp[key]; A = A[::-1] if rev else A; parts.append(A[:-1])
            out.append(np.vstack(parts))
        return out

# ---------------------------------------------------------------- matching the game's county ids / names
def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = s.replace("st.", "saint").replace("ste.", "sainte")
    return re.sub(r"[^a-z0-9]+", "", s)
def slug(s): return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")

AK_CENSUS_AREAS = {"Aleutians West", "Bethel", "Chugach", "Copper River", "Dillingham", "Hoonah-Angoon", "Kusilvak", "Nome", "Prince of Wales-Hyder", "Southeast Fairbanks", "Yukon-Koyukuk"}
AK_CITY_BOROUGHS = {"Juneau", "Sitka", "Wrangell", "Yakutat"}
VA_TWIN = {"Richmond City", "Fairfax City", "Franklin City", "Roanoke City", "Bedford City"}
VA_CITIES = {"Alexandria", "Bristol", "Buena Vista", "Charlottesville", "Chesapeake", "Colonial Heights", "Covington", "Danville", "Emporia", "Falls Church", "Fredericksburg", "Galax", "Hampton", "Harrisonburg", "Hopewell", "Lexington", "Lynchburg", "Manassas", "Manassas Park", "Martinsville", "Newport News", "Norfolk", "Norton", "Petersburg", "Poquoson", "Portsmouth", "Radford", "Salem", "Staunton", "Suffolk", "Virginia Beach", "Waynesboro", "Williamsburg", "Winchester"}
def full_name(n, s):
    """The game's county name -> the Census NAMELSAD it should match (same rules as the game's tucFullName)."""
    if s == "louisiana": return n + " Parish"
    if s == "connecticut": return n + " Planning Region"
    if s == "alaska":
        if n in AK_CENSUS_AREAS: return n + " Census Area"
        if n in AK_CITY_BOROUGHS: return n + " City and Borough"
        if n in ("Anchorage", "Skagway"): return n + " Municipality"
        return n + " Borough"
    if s == "virginia":
        if n in VA_TWIN: return re.sub(r" City$", " city", n)
        if n in VA_CITIES: return n + " city"
        return n + " County"
    if s == "maryland": return "Baltimore city" if n == "Baltimore City" else n + " County"
    if s == "missouri": return re.sub(r" City$", " city", n) if n.endswith(" City") else n + " County"
    if s == "nevada": return n if n == "Carson City" else n + " County"
    if s == "district_of_columbia": return n
    return n + " County"

def load_game_counties(script_path, manifest_path):
    out = {}
    if script_path and os.path.exists(script_path):
        js = open(script_path, encoding="utf-8").read()
        for i, n, s in re.findall(r'\{ id: "([^"]+)", name: "([^"]+)", stateKey: "([^"]+)"', js): out.setdefault(s, []).append((i, n))
    if manifest_path and os.path.exists(manifest_path):
        t = open(manifest_path, encoding="utf-8").read()
        for e in json.loads(re.search(r"=\s*(\[.*\])\s*;?\s*$", t, re.S).group(1)):
            for i, n in e["counties"]: out.setdefault(e["key"], []).append((i, n))
    return out

# ---------------------------------------------------------------- output helpers
def ring_area(a): x, y = a[:, 0].astype(float), a[:, 1].astype(float); return 0.5 * abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))
def to_ints(a):
    a = np.rint(a).astype(np.int64); keep = np.ones(len(a), bool); keep[1:] = np.any(a[1:] != a[:-1], axis=1); return a[keep]
def path_of(a, close=True):
    d = np.diff(a, axis=0).ravel()
    return "M%d %d" % (a[0, 0], a[0, 1]) + ("l" + " ".join(map(str, d.tolist())) if len(d) else "") + ("z" if close else "")

def finish(ring_xy, owners, min_area):
    """-> {county index: [int rings]}; tiny rings dropped, but every county keeps its biggest ring."""
    per = {}
    for a, o in zip(ring_xy, owners):
        if a is None: continue
        a = to_ints(a)
        if len(a) >= 3: per.setdefault(o, []).append((ring_area(a), a))
    out = {}
    for o, lst in per.items():
        lst.sort(key=lambda t: -t[0]); out[o] = [lst[0][1]] + [a for ar, a in lst[1:] if ar >= min_area]
    return out

# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="One national county map (lower 48 + DC, AK/HI insets)")
    ap.add_argument("counties", nargs="?", help="cb_YYYY_us_county_500k.zip (found automatically if it is in this folder)")
    ap.add_argument("--script"); ap.add_argument("--manifest"); ap.add_argument("--out", default="national-out")
    ap.add_argument("--width", type=int, default=48000); ap.add_argument("--lo-tol", type=float, default=10.0); ap.add_argument("--full-tol", type=float, default=0.8)
    ap.add_argument("--lo-min-area", type=float, default=400.0); ap.add_argument("--full-min-area", type=float, default=3.0)
    ap.add_argument("--ak-scale", type=float, default=0.33); ap.add_argument("--hi-scale", type=float, default=1.0)
    a = ap.parse_args()
    zp = a.counties or (sorted(glob.glob("cb_*_us_county_500k.zip")) or [None])[-1]
    if not zp: sys.exit("Can't find cb_YYYY_us_county_500k.zip in this folder (or pass it as the first argument).")
    os.makedirs(a.out, exist_ok=True); report = []
    log = lambda *s: (print(*s), report.append(" ".join(str(x) for x in s)))
    geoms, rows = read_zip(zp); log("read", len(rows), "counties from", os.path.basename(zp))

    # --- which counties are in the national map
    TERR = {"60", "66", "69", "72", "78"}
    idx = [i for i, r in enumerate(rows) if r["STATEFP"] not in TERR]
    log("national map: %d counties (50 states + DC). Not included (they keep their own boxes): %d territory counties" % (len(idx), len(rows) - len(idx)))

    # --- ids and names the game uses
    game = load_game_counties(a.script, a.manifest); ids = {}; unmatched_cb = []
    if game:
        by_state = {}
        for s, lst in game.items():
            m = {}
            for gid, gname in lst: m[norm(full_name(gname, s))] = (gid, gname)
            by_state[s] = (m, {norm(n): (g, n) for g, n in lst})
        used = set()
        for i in idx:
            r = rows[i]; s = slug(r["STATE_NAME"]); m, plain = by_state.get(s, ({}, {}))
            hit = m.get(norm(r["NAMELSAD"])) or plain.get(norm(r["NAME"]))
            if hit and hit[0] not in used: ids[i] = hit; used.add(hit[0])
            else: unmatched_cb.append("%s: %s" % (r["STATE_NAME"], r["NAMELSAD"]))
        in_map = {slug(rows[i]["STATE_NAME"]) for i in idx}
        game_unused = [(s, g, n) for s, lst in game.items() if s in in_map for g, n in lst if g not in used]
        log("matched %d of %d counties to the game's ids" % (len(ids), len(idx)))
        if unmatched_cb: log("  Census counties with no game id (they get id 'c<GEOID>'):", "; ".join(unmatched_cb))
        if game_unused: log("  game counties with no Census shape:", "; ".join("%s: %s" % (s, n) for s, g, n in game_unused))
    for i in idx: ids.setdefault(i, ("c" + rows[i]["GEOID"], rows[i]["NAME"]))

    # --- regions: lower 48 + DC, Alaska, Hawaii (main islands only)
    def collect(fips_ok, ring_ok=None):
        rs, ow = [], []
        for i in idx:
            if rows[i]["STATEFP"] in fips_ok:
                for r in geoms[i]:
                    if ring_ok is None or ring_ok(r): rs.append(r); ow.append(i)
        return rs, ow
    lower_rs, lower_ow = collect(lambda f: False) if False else ([], [])
    lower_set = {rows[i]["STATEFP"] for i in idx} - {"02", "15"}
    lower_rs, lower_ow = collect(lower_set)
    ak_rs, ak_ow = collect({"02"})
    hi_rs, hi_ow = collect({"15"}, lambda r: r[:, 0].mean() > -161.0)
    far_hi = sum(1 for i in idx if rows[i]["STATEFP"] == "15" for r in geoms[i]) - len(hi_rs)
    log("Hawaii: dropped %d far-northwest island rings (the 2,000 km chain past Kauai), same as every standard US map" % far_hi)

    km = lambda P, ll, s: P(ll) / 1000.0 * s
    lo_km = km(CONUS, np.vstack(lower_rs), 1.0); lminx, lminy = lo_km.min(0); lmaxx, lmaxy = lo_km.max(0)
    pad = 25.0; X0 = lminx - pad; YTOP = lmaxy + pad; wkm = (lmaxx - lminx) + 2 * pad; U = a.width / wkm
    H = int(np.ceil(((lmaxy - lminy) + 2 * pad) * U)); log("canvas: viewBox 0 0 %d %d  (%.3f km per unit)" % (a.width, H, 1 / U))
    ak_km = km(ALASKA, np.vstack(ak_rs), a.ak_scale); hi_km = km(HAWAII, np.vstack(hi_rs), a.hi_scale)
    bottom = lminy - pad + 15
    ak_off = np.array([X0 + 15 - ak_km[:, 0].min(), bottom - ak_km[:, 1].min()])
    ak_right = ak_km[:, 0].max() + ak_off[0]
    hi_off = np.array([ak_right + 60 - hi_km[:, 0].min(), bottom - hi_km[:, 1].min()])
    # check the insets don't touch the lower 48
    for nm, pts, off in (("Alaska", ak_km, ak_off), ("Hawaii", hi_km, hi_off)):
        q = pts + off; bx0, by0, bx1, by1 = q[:, 0].min() - 25, q[:, 1].min() - 25, q[:, 0].max() + 25, q[:, 1].max() + 25
        near = ((lo_km[:, 0] > bx0) & (lo_km[:, 0] < bx1) & (lo_km[:, 1] > by0) & (lo_km[:, 1] < by1)).sum()
        log("%s inset: %.0f x %.0f km on the map%s" % (nm, np.ptp(q[:, 0]), np.ptp(q[:, 1]), "   <-- WARNING: %d lower-48 points within 25 km, move or shrink it" % near if near else ", clear of the lower 48"))
    def layout(P, s, off):
        return lambda ll: np.column_stack([((P(ll) / 1000.0 * s + off)[:, 0] - X0) * U, (YTOP - (P(ll) / 1000.0 * s + off)[:, 1]) * U])
    regions = [("lower48", lower_rs, lower_ow, layout(CONUS, 1.0, np.zeros(2))),
               ("alaska", ak_rs, ak_ow, layout(ALASKA, a.ak_scale, ak_off)),
               ("hawaii", hi_rs, hi_ow, layout(HAWAII, a.hi_scale, hi_off))]
    topos = []
    for nm, rs, ow, fn in regions:
        T = Topology(rs, fn); T.owners = ow; topos.append(T)
        log("%-8s %6d rings, %7d vertices -> %6d unique, %5d arcs" % (nm, len(rs), sum(len(r) for r in rs), T.nv, len(T.arcs)))

    # --- build both detail levels
    order = sorted(idx, key=lambda i: (rows[i]["STATE_NAME"], rows[i]["NAME"]))
    def build(tol, min_area):
        per = {}; border = []
        for T in topos:
            xy = T.simplify(tol); per.update(finish(xy, T.owners, min_area))
            st = {}
            for ri, pieces in enumerate(T.ring_arcs):
                for key, rev in pieces: st.setdefault(key, set()).add(rows[T.owners[ri]]["STATEFP"])
            for key, s in st.items():
                if len(s) > 1:
                    arc = to_ints(T.simp[key])
                    if len(arc) >= 2: border.append(path_of(arc, close=False))
        return per, "".join(border)
    def svg_text(per, border, name):
        parts = ['<svg id="%s" class="state-map" viewBox="0 0 %d %d" data-unit-scale="%g" width="100%%" xmlns="http://www.w3.org/2000/svg" aria-label="Map of the United States">' % (name, a.width, H, a.width / 800)]
        for i in order:
            if i not in per: continue
            gid, gname = ids[i]; nm = html.escape(gname, quote=True)
            parts.append('<path id="%s" class="county" fill-rule="evenodd" data-state="%s" data-name="%s" tabindex="0" role="button" aria-label="%s" d="%s" />' % (gid, slug(rows[i]["STATE_NAME"]), nm, nm, "".join(path_of(r) for r in per[i])))
        parts.append('<path class="state-borders" fill="none" pointer-events="none" d="%s" />' % border); parts.append("</svg>")
        return "\n".join(parts)
    results = {}
    for label, tol, ma, fname in (("lo", a.lo_tol, a.lo_min_area, "svg-usa.lo"), ("full", a.full_tol, a.full_min_area, "svg-usa")):
        per, border = build(tol, ma)
        missing = [rows[i]["NAMELSAD"] + ", " + rows[i]["STATE_NAME"] for i in idx if i not in per]
        svg = svg_text(per, border, "svg-usa"); results[label] = svg
        with open(os.path.join(a.out, fname + ".js"), "w", encoding="utf-8") as f:
            f.write('(window.__stateMaps = window.__stateMaps || {})[%s] = %s;\n' % (json.dumps(fname), json.dumps(svg)))
        nv = sum(len(r) for rl in per.values() for r in rl)
        log("%-4s tol %-5g -> %7d vertices, %d counties, %d rings, file %.2f MB raw%s" % (label, tol, nv, len(per), sum(len(v) for v in per.values()), len(svg) / 1e6, "  MISSING: " + "; ".join(missing) if missing else ""))
    open(os.path.join(a.out, "usa-preview.html"), "w", encoding="utf-8").write(PREVIEW)
    open(os.path.join(a.out, "usa-report.txt"), "w", encoding="utf-8").write("\n".join(report) + "\n")
    log("wrote", a.out + "/  (open usa-preview.html in a browser)")

PREVIEW = r"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>National county map: preview</title>
<style>
:root{--bg:#fdeca6;--fg:#1c1c1a;--land:#e8e4d9;--stroke:#6b6b5f;--sb:#2a2a26;--hl:#7fa9e6}
@media (prefers-color-scheme:dark){:root{--bg:#1a1a18;--fg:#fdeca6;--land:#3a3a34;--stroke:#6b6b5f;--sb:#b9b49e;--hl:#4f6785}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.4 Georgia,serif;height:100vh;display:flex;flex-direction:column}
#bar{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:8px 12px}#bar button{font:inherit;padding:4px 10px;cursor:pointer}
#info{margin-left:auto;font-weight:700}#wrap{flex:1;min-height:0;position:relative}#wrap svg{width:100%;height:100%;display:block;cursor:grab}
.county{fill:var(--land);stroke:var(--stroke);stroke-width:.5px;vector-effect:non-scaling-stroke}.county:hover{fill:var(--hl)}
.state-borders{stroke:var(--sb);stroke-width:1.3px;vector-effect:non-scaling-stroke;stroke-linejoin:round}
.has-sel .county{fill-opacity:.28;stroke-opacity:.5}.has-sel .county.sel{fill-opacity:1;stroke-opacity:1}
</style>
<div id="bar"><b>National map preview</b><button id="dt">Detail: coarse (click for full)</button><span>wheel = zoom, drag = pan, click a county = toggle its state as "playable"</span><span id="info">&nbsp;</span></div>
<div id="wrap"></div>
<script src="svg-usa.lo.js"></script><script src="svg-usa.js"></script>
<script>
const wrap=document.getElementById("wrap"),info=document.getElementById("info");wrap.innerHTML=window.__stateMaps["svg-usa.lo"];
const svg=wrap.querySelector("svg");svg.removeAttribute("width");const vb0=svg.getAttribute("viewBox").split(" ").map(Number);let vb=vb0.slice();
const setvb=()=>svg.setAttribute("viewBox",vb.join(" "));
// detail swap: same idea as the game's upgradeToFullDetail (swap each path's d by id; ids, classes and state stay put)
const full=document.createElement("div");full.innerHTML=window.__stateMaps["svg-usa"];let isFull=false;
document.getElementById("dt").onclick=function(){isFull=!isFull;const src=isFull?full:null;
 if(isFull){full.querySelectorAll("path.county").forEach(p=>{const t=svg.getElementById(p.id);if(t)t.setAttribute("d",p.getAttribute("d"))});svg.querySelector(".state-borders").setAttribute("d",full.querySelector(".state-borders").getAttribute("d"))}
 else{const lo=document.createElement("div");lo.innerHTML=window.__stateMaps["svg-usa.lo"];lo.querySelectorAll("path.county").forEach(p=>{const t=svg.getElementById(p.id);if(t)t.setAttribute("d",p.getAttribute("d"))});svg.querySelector(".state-borders").setAttribute("d",lo.querySelector(".state-borders").getAttribute("d"))}
 this.textContent="Detail: "+(isFull?"full (click for coarse)":"coarse (click for full)")};
const pretty=s=>s.replace(/_/g," ").replace(/\b\w/g,c=>c.toUpperCase());
svg.addEventListener("mouseover",e=>{const p=e.target.closest(".county");info.textContent=p?p.dataset.name+", "+pretty(p.dataset.state):"\u00a0"});
const sel=new Set();svg.addEventListener("click",e=>{if(moved)return;const p=e.target.closest(".county");if(!p)return;const s=p.dataset.state;sel.has(s)?sel.delete(s):sel.add(s);
 svg.classList.toggle("has-sel",sel.size>0);svg.querySelectorAll(".county").forEach(c=>c.classList.toggle("sel",sel.has(c.dataset.state)))});
let drag=null,moved=false;
svg.addEventListener("pointerdown",e=>{drag={x:e.clientX,y:e.clientY,vx:vb[0],vy:vb[1]};moved=false});
window.addEventListener("pointermove",e=>{if(!drag)return;const r=svg.getBoundingClientRect(),k=vb[2]/r.width;if(Math.hypot(e.clientX-drag.x,e.clientY-drag.y)>4)moved=true;vb[0]=drag.vx-(e.clientX-drag.x)*k;vb[1]=drag.vy-(e.clientY-drag.y)*k;setvb()});
window.addEventListener("pointerup",()=>{drag=null;setTimeout(()=>moved=false,0)});
svg.addEventListener("wheel",e=>{e.preventDefault();const r=svg.getBoundingClientRect(),f=Math.exp(e.deltaY*0.0015),px=(e.clientX-r.left)/r.width,py=(e.clientY-r.top)/r.height;
 const nw=Math.min(vb0[2],vb[2]*f),nh=nw*vb[3]/vb[2];vb[0]+=(vb[2]-nw)*px;vb[1]+=(vb[3]-nh)*py;vb[2]=nw;vb[3]=nh;setvb()},{passive:false});
</script>
"""

if __name__ == "__main__":
    main()
