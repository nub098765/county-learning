#!/usr/bin/env python3
"""
apply_osm_lakes.py - cuts REAL lake outlines (OpenStreetMap, via Geofabrik) out of a state's v4 json, instead of the Census water.

What it does, per state:
  1. reads the state's v4 json (22_v4.json ...) and fits that map's projection against the Census counties (same fit as
     build_national_detail.py), so OSM lon/lat can be drawn in the map's own units;
  2. takes the OSM water polygons that are lakes/reservoirs of at least --min-km2 (default 100, like build_maps_hires.py's
     --lake-min-km2), and subtracts them from every county they touch;
  3. writes a new json (same format). Counties no lake touches are left byte-for-byte as they were.
The lake becomes the UNION of what was already cut and the OSM outline, so nothing that was already water turns back into land.

Needs: numpy, shapely, and pyshp OR geopandas (pip install shapely pyshp). build_national.py and build_national_detail.py in the same folder.

  python3 apply_osm_lakes.py 22_v4.json louisiana-latest-free_shp/gis_osm_water_a_free_1.shp 22_v4_osm.json \\
          --county-zip cb_2025_us_county_500k.zip [--min-km2 100] [--names "Lake Salvador,Lac Des Allemands"] [--report]

  --names   cut these lakes (exact OSM names) in addition to / instead of the size rule; --min-km2 0 with --names = only those.
  --report  just list the lakes it would cut (name, km2, counties touched) and exit.
Credit: lake outlines (c) OpenStreetMap contributors, ODbL.
"""
import argparse, json, re, sys
import numpy as np
from shapely.geometry import Polygon, MultiPolygon, box
from shapely.geometry.polygon import orient
import shapely
import build_national as bn
import build_national_detail as d

def read_lakes(path, min_km2, names, bounds):
    """-> list of (name, fclass, shapely geometry in lon/lat). Skips ponds and anything outside `bounds` before building geometry."""
    minx, miny, maxx, maxy = bounds; out = []
    def wanted(fc, name, bb):
        if bb[2] < minx - .5 or bb[0] > maxx + .5 or bb[3] < miny - .5 or bb[1] > maxy + .5: return False
        if name in names: return True
        if fc not in ("water", "reservoir"): return False
        lat = (bb[1] + bb[3]) / 2          # the bounding box is never smaller than the lake, so this only skips lakes that are surely too small
        return (bb[2] - bb[0]) * (bb[3] - bb[1]) * 111.32 * 111.2 * np.cos(np.radians(lat)) >= min_km2
    try:
        import geopandas as gpd
        g = gpd.read_file(path, bbox=(minx - .5, miny - .5, maxx + .5, maxy + .5))
        for geom, name, fc in zip(g.geometry, g["name"].fillna(""), g["fclass"].fillna("")):
            if geom is not None and not geom.is_empty and wanted(fc, name, geom.bounds): out.append((name, fc, geom))
        return out
    except ImportError:
        pass
    import shapefile
    from shapely.geometry import shape
    sf = shapefile.Reader(path.rsplit(".shp", 1)[0])
    fcs = [r["fclass"] for r in sf.iterRecords(fields=["fclass"])]
    nms = [r["name"] for r in sf.iterRecords(fields=["name"])]
    for i in range(len(sf)):
        if fcs[i] not in ("water", "reservoir") and nms[i] not in names: continue
        try: sh = sf.shape(i)
        except Exception: continue
        if not getattr(sh, "points", None) or not wanted(fcs[i], nms[i], sh.bbox): continue
        out.append((nms[i] or "", fcs[i] or "", shape(sh.__geo_interface__)))
    return out

def county_geometry(rings):
    """even-odd by nesting: a ring inside an odd number of bigger rings is a hole, inside an even number it is land again
    (islands in lakes). Works whatever the winding direction of the file is."""
    polys = [shapely.make_valid(Polygon(r)) for r in rings if len(r) >= 3]
    polys = [p for p in polys if not p.is_empty and p.area > 0]
    if not polys: return Polygon()
    order = sorted(range(len(polys)), key=lambda i: -polys[i].area); polys = [polys[i] for i in order]
    areas = [p.area for p in polys]
    from shapely.strtree import STRtree
    tree = STRtree(polys); parents = []
    for i, p in enumerate(polys):
        cand = [j for j in tree.query(p, predicate="within") if j != i and areas[j] >= areas[i]]
        parents.append(sorted(cand, key=lambda j: areas[j]))      # smallest container first
    depth = [len(c) for c in parents]
    shells = {i: [] for i in range(len(polys)) if depth[i] % 2 == 0}
    for i, c in enumerate(parents):
        if depth[i] % 2 == 1 and c: shells[c[0]].append(polys[i])
    out = []
    for i, holes in shells.items():
        sh = polys[i]
        out.append(Polygon(sh.exterior.coords if isinstance(sh, Polygon) else sh.convex_hull.exterior.coords, [h.exterior.coords for h in holes if isinstance(h, Polygon)]))
    return shapely.make_valid(MultiPolygon(out)) if len(out) > 1 else out[0]

def ring_string(coords):
    pts = [(int(round(x)), int(round(y))) for x, y in coords]
    clean = [pts[0]] + [q for p, q in zip(pts, pts[1:]) if q != p]
    if len(clean) > 1 and clean[0] == clean[-1]: clean.pop()
    if len(clean) < 3: return ""
    return "M%d %dl" % clean[0] + " ".join("%d %d" % (q[0] - p[0], q[1] - p[1]) for p, q in zip(clean, clean[1:])) + "z"

def geometry_to_d(g, sign):
    parts = [g] if isinstance(g, Polygon) else [p for p in getattr(g, "geoms", []) if isinstance(p, Polygon)]
    out = []
    for p in parts:
        if p.is_empty: continue
        p = orient(p, sign=sign)          # exterior one way, holes the other
        out.append(ring_string(p.exterior.coords))
        out += [ring_string(r.coords) for r in p.interiors]
    return "".join(s for s in out if s)

def main():
    ap = argparse.ArgumentParser(description="Cut real OSM lake outlines out of a state v4 json")
    ap.add_argument("state_json"); ap.add_argument("water_shp"); ap.add_argument("out_json")
    ap.add_argument("--county-zip", required=True)
    ap.add_argument("--min-km2", type=float, default=100.0)
    ap.add_argument("--names", default="")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()

    data = json.load(open(a.state_json, encoding="utf-8"))
    geoms, rows = bn.read_zip(a.county_zip); by_geoid = {r["GEOID"]: i for i, r in enumerate(rows)}
    cs = data["counties"]; miss = [c["geoid"] for c in cs if c["geoid"] not in by_geoid]
    if miss: sys.exit("geoids not in the Census file: %s" % miss[:5])
    fips = cs[0]["geoid"][:2]
    print("state FIPS %s, %d counties" % (fips, len(cs)))

    # --- projection fit (same method as build_national_detail.py)
    rings = {c["geoid"]: d.parse_d(c["d"]) for c in cs}
    cb_pts = [np.vstack(geoms[by_geoid[c["geoid"]]]) for c in cs]
    sv_bb = np.array([d.bbox_rows(np.vstack(rings[c["geoid"]])) for c in cs])
    allll = np.vstack([np.vstack(geoms[i]) for i, r in enumerate(rows) if r["STATEFP"] == fips])
    b0 = [allll[:, 0].min(), allll[:, 1].min(), allll[:, 0].max(), allll[:, 1].max()]
    if fips in ("02", "15"):
        A = bn.ALASKA if fips == "02" else bn.HAWAII
        k, b1, b2, res, keep = d.fit_scale_offset(np.array([d.bbox_rows(A(p)) for p in cb_pts]), sv_bb)
    else:
        (A, k, b1, b2, res, keep), _, _ = d.refine_crs(b0, cb_pts, sv_bb, None)
    med = float(np.median(np.abs(res[keep]))); print("projection fit: median county-edge error %.0f m" % med)
    if med > 120: sys.exit("fit too poor (%.0f m): refusing to place lakes on this map" % med)
    def to_map(ll): P = A(np.asarray(ll)); return np.column_stack([k * P[:, 0] + b1, -k * P[:, 1] + b2])

    # --- pick the lakes
    names = {n.strip() for n in a.names.split(",") if n.strip()}
    lakes = []
    for name, fc, geom in read_lakes(a.water_shp, a.min_km2, names, b0):
        lat = (geom.bounds[1] + geom.bounds[3]) / 2; km2 = geom.area * 111.32 * 111.2 * np.cos(np.radians(lat))
        if km2 >= a.min_km2 and a.min_km2 > 0 or name in names: lakes.append((name, km2, geom))
    lakes.sort(key=lambda t: -t[1])
    W, H = [float(v) for v in data["viewBox"].split()[2:4]]
    mapbox = box(-W, -H, 2 * W, 2 * H)
    projected = []
    for name, km2, geom in lakes:
        parts = []
        for pg in (geom.geoms if hasattr(geom, "geoms") else [geom]):
            if not isinstance(pg, Polygon): continue
            parts.append(Polygon(to_map(np.array(pg.exterior.coords)), [to_map(np.array(r.coords)) for r in pg.interiors]))
        g = shapely.make_valid(MultiPolygon([shapely.make_valid(p) if not p.is_valid else p for p in parts]) if parts else Polygon())
        projected.append((name, km2, g))

    # --- cut
    cgeo = {}; touched = {}
    for name, km2, g in projected:
        near = [c for c in cs if not (sv_bb[cs.index(c)][1] < g.bounds[0] or sv_bb[cs.index(c)][0] > g.bounds[2] or sv_bb[cs.index(c)][3] < g.bounds[1] or sv_bb[cs.index(c)][2] > g.bounds[3])]
        for c in near:
            if c["geoid"] not in cgeo: cgeo[c["geoid"]] = county_geometry(rings[c["geoid"]])
        touched[name or "(unnamed)"] = (km2, [c["name"] for c in near if cgeo[c["geoid"]].intersects(g)])
    print("\nlakes to cut (%d):" % len(projected))
    for n, (km2, hit) in touched.items(): print("  %-28s %7.1f km2   %s" % (n, km2, ", ".join(hit[:6]) + (" ..." if len(hit) > 6 else "")))
    if a.report: return
    if not projected: print("nothing to cut"); return
    lake_union = shapely.union_all([g for _, _, g in projected])
    n_changed = 0
    for c in cs:
        if c["geoid"] not in cgeo: continue
        g = cgeo[c["geoid"]]
        if not g.intersects(lake_union): continue
        sign = 1.0
        main_ring = max(rings[c["geoid"]], key=lambda r: abs(d.ring_area_signed(r)))
        sign = 1.0 if d.ring_area_signed(main_ring) >= 0 else -1.0
        new = shapely.set_precision(g.difference(lake_union), 1.0)
        if new.is_empty: print("  WARNING: %s would vanish; left unchanged" % c["name"]); continue
        c["d"] = geometry_to_d(new, sign); n_changed += 1
        print("  %-24s rings %5d -> %5d" % (c["name"], len(rings[c["geoid"]]), len(re.findall("M", c["d"]))))
    json.dump(data, open(a.out_json, "w", encoding="utf-8"), separators=(",", ":"), ensure_ascii=False)
    print("\nchanged %d of %d counties -> %s" % (n_changed, len(cs), a.out_json))

if __name__ == "__main__":
    main()
