#!/usr/bin/env python3
"""
build_maps_hires.py - HIGH-DETAIL, LAND-ONLY county outlines.

Why this exists
  The Census "cartographic boundary" files (what build_maps.py used) are
  generalized for printing at 1:500,000, which smooths away narrow rivers,
  barrier islands and bay inlets (e.g. Aquidneck Island looks attached to
  mainland Rhode Island). This script instead takes:

    1. TIGER/Line county boundaries  - full detail, but they run out over the
       water (a county "includes" its bays and coastal waters), and
    2. OpenStreetMap land polygons   - an accurate coastline,

  and keeps only the part of each county that is LAND (county  ∩  land).
  Small inland lakes and ponds stay as part of their county, like the Census
  maps, but BIG lakes (at least --lake-min-km2, default 100: Lake Okeechobee,
  Lake Winnebago, ...) are cut out using the Census water polygons. The ocean
  is cut away using the OSM coastline. OSM's land layer has two blind spots, so
  the script ALSO cuts away the Census's own water polygons for:
    - the GREAT LAKES (OSM counts them as land), and
    - bays, sounds and lagoons OSM leaves as land (e.g. Laguna Madre, which
      otherwise fuses Padre Island to the Texas mainland).
  Those water files are downloaded the first time into ./areawater/ (only for
  counties that touch the sea or a Great Lake) - this step needs internet.
  Alaska is skipped (huge files; OSM's Alaska coast is good) unless you pass
  --water-alaska.

DOWNLOADS (put them in the same folder as this script)
  A) TIGER/Line counties, national file:
       https://www2.census.gov/geo/tiger/TIGER2025/COUNTY/tl_2025_us_county.zip
     (use the newest TIGER year; keep the file name tl_YYYY_us_county.zip)
  B) OSM land polygons, split WGS84 version (~900 MB):
       https://osmdata.openstreetmap.de/data/land-polygons.html
       -> "Split polygons, WGS84"  = land-polygons-split-4326.zip
     UNZIP this one (the script finds land_polygons.shp inside the folder;
     reading straight from the zip also works but is much slower).

  OPTIONAL SPEEDUP for big runs (--states all): the shapefile has no spatial
  index, so every state re-scans all 900 MB. Convert it once with GDAL
  (ogr2ogr -f GPKG land.gpkg land_polygons.shp) and put land.gpkg next to this
  script; it is used automatically and is many times faster.

  OpenStreetMap data is © OpenStreetMap contributors (ODbL). If your site is
  public, put "Coastlines © OpenStreetMap contributors" somewhere visible
  (the footer next to "Made by ..." is fine).

SETUP (once)
  pip install -U geopandas shapely pyproj pyogrio

RUN
  python build_maps_hires.py                 # the 11 states your game uses
  python build_maps_hires.py --states 44,48  # just Rhode Island and Texas
  python build_maps_hires.py --states all    # every state, DC and the territories
                                             # (slow: an hour or more; safe to stop and
                                             # re-run - finished states are saved in
                                             # map-data/hires/ and skipped)

  --tolerance-m   simplification in real metres (default 8). Lower = more
                  detail, bigger file. 0 keeps every vertex.
  --min-island-m2 drop islets smaller than this (default 3000 m^2, about a
                  tennis court). Alaska uses --ak-min-island-m2 (default
                  50000) because it has a staggering number of rocks.
  --min-water-km2 water bodies smaller than this are left as land, so they never show
                  up as stray dots (default 25). It applies to the Census "Bay / Sound /
                  Inlet ..." name cut and to any tiny hole left inside a county. ISLANDS
                  are not affected (see --min-island-m2). 0 turns the filter off.
  --lake-min-km2  inland lakes at least this big are cut out of their counties
                  (default 100). --no-lakes turns it off. Needs the Census water file
                  of EVERY county (downloaded once into ./areawater/). Alaska is
                  skipped unless you pass --water-alaska.

OUTPUT: ./map-data/counties-hires.json
  { "<STATE_FIPS>": { name, viewBox, scale, counties:[{geoid,name,namelsad,d}] } }
  Coordinates are whole numbers in a 16000-unit-wide viewBox (so "scale" is
  20 relative to the old 800-wide maps) and paths use relative commands to
  stay compact. Every county still carries its GEOID.
"""
import argparse, glob, json, os, re, sys, time, urllib.request

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from shapely import STRtree
from shapely.geometry import Polygon, MultiPolygon, box
from shapely.ops import unary_union
from shapely.validation import make_valid


W = 16000  # output viewBox width, in integer units
# fixed projections where a "local Albers" would be wrong or awkward
FIXED_CRS = {
    "02": "EPSG:3338",    # Alaska Albers
    "15": "ESRI:102007",  # Hawaii Albers
    "72": "EPSG:32161",   # Puerto Rico
    "78": "EPSG:32161",   # US Virgin Islands
    "66": "EPSG:32655",   # Guam
    "69": "EPSG:32655",   # N. Mariana Islands
    "60": "EPSG:32702",   # American Samoa
}
# land-polygon bounding boxes to read (lon/lat). Alaska needs two because the
# Aleutians cross the 180th meridian.
LAND_BOXES = {
    "02": [(-180, 50, -128, 72), (166, 50, 180, 56)],
    "15": [(-162, 18, -154, 23)],
}


# states with Great Lakes shoreline (the lake water has to be removed from these)
# Alaska's water files are enormous and OSM handles its coast well, so skip it unless asked
SKIP_WATER_STATES = {"02"}
# Tidal rivers: OSM's land layer treats the lower James, York, Rappahannock, Potomac ... as land, so the rivers vanish and
# the counties on opposite banks touch. In these states, Census river polygons ("James Riv" etc.) are cut out, but only
# where the river is at least this wide, so wide tidal rivers show and narrow upstream ribbons stay land. 0 turns it off.
TIDAL_RIVER_STATES = {"51"}          # Virginia
TIDAL_RIVER_MIN_WIDTH_M = 300
# Rivers that get a narrower cut-off than the general one (lower-case name fragment -> minimum width in metres).
# Add a river here to follow it further upstream, e.g. "chickahominy": 100.
# "lk meade" is how the Census names the Nansemond estuary (a 26 km2 H3010 polygon from Suffolk down to the mouth; the real
# Lake Meade reservoir upstream is a different, H2030 polygon and is not touched). "chuckatuck" is its tributary.
TIDAL_RIVER_WIDTHS = {"nansemond": 100, "lk meade": 100, "chuckatuck": 100}
# The named rivers above are also cut out AFTER the small-water and tiny-hole filters, so neither of them can fill a narrow
# river back in as land. tiger_water() leaves the cut here (in the state's projected CRS); main() applies it.
NAMED_RIVER_CUT = {"cut": None}
GREAT_LAKES_STATES = {"17", "18", "26", "27", "36", "39", "42", "55"}
LAKE_NAME = re.compile(r"^(Lake|Lk) (Superior|Michigan|Huron|Erie|Ontario|St\.? ?Clair|Saint Clair)$|^Green Bay$", re.I)   # the Census abbreviates Lake as "Lk"
SEA_NAME = re.compile(r"\b(Laguna|Lagoon|Sound|Snd|Bay|Gulf|Harbor|Harbour|Hbr|Inlet|Ocean|Sea)\b", re.I)
BAY_NAME = re.compile(r"\b(Bay|Harbor|Harbour|Hbr|Haven)\b", re.I)


def fetch(url, dest):
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return True
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "county-map-builder"})
    for attempt in range(3):
        try:
            tmp = dest + ".part"          # write to a temp name so a stop mid-download
            with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:   # never leaves a half file
                f.write(r.read())
            os.replace(tmp, dest)
            return True
        except Exception as e:  # network hiccup: retry, then give up on this county
            err = e
            time.sleep(1.5 * (attempt + 1))
    print(f"   WARNING: could not download {url}: {err}")
    if os.path.exists(dest):
        os.remove(dest)
    return False


def tiger_water(grp, year, crs, lakes, min_water_m2=0):
    """Water polygons (in `crs`) that the OSM coastline treats as land, from the Census.

    Always:  bays, sounds, lagoons, gulf/ocean polygons  (e.g. Laguna Madre, which
             OSM calls land - that fused Padre Island to the Texas mainland).
    If lakes: also the Great Lakes (Superior, Michigan, ...) and bays touching them.
    Returns one geometry, or None.
    """
    frames = []
    geoids = list(grp.GEOID)
    for n, geoid in enumerate(geoids, 1):
        dest = os.path.join("areawater", f"tl_{year}_{geoid}_areawater.zip")
        url = f"https://www2.census.gov/geo/tiger/TIGER{year}/AREAWATER/tl_{year}_{geoid}_areawater.zip"
        if fetch(url, dest):
            frames.append(gpd.read_file(dest))
        if n % 20 == 0:
            print(f"   water files: {n}/{len(geoids)}")
    if not frames:
        return None
    water = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=frames[0].crs).to_crs(crs)
    names = water["FULLNAME"].fillna("").str.strip()
    mt = water["MTFCC"].fillna("")
    geoms = list(water.geometry)
    pick = set()

    # coastal bays / sounds / lagoons / gulf
    sea = mt.isin(["H2051", "H2053"]) | (mt.eq("H2030") & names.map(lambda s: bool(SEA_NAME.search(s))))
    osm_hull = {}
    for f in osm_lake_files():
        k = os.path.splitext(os.path.basename(f))[0].lower().replace("_", " ")
        d = gpd.read_file(f)
        if d.crs is None:
            d = d.set_crs(4326)
        osm_hull[k] = unary_union([make_valid(g) for g in d.to_crs(crs).geometry]).convex_hull
    for i in list(water.index[sea]):
        k = lake_core(names[i])
        if k in osm_hull and geoms[i].intersects(osm_hull[k]):
            sea.loc[i] = False
    pick |= set(water.index[sea])

    # wide tidal rivers (Virginia): the parts of "... Riv" polygons that are at least TIDAL_RIVER_MIN_WIDTH_M wide
    river_cut = None
    if str(grp.GEOID.iloc[0])[:2] in TIDAL_RIVER_STATES and TIDAL_RIVER_MIN_WIDTH_M > 0:
        rv = list(water.index[mt.isin(["H3010", "H3013"]) & names.map(
            lambda s: bool(re.search(r"\bRiv\b", s, re.I)) or any(f in s.lower() for f in TIDAL_RIVER_WIDTHS))])
        if rv:
            u = make_valid(unary_union([make_valid(geoms[i]) for i in rv]))
            half = TIDAL_RIVER_MIN_WIDTH_M / 2
            wide = u.buffer(-half).buffer(half + 40)          # where the river is wide enough (plus a little margin)
            river_cut = make_valid(u.intersection(wide))      # intersect with the original so the real bank detail is kept
            named_parts = []
            for frag, wmin in TIDAL_RIVER_WIDTHS.items():     # named rivers with their own, narrower cut-off
                mine = [i for i in rv if frag in names[i].lower()]
                if mine:
                    um = make_valid(unary_union([make_valid(geoms[i]) for i in mine]))
                    hm = wmin / 2
                    part = um.intersection(um.buffer(-hm).buffer(hm + 20))
                    named_parts.append(part)
                    river_cut = make_valid(unary_union([river_cut, part]))
                    print(f"   {frag}: {len(mine)} river polygons, cut where at least {wmin} m wide ({part.area/1e6:.2f} km2)")
            if named_parts:
                NAMED_RIVER_CUT["cut"] = make_valid(unary_union(named_parts))
            if river_cut.is_empty:
                river_cut = None
            else:
                rn = sorted({names[i] for i in rv if names[i]})
                print(f"   cutting wide tidal rivers (at least {TIDAL_RIVER_MIN_WIDTH_M} m wide): {river_cut.area/1e6:,.0f} km2 from {len(rv)} river polygons ({', '.join(rn[:8])}{' ...' if len(rn) > 8 else ''})")

    # Great Lakes + bays that touch them
    if lakes:
        seeds = set(water.index[names.map(lambda s: bool(LAKE_NAME.match(s)))])
        if not seeds:
            top = sorted(range(len(geoms)), key=lambda i: -geoms[i].area)[:8]
            print("   WARNING: found NO Great Lakes polygon by name. Largest water polygons here are:")
            for i in top:
                print(f"      {names[i] or '(no name)'!r:32} MTFCC={mt[i]}  {geoms[i].area/1e6:,.0f} km2")
        cand_ok = set(water.index[mt.isin(["H2030", "H2051"]) & names.map(lambda s: bool(BAY_NAME.search(s)))])
        tree = STRtree(geoms)
        inc, frontier = set(seeds), list(seeds)
        while frontier:
            nxt = []
            for i in frontier:
                for j in tree.query(geoms[i], predicate="intersects"):
                    if j not in inc and j in cand_ok:
                        inc.add(j); nxt.append(j)
            frontier = nxt
        pick |= inc
    if not pick and river_cut is None:
        return None
    # say what is being cut, biggest first, so odd choices are easy to spot
    big = sorted(pick, key=lambda i: -geoms[i].area)[:6]
    print("   cutting water:", "; ".join(f"{names[i] or '(unnamed)'} [{mt[i]}]" for i in big), f"... {len(pick)} polygons")
    cut = unary_union([make_valid(geoms[i]) for i in pick] + ([river_cut] if river_cut is not None else []))
    if min_water_m2 > 0:
        # Merge touching pieces first (a bay split across counties is one body of water), then drop
        # the small ones. A small pond that merely has "Bay" or "Inlet" in its name is not connected to
        # anything big, so it fails this test and stays land; a real bay touches the sea / a Great Lake
        # and merges into a big body, so it passes. This is what stops stray dots appearing.
        parts = polygons_of(cut)
        keep = [p for p in parts if p.area >= min_water_m2]
        if len(keep) != len(parts):
            print(f"   ignoring {len(parts) - len(keep)} small water bodies (under {min_water_m2/1e6:g} km2) so they stay land")
        cut = unary_union(keep) if keep else None
    return cut


def local_crs(bounds):
    minx, miny, maxx, maxy = bounds
    lat1 = miny + (maxy - miny) / 6
    lat2 = maxy - (maxy - miny) / 6
    return (f"+proj=aea +lat_1={lat1:.4f} +lat_2={lat2:.4f} +lat_0={(miny+maxy)/2:.4f} "
            f"+lon_0={(minx+maxx)/2:.4f} +x_0=0 +y_0=0 +datum=NAD83 +units=m +no_defs")


def polygons_of(g):
    """All Polygon parts of any geometry (drops stray lines/points)."""
    if g is None or g.is_empty:
        return []
    return [p for p in shapely.get_parts(g) if isinstance(p, Polygon) and not p.is_empty]


INCLUDE_LAKES = {
    "iliamna", "okeechobee", "pontchartrain", "maurepas", "salvador",
    "of the woods", "mille lacs", "leech", "winnibigoshish", "red", "upper red", "lower red", "rainy",
    "champlain", "oneida", "cayuga", "seneca", "mattamuskeet", "great salt", "winnebago", "cataouatche"
}


def is_wanted_lake(name):
    """True only for the inland lakes in INCLUDE_LAKES ("Lk"/"Lake" and word order are ignored)."""
    if not re.search(r"\b(Lk|Lake)\b", name, re.I):
        return False
    core = re.sub(r"\b(Lk|Lake)\b", "", name, flags=re.I)
    return " ".join(core.lower().split()) in INCLUDE_LAKES


CONNECT_NAME = re.compile(r"\b(Bay|Bays|Harbor|Harbour|Hbr|Inlet|Sea|Sound|Snd|Passage|Narrows|Cove|Arm)\b", re.I)


# lakes whose bays and channels are separate Census polygons that must be cut too (else the islands bloat).
# Kept to Champlain on purpose: doing this for every lake (Okeechobee, ...) swallowed huge areas of marsh.
FLOOD_LAKES = {"champlain"}
CLOSE_LAKES = {"okeechobee"}   # lakes that get the seam-closing step (see tiger_lakes)
CLOSE_M = 60                   # metres
BIG_UNNAMED_M2 = 20e6     # an unnamed lake polygon counts as part of a touching wanted lake only if it is at least 20 km2


def is_flood_lake(name):
    core = re.sub(r"\b(Lk|Lake)\b", "", name, flags=re.I)
    return is_wanted_lake(name) and " ".join(core.lower().split()) in FLOOD_LAKES


def is_connector(name):
    """A NAMED bay / sound / inlet / sea (never unnamed water): cut only if it touches a FLOOD_LAKES lake."""
    return bool(CONNECT_NAME.search(name.strip()))


OSM_LAKE_DIR = "osm_lakes"   # drop <lake>.geojson files here (see fetch_osm_lakes.py); they REPLACE the Census shape of that lake
NLCD_DIR = "nlcd"            # optional: <lake>.tif here (see fetch_nlcd.py) keeps only the part of the OSM lake that is open water
NLCD_WATER = 11              # NLCD class 11 = open water (marsh is 95 / 90, not water)
NLCD_SMOOTH_M = 60           # the OSM shore is kept wherever it is within this many metres of NLCD open water (NLCD pixels are 30 m)
# Hand-drawn fallbacks, used only when there is NO nlcd/<lake>.tif for that lake:
# Boxes (min_lon, min_lat, max_lon, max_lat) cut OUT of an OSM lake so that area stays land. Okeechobee: OSM maps Fisheating Bay,
# a shallow marshy bay on the west shore, as open water; Google and satellite show it as marsh. Set to {} to switch this off.
OSM_LAKE_TRIM = {"okeechobee": [(-81.08, 26.86, -80.99, 26.948)]}
# Islands (holes) of an OSM lake whose centre falls in one of these boxes are filled in, i.e. turned back into water.
# Okeechobee: the big oval off the NW shore. Google paints it as water (a darker blue), not land.  Set to {} to keep it.
OSM_LAKE_FILL = {"okeechobee": [(-80.87, 27.08, -80.81, 27.14)]}
OSM_LAKE_MIN_ISLAND_M2 = 1e6   # OSM maps hundreds of tiny marsh patches in a lake; islands under 1 km2 are dropped, bigger ones kept
OSM_LAKE_ISLAND_MIN = {"laguna madre": 5e4}   # keep islands down to 0.05 km2 here (the ICW spoil banks); other lakes use the 1 km2 default


def lake_core(name):
    """'Lake Okeechobee' / 'Okeechobee Lk' -> 'okeechobee' (same rule as is_wanted_lake)."""
    core = re.sub(r"\b(Lk|Lake)\b", "", name, flags=re.I)
    return " ".join(core.lower().split())


def osm_lake_files():
    return sorted(glob.glob(os.path.join(OSM_LAKE_DIR, "*.geojson")))


def osm_lake_names():
    """Lakes that have an OSM file, e.g. okeechobee.geojson -> 'okeechobee', great_salt.geojson -> 'great salt'."""
    return {os.path.splitext(os.path.basename(f))[0].lower().replace("_", " ") for f in osm_lake_files()}


def nlcd_water(path, crs):
    """Open-water pixels (NLCD class 11) of a land-cover GeoTIFF as one geometry in `crs`, or None."""
    try:
        import rasterio
        from rasterio.features import shapes
    except ImportError:
        sys.exit("   nlcd/ has a GeoTIFF but the rasterio package is missing - run:  pip install rasterio")
    with rasterio.open(path) as ds:
        mask = ds.read(1) == NLCD_WATER
        src = ds.crs
        polys = [shapely.geometry.shape(g) for g, _ in shapes(mask.astype("uint8"), mask=mask, transform=ds.transform)]
    if not polys:
        return None
    return unary_union([make_valid(g) for g in gpd.GeoSeries(polys, crs=src).to_crs(crs)])


def boxes_in(boxes, crs):
    """lon/lat boxes -> one geometry in `crs`."""
    return unary_union(list(gpd.GeoSeries([box(*b) for b in boxes], crs=4326).to_crs(crs)))


def osm_lakes(grp, crs, min_m2):
    """Lake shapes from osm_lakes/*.geojson (OpenStreetMap open water), in `crs`, for the lakes that touch `grp`.

    These are used INSTEAD of the Census shape for the same lake (tiger_lakes is told to skip it), because the
    Census polygons are split by county, include unnamed marsh pieces and can swallow far more than the open
    water. Islands are the inner rings of the OSM shape, so they come through on their own.

    If nlcd/<lake>.tif exists, the lake is also cut back to NLCD open water, so marsh that OSM calls water
    (Okeechobee's Fisheating Bay) becomes land again. Without it, the hand-drawn OSM_LAKE_TRIM boxes are used.
    """
    files = osm_lake_files()
    if not files:
        return None
    area = box(*grp.total_bounds)
    parts, report = [], []
    for f in files:
        key = os.path.splitext(os.path.basename(f))[0].lower().replace("_", " ")
        d = gpd.read_file(f)
        if d.crs is None:
            d = d.set_crs(4326)
        lakes = [make_valid(g) for g in d.to_crs(crs).geometry if g is not None and not g.is_empty]
        lakes = [g for g in lakes if g.intersects(area)]
        if not lakes:
            continue
        lake = unary_union(lakes)

        nlcd_path = os.path.join(NLCD_DIR, key.replace(" ", "_") + ".tif")
        used_nlcd = False
        if os.path.exists(nlcd_path):
            water = nlcd_water(nlcd_path, crs)
            if water is not None and not water.is_empty:
                was = lake.area
                lake = make_valid(lake).intersection(water.buffer(NLCD_SMOOTH_M))
                used_nlcd = True
                print(f"   {key}: cut back to NLCD open water ({was/1e6:,.0f} -> {lake.area/1e6:,.0f} km2)")
            else:
                print(f"   {key}: {nlcd_path} has no open-water pixels - ignoring it")

        fills = OSM_LAKE_FILL.get(key, [])
        if fills:
            fbox = boxes_in(fills, crs)
            lake = unary_union([Polygon(p.exterior, [r for r in p.interiors if not Polygon(r).centroid.within(fbox)])
                                for p in polygons_of(make_valid(lake))])
        trims = OSM_LAKE_TRIM.get(key, [])
        if trims and not used_nlcd:
            lake = make_valid(lake).difference(boxes_in(trims, crs))

        isl_min = OSM_LAKE_ISLAND_MIN.get(key, OSM_LAKE_MIN_ISLAND_M2)
        floor = OSM_LAKE_MIN_ISLAND_M2 if used_nlcd else min_m2
        got = 0
        for p in polygons_of(lake):
            if p.area >= floor:
                before = len(p.interiors)
                for q in polygons_of(drop_small_holes(p, isl_min)):
                    parts.append(q)
                    got += 1
                    print(f"   {os.path.basename(f)}: kept {len(q.interiors)} of {before} islands (each at least {isl_min/1e6:g} km2)")
        if got:
            report.append(os.path.basename(f))
    if not parts:
        return None
    print(f"   using OpenStreetMap lake shape(s) for: {', '.join(report)}")
    return unary_union(parts)


def tiger_lakes(grp, year, crs, min_m2, skip=()):
    """Big INLAND lakes and reservoirs (Okeechobee, Winnebago, ...) from the Census water files.

    Reads the water file of every county in `grp`, merges touching pieces (a lake is split at county
    lines in these files, so each piece is small but the lake is big), and keeps the merged lakes of
    at least min_m2. Returns one geometry in `crs`, or None. The Great Lakes are skipped here: the
    other cut (tiger_water) already handles them. Lakes named in `skip` (those that have an OSM file in
    osm_lakes/) are left out, and so are the unnamed pieces that would only have joined them.
    """
    frames = []
    geoids = list(grp.GEOID)
    for n, geoid in enumerate(geoids, 1):
        dest = os.path.join("areawater", f"tl_{year}_{geoid}_areawater.zip")
        url = f"https://www2.census.gov/geo/tiger/TIGER{year}/AREAWATER/tl_{year}_{geoid}_areawater.zip"
        if fetch(url, dest):
            d = gpd.read_file(dest)
            fn = d["FULLNAME"].fillna("")
            # the wanted lakes, under any Census tag, PLUS the bays / sounds / unnamed arms of water that
            # touch them (Missisquoi Bay, Malletts Bay, the Inland Sea ... are separate Census polygons; if
            # they are not cut too, the islands in Lake Champlain come out bloated, joined by land)
            # The Census splits a big lake into one polygon per county and leaves SOME pieces with no name at
            # all (Lake Okeechobee: 3 of its 8 pieces, 538 km2). So also keep the big unnamed lake polygons;
            # below, only the ones that touch a wanted lake are used.
            big = d["AWATER"].astype(float) >= BIG_UNNAMED_M2 if "AWATER" in d.columns else d.geometry.area > 0
            d = d[(d["MTFCC"].isin(["H2030", "H2040", "H2051", "H3010", "H3020"]) & fn.map(is_wanted_lake))
                  | (d["MTFCC"].isin(["H2030", "H2051", "H2053"]) & fn.map(is_connector))
                  | (d["MTFCC"].isin(["H2030", "H2040"]) & (fn.str.strip() == "") & big)]
            if len(d):
                frames.append(d)
        if n % 20 == 0:
            print(f"   lake water files: {n}/{len(geoids)}")
    if not frames:
        return None
    water = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=frames[0].crs).to_crs(crs)
    wnames = water["FULLNAME"].fillna("").str.strip().tolist()
    wgeoms = [make_valid(g) for g in water.geometry]
    wtree = STRtree(wgeoms)
    inc = {i for i, nm in enumerate(wnames) if is_wanted_lake(nm) and lake_core(nm) not in skip}   # every wanted lake itself
    frontier = list(inc)                  # every wanted lake absorbs the big unnamed pieces that touch it
    while frontier:                       # (and those pieces chain on to the next big unnamed piece)
        nxt = []
        for i in frontier:
            for j in wtree.query(wgeoms[i], predicate="intersects"):
                if j not in inc and not wnames[j].strip():
                    inc.add(j); nxt.append(j)
        frontier = nxt
    frontier = [i for i in inc if is_flood_lake(wnames[i])]                # only these also pull in their bays
    while frontier:                       # named bays / sounds that touch such a lake (directly or via another bay)
        nxt = []
        for i in frontier:
            for j in wtree.query(wgeoms[i], predicate="intersects"):
                if j not in inc and is_connector(wnames[j]):
                    inc.add(j); nxt.append(j)
        frontier = nxt
    water = water.iloc[sorted(inc)].reset_index(drop=True)
    if not len(water):
        return None
    names = water["FULLNAME"].fillna("").str.strip().tolist()
    keep = [i for i, nm in enumerate(names) if not LAKE_NAME.match(nm)]
    geoms = [make_valid(water.geometry.iloc[i]) for i in keep]
    names = [names[i] for i in keep]
    if not geoms:
        return None
    lakes = [p for p in polygons_of(unary_union(geoms)) if p.area >= min_m2]
    if not lakes:
        print(f"   no inland lake reaches {min_m2/1e6:g} km2")
        return None
    tree = STRtree(geoms)
    report = []
    for k, p in enumerate(lakes):
        idx = tree.query(p, predicate="intersects")
        # Okeechobee only: the Census cuts it into one piece per county, and the seams between the pieces leave
        # thin slivers of land inside the lake. Grow the lake by CLOSE_M metres and shrink it back to close them.
        # (Anything wider than 2 x CLOSE_M, i.e. every real island, is untouched. Other lakes are not changed.)
        if any(re.sub(r"\b(Lk|Lake)\b", "", names[i], flags=re.I).strip().lower() in CLOSE_LAKES for i in idx):
            lakes[k] = p = p.buffer(CLOSE_M).buffer(-CLOSE_M)
        best = max(idx, key=lambda i: geoms[i].area)
        report.append((p.area, names[best] or "(unnamed)"))
    report.sort(reverse=True)
    print(f"   cutting {len(lakes)} lake(s) of at least {min_m2/1e6:g} km2: "
          + "; ".join(f"{nm} {a/1e6:,.0f} km2" for a, nm in report[:8]) + (" ..." if len(report) > 8 else ""))
    return unary_union(lakes)


def drop_small_holes(g, min_area):
    """Fill in holes smaller than min_area (stray ponds); bigger holes and every island are kept."""
    if g is None or g.is_empty or min_area <= 0:
        return g
    polys, changed = [], False
    for p in polygons_of(g):
        keep = [r for r in p.interiors if Polygon(r).area >= min_area]
        if len(keep) != len(p.interiors):
            changed = True
            p = Polygon(p.exterior, keep)
        polys.append(p)
    # union again so an island that sat inside a filled-in hole is absorbed instead of overlapping
    return unary_union(polys) if changed else g


def fill_holes_keep_enclaves(geoms, min_area):
    """Like drop_small_holes on every county, except a hole that ANOTHER COUNTY'S LAND fills stays a hole.

    Such a hole is an enclave: Fairfax city has a hole where a piece of Fairfax County (the courthouse) lies, Manassas
    has one for Prince William County, Radford one for Montgomery County, and every independent city is a hole in the
    county around it. Filling those in hides the other county's piece (or merges it away). A hole counts as an enclave
    when other counties cover at least half of it; ponds, bays and lakes have no county land in them and are filled
    in as before.
    """
    tree = STRtree([g if g is not None else Polygon() for g in geoms])
    out, kept_enclaves = [], 0
    for i, g in enumerate(geoms):
        if g is None or g.is_empty:
            out.append(g)
            continue
        polys, changed = [], False
        for p in polygons_of(g):
            keep = []
            for r in p.interiors:
                h = Polygon(r)
                if h.area >= min_area:
                    keep.append(r)
                    continue
                covered = 0.0
                for j in tree.query(h):
                    if j == i or geoms[j] is None or geoms[j].is_empty:
                        continue
                    try:
                        covered += h.intersection(geoms[j]).area
                    except Exception:
                        pass
                if h.area > 0 and covered >= 0.5 * h.area:
                    keep.append(r)
                    kept_enclaves += 1
            if len(keep) != len(p.interiors):
                changed = True
                p = Polygon(p.exterior, keep)
            polys.append(p)
        out.append(unary_union(polys) if changed else g)
    if kept_enclaves:
        print(f"   kept {kept_enclaves} small hole(s) that another county's land fills (enclaves / independent cities)")
    return out


def ring_path(pts):
    """Closed ring -> 'M x y l dx dy ... z' with integer, relative coordinates."""
    pts = [(int(round(x)), int(round(y))) for x, y in pts]
    out = [pts[0]]
    for p in pts[1:]:
        if p != out[-1]:
            out.append(p)
    if len(out) > 1 and out[0] == out[-1]:
        out.pop()
    if len(out) < 3:
        return ""
    s = f"M{out[0][0]} {out[0][1]}l"
    s += " ".join(f"{b[0]-a[0]} {b[1]-a[1]}" for a, b in zip(out, out[1:]))
    return s + "z"


def geom_path(g):
    parts = []
    for poly in polygons_of(g):
        parts.append(ring_path(poly.exterior.coords))
        parts += [ring_path(r.coords) for r in poly.interiors]
    return "".join(p for p in parts if p)


OPEN_HOLE_MIN_EDGE = 10   # output units (20 per km): a hole sharing at least this much outline with its own county is re-opened


def open_shared_edge_holes(g, label=""):
    """Re-open holes that lie on their own county's outline.

    A river cut out of a county can leave a land strip thinner than one output unit between the river and the
    open water (the Nansemond in Suffolk: strip between the river and Hampton Roads). Rounding to whole units
    squeezes that strip to nothing, and the hole's edge then lies exactly on the county outline. It is drawn as a
    straight hairline across the river mouth, with water on both sides. Here the geometry is rounded the way
    ring_path will round it, and any hole that shares an edge of at least OPEN_HOLE_MIN_EDGE units with its own
    outline is cut out of the polygon, so the water inside joins the water outside. Anything else is left exactly
    as it was.
    """
    if g is None or g.is_empty:
        return g
    r = shapely.transform(g, np.round)
    out, opened = [], 0
    for p in polygons_of(r):
        if not len(p.interiors):
            out.append(p)
            continue
        shell = {}
        for a, b in zip(p.exterior.coords[:-1], p.exterior.coords[1:]):
            shell[frozenset((a, b))] = float(np.hypot(a[0] - b[0], a[1] - b[1]))
        bad = False
        for h in p.interiors:
            if any(shell.get(frozenset((a, b)), 0) >= OPEN_HOLE_MIN_EDGE for a, b in zip(h.coords[:-1], h.coords[1:])):
                bad = True
                break
        if not bad:
            out.append(p)
            continue
        q = make_valid(Polygon(p.exterior)).difference(unary_union([make_valid(Polygon(h)) for h in p.interiors]))
        out.extend(polygons_of(q))
        opened += 1
    if not opened:
        return g
    print(f"   {label}: re-opened {opened} hole(s) that touched the county outline (hairline across a river mouth)")
    return unary_union(out)


def find_land():
    gp = glob.glob("land*.gpkg")
    if gp:
        print("Using indexed land file", gp[0])
        return gp[0]
    for pat in ("land_polygons.shp", os.path.join("*", "land_polygons.shp"),
                os.path.join("*", "*", "land_polygons.shp")):
        hit = glob.glob(pat)
        if hit:
            return hit[0]
    zips = glob.glob("land-polygons-*4326*.zip")
    if zips:
        print("Reading land polygons straight from the zip (slow - unzipping it first is much faster).")
        return f"zip://{zips[0]}"
    return None


def read_land(path, fips, state_bounds):
    pad = 0.15
    minx, miny, maxx, maxy = state_bounds
    boxes = LAND_BOXES.get(fips) or [(minx - pad, miny - pad, maxx + pad, maxy + pad)]
    frames = [gpd.read_file(path, bbox=b) for b in boxes]
    land = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=frames[0].crs)
    return land


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--states", default="all", help="comma list of state FIPS, or 'all'")
    ap.add_argument("--tolerance-m", type=float, default=8.0)
    ap.add_argument("--min-island-m2", type=float, default=3000.0)
    ap.add_argument("--ak-min-island-m2", type=float, default=50000.0)
    ap.add_argument("--redo", action="store_true", help="rebuild states even if already saved in map-data/hires/")
    ap.add_argument("--no-tiger-water", action="store_true", help="skip the Census water cut (Great Lakes, lagoons, sounds)")
    ap.add_argument("--water-alaska", action="store_true", help="also run the Census water cut for Alaska (huge downloads)")
    ap.add_argument("--min-water-km2", type=float, default=25.0,
                    help="water bodies smaller than this stay land, so no stray dots (default 25; 0 = off)")
    ap.add_argument("--lake-min-km2", type=float, default=100.0,
                    help="cut inland lakes at least this big out of their counties (default 100)")
    ap.add_argument("--no-lakes", action="store_true", help="don't cut big inland lakes")
    a = ap.parse_args()

    tl = sorted(glob.glob("tl_*_us_county.zip")) or sorted(glob.glob("tl_*_us_county"))
    if not tl:
        sys.exit("Could not find tl_YYYY_us_county.zip in this folder (see the DOWNLOADS section).")
    land_path = find_land()
    if not land_path:
        sys.exit("Could not find the OSM land polygons (land_polygons.shp). See the DOWNLOADS section.")
    print("Counties:", tl[-1]); print("Land    :", land_path)
    year = re.search(r"tl_(\d{4})_us_county", tl[-1]).group(1)

    counties = gpd.read_file(tl[-1])
    want = None if a.states == "all" else a.states.split(",")
    if want:
        counties = counties[counties.STATEFP.isin(want)]
    counties = counties.to_crs(4326)

    os.makedirs("map-data", exist_ok=True)
    out = {}
    os.makedirs(os.path.join("map-data", "hires"), exist_ok=True)
    for fips, grp in counties.groupby("STATEFP"):
        cache = os.path.join("map-data", "hires", f"{fips}.v4.json")
        if os.path.exists(cache) and not a.redo:
            out[fips] = json.load(open(cache))
            print(f"\n== {fips}: already built, using {cache}  (add --redo to rebuild)")
            continue
        print(f"\n== {fips}: {len(grp)} counties")
        land = read_land(land_path, fips, grp.total_bounds)
        crs = FIXED_CRS.get(fips) or local_crs(grp.total_bounds)
        grp = grp.to_crs(crs)
        land = land.to_crs(crs)
        land_geoms = [make_valid(g) for g in land.geometry]
        tree = STRtree(land_geoms)

        clipped = []
        for g in grp.geometry:
            g = make_valid(g)
            hits = tree.query(g, predicate="intersects")
            pieces = [g.intersection(land_geoms[i]) for i in hits]
            clipped.append(unary_union(pieces) if pieces else Polygon())

        # Cut water the OSM coastline treats as land: the Great Lakes, and lagoons/bays/sounds
        # (e.g. Laguna Madre). Only counties that touch the sea are checked, plus every county
        # in a Great Lakes state.
        want_lakes = fips in GREAT_LAKES_STATES
        NAMED_RIVER_CUT["cut"] = None
        if not a.no_tiger_water and (fips not in SKIP_WATER_STATES or a.water_alaska):
            raw = [make_valid(g) for g in grp.geometry]
            coastal = [i for i, (r, c) in enumerate(zip(raw, clipped))
                       if want_lakes or fips in TIDAL_RIVER_STATES or (r.area > 0 and (1 - c.area / r.area) > 0.001)]
            if coastal:
                print(f"   checking Census water for {len(coastal)} coastal/lake counties")
                cut = tiger_water(grp.iloc[coastal], year, crs, want_lakes, a.min_water_km2 * 1e6)
                if cut is not None and not cut.is_empty:
                    ctree = STRtree([cut])
                    clipped = [g.difference(cut) if not g.is_empty and len(ctree.query(g)) else g for g in clipped]

        # Cut the BIG inland lakes (Okeechobee, Winnebago, ...). Unlike the cut above this needs the Census
        # water file of every county, not just the coastal ones.
        if not a.no_lakes and not a.no_tiger_water and (fips not in SKIP_WATER_STATES or a.water_alaska):
            print(f"   checking Census water of all {len(grp)} counties for big lakes")
            lake_cut = tiger_lakes(grp, year, crs, a.lake_min_km2 * 1e6, skip=osm_lake_names())
            osm_cut = osm_lakes(grp, crs, a.lake_min_km2 * 1e6)
            parts = [g for g in (lake_cut, osm_cut) if g is not None and not g.is_empty]
            lake_cut = unary_union(parts) if parts else None
            if lake_cut is not None and not lake_cut.is_empty:
                ltree = STRtree([lake_cut])
                clipped = [g.difference(lake_cut) if not g.is_empty and len(ltree.query(g)) else g for g in clipped]

        # drop islets below the size cut-off
        min_area = a.ak_min_island_m2 if fips == "02" else a.min_island_m2
        cleaned = []
        for g in clipped:
            keep = [p for p in polygons_of(g) if p.area >= min_area]
            cleaned.append(MultiPolygon(keep) if keep else Polygon())

        # fill in tiny holes (stray ponds) left inside counties; islands are untouched, big lakes stay cut
        holes_before = sum(len(p.interiors) for g in cleaned for p in polygons_of(g))
        cleaned = fill_holes_keep_enclaves(cleaned, a.min_water_km2 * 1e6)
        holes_after = sum(len(p.interiors) for g in cleaned for p in polygons_of(g))
        if holes_before != holes_after:
            print(f"   filled in {holes_before - holes_after} tiny holes (under {a.min_water_km2:g} km2); {holes_after} kept")

        # named narrow rivers (Nansemond ...): cut them out again now, after the small-water and tiny-hole filters,
        # so those filters cannot turn them back into land
        nc = NAMED_RIVER_CUT["cut"]
        if nc is not None and not nc.is_empty:
            ntree = STRtree([nc])
            before = sum(g.area for g in cleaned if not g.is_empty)
            cleaned = [g.difference(nc) if not g.is_empty and len(ntree.query(g)) else g for g in cleaned]
            print(f"   named rivers cut after the filters: {(before - sum(g.area for g in cleaned if not g.is_empty))/1e6:.2f} km2 of land removed")

        # simplify all counties together so shared borders stay shared
        if a.tolerance_m > 0:
            try:
                cleaned = list(shapely.coverage_simplify(np.asarray(cleaned, dtype=object), a.tolerance_m))
            except Exception:
                cleaned = [g.simplify(a.tolerance_m, preserve_topology=True) for g in cleaned]

        # fit to a W-unit-wide viewBox, y flipped for SVG
        allb = unary_union([g for g in cleaned if not g.is_empty]).bounds
        x0, y0, x1, y1 = allb
        k = W / (x1 - x0)
        tf = lambda g: shapely.transform(g, lambda c: np.column_stack(((c[:, 0]-x0)*k, (y1-c[:, 1])*k)))
        entries = []
        for row, g in zip(grp.itertuples(), cleaned):
            d = geom_path(open_shared_edge_holes(tf(g), row.NAME)) if not g.is_empty else ""
            entries.append({"geoid": row.GEOID, "name": row.NAME, "namelsad": row.NAMELSAD, "d": d})
            if not d:
                print("   WARNING: no land found for", row.NAMELSAD)
        out[fips] = {"viewBox": f"0 0 {W} {round((y1-y0)*k)}", "scale": W / 800, "counties": entries}
        kb = sum(len(e["d"]) for e in entries) // 1000
        print(f"   {len(entries)} counties, {kb} KB, viewBox {out[fips]['viewBox']}")
        with open(cache, "w") as f:
            json.dump(out[fips], f, separators=(",", ":"))
        for e in entries:
            if e["name"] in ("Newport", "Calhoun"):
                print(f"   {e['name']}: {e['d'].count('M')} separate land pieces")

    # (each finished state is also saved on its own, so a crash or Ctrl-C never loses work)
    with open("map-data/counties-hires.json", "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print("\nWrote map-data/counties-hires.json")


if __name__ == "__main__":
    main()