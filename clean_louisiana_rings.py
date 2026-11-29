#!/usr/bin/env python3
"""
clean_louisiana_rings.py - removes the 5 stray rings from Louisiana's v4 json (22_v4.json), so a rebuild no longer brings them back:
  - the Lake Pontchartrain Causeway (2 thin rings: St. Tammany + Jefferson)
  - the small island next to the causeway on the north shore (St. Tammany 16-point ring + Tangipahoa 4-point ring)
  - the triangle in Lake Maurepas (St. John the Baptist, 3 points)
Rings are matched by county + start point + point count, so nothing else can be hit, and running it twice is harmless.

  python3 clean_louisiana_rings.py 22_v4.json 22_v4_clean.json
"""
import json, re, sys

# county name: [(start x, start y, number of points), ...]
REMOVE = {
    "St. Tammany":          [(12007, 9752, 23), (11582, 9538, 16)],
    "Jefferson":            [(11868, 10729, 5)],
    "Tangipahoa":           [(11603, 9563, 4)],
    "St. John the Baptist": [(10786, 9932, 3)],
}

def points(chunk):
    m = re.match(r"M(-?\d+) (-?\d+)(.*)", chunk, re.S)
    n = 1 + len(re.findall(r"-?\d+ -?\d+", m.group(3))) if m else 0
    return (int(m.group(1)), int(m.group(2)), n) if m else None

def main(src, dst):
    data = json.load(open(src, encoding="utf-8")); removed = 0
    for c in data["counties"]:
        want = set(REMOVE.get(c["name"], []))
        if not want: continue
        keep = []
        for chunk in re.split(r"(?=M)", c["d"]):
            if chunk and points(chunk) in want: removed += 1; continue
            keep.append(chunk)
        c["d"] = "".join(keep)
    json.dump(data, open(dst, "w", encoding="utf-8"), separators=(",", ":"), ensure_ascii=False)
    print("removed %d of 5 rings -> %s" % (removed, dst))
    if removed not in (0, 5): print("WARNING: expected 5 (or 0 if already clean); check the file")

if __name__ == "__main__":
    if len(sys.argv) != 3: sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
