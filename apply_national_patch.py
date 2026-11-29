#!/usr/bin/env python3
"""Stage 3b: add the national layout to the game.

Reads script.js and index.html and writes script.national.js and index.national.html next to them.
Your own files are never modified. Every replacement must match exactly the expected number of times,
otherwise nothing is written and the mismatch is reported (so a changed script.js is noticed, not guessed at).

    python3 apply_national_patch.py [folder-with-script.js-and-index.html]
"""
import sys, os

folder = sys.argv[1] if len(sys.argv) > 1 else "."
src = open(os.path.join(folder, "script.js"), encoding="utf-8").read()
html = open(os.path.join(folder, "index.html"), encoding="utf-8").read()
problems = []


def sub(text, old, new, count=1, label=""):
    n = text.count(old)
    if n != count:
        problems.append(f"{label or old[:60]!r}: expected {count} match(es), found {n}")
        return text
    return text.replace(old, new)


# ---- script.js ---------------------------------------------------------------------------------------------

# 1. create the national layout object (after the manifest states are registered, before the per-map labels)
src = sub(src, "(function addMapStateLabels() {", '''const NAT = (typeof window.createNationalGame === "function" ? window.createNationalGame : () => null)({
  stateData,
  dir: "maps/",
  threshold: 10,
  getMode: () => gameSettings.nationalLayout,
  cacheBust: () => MAP_CACHE_BUST,
  bind: el => bindCountyInteractivity(el),
  refreshCountyPaths: () => { countyPaths = document.querySelectorAll(".state-map .county"); },
  setLoading: on => {
    mapsLoadingCount += on ? 1 : -1;
    document.body.classList.toggle("maps-loading", mapsLoadingCount > 0);
  },
  onChange: () => queueSvgRefresh()
}) || {
  mount() {}, place() {}, update: () => false, ensure: () => Promise.resolve(), afterShow() {},
  markDone() {}, clearDone() {}, on: () => false, owns: () => false, svgFor: () => null, perStateKeys: k => k
};
NAT.mount(document.querySelector(".map-wrapper"));
(function addMapStateLabels() {''', label="glue before addMapStateLabels")

# 2. the setting
src = sub(src, "  statesPerRow: 2,\n  requireDiacritics: false,",
          '  statesPerRow: 2,\n  nationalLayout: "auto",\n  requireDiacritics: false,', label="DEFAULT_SETTINGS")
src = sub(src, "if (gameSettings.statesPerRow === undefined) gameSettings.statesPerRow = 2;",
          'if (gameSettings.statesPerRow === undefined) gameSettings.statesPerRow = 2;\n'
          'if (![\"auto\", \"on\", \"off\"].includes(gameSettings.nationalLayout)) gameSettings.nationalLayout = \"auto\";',
          label="nationalLayout validation")
src = sub(src, '  { id: "select-states-per-row", key: "statesPerRow", ...asSelect, after: () => updateMapGridColumns() },',
          '  { id: "select-states-per-row", key: "statesPerRow", ...asSelect, after: () => updateMapGridColumns() },\n'
          '  { id: "select-national-layout", key: "nationalLayout", read: el => el.value, write: (el, v) => { el.value = v; },\n'
          '    after: () => { if (!isGameActive && activeStateKeys.length) switchVisibleSvgMap(); } },',
          label="SETTING_CONTROLS entry")

# 3. helpers: the map for a state on the game screen, and map loading for the game screen
src = sub(src, 'const zoomBackdrop = document.createElement("div");', '''function stateSvg(key) {
  return NAT.svgFor(key) || document.getElementById(stateData[key]?.svgId);
}
async function ensureGameMaps(keys) {
  NAT.update(keys);
  await NAT.ensure();
  return ensureStateMaps(NAT.perStateKeys(keys));
}
const zoomBackdrop = document.createElement("div");''', label="stateSvg / ensureGameMaps")

# 4. switchVisibleSvgMap / applyMapDomOrder
src = sub(src, "function switchVisibleSvgMap() {\n  prefetchStateMaps(activeStateKeys);",
          "function switchVisibleSvgMap() {\n  NAT.update(activeStateKeys);\n  prefetchStateMaps(NAT.perStateKeys(activeStateKeys));",
          label="switchVisibleSvgMap prefetch")
src = sub(src, "    const targetSvg = document.getElementById(stateData[key]?.svgId);\n    if (targetSvg) {\n      targetSvg.style.display = \"block\";",
          "    const targetSvg = stateSvg(key);\n    if (targetSvg) {\n      targetSvg.style.display = \"block\";", label="switchVisibleSvgMap target")
src = sub(src, "      setupStateCallouts(key, targetSvg);\n    }\n  });\n  const domOrderedVisibleMaps = Array.from(currentSvgMaps).filter(map => visibleMaps.includes(map));",
          "      if (!NAT.owns(targetSvg)) setupStateCallouts(key, targetSvg);\n    }\n  });\n  NAT.afterShow(activeStateKeys);\n"
          "  const domOrderedVisibleMaps = Array.from(currentSvgMaps).filter(map => visibleMaps.includes(map));",
          label="switchVisibleSvgMap callouts")
src = sub(src, "    if (box) wrapper.appendChild(box);\n  });\n}\nfunction shouldUseDividerLayout() {",
          "    if (box) wrapper.appendChild(box);\n  });\n  NAT.place(wrapper);\n}\nfunction shouldUseDividerLayout() {",
          label="applyMapDomOrder")

# 5. game start / resume / review load the national map instead of every state's own map
src = sub(src, '    try { await ensureStateMaps(activeStateKeys); }\n    catch (err) { alert(',
          '    try { await ensureGameMaps(activeStateKeys); }\n    catch (err) { alert(', label="start game")
src = sub(src, "    await ensureStateMaps(activeStateKeys);\n    showScreen(\"screen-game\");",
          "    await ensureGameMaps(activeStateKeys);\n    showScreen(\"screen-game\");", label="resume game")
src = sub(src, '    try { await ensureStateMaps(activeStateKeys); }\n    catch (err) { msg.textContent = "Couldn\'t load the map data."; return; }',
          '    try { await (chosen.mode === "review" ? ensureGameMaps(activeStateKeys) : ensureStateMaps(activeStateKeys)); }\n'
          '    catch (err) { msg.textContent = "Couldn\'t load the map data."; return; }', label="learn start")

# 6. zoom, county list, jump-to-state, auto-zoom
src = sub(src, "  const svg = document.getElementById(stateData[stateKey]?.svgId);\n  const showing = !countyListPanel",
          "  const svg = stateSvg(stateKey);\n  const showing = !countyListPanel", label="toggleCountyListFor")
src = sub(src, "  const svg = document.getElementById(stateData[countyListState]?.svgId);\n  if (zoomedMap && svg)",
          "  const svg = stateSvg(countyListState);\n  if (zoomedMap && svg)", label="county list select")
src = sub(src, "  const svg = data && document.getElementById(data.svgId);", "  const svg = data && stateSvg(key);", label="jumpToStateMap")
src = sub(src, "  const svg = document.getElementById(stateData[currentTarget.stateKey]?.svgId);\n  if (!svg || zoomedMap === svg) return;",
          "  const svg = stateSvg(currentTarget.stateKey);\n  if (!svg || NAT.owns(svg) || zoomedMap === svg) return;", label="autoZoomToTarget")
src = sub(src, "toggleCountyListFor(Object.keys(stateData).find(k => stateData[k].svgId === svg.id));",
          "toggleCountyListFor(Object.keys(stateData).find(k => stateData[k].svgId === svg.id) || activeStateKeys[0]);", label="List button")

# 7. "state done" frame
src = sub(src, '      if (box) box.classList.add("state-done");', '      if (box) box.classList.add("state-done");\n      NAT.markDone(k);', label="state-done (end of game)")
src = sub(src, '  const box = document.querySelector(`.map-box[data-state="${stateKey}"]`);\n  if (box) box.classList.add("state-done");',
          '  const box = document.querySelector(`.map-box[data-state="${stateKey}"]`);\n  if (box) box.classList.add("state-done");\n  NAT.markDone(stateKey);',
          label="state-done (single state)")
src = sub(src, '  document.querySelectorAll(".map-box.state-done").forEach(b => b.classList.remove("state-done"));',
          '  document.querySelectorAll(".map-box.state-done").forEach(b => b.classList.remove("state-done"));\n  NAT.clearDone();',
          count=2, label="clear state-done")

# 8. the locator needs the state's own map: load it when only the national map is there
src = sub(src, "function openLocator(countyId) {", "function openLocator(countyId, retried) {", label="openLocator signature")
src = sub(src, "  const sourceSvg = document.getElementById(stateData[county.stateKey]?.svgId);\n  if (!sourceSvg) return;",
          "  const sourceSvg = document.getElementById(stateData[county.stateKey]?.svgId);\n  if (!sourceSvg) return;\n"
          "  if (!retried && !sourceSvg.querySelector(\".county\")) {\n"
          "    ensureStateMaps([county.stateKey]).then(() => openLocator(countyId, true)).catch(() => {});\n    return;\n  }",
          label="openLocator load")

# ---- index.html --------------------------------------------------------------------------------------------

html = sub(html, '<link rel="stylesheet" href="style.css">', '<link rel="stylesheet" href="style.css">\n<link rel="stylesheet" href="national-game.css">',
           label="css link")
html = sub(html, '<script src="script.js"></script>', '<script src="national-detail.js"></script>\n<script src="national-game.js"></script>\n<script src="script.js"></script>',
           label="script tags")
html = sub(html, '<div class="setting-item" id="setting-dividers-for-few-states">', '''<div class="setting-item" id="setting-national-layout">
<div class="setting-text">
<label for="select-national-layout">National Map Layout</label>
<p class="setting-desc">Draw the chosen states together on one map of the US, with the other states greyed out. Auto switches it on when you choose 10 or more states.</p>
</div>
<select id="select-national-layout">
<option value="auto">Auto (10+ states)</option>
<option value="on">Always</option>
<option value="off">Never</option>
</select>
</div>
<div class="setting-item" id="setting-dividers-for-few-states">''', label="settings block")

if problems:
    print("NOT WRITTEN. These replacements did not match:")
    for p in problems:
        print("  -", p)
    sys.exit(1)

open(os.path.join(folder, "script.national.js"), "w", encoding="utf-8").write(src)
open(os.path.join(folder, "index.national.html"), "w", encoding="utf-8").write(html)
print("wrote script.national.js and index.national.html")
