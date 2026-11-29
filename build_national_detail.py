#!/usr/bin/env python3
"""
build_national_detail.py - STAGE 2 of the national-map project: finest detail, taken from YOUR existing state maps.

For every state map in your maps/ folder (svg-<state>.js, plus map-delaware.js) it
  1. finds the state's projection (the local Albers that build_maps_hires.py used; Alaska/Hawaii use their fixed ones),
     and fits the state map's exact scale and offset against the Census county shapes,
  2. converts every vertex of every ring back to longitude/latitude,
  3. places it in the SAME national frame that build_national.py draws (same canvas, same Alaska/Hawaii insets),
  4. writes one detail file per state: { county id : path d } in national coordinates (1 decimal = about 10 m).

Water is not a separate layer in your state maps: lakes, bays and islands are extra rings inside each county's path.
They are carried over as they are (ring direction is kept, so paths must be drawn with fill-rule="evenodd").

  pip install numpy
  python3 build_national_detail.py maps --county-zip cb_2025_us_county_500k.zip --script script.js --manifest maps/manifest.js

Needs build_national.py in the same folder (it reuses its shapefile reader, Albers class and id matching).
Run it with the same --width / --ak-scale / --hi-scale you gave build_national.py (defaults are the same).

Outputs (in --out, default national-out):
  detail/<state>.js         (window.__nationalDetail = window.__nationalDetail || {})["<state>"] = { "<county id>": "<d>", ... }
  detail/index.js           window.__nationalDetailIndex = { "<state>": {file, bytes, counties}, ... }
  detail-report.txt         per state: projection fit error (metres), rings and holes before/after, anything dropped, ids not matched
A state whose fit error is too large is NOT written (it is listed in the report), so a bad file never ends up on the map.
"""
import argparse, glob, json, os, re, sys
import numpy as np
import build_national as bn

# ---------------------------------------------------------------- Albers inverse (GRS80), matches bn.Albers
def albers_inverse(A, xy):
    xy = np.asarray(xy, float)
    x, y = xy[:, 0], xy[:, 1]
    dy = A.rho0 - y
    rho = np.sqrt(x * x + dy * dy)
    theta = np.arctan2(x, dy)
    lon = A.lon0 + np.degrees(theta / A.n)
    q = (A.C - (rho * A.n / bn.A_GRS80) ** 2) / A.n
    qp = (1 - bn.E2) * (1 / (1 - bn.E2) - (1 / (2 * bn.E)) * np.log((1 - bn.E) / (1 + bn.E)))
    phi = np.arcsin(np.clip(q / 2, -1, 1))
    for _ in range(8):
        s = np.sin(phi)
        phi = phi + (1 - bn.E2 * s * s) ** 2 / (2 * np.cos(phi)) * (
            q / (1 - bn.E2) - s / (1 - bn.E2 * s * s) + (1 / (2 * bn.E)) * np.log((1 - bn.E * s) / (1 + bn.E * s)))
    lat = np.degrees(phi)
    return np.column_stack([(lon + 180.0) % 360.0 - 180.0, lat])

def local_albers(bounds):
    """Same recipe as build_maps_hires.local_crs (including its 4-decimal rounding)."""
    minx, miny, maxx, maxy = bounds
    lat1 = round(miny + (maxy - miny) / 6, 4); lat2 = round(maxy - (maxy - miny) / 6, 4)
    return bn.Albers(lat1, lat2, round((miny + maxy) / 2, 4), round((minx + maxx) / 2, 4))

# ---------------------------------------------------------------- reading a state map file
NUM = re.compile(r"-?\d+\.?\d*(?:e-?\d+)?")
def parse_state_file(path):
    t = open(path, encoding="utf-8").read()
    key = re.search(r'\[\s*"([^"]+)"\s*\]\s*=', t)
    m = re.search(r'\]\s*=\s*("(?:[^"\\]|\\.)*")\s*;?\s*$', t, re.S)
    if not m: raise ValueError("not a state map wrapper")
    svg = json.loads(m.group(1))
    vb = [float(v) for v in re.search(r'viewBox="([^"]+)"', svg).group(1).split()]
    out = []
    for p in re.findall(r"<path ([^>]*?)/>", svg, re.S):
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', p))
        if "d" in a and a.get("id"): out.append((a["id"], parse_d(a["d"]), a))
    return (key.group(1) if key else os.path.basename(path)), vb, out

def parse_d(d):
    """'M x y l dx dy ... z M ...' (also h v H V L m) -> list of (N,2) absolute float arrays (closed rings, open form)."""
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

# ---------------------------------------------------------------- national layout (same numbers as build_national.py)
def make_layout(rows, geoms, idx, width, ak_scale, hi_scale):
    def collect(fips_ok, ring_ok=None):
        return [r for i in idx if rows[i]["STATEFP"] in fips_ok for r in geoms[i] if ring_ok is None or ring_ok(r)]
    lower_set = {rows[i]["STATEFP"] for i in idx} - {"02", "15"}
    lower_rs, ak_rs, hi_rs = collect(lower_set), collect({"02"}), collect({"15"}, lambda r: r[:, 0].mean() > -161.0)
    km = lambda P, ll, s: P(ll) / 1000.0 * s
    lo_km = km(bn.CONUS, np.vstack(lower_rs), 1.0); lminx, lminy = lo_km.min(0); lmaxx, lmaxy = lo_km.max(0)
    pad = 25.0; X0 = lminx - pad; YTOP = lmaxy + pad; wkm = (lmaxx - lminx) + 2 * pad; U = width / wkm
    H = int(np.ceil(((lmaxy - lminy) + 2 * pad) * U))
    ak_km = km(bn.ALASKA, np.vstack(ak_rs), ak_scale); hi_km = km(bn.HAWAII, np.vstack(hi_rs), hi_scale)
    bottom = lminy - pad + 15
    ak_off = np.array([X0 + 15 - ak_km[:, 0].min(), bottom - ak_km[:, 1].min()])
    ak_right = ak_km[:, 0].max() + ak_off[0]
    hi_off = np.array([ak_right + 60 - hi_km[:, 0].min(), bottom - hi_km[:, 1].min()])
    reg = {"lower48": (bn.CONUS, 1.0, np.zeros(2)), "alaska": (bn.ALASKA, ak_scale, ak_off), "hawaii": (bn.HAWAII, hi_scale, hi_off)}
    def place(ll, fips):
        P, s, off = reg["alaska" if fips == "02" else "hawaii" if fips == "15" else "lower48"]
        q = P(ll) / 1000.0 * s + off
        return np.column_stack([(q[:, 0] - X0) * U, (YTOP - q[:, 1]) * U])
    return place, H, U

# ---------------------------------------------------------------- fitting a state map to the Census shapes
def bbox_rows(P):
    return P[:, 0].min(), P[:, 0].max(), P[:, 1].min(), P[:, 1].max()

def fit_scale_offset(cb_bb, sv_bb):
    """u = k*X + b1 ; v = -k*Y + b2  (SVG y is flipped). Robust (trimmed) least squares over all county bbox edges.
    cb_bb / sv_bb: (n,4) arrays [xmin,xmax,ymin,ymax] in projected metres / in map units. Returns k, b1, b2, residuals (metres)."""
    X = np.concatenate([cb_bb[:, 0], cb_bb[:, 1]]); U_ = np.concatenate([sv_bb[:, 0], sv_bb[:, 1]])
    Y = np.concatenate([cb_bb[:, 3], cb_bb[:, 2]]); V = np.concatenate([sv_bb[:, 2], sv_bb[:, 3]])   # ymax <-> vmin
    k0 = (np.ptp(U_)) / max(np.ptp(X), 1.0)
    keep = np.ones(len(X) * 2, bool)
    A = np.zeros((len(X) * 2, 3)); A[:len(X), 0] = X; A[:len(X), 1] = 1; A[len(X):, 0] = -Y; A[len(X):, 2] = 1
    b = np.concatenate([U_, V]); sol = np.array([k0, 0.0, 0.0])
    # start from a median offset so the first pass is not thrown by outliers
    sol[1] = np.median(U_ - k0 * X); sol[2] = np.median(V + k0 * Y)
    for _ in range(8):
        r = A @ sol - b
        mad = max(np.median(np.abs(r[keep] - np.median(r[keep]))) * 1.4826, 0.05)
        keep = np.abs(r - np.median(r[keep])) < 3.5 * mad
        sol = np.linalg.lstsq(A[keep], b[keep], rcond=None)[0]
    r = (A @ sol - b) / sol[0]
    return sol[0], sol[1], sol[2], r, keep

def refine_crs(bounds, cb_pts, sv_bb, k_scale_hint, steps=(0.5, 0.25, 0.1, 0.05, 0.02, 0.01)):
    """Pattern search around the bounds-derived projection (the cb bounds differ a little from the TIGER bounds the maps were built
    from). cb_pts: list of (n,2) lon/lat arrays per county. Returns (Albers, fit tuple). Objective: median abs bbox error."""
    def evaluate(bnds):
        A = local_albers(bnds)
        cb_bb = np.array([bbox_rows(A(p)) for p in cb_pts])
        k, b1, b2, r, keep = fit_scale_offset(cb_bb, sv_bb)
        return float(np.median(np.abs(r[keep]))) if keep.any() else 1e18, (A, k, b1, b2, r, keep)
    best = list(bounds); score, fit = evaluate(best)
    for st in steps:
        improved = True; guard = 0
        while improved and guard < 20:
            improved = False; guard += 1
            for j in range(4):
                for sgn in (-1, 1):
                    trial = list(best); trial[j] += sgn * st
                    s2, f2 = evaluate(trial)
                    if s2 < score - 1e-9: best, score, fit, improved = trial, s2, f2, True
    return fit, best, score

# ---------------------------------------------------------------- number formatting: 1 decimal, no trailing .0
def fmt(i):
    s = "-" if i < 0 else ""; a = abs(int(i)); return s + str(a // 10) + ("." + str(a % 10) if a % 10 else "")

def path_tenths(T):
    """T: (n,2) int array in tenths of a unit -> 'M x y l dx dy ... z'"""
    d = np.diff(T, axis=0).ravel().tolist()
    return "M%s %s" % (fmt(T[0, 0]), fmt(T[0, 1])) + "l" + " ".join(fmt(v) for v in d) + "z"

def ring_area_signed(a): return 0.5 * (np.dot(a[:, 0], np.roll(a[:, 1], -1)) - np.dot(a[:, 1], np.roll(a[:, 0], -1)))

# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Re-place every state's detailed map into the national frame")
    ap.add_argument("maps", help="folder with svg-<state>.js (and map-delaware.js)")
    ap.add_argument("--county-zip"); ap.add_argument("--script"); ap.add_argument("--manifest"); ap.add_argument("--out", default="national-out")
    ap.add_argument("--width", type=int, default=48000); ap.add_argument("--ak-scale", type=float, default=0.33); ap.add_argument("--hi-scale", type=float, default=1.0)
    ap.add_argument("--max-err-m", type=float, default=120.0, help="largest median county-edge error (metres) a state may have before it is refused (default 120)")
    ap.add_argument("--min-area", type=float, default=0.02, help="drop rings smaller than this many national units^2 (default 0.02, about 200 m2); every county keeps its biggest ring")
    ap.add_argument("--only", help="comma list of state names/slugs to build (default all found)")
    a = ap.parse_args()
    zp = a.county_zip or (sorted(glob.glob("cb_*_us_county_500k.zip")) or [None])[-1]
    if not zp: sys.exit("Can't find cb_YYYY_us_county_500k.zip (pass --county-zip).")
    os.makedirs(os.path.join(a.out, "detail"), exist_ok=True); report = []
    log = lambda *s: (print(*s), report.append(" ".join(str(x) for x in s)))

    geoms, rows = bn.read_zip(zp); log("read", len(rows), "Census counties from", os.path.basename(zp))
    TERR = {"60", "66", "69", "72", "78"}
    idx = [i for i, r in enumerate(rows) if r["STATEFP"] not in TERR]
    place, H, U = make_layout(rows, geoms, idx, a.width, a.ak_scale, a.hi_scale)
    log("national canvas: viewBox 0 0 %d %d  (%.3f km per unit)" % (a.width, H, 1 / U))

    # game id -> Census row (same matching as build_national.py)
    game = bn.load_game_counties(a.script, a.manifest)
    if not game: sys.exit("Pass --script script.js and --manifest maps/manifest.js so county ids can be matched.")
    id_to_row = {}; used = set()
    by_state = {}
    for s, lst in game.items():
        by_state[s] = ({bn.norm(bn.full_name(n, s)): (g, n) for g, n in lst}, {bn.norm(n): (g, n) for g, n in lst})
    for i in idx:
        r = rows[i]; s = bn.slug(r["STATE_NAME"]); m, plain = by_state.get(s, ({}, {}))
        hit = m.get(bn.norm(r["NAMELSAD"])) or plain.get(bn.norm(r["NAME"]))
        if hit and hit[0] not in used: id_to_row[hit[0]] = i; used.add(hit[0])

    files = sorted(glob.glob(os.path.join(a.maps, "svg-*.js")) + glob.glob(os.path.join(a.maps, "map-*.js")))
    files = [f for f in files if not re.search(r"(\.lo|_lo)\.js$", f)]
    only = {s.strip().lower().replace("-", "_") for s in a.only.split(",")} if a.only else None
    index = {}; summary = []
    for f in files:
        base = os.path.basename(f)
        try: key, vb, paths = parse_state_file(f)
        except Exception as e: log("SKIP %s: %s" % (base, e)); continue
        matched = [(pid, rings, id_to_row[pid]) for pid, rings, _ in paths if pid in id_to_row]
        if not matched: log("SKIP %-34s none of its %d path ids are national-map counties (territory / outlying islands / unknown ids)" % (base, len(paths))); continue
        fips = max({rows[i]["STATEFP"] for _, _, i in matched}, key=lambda s: sum(rows[i]["STATEFP"] == s for _, _, i in matched))
        sname = rows[matched[0][2]]["STATE_NAME"]; skey = bn.slug(sname)
        if only and skey not in only: continue
        unmatched = [pid for pid, _, _ in paths if pid not in id_to_row]
        log("\n== %s  (%s, FIPS %s): %d paths, %d matched to the national map, viewBox %g x %g" % (sname, base, fips, len(paths), len(matched), vb[2], vb[3]))
        if unmatched: log("   path ids with no national county (left out): %s" % ", ".join(unmatched))

        cb_pts = [np.vstack(geoms[i]) for _, _, i in matched]
        sv_bb = np.array([bbox_rows(np.vstack(r)) for _, r, _ in matched])
        if fips in ("02", "15"):
            A = bn.ALASKA if fips == "02" else bn.HAWAII
            cb_bb = np.array([bbox_rows(A(p)) for p in cb_pts]); k, b1, b2, res, keep = fit_scale_offset(cb_bb, sv_bb); how = "fixed projection"
        else:
            allll = np.vstack([np.vstack(geoms[i]) for i in idx if rows[i]["STATEFP"] == fips])
            b0 = [allll[:, 0].min(), allll[:, 1].min(), allll[:, 0].max(), allll[:, 1].max()]
            (A, k, b1, b2, res, keep), bnds, score = refine_crs(b0, cb_pts, sv_bb, None); how = "local Albers, bounds nudged %s" % ", ".join("%+.3f" % (n - o) for n, o in zip(bnds, b0))
        med = float(np.median(np.abs(res[keep]))); p90 = float(np.percentile(np.abs(res[keep]), 90))
        w_pred = vb[2] / k  # state width in metres implied by the fit
        log("   projection: %s; scale %.4f units/km; county-edge error median %.0f m, 90%% %.0f m (%d of %d edge values used)" % (how, k * 1000, med, p90, keep.sum(), len(keep)))
        if med > a.max_err_m:
            log("   REFUSED: median error %.0f m is above --max-err-m %.0f. This state needs a closer look (different projection?)." % (med, a.max_err_m)); summary.append((sname, "REFUSED", med, 0, 0, 0)); continue

        def to_national(R):
            xy = np.column_stack([(R[:, 0] - b1) / k, (b2 - R[:, 1]) / k])
            ll = albers_inverse(A, xy); return ll, place(ll, fips)
        out = {}; r_in = r_out = h_in = h_out = dropped_far = dropped_tiny = 0
        for pid, rings, i in matched:
            conv = []
            for R in rings:
                ll, nat = to_national(R)
                conv.append((R, ll, nat))
            big_sign = np.sign(ring_area_signed(max(conv, key=lambda c: abs(ring_area_signed(c[0])))[0]))
            keepers = []
            for R, ll, nat in conv:
                r_in += 1; is_hole = np.sign(ring_area_signed(R)) != big_sign; h_in += is_hole
                if fips == "15" and ll[:, 0].mean() <= -161.0: dropped_far += 1; continue          # far NW Hawaiian chain: not in the national map either
                T = np.rint(nat * 10).astype(np.int64); T = T[np.concatenate([[True], np.any(T[1:] != T[:-1], axis=1)])]
                if len(T) > 1 and np.all(T[0] == T[-1]): T = T[:-1]
                ar = abs(ring_area_signed(T / 10.0)) if len(T) >= 3 else 0
                if len(T) < 3 or ar < a.min_area: dropped_tiny += 1; keepers.append((ar, is_hole, None)); continue
                keepers.append((ar, is_hole, T))
            good = [(ar, h, T) for ar, h, T in keepers if T is not None]
            if not good:                                                                          # keep the biggest ring so the county never vanishes
                continue
            out[pid] = "".join(path_tenths(T) for ar, h, T in good)
            r_out += len(good); h_out += sum(1 for ar, h, T in good if h)
        missing = [pid for pid, _, _ in matched if pid not in out]
        log("   rings %d -> %d  (holes %d -> %d; dropped: %d tiny after rounding, %d far Hawaiian islands)%s" % (r_in, r_out, h_in, h_out, dropped_tiny, dropped_far,
            ("; NO OUTPUT for: " + ", ".join(missing)) if missing else ""))
        js = "(window.__nationalDetail = window.__nationalDetail || {})[%s] = %s;\n" % (json.dumps(skey), json.dumps(out, separators=(",", ":")))
        fn = "detail/%s.js" % skey; open(os.path.join(a.out, fn), "w", encoding="utf-8").write(js)
        index[skey] = {"file": fn, "bytes": len(js.encode()), "counties": len(out)}
        log("   wrote %s  (%.2f MB, %d counties)" % (fn, len(js) / 1e6, len(out)))
        summary.append((sname, "ok", med, r_in, r_out, len(js)))

    open(os.path.join(a.out, "detail", "index.js"), "w", encoding="utf-8").write("window.__nationalDetailIndex = %s;\n" % json.dumps(index))
    log("\n==== summary ====")
    for s, st, med, ri, ro, sz in summary: log("%-16s %-8s edge error median %4.0f m   rings %5d -> %5d   %.2f MB" % (s, st, med, ri, ro, sz / 1e6))
    log("total detail size: %.1f MB for %d states" % (sum(v["bytes"] for v in index.values()) / 1e6, len(index)))
    open(os.path.join(a.out, "detail-report.txt"), "w", encoding="utf-8").write("\n".join(report) + "\n")

if __name__ == "__main__":
    main()
