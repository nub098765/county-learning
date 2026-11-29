/* national-game.js
 *
 * "True positions" layout for the game screen: the selected states are drawn together on ONE map of the US
 * (cropped to the selection), every other state greyed out and unclickable. Loaded BEFORE script.js.
 *
 * It does not touch the per-state maps. script.js asks it three things:
 *   NAT.update(keys)        decide whether the national layout is in effect for these states (and start loading it)
 *   NAT.svgFor(key)         the shared national <svg> if that state is drawn there, else null (use its own map)
 *   NAT.afterShow(keys)     once the map is visible: grey out the other states, crop the view, load fine detail
 * The layout is "auto" (on when >= 10 states are chosen), "on" (always) or "off" (never): setting nationalLayout.
 *
 * Files it loads (same folder as the per-state maps, ctx.dir):
 *   svg-usa.lo.js   coarse national map (falls back to svg-usa.js if there is no .lo file)
 *   detail/*.js     fine per-state shapes, through national-detail.js (window.NationalDetail), if that is loaded
 */
(function () {
  "use strict";
  const SVG_ID = "svg-usa";
  const NON_NATIONAL = /^(puerto_rico|guam|american_samoa|northern_mariana_islands|(us_|united_states_)?virgin_islands|united_states_minor_outlying_islands)$/;

  window.createNationalGame = function createNationalGame(ctx) {
    const stateData = ctx.stateData;
    const dir = ctx.dir || "maps/";
    const threshold = ctx.threshold || 10;
    let box = null, svg = null, wrapperEl = null;
    let active = false;          // the national layout is in effect (decided by update())
    let failed = false;          // the national files could not be loaded -> everything falls back to per-state maps
    let loaded = false, loadPromise = null;
    let fullVB = null;           // [x, y, w, h] of the whole national map
    let byId = null, owner = null;
    let coverCache = {};
    let dimSig = "", fitSig = "";
    let nd = null, ndBase = null;
    const doneKeys = new Set();

    function mode() {
      const m = ctx.getMode && ctx.getMode();
      return m === "on" || m === "off" ? m : "auto";
    }
    function covers(key) {
      if (!stateData[key] || NON_NATIONAL.test(key)) return false;
      if (!loaded) return true;
      if (key in coverCache) return coverCache[key];
      return (coverCache[key] = stateData[key].counties.some(c => byId.has(c.id)));
    }
    function decide(keys) {
      const m = mode();
      if (m === "off") return false;
      if (!keys.some(k => stateData[k] && !NON_NATIONAL.test(k))) return false;
      return m === "on" || keys.length >= threshold;
    }

    function mount(wrapper) {
      if (box || !wrapper) return;
      wrapperEl = wrapper;
      box = document.createElement("div");
      box.className = "map-box national-box hidden";
      box.id = "national-box";
      box.dataset.state = "_national";
      svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("id", SVG_ID);
      svg.setAttribute("class", "state-map nat-svg hidden");
      svg.setAttribute("viewBox", "0 0 1000 620");
      svg.setAttribute("width", "100%");
      svg.setAttribute("aria-label", "Map of the United States counties");
      box.appendChild(svg);
      wrapper.appendChild(box);   // attached on purpose: script.js binds its zoom/long-press handlers to every .state-map at start-up
    }

    // The national box is only in the page while the layout is in effect, and then FIRST in the map wrapper, so
    // document.getElementById(countyId) finds the national county rather than a same-id county of a per-state map.
    function place(wrapper) {
      wrapper = wrapper || wrapperEl;
      if (!box || !wrapper) return;
      const attached = box.parentNode === wrapper;
      if (active) {
        if (wrapper.firstElementChild !== box) wrapper.prepend(box);
      } else if (box.parentNode) box.remove();
      wrapper.classList.toggle("has-national", active);
      if (active !== attached) ctx.refreshCountyPaths();
    }

    // on the wrapper (not the box) so the wrapper's own width rule in national-game.css can use it too
    function setAspect(ratio) {
      (wrapperEl || box).style.setProperty("--nat-aspect", Math.min(3, Math.max(0.5, ratio)).toFixed(4));
    }

    function loadText(name) {
      return new Promise((resolve, reject) => {
        const tag = document.createElement("script");
        tag.src = `${dir}${name}.js?v=${ctx.cacheBust ? ctx.cacheBust() : ""}`;
        tag.onload = () => { tag.remove(); resolve(); };
        tag.onerror = () => { tag.remove(); reject(new Error(`couldn't load ${tag.src}`)); };
        document.head.appendChild(tag);
      }).then(() => {
        const maps = window.__stateMaps || {};
        const text = maps[name];
        if (!text) throw new Error(`${name}.js loaded but had no map data`);
        delete maps[name];
        return text;
      });
    }

    function install(text) {
      const open = text.indexOf("<svg");
      const tagEnd = open < 0 ? -1 : text.indexOf(">", open);
      const end = text.lastIndexOf("</svg>");
      if (open < 0 || tagEnd < 0 || end < tagEnd) throw new Error("unexpected national map file format");
      const vb = /viewBox\s*=\s*"([^"]+)"/.exec(text.slice(open, tagEnd + 1));
      if (vb) {
        svg.setAttribute("viewBox", vb[1]);
        fullVB = vb[1].trim().split(/[\s,]+/).map(Number);
        if (fullVB.length === 4 && fullVB[3] > 0) setAspect(fullVB[2] / fullVB[3]);
      }
      svg.insertAdjacentHTML("beforeend", text.slice(tagEnd + 1, end));
      svg.dataset.detail = "national";          // upgradeToFullDetail() leaves it alone
      owner = new Map();
      Object.keys(stateData).forEach(k => stateData[k].counties.forEach(c => owner.set(c.id, k)));
      byId = new Map();
      svg.querySelectorAll(".county").forEach(el => {
        byId.set(el.dataset.countyId || el.id, el);
        ctx.bind(el);
      });
      if (!byId.size) throw new Error("the national map has no .county paths");
      let missing = 0;
      owner.forEach((k, id) => { if (!byId.has(id) && !NON_NATIONAL.test(k)) missing++; });
      if (missing) console.info(`[national-map] ${missing} game counties have no shape in the national map`);
      loaded = true;
      coverCache = {};
      ctx.refreshCountyPaths();   // script.js keeps a list of every county element for its reset loops: it must include these
      attachDetail();
    }

    function attachDetail() {
      const ND = window.NationalDetail;
      if (!ND || typeof ND.attach !== "function") return;
      try {
        nd = ND.attach(svg, { dir: dir + "detail/", maxFull: 10, maxStored: 8, maxFineCounties: 700 });
        ndBase = Promise.resolve(nd && nd.upgradeBase ? nd.upgradeBase() : null).catch(() => {});
      } catch (e) { nd = null; console.warn("[national-map] detail loader failed:", e); }
    }

    function startLoad() {
      if (loadPromise) return loadPromise;
      ctx.setLoading(true);
      loadPromise = loadText("svg-usa.lo")
        .catch(() => loadText("svg-usa"))
        .then(install)
        .catch(err => {
          failed = true; active = false;
          console.warn("[national-map] not available, using the per-state maps:", err);
        })
        .then(() => { ctx.setLoading(false); if (ctx.onChange) ctx.onChange(); });
      return loadPromise;
    }

    function update(keys) {
      active = !failed && decide(keys || []);
      if (active) startLoad();
      return active;
    }
    function ensure() {
      return active && loadPromise ? loadPromise : Promise.resolve();
    }

    function applyDim(set) {
      byId.forEach((el, id) => {
        const k = owner.get(id);
        el.classList.toggle("nat-off", !(k && set.has(k)));
      });
    }
    function fit(cov) {
      if (!cov.length || !fullVB || fullVB.length !== 4) return false;
      const want = new Set(cov);
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, n = 0;
      byId.forEach((el, id) => {
        const k = owner.get(id);
        if (!k || !want.has(k)) return;
        let b;
        try { b = el.getBBox(); } catch (e) { return; }
        if (!b || (!b.width && !b.height)) return;
        x0 = Math.min(x0, b.x); y0 = Math.min(y0, b.y);
        x1 = Math.max(x1, b.x + b.width); y1 = Math.max(y1, b.y + b.height);
        n++;
      });
      if (!n || !isFinite(x0 + y0 + x1 + y1)) return false;   // not rendered yet: try again on the next call
      const pad = Math.max(x1 - x0, y1 - y0) * 0.05;
      const [fx, fy, fw, fh] = fullVB;
      x0 = Math.max(fx, x0 - pad); y0 = Math.max(fy, y0 - pad);
      x1 = Math.min(fx + fw, x1 + pad); y1 = Math.min(fy + fh, y1 + pad);
      const w = x1 - x0, h = y1 - y0;
      if (!(w > 0 && h > 0)) return false;
      svg.setAttribute("viewBox", `${x0.toFixed(1)} ${y0.toFixed(1)} ${w.toFixed(1)} ${h.toFixed(1)}`);
      setAspect(w / h);
      return true;
    }
    // ---- fine detail follows the camera, county by county (like a web map) ----
    // At or beyond detailZoom (5x the whole-US view) the counties on screen (plus a margin, so panning doesn't pop) get their fine
    // shape; every other county stays coarse. Zoom out and everything goes back to coarse.
    const detailZoom = ctx.detailZoom || 5;
    const alwaysFine = ctx.alwaysFine || ["jefferson-la", "st-charles", "lafourche", "st-john-the-baptist"];   // Lake Salvador area
    let countyBoxes = null;     // [id, x0, y0, x1, y1] in map units, measured once from the coarse shapes
    let lastCamSig = "", appliedCamSig = "", shownSig = "";
    function measureCounties() {
      const out = [];
      byId.forEach((el, id) => {
        let r;
        try { r = el.getBBox(); } catch (e) { return; }
        if (r && (r.width || r.height)) out.push([id, r.x, r.y, r.x + r.width, r.y + r.height]);
      });
      if (out.length) countyBoxes = out;
      return !!countyBoxes;
    }
    // how many times closer than the whole-US view the camera is: the zoom control's level, times how much the crop to the chosen states already magnifies
    function effectiveZoom() {
      let z = 1;
      try { z = Number(ctx.getZoom && ctx.getZoom()) || 1; } catch (e) { z = 1; }
      const vb = svg.viewBox && svg.viewBox.baseVal;
      const crop = fullVB && vb && vb.width && vb.height ? Math.max(fullVB[2] / vb.width, fullVB[3] / vb.height) : 1;
      return z * Math.max(1, crop);
    }
    function countiesInView() {
      const r = svg.getBoundingClientRect();
      if (!r.width || !r.height) return null;
      const sx0 = Math.max(r.left, 0), sy0 = Math.max(r.top, 0);
      const sx1 = Math.min(r.right, window.innerWidth), sy1 = Math.min(r.bottom, window.innerHeight);
      if (sx1 <= sx0 || sy1 <= sy0) return null;
      const m = svg.getScreenCTM();
      if (!m) return null;
      const inv = m.inverse();
      const a = new DOMPoint(sx0, sy0).matrixTransform(inv), c = new DOMPoint(sx1, sy1).matrixTransform(inv);
      let vx0 = Math.min(a.x, c.x), vx1 = Math.max(a.x, c.x), vy0 = Math.min(a.y, c.y), vy1 = Math.max(a.y, c.y);
      const mx = (vx1 - vx0) * 0.15, my = (vy1 - vy0) * 0.15;       // a margin of 15%: counties just off screen are ready when you pan
      vx0 -= mx; vx1 += mx; vy0 -= my; vy1 += my;
      const cx = (vx0 + vx1) / 2, cy = (vy0 + vy1) / 2, hits = [];
      for (const b of countyBoxes) {
        if (b[3] < vx0 || b[1] > vx1 || b[4] < vy0 || b[2] > vy1) continue;
        hits.push([b[0], Math.abs((b[1] + b[3]) / 2 - cx) + Math.abs((b[2] + b[4]) / 2 - cy)]);
      }
      hits.sort((p, q) => p[1] - q[1]);                               // nearest the centre first (the loader keeps at most ~700)
      return hits.map(h => h[0]);
    }
    function cameraTick() {
      if (!active || !loaded || !nd || !svg.getClientRects().length) return;
      if (typeof nd.showCounties !== "function") { if (!cameraTick.warned) { cameraTick.warned = true; console.warn("[national-map] national-detail.js has no showCounties(): use the updated file"); } return; }
      const r = svg.getBoundingClientRect(), z = effectiveZoom();
      const sig = [r.left, r.top, r.width, r.height, svg.getAttribute("viewBox"), window.innerWidth, window.innerHeight, svg.parentNode && svg.parentNode.scrollLeft, svg.parentNode && svg.parentNode.scrollTop, z.toFixed(2)].map(v => (typeof v === "number" ? Math.round(v) : v)).join("|");
      if (sig !== lastCamSig) { lastCamSig = sig; return; }          // still moving: wait until the camera has settled
      if (sig === appliedCamSig) return;
      appliedCamSig = sig;
      let ids = [];
      if (z >= detailZoom) {
        if (!countyBoxes && !measureCounties()) return;
        ids = countiesInView() || [];
      }
      // counties that always get their fine shape, even zoomed all the way out: the coarse Census layer still has
      // errors here (the wedge of Jefferson Parish in Lake Salvador), and the fine Louisiana data has them fixed.
      // They go first, so the loader's county cap never drops them.
      if (alwaysFine.length) ids = alwaysFine.concat(ids.filter(id => !alwaysFine.includes(id)));
      const key = ids.join(",");
      if (key === shownSig) return;
      shownSig = key;
      ndBase.then(() => { try { return nd.showCounties(ids); } catch (e) { console.warn("[national-map] detail:", e); } });
    }
    setInterval(cameraTick, 250);
    function afterShow(keys) {
      if (!active || !loaded) return;
      const cov = (keys || []).filter(covers).sort();
      const sig = cov.join(",");
      if (sig !== dimSig) { applyDim(new Set(cov)); dimSig = sig; }
      if (sig !== fitSig && fit(cov)) fitSig = sig;
    }

    function markDone(key) {
      if (!loaded || !covers(key)) return;
      doneKeys.add(key);
      byId.forEach((el, id) => { if (owner.get(id) === key) el.classList.add("nat-done"); });
    }
    function clearDone() {
      if (!doneKeys.size) return;
      doneKeys.clear();
      byId.forEach(el => el.classList.remove("nat-done"));
    }

    return {
      mount, place, update, ensure, afterShow, markDone, clearDone,
      on: () => active,
      owns: el => !!svg && el === svg,
      svgFor: key => (active && covers(key) ? svg : null),
      perStateKeys: keys => (active ? keys.filter(k => !covers(k)) : keys),
    };
  };
})();