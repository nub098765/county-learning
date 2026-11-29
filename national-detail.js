/*
 * national-detail.js - loads the fine per-state shapes into the ONE national map.
 *
 * Same idea as the game's upgradeToFullDetail: only each county path's `d` is replaced (matched by id), so ids, classes,
 * found-state, listeners and data attributes never change. Detail files come from build_national_detail.py
 * (detail/<state>.js, each one: (window.__nationalDetail = window.__nationalDetail || {})["<state>"] = { "<county id>": "<d>" }).
 *
 *   const nd = NationalDetail.attach(svgElement, { dir: "detail/", version: "2026-11-27a", maxFull: 10 });
 *   await nd.show(["utah", "virginia"]);   // these states get fine shapes (at most maxFull of them), all others go back to coarse
 *   await nd.ensure("texas");              // sharpen one more state regardless of maxFull (e.g. the player zoomed into it)
 *   nd.release("texas");                   // back to coarse (frees the memory)
 *   nd.loaded()                            // -> ["utah", "virginia"]
 *   await nd.upgradeBase();                // once, before the first show(): swaps ALL counties from the lo layer to the mid layer
 *                                          // (svg-usa.js from build_national.py, ~3 MB, borders accurate to ~75 m). Without it, a fine state
 *                                          // sits next to coarse neighbours whose borders are straight chords up to ~1 km off, so a thin
 *                                          // strip of background shows between them when zoomed in.
 *
 * PER-COUNTY MODE (for "detail follows the camera"): only the counties you pass in have fine shapes, every other county is coarse.
 *   await nd.showCounties(["tazewell-va", "bland-va"]);   // exactly these counties fine, all others (not in a show()/ensure() state) coarse
 *   await nd.showCounties([]);                              // everything coarse again
 *   nd.fineCount()                                          // -> how many counties currently carry a fine shape
 * A state's file is loaded once, on the first county of it that is asked for, and its strings are kept in a small cache
 * (opts.maxStored states, default 8, least recently used go first) so panning back is instant. At most opts.maxFineCounties
 * (default 700) counties are fine at once; the ones listed first win. Don't mix this with show()/ensure() on the same state.
 *
 * State keys are the same as the data-state values on the national paths (lower case, underscores: "north_carolina").
 * Events on the svg: "nationaldetail" (detail: {loaded:[...]}) after every change.
 */
(function () {
  function attach(svg, opts) {
    opts = opts || {};
    const dir = opts.dir || "detail/", version = opts.version || String(Date.now()), maxFull = opts.maxFull || 10;
    const byId = new Map(); svg.querySelectorAll(".county").forEach(el => byId.set(el.dataset.countyId || el.id, el));
    const coarse = new Map();          // county id -> its coarse d, kept while a state is sharpened
    const sharp = new Map();           // state key -> [county ids] currently showing fine shapes
    const pending = new Map();         // state key -> Promise (in-flight load)

    function fetchState(key) {
      if (pending.has(key)) return pending.get(key);
      const p = new Promise((resolve, reject) => {
        const have = window.__nationalDetail && window.__nationalDetail[key];
        if (have) return resolve(have);
        const tag = document.createElement("script");
        tag.src = dir + key + ".js?v=" + version;
        tag.onload = () => { tag.remove(); const d = window.__nationalDetail && window.__nationalDetail[key]; d ? resolve(d) : reject(new Error(key + ": file had no detail")); };
        tag.onerror = () => { tag.remove(); reject(new Error("couldn't load " + tag.src)); };
        document.head.appendChild(tag);
      }).finally(() => pending.delete(key));
      pending.set(key, p); return p;
    }

    function ensure(key) {
      if (sharp.has(key)) return Promise.resolve();
      return fetchState(key).then(data => {
        if (sharp.has(key)) return;
        const ids = [];
        for (const id in data) {
          const el = byId.get(id); if (!el) continue;
          if (!coarse.has(id)) coarse.set(id, el.getAttribute("d"));
          el.setAttribute("d", data[id]); ids.push(id);
        }
        sharp.set(key, ids);
        if (window.__nationalDetail) delete window.__nationalDetail[key];    // the strings now live in the DOM
        changed();
      });
    }

    function release(key) {
      const ids = sharp.get(key); if (!ids) return;
      ids.forEach(id => { const el = byId.get(id), d = coarse.get(id); if (el && d != null) el.setAttribute("d", d); coarse.delete(id); });
      sharp.delete(key); changed();
    }

    function show(keys) {
      const want = [...new Set(keys)].slice(0, maxFull);
      [...sharp.keys()].filter(k => !want.includes(k)).forEach(release);
      return Promise.all(want.map(k => ensure(k).catch(err => { console.warn("[national-detail]", err.message); })));
    }

    // ---- per-county mode ----
    const store = new Map();           // state key -> { county id: fine d }, kept so single counties can be swapped in and out (LRU, maxStored states)
    const storeLoading = new Map();    // state key -> Promise
    const fineOn = new Set();          // county ids currently showing a fine shape because of showCounties()
    const maxStored = opts.maxStored || 8, maxFine = opts.maxFineCounties || 700;
    let wantIds = new Set();

    function stateOf(id) { const el = byId.get(id); return el ? el.dataset.state : null; }

    function loadStore(key) {
      if (store.has(key)) { const v = store.get(key); store.delete(key); store.set(key, v); return Promise.resolve(v); }   // touch = most recent
      if (storeLoading.has(key)) return storeLoading.get(key);
      const p = fetchState(key).then(data => {
        store.set(key, data);
        if (window.__nationalDetail) delete window.__nationalDetail[key];          // the cache holds it now
        trimStore();
        return data;
      }).finally(() => storeLoading.delete(key));
      storeLoading.set(key, p); return p;
    }
    function trimStore() {
      const needed = new Set(); wantIds.forEach(id => { const k = stateOf(id); if (k) needed.add(k); });
      for (const k of [...store.keys()]) { if (store.size <= maxStored) break; if (!needed.has(k)) store.delete(k); }
    }

    function applyCounties() {
      let touched = false;
      fineOn.forEach(id => {                                                      // counties that left the view (or whose state is now sharpened as a whole)
        const el = byId.get(id), whole = el && sharp.has(el.dataset.state);
        if (el && wantIds.has(id) && !whole) return;
        fineOn.delete(id); touched = true;
        if (el && !whole) { const d = coarse.get(id); if (d != null) el.setAttribute("d", d); coarse.delete(id); }
      });
      wantIds.forEach(id => {                                                     // counties that came into view
        if (fineOn.has(id)) return;
        const el = byId.get(id); if (!el) return;
        const k = el.dataset.state; if (sharp.has(k)) return;
        const data = store.get(k), d = data && data[id]; if (!d) return;          // its state file is not here (yet)
        if (!coarse.has(id)) coarse.set(id, el.getAttribute("d"));
        el.setAttribute("d", d); fineOn.add(id); touched = true;
      });
      if (touched) changed();
    }

    function showCounties(ids) {
      wantIds = new Set(Array.from(ids || []).slice(0, maxFine));
      const keys = new Set();
      wantIds.forEach(id => { const k = stateOf(id); if (k && !sharp.has(k)) keys.add(k); });
      applyCounties();                                                            // counties that left the view go coarse right away
      return Promise.all([...keys].map(k => loadStore(k).catch(err => { console.warn("[national-detail]", err.message); })))
        .then(applyCounties);                                                     // newest request wins: applyCounties always reads the latest wantIds
    }

    let baseP = null;
    function upgradeBase(name) {
      if (baseP) return baseP;
      name = name || "svg-usa";
      baseP = new Promise((resolve, reject) => {
        const tag = document.createElement("script");
        tag.src = (opts.baseDir || "") + name + ".js?v=" + version;
        tag.onload = () => { tag.remove(); resolve(); };
        tag.onerror = () => { tag.remove(); reject(new Error("couldn't load " + tag.src)); };
        document.head.appendChild(tag);
      }).then(() => {
        const text = window.__stateMaps && window.__stateMaps[name]; if (!text) throw new Error(name + ".js had no map data");
        delete window.__stateMaps[name];
        const tmp = document.createElement("div"); tmp.innerHTML = text;
        tmp.querySelectorAll("path.county").forEach(full => {
          const el = byId.get(full.id); if (!el) return;
          if (coarse.has(full.id)) coarse.set(full.id, full.getAttribute("d")); else el.setAttribute("d", full.getAttribute("d"));
        });
        const b0 = svg.querySelector(".state-borders"), b1 = tmp.querySelector(".state-borders");
        if (b0 && b1) b0.setAttribute("d", b1.getAttribute("d"));
        changed();
      }).catch(err => { baseP = null; console.warn("[national-detail]", err.message); });
      return baseP;
    }

    function changed() { svg.dispatchEvent(new CustomEvent("nationaldetail", { detail: { loaded: [...sharp.keys()] } })); }
    return { show, ensure, release, upgradeBase, showCounties, loaded: () => [...sharp.keys()], fineCount: () => fineOn.size, stored: () => [...store.keys()] };
  }
  window.NationalDetail = { attach };
})();
