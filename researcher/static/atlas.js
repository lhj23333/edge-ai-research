(() => {
  const $ = s => document.querySelector(s);
  const $$ = s => [...document.querySelectorAll(s)];
  const SVG_NS = "http://www.w3.org/2000/svg";
  const app = $("#atlas-app");
  if (!app) return;

  if (!localStorage.getItem("researcher.sidebar") && window.innerWidth > 900) {
    document.documentElement.classList.add("sidebar-collapsed");
  }

  // ── Application State ───────────────────────────────────────────────────
  const urlParams = new URLSearchParams(location.search);
  const initialId = Number(app.dataset.entity) || null;
  const topologyKinds = new Set(JSON.parse(app.dataset.topologyKinds));
  const ecosystemTabs = JSON.parse(app.dataset.ecosystemTabs);
  const state = {
    mode: app.dataset.view,
    sankeyStage: urlParams.get("stage_view") || (app.dataset.chip ? "focus" : "macro"),
    highlightChip: app.dataset.chip || "",
    focusChip: app.dataset.chip || "",
    focusModBucket: "",
    focusSort: "score",
    drawerGroupBy: "type",
    drawerFilterKey: "",
    hoverDevice: null,
    drill: { chipKey: app.dataset.chip || "", modKey: "", devKey: "" },
    topoEntityId: app.dataset.view === "topology" ? initialId : null,
    topoTab: 0,
    topoZoom: 1,
    topoAllModels: false,
    topoData: null,
    eco: {
      tab: ["models", "vendors"].includes(urlParams.get("eco_tab")) ? urlParams.get("eco_tab") : "software",
      q: "",
      ecosystemFilter: "",
      categoryFilter: "",
      taskFilter: "",
      vendorTierFilter: "",
      selectedId: app.dataset.view === "ecosystem" ? initialId : null,
      data: null,
    },
    filters: JSON.parse(app.dataset.filters),
    basket: new Map(JSON.parse(app.dataset.basket).map(item => [item.id, item])),
    atlas: null,
    atlasQuery: "",
  };

  // 视图共用加载状态，切换后旧请求不能覆盖当前页面或提前关闭加载提示。
  let viewReqId = 0;
  let evidenceReqId = 0;
  let basketReqId = 0;
  let searchReqId = 0;
  let searchTimer = null;

  // ── DOM & SVG Helpers (100% CSP-safe: zero inline style attributes) ─────
  function el(tag, cls = "", text = "") {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== "" && text !== null && text !== undefined) node.textContent = String(text);
    return node;
  }

  function btn(label, onClick, cls = "atlas-btn") {
    const b = el("button", cls, label);
    b.type = "button";
    if (onClick) b.addEventListener("click", onClick);
    return b;
  }

  function svgEl(tag, attrs = {}, text = "") {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) node.setAttribute(k, String(v));
    }
    if (text !== "" && text !== null && text !== undefined) node.textContent = String(text);
    return node;
  }

  function truncate(str, max) {
    if (!str) return "";
    const chars = [...String(str)];
    let units = 0;
    let out = "";
    for (const ch of chars) {
      units += /[\u3000-\u9fff\uff00-\uffef]/.test(ch) ? 1.85 : 1;
      if (units > max) return out + "…";
      out += ch;
    }
    return out;
  }

  function showNotice(msg) {
    const box = $("#atlas-notice");
    box.textContent = typeof msg === "string" ? msg : (msg?.message || "操作失败，请稍后重试。");
    box.hidden = false;
  }

  function clearNotice() {
    $("#atlas-notice").hidden = true;
  }

  async function api(path, options) {
    const res = await fetch("/api/industry/" + path, options);
    if (!res.ok) {
      const detail = res.headers.get("content-type")?.includes("json")
        ? (await res.json()).detail
        : await res.text();
      throw new Error(typeof detail === "string" ? detail : "数据加载失败");
    }
    return res.json();
  }

  function syncUrl() {
    const url = new URL(location.href);
    const p = new URLSearchParams({ view: state.mode });
    if (state.mode === "sankey" && state.focusChip && state.sankeyStage !== "macro") {
      p.set("chip", state.focusChip);
      p.set("stage_view", state.sankeyStage);
    } else if (state.mode === "drilldown" && state.drill.chipKey) {
      p.set("chip", state.drill.chipKey);
    } else if (state.mode === "ecosystem") {
      if (state.eco.tab !== "software") p.set("eco_tab", state.eco.tab);
      if (state.eco.selectedId) p.set("entity", String(state.eco.selectedId));
    }
    if (state.mode === "topology" && state.topoEntityId) {
      p.set("entity", String(state.topoEntityId));
    }
    if (state.filters.chip_role !== "discrete") p.set("chip_role", state.filters.chip_role);
    if (state.filters.scope !== "all") p.set("scope", state.filters.scope);
    if (state.filters.evidence !== "published") p.set("evidence", state.filters.evidence);
    if (state.filters.include_pending) p.set("include_pending", "1");
    for (const k of ["task", "software", "stage", "host"]) {
      if (state.filters[k]) p.set(k, state.filters[k]);
    }
    for (const id of state.basket.keys()) p.append("id", String(id));
    url.search = p;
    window.history.replaceState(null, "", url);
  }

  // ── Mode Switching & Header Context ─────────────────────────────────────
  function openEntity(id, kind) {
    if (topologyKinds.has(kind)) {
      setMode("topology", { entityId: id });
    } else if (ecosystemTabs[kind]) {
      setMode("ecosystem", { ecoTab: ecosystemTabs[kind], ecoSelectedId: id });
    } else {
      window.location.href = "/map/entity/" + id;
    }
  }

  function setMode(mode, opts = {}) {
    if (mode === "topology" && !opts.entityId && state.mode === "drilldown") {
      state.topoEntityId = pickDefaultTopologyEntity();
    }
    state.mode = mode;
    if (opts.chipKey) {
      state.highlightChip = opts.chipKey;
      state.focusChip = opts.chipKey;
      state.drill.chipKey = opts.chipKey;
    }
    if (opts.sankeyStage) state.sankeyStage = opts.sankeyStage;
    if (opts.entityId) state.topoEntityId = opts.entityId;
    if (opts.ecoTab) {
      selectEco(opts.ecoTab, opts.ecoSelectedId, opts.ecoTier);
    }
    if (opts.resetFocus) {
      state.sankeyStage = "macro";
      state.focusChip = "";
      state.focusModBucket = "";
      state.drawerFilterKey = "";
      state.hoverDevice = null;
    }
    syncModeChrome();
    syncUrl();
    loadView();
  }

  function loadView() {
    if (state.mode === "ecosystem") return loadEcosystem();
    if (state.mode === "topology" && state.topoEntityId) return loadTopology(state.topoEntityId);
    return loadAtlas();
  }

  function pickDefaultTopologyEntity() {
    const data = state.atlas;
    if (!data) return null;
    const selected = data.devices.find(d => d.key === state.drill.devKey);
    const module = data.modules.find(m => m.key === state.drill.modKey);
    const chip = state.focusChip || state.highlightChip;
    return selected?.id || module?.id || data.devices.find(d => d.chip_keys.includes(chip))?.id ||
      data.modules.find(m => m.chip_keys.includes(chip))?.id || data.chips.find(c => c.key === chip)?.id ||
      data.devices[0]?.id || data.modules[0]?.id || data.chips[0]?.id || null;
  }

  function syncModeChrome() {
    for (const b of $$("#mode-tabs .mode-tab")) {
      b.setAttribute("aria-pressed", String(b.dataset.mode === state.mode));
    }
    const tagMap = { macro: "宏观流向", focus: "局部展开", drawer: "图 + 表联动" };
    $("#sankey-mode-tag").textContent = tagMap[state.sankeyStage] || "宏观流向";

    $("#view-sankey").hidden = state.mode !== "sankey";
    $("#view-drilldown").hidden = state.mode !== "drilldown";
    $("#view-topology").hidden = state.mode !== "topology";
    $("#view-ecosystem").hidden = state.mode !== "ecosystem";
    $("#atlas-filters").hidden =
      state.mode === "topology" ||
      state.mode === "ecosystem" ||
      (state.mode === "sankey" && state.sankeyStage !== "macro");

    const pill = $("#atlas-context-pill");
    pill.replaceChildren();
    if (state.mode === "sankey" && state.sankeyStage !== "macro" && state.atlas) {
      const chip = state.atlas.chips.find(c => c.key === state.focusChip);
      pill.hidden = false;
      pill.append(
        el("strong", "", chip ? chip.name : "局部展开"),
        btn("← 恢复全行业桑基", () => {
          state.sankeyStage = "macro";
          state.focusModBucket = "";
          state.drawerFilterKey = "";
          state.hoverDevice = null;
          syncModeChrome();
          syncUrl();
          renderSankey();
        }, "")
      );
    } else if (state.mode === "topology" && state.topoData) {
      const roleTag = state.topoData.entity.subject_role === "chip"
        ? "芯片拓扑"
        : state.topoData.entity.subject_role === "module"
          ? "模组拓扑"
          : "单机拆解";
      pill.hidden = false;
      pill.append(
        el("strong", "", `${state.topoData.entity.name} · ${roleTag}`),
        btn("← 生态下钻", () => setMode("drilldown"), ""),
        btn("← 产业格局", () => setMode("sankey", { resetFocus: true }), "")
      );
    } else {
      pill.hidden = true;
    }
  }

  // ── Filter Controls (Balanced Vendor-Grouped Software + Real Evidence) ──
  function populateFilterOptions(opts) {
    const syncSelect = (selId, items, placeholder, current) => {
      const sel = $(selId);
      sel.replaceChildren(new Option(placeholder, ""));
      for (const item of items || []) sel.add(new Option(item, item));
      if (current && !(items || []).includes(current)) sel.add(new Option(current, current));
      sel.value = current;
      sel.closest(".filter-pill")?.classList.toggle("is-active", Boolean(current));
    };

    $("#f-chip-role").value = state.filters.chip_role;
    $("#f-scope").value = state.filters.scope;
    $("#f-scope").closest(".filter-pill")?.classList.toggle("is-active", state.filters.scope !== "all");
    $("#f-evidence").value = state.filters.evidence;
    $("#f-evidence").closest(".filter-pill")?.classList.toggle("is-active", state.filters.evidence !== "published");
    $("#f-pending").checked = state.filters.include_pending;

    syncSelect("#f-task", opts.tasks, "全部能力", state.filters.task);
    syncSelect("#f-stage", opts.stages, "全部阶段", state.filters.stage);
    syncSelect("#f-host", opts.hosts, "全部架构", state.filters.host);

    // Populate balanced vendor-grouped software dropdown (<optgroup>)
    const swSel = $("#f-software");
    swSel.replaceChildren(new Option("全部软件", ""));
    const seen = new Set();
    for (const grp of opts.software_groups || []) {
      const og = document.createElement("optgroup");
      og.label = grp.group;
      for (const it of grp.items) {
        og.append(new Option(it.label, it.value));
        seen.add(it.value);
      }
      swSel.append(og);
    }
    if (state.filters.software && !seen.has(state.filters.software)) {
      swSel.add(new Option(state.filters.software, state.filters.software));
    }
    swSel.value = state.filters.software;
    swSel.closest(".filter-pill")?.classList.toggle("is-active", Boolean(state.filters.software));

    const hasFilters =
      state.filters.chip_role !== "discrete" ||
      state.filters.scope !== "all" ||
      state.filters.evidence !== "published" ||
      state.filters.include_pending ||
      Boolean(state.filters.task || state.filters.software || state.filters.stage || state.filters.host);
    $("#f-clear").hidden = !hasFilters;
  }

  async function loadAtlas() {
    const ticket = ++viewReqId;
    app.setAttribute("aria-busy", "true");
    clearNotice();
    try {
      const query = new URLSearchParams(state.filters).toString();
      const data = state.atlasQuery === query ? state.atlas : await api("atlas?" + query);
      if (ticket !== viewReqId) return;
      state.atlas = data;
      state.atlasQuery = query;
      populateFilterOptions(data.filter_options);
      $("#f-updated").textContent = data.kpis.updated_at ? "更新于 " + data.kpis.updated_at : "已同步本地库";

      const chipKeys = new Set(data.chips.map(c => c.key));
      const firstActive = data.chips.find(c => !c.is_pending) || data.chips[0];
      if (!state.highlightChip || !chipKeys.has(state.highlightChip)) {
        state.highlightChip = firstActive ? firstActive.key : "";
      }
      if (state.focusChip && !chipKeys.has(state.focusChip)) {
        state.focusChip = firstActive ? firstActive.key : "";
        if (!state.focusChip) state.sankeyStage = "macro";
      }
      if (!state.drill.chipKey || !chipKeys.has(state.drill.chipKey)) {
        state.drill.chipKey = firstActive ? firstActive.key : "";
        state.drill.modKey = "";
        state.drill.devKey = "";
      }

      syncModeChrome();
      if (state.mode === "sankey") renderSankey();
      else if (state.mode === "drilldown") renderDrilldown();
      else if (state.mode === "topology") {
        await loadTopology(state.topoEntityId || pickDefaultTopologyEntity());
      }
    } catch (err) {
      if (ticket === viewReqId) showNotice(err);
    } finally {
      if (ticket === viewReqId) app.setAttribute("aria-busy", "false");
    }
  }

  // ═════════════════════════════════════════════════════════════════════════
  // MODE 1: MACRO SANKEY + FOCUS EXPAND + SPLIT BREAKDOWN DRAWER
  // ═════════════════════════════════════════════════════════════════════════
  function renderSankey() {
    const data = state.atlas;
    if (!data) return;
    const view = $("#view-sankey");
    view.dataset.sankeyMode = state.sankeyStage;
    $("#chip-switch-popover").hidden = true;

    const hasChips = data.chips.length > 0;
    $("#sankey-empty").hidden = hasChips;
    $("#sankey-svg").toggleAttribute("hidden", !hasChips);
    if (!hasChips) {
      $("#sankey-svg").replaceChildren();
      $("#sankey-col-headers").replaceChildren();
      $("#sankey-footer").replaceChildren();
      const empty = $("#sankey-empty");
      empty.replaceChildren(
        el("strong", "", "当前筛选条件下暂无匹配的芯片与产业链数据"),
        el("span", "", "可放宽设备口径、证据口径或横切维度筛选，或在资料维护中补充公开原文。"),
        btn("重置全部筛选", resetFilters, "atlas-btn primary")
      );
      $("#sankey-kpis").hidden = true;
      $("#sankey-focus-bar").hidden = true;
      $("#sankey-banner").hidden = true;
      $("#sankey-compact-bar").hidden = true;
      $("#sankey-drawer").hidden = true;
      return;
    }

    if (state.sankeyStage === "macro") renderSankeyMacro(data);
    else if (state.sankeyStage === "focus") renderSankeyFocus(data);
    else renderSankeyDrawer(data);
  }

  function ribbonPath(x0, y0t, y0b, x1, y1t, y1b) {
    const mx = (x0 + x1) / 2;
    return `M ${x0} ${y0t} C ${mx} ${y0t}, ${mx} ${y1t}, ${x1} ${y1t} L ${x1} ${y1b} C ${mx} ${y1b}, ${mx} ${y0b}, ${x0} ${y0b} Z`;
  }

  function addSankeyGradients(svg) {
    const defs = svgEl("defs");
    const grads = [
      ["g-c1-c2", "#818cf8", "#34d399", 0.42, 0.46],
      ["g-c2-c3", "#34d399", "#fbbf24", 0.40, 0.44],
      ["g-c3-c4", "#fbbf24", "#f472b6", 0.38, 0.44],
      ["g-hi-1", "#38bdf8", "#34d399", 0.72, 0.72],
      ["g-hi-2", "#34d399", "#fbbf24", 0.68, 0.70],
      ["g-hi-3", "#fbbf24", "#f472b6", 0.65, 0.72],
      ["g-cyan", "#38bdf8", "#38bdf8", 0.85, 0.80],
      ["g-tail", "#34d399", "#94a3b8", 0.28, 0.34],
      ["g-uncl", "#64748b", "#475569", 0.24, 0.26],
      ["g-uncl-hi", "#94a3b8", "#64748b", 0.44, 0.44],
    ];
    for (const [id, c1, c2, o1, o2] of grads) {
      const lg = svgEl("linearGradient", { id, x1: "0%", y1: "0%", x2: "100%", y2: "0%" });
      lg.append(
        svgEl("stop", { offset: "0%", "stop-color": c1, "stop-opacity": o1 }),
        svgEl("stop", { offset: "100%", "stop-color": c2, "stop-opacity": o2 })
      );
      defs.append(lg);
    }
    svg.append(defs);
  }

  function stackColumn(items, totalH, gap, minH, weightFn) {
    if (!items.length) return [];
    const usable = Math.max(0, totalH - gap * (items.length - 1));
    const weights = items.map(x => Math.max(1, weightFn(x)));
    const rawTotal = weights.reduce((a, b) => a + b, 0);
    const base = Math.min(minH, usable / items.length);
    const remaining = usable - base * items.length;
    const out = [];
    let y = 0;
    items.forEach((item, i) => {
      const h = base + remaining * weights[i] / rawTotal;
      out.push({ item, y, h });
      y += h + gap;
    });
    return out;
  }

  function drawRibbonLayer(g, edges, srcMap, dstMap, fillFn, onClick) {
    const outGroups = new Map();
    const inGroups = new Map();
    for (const e of edges) {
      if (!srcMap.has(e.source) || !dstMap.has(e.target)) continue;
      (outGroups.get(e.source) || outGroups.set(e.source, []).get(e.source)).push(e);
      (inGroups.get(e.target) || inGroups.set(e.target, []).get(e.target)).push(e);
    }
    const outSpan = new Map();
    for (const [sid, list] of outGroups) {
      list.sort((a, b) => dstMap.get(a.target).y - dstMap.get(b.target).y);
      const box = srcMap.get(sid);
      const pad = Math.min(8, box.h * 0.12);
      for (const span of stackColumn(list, box.h - pad * 2, 0, 2.5, e => e.weight)) {
        const top = box.y + pad + span.y;
        outSpan.set(span.item, [top, top + span.h]);
      }
    }
    const inSpan = new Map();
    for (const [tid, list] of inGroups) {
      list.sort((a, b) => srcMap.get(a.source).y - srcMap.get(b.source).y);
      const box = dstMap.get(tid);
      const pad = Math.min(8, box.h * 0.12);
      for (const span of stackColumn(list, box.h - pad * 2, 0, 2.5, e => e.weight)) {
        const top = box.y + pad + span.y;
        inSpan.set(span.item, [top, top + span.h]);
      }
    }
    for (const e of edges) {
      const sSpan = outSpan.get(e);
      const dSpan = inSpan.get(e);
      if (!sSpan || !dSpan) continue;
      const src = srcMap.get(e.source);
      const dst = dstMap.get(e.target);
      const meta = fillFn(e);
      const path = svgEl("path", {
        d: ribbonPath(src.x + src.w, sSpan[0], sSpan[1], dst.x, dSpan[0], dSpan[1]),
        fill: meta.fill,
        class: "sk-ribbon" + (meta.cls ? " " + meta.cls : ""),
      });
      if (meta.title) path.append(svgEl("title", {}, meta.title));
      if (onClick) path.addEventListener("click", () => onClick(e));
      g.append(path);
    }
  }

  // 同一设备可同时装有主控和加速卡，或仅与某张卡兼容。只沿当前芯片对应的模组展示。
  function devicesForChip(data, chipKey, moduleKey = "") {
    const modules = new Map(data.modules.filter(m => m.chip_keys.includes(chipKey)).map(m => [m.key, m]));
    const cases = new Set(data.cases.filter(c => c.chip_keys.includes(chipKey)).map(c => c.id));
    const compat = data.buckets.devices.find(b => b.id === "compat");
    const devices = [];
    for (const d of data.devices) {
      if (!d.chip_keys.includes(chipKey)) continue;
      const keys = d.module_keys.filter(k => modules.has(k) && (!moduleKey || moduleKey === k));
      if (!keys.length) continue;
      const matched = { ...d, module_keys: keys, case_ids: d.case_ids.filter(id => cases.has(id)),
        module_bucket_ids: [...new Set(keys.map(k => modules.get(k).bucket_id))] };
      if (!d.integrated_chip_keys.includes(chipKey) || keys.every(k => d.compat_module_keys.includes(k))) {
        Object.assign(matched, { bucket_id: "compat", bucket_name: compat.name, integration_type: "兼容验证",
          case_ids: [], stage: "", ai_compute: "" });
      }
      devices.push(matched);
    }
    return devices;
  }

  // 产业格局总览。
  function renderSankeyMacro(data) {
    const kpiBox = $("#sankey-kpis");
    kpiBox.hidden = false;
    $("#sankey-focus-bar").hidden = true;
    $("#sankey-compact-bar").hidden = true;
    $("#sankey-drawer").hidden = true;

    const k = data.kpis;
    kpiBox.replaceChildren(
      kpiCard("t1", state.filters.chip_role === "host" ? "主控芯片平台" : "上游芯片平台", "本体归并变体", k.chips, "活跃芯片家族", k.chips_sub),
      kpiCard("t2", "中游模组与板卡", "按封装形态归拢", k.modules, "款标准形态产品", k.modules_sub),
      kpiCard("t3", "下游关联设备与方案", "区分集成/方案/兼容", k.devices, "项下游收录", k.devices_sub),
      kpiCard("t4", "已关联行业案例", "仅统计实证依据", k.cases, "项链上采用案例", k.cases_sub)
    );

    const activeChips = data.chips.filter(c => !c.is_pending);
    const pendingChips = data.chips.filter(c => c.is_pending);
    const MAX_MACRO_CHIPS = 8;
    const visibleChips = activeChips.slice(0, MAX_MACRO_CHIPS);
    if (visibleChips.length < 6 && pendingChips.length) {
      visibleChips.push(...pendingChips.slice(0, 6 - visibleChips.length));
    }
    const hlChip = data.chips.find(c => c.key === state.highlightChip) || visibleChips[0];
    if (hlChip) {
      state.highlightChip = hlChip.key;
      if (!visibleChips.includes(hlChip) && visibleChips.length) {
        visibleChips[visibleChips.length - 1] = hlChip;
      }
    }

    const overflowChips = data.chips.filter(c => !visibleChips.includes(c));
    const banner = $("#sankey-banner");
    if (hlChip) {
      banner.hidden = false;
      const left = el("div", "hb-left");
      const title = el("span", "hb-title");
      title.append(el("span", "hb-dot"), document.createTextNode("当前高亮：" + hlChip.name));
      left.append(
        title,
        el("span", "", hlChip.vendor ? `${hlChip.vendor} · ${hlChip.headline_spec}` : hlChip.headline_spec),
        el("span", "", "|"),
        el("span", "", `关联 ${hlChip.module_bucket_count} 种承载形态`),
        el("span", "hb-hl", `${hlChip.integrated_device_count} 集成硬件 / 共 ${hlChip.device_count} 项 · ${hlChip.case_count} 案例`)
      );
      const right = el("div", "hb-right");
      right.append(
        el("span", "hb-tag", `${hlChip.fact_count} 事实 · 核对 ${hlChip.verified_fact_count}`),
        btn("局部展开下游设备 ▾", () => openSankeyFocus(hlChip.key), "atlas-btn primary"),
        btn("进入生态分栏下钻 →", () => setMode("drilldown", { chipKey: hlChip.key }), "atlas-btn solid")
      );
      banner.replaceChildren(left, right);
    } else {
      banner.hidden = true;
    }

    const colHdrs = $("#sankey-col-headers");
    colHdrs.className = "sankey-col-headers";
    colHdrs.replaceChildren(
      colHeader("c1", "01", state.filters.chip_role === "host" ? "主控 CPU / SoC" : "上游芯片平台", "含产品系列平台 · 本体去重"),
      colHeader("c2", "02", "中游模组与板卡", "按封装形态吸收 SKU 发散"),
      colHeader("c3", "03", "下游整机与方案", "严格区隔集成整机 / 方案 / 兼容清单"),
      colHeader("c4", "04", "终端行业应用", "缺少依据的行业标为待补充")
    );

    const svg = $("#sankey-svg");
    svg.setAttribute("viewBox", "0 0 1280 540");
    svg.setAttribute("preserveAspectRatio", "xMidYMid meet");
    svg.replaceChildren();
    addSankeyGradients(svg);

    const W = 248;
    const colsX = [8, 346, 684, 1022];
    const H = 528;
    const yOff = 6;

    const c1H = overflowChips.length ? H - 46 : H;
    const c1Boxes = stackColumn(visibleChips, c1H, 8, 50, c => c.is_pending ? 1.2 : Math.max(2, c.device_count + c.module_count));
    const c2Boxes = stackColumn(data.buckets.modules, H, 10, 56, b => Math.max(2, b.device_count + b.module_count));
    const c3Boxes = stackColumn(data.buckets.devices, H, 8, 48, b => Math.max(2, b.device_count));
    const c4Boxes = stackColumn(data.buckets.industries, H, 8, 44, b => b.is_unclassified ? Math.min(b.weight, 10) : Math.max(2, b.weight));

    const map1 = new Map(c1Boxes.map(b => [b.item.key, { ...b, x: colsX[0], w: W, y: b.y + yOff }]));
    const map2 = new Map(c2Boxes.map(b => [b.item.id, { ...b, x: colsX[1], w: W, y: b.y + yOff }]));
    const map3 = new Map(c3Boxes.map(b => [b.item.id, { ...b, x: colsX[2], w: W, y: b.y + yOff }]));
    const map4 = new Map(c4Boxes.map(b => [b.item.id, { ...b, x: colsX[3], w: W, y: b.y + yOff }]));

    const hlKey = hlChip?.key || "";
    const hlDevs = devicesForChip(data, hlKey);
    const hlModBuckets = new Set(data.flows.chip_to_module.filter(e => e.source === hlKey).map(e => e.target));
    const hlDevBuckets = new Set(hlDevs.map(d => d.bucket_id));
    const hlIndBuckets = new Set([
      ...hlDevs.flatMap(d => d.industry_ids),
      ...data.cases.filter(c => c.chip_keys.includes(hlKey)).map(c => c.industry_id),
    ]);

    const gRibbons = svgEl("g");
    const gNodes = svgEl("g");
    svg.append(gRibbons, gNodes);

    drawRibbonLayer(gRibbons, data.flows.chip_to_module, map1, map2, e => {
      const lit = !hlKey || e.source === hlKey;
      return {
        fill: lit ? "url(#g-hi-1)" : "url(#g-c1-c2)",
        cls: hlKey ? (lit ? "is-lit" : "is-dim") : "",
        title: `${e.device_count} 项下游 · ${e.module_count} 类模组`,
      };
    });
    drawRibbonLayer(gRibbons, data.flows.module_to_device, map2, map3, e => {
      const lit = !hlKey || (hlModBuckets.has(e.source) && e.chips.includes(hlKey));
      return {
        fill: lit ? "url(#g-hi-2)" : "url(#g-c2-c3)",
        cls: hlKey ? (lit ? "is-lit" : "is-dim") : "",
        title: `${e.device_count} 项下游设备/方案`,
      };
    });
    drawRibbonLayer(gRibbons, data.flows.device_to_industry, map3, map4, e => {
      const lit = !hlKey || (hlDevBuckets.has(e.source) && e.chips.includes(hlKey));
      const isUncl = e.target === "unclassified";
      return {
        fill: isUncl ? (lit ? "url(#g-uncl-hi)" : "url(#g-uncl)") : (lit ? "url(#g-hi-3)" : "url(#g-c3-c4)"),
        cls: hlKey ? (lit ? "is-lit" : "is-dim") : "",
        title: isUncl ? `${e.device_count} 项尚无显式行业依据` : `${e.device_count} 款设备 · ${e.case_count} 项案例`,
      };
    });

    // Col 1: Chip Family Cards
    for (const box of map1.values()) {
      const c = box.item;
      const isHl = c.key === hlKey;
      const g = svgEl("g", { class: "sk-node" + (hlKey && !isHl && !c.is_pending ? " is-dim" : ""), tabindex: 0, role: "button", "data-chip-key": c.key });
      g.append(
        svgEl("rect", {
          x: box.x, y: box.y, width: box.w, height: box.h, rx: 9,
          fill: isHl ? "#10233a" : (c.is_pending ? "#0c121e" : "#11192a"),
          stroke: isHl ? "#38bdf8" : (c.is_pending ? "#25344f" : "#263652"),
          "stroke-width": isHl ? 2 : 1,
          "stroke-dasharray": c.is_pending ? "5 4" : null,
          class: "sk-card-bg",
        }),
        svgEl("rect", { x: box.x, y: box.y + 7, width: 3.5, height: Math.max(12, box.h - 14), rx: 2, fill: isHl ? "#38bdf8" : "#818cf8" }),
        svgEl("text", { x: box.x + 13, y: box.y + 21, fill: isHl ? "#f8fafc" : "#e2e8f0", "font-size": 13.5, "font-weight": 700 }, truncate(c.name, 17))
      );
      if (c.role_label) {
        g.append(
          svgEl("rect", { x: box.x + box.w - 72, y: box.y + 8, width: 63, height: 16, rx: 4, fill: isHl ? "#0f3a54" : "#1a253d" }),
          svgEl("text", { x: box.x + box.w - 40, y: box.y + 19.5, fill: isHl ? "#7dd3fc" : "#a5b4fc", "font-size": 9.5, "font-weight": 600, "text-anchor": "middle" }, truncate(c.role_label, 9))
        );
      }
      if (box.h >= 46) {
        g.append(svgEl("text", { x: box.x + 13, y: box.y + 38, fill: "#94a3b8", "font-size": 10.5 },
          truncate(c.is_pending ? `${c.vendor || "跟踪中"} · 待补充下游整机` : `${c.vendor || ""} · ${c.headline_spec}`, 28)));
      }
      if (box.h >= 66 && !c.is_pending) {
        g.append(svgEl("text", { x: box.x + 13, y: box.y + box.h - 10, fill: isHl ? "#7dd3fc" : "#64748b", "font-size": 10.5, "font-weight": isHl ? 600 : 400 },
          `${c.module_bucket_count} 形态 · 集成 ${c.integrated_device_count} / 共 ${c.device_count} · ${c.case_count} 案例`));
      }
      g.addEventListener("click", () => {
        if (state.highlightChip === c.key && !c.is_pending) {
          openSankeyFocus(c.key);
        } else {
          state.highlightChip = c.key;
          renderSankeyMacro(data);
        }
      });
      gNodes.append(g);
    }

    if (overflowChips.length) {
      const ay = yOff + c1H + 8;
      const ag = svgEl("g", { class: "sk-node", tabindex: 0, role: "button", id: "compressed-chip-anchor" });
      ag.append(
        svgEl("rect", { x: colsX[0], y: ay, width: W, height: 36, rx: 8, fill: "#0c121e", stroke: "#283956", "stroke-dasharray": "5 4", class: "sk-card-bg" }),
        svgEl("text", { x: colsX[0] + 12, y: ay + 22, fill: "#94a3b8", "font-size": 11, "font-weight": 600 }, `＋ 其余 ${overflowChips.length} 个芯片家族（点击切换）`)
      );
      ag.addEventListener("click", ev => {
        ev.stopPropagation();
        toggleChipSwitchPopover(overflowChips);
      });
      gNodes.append(ag);
    }

    // Col 2: Module Form-Factor Buckets
    for (const box of map2.values()) {
      const b = box.item;
      const isLit = !hlKey || hlModBuckets.has(b.id);
      const chipDevsInBucket = hlDevs.filter(d => d.module_bucket_ids.includes(b.id)).length;
      const g = svgEl("g", { class: "sk-node" + (!isLit ? " is-dim" : ""), tabindex: 0, role: "button", "data-bucket": b.id });
      g.append(
        svgEl("rect", {
          x: box.x, y: box.y, width: box.w, height: box.h, rx: 9,
          fill: isLit && hlKey ? "#0f2226" : "#101827",
          stroke: isLit && hlKey ? "#34d399" : "#223447",
          "stroke-width": isLit && hlKey ? 1.5 : 1,
          class: "sk-card-bg",
        }),
        svgEl("rect", { x: box.x, y: box.y + 7, width: 3.5, height: Math.max(12, box.h - 14), rx: 2, fill: "#34d399" }),
        svgEl("text", { x: box.x + 13, y: box.y + 22, fill: "#f8fafc", "font-size": 13, "font-weight": 700 }, b.name),
        svgEl("text", { x: box.x + box.w - 11, y: box.y + 22, fill: "#6ee7b7", "font-size": 11.5, "font-weight": 700, "text-anchor": "end" },
          b.device_count ? `${b.device_count} 关联` : `${b.module_count} 模组`)
      );
      if (box.h >= 50) {
        const sub = b.representatives.length ? b.representatives.join(" · ") : b.desc;
        g.append(svgEl("text", { x: box.x + 13, y: box.y + 40, fill: "#94a3b8", "font-size": 10.5 }, truncate(sub, 28)));
      }
      if (box.h >= 78 && hlKey && chipDevsInBucket > 0) {
        g.append(
          svgEl("rect", { x: box.x + 11, y: box.y + box.h - 28, width: box.w - 22, height: 20, rx: 5, fill: "#0e2f38", stroke: "#2b7a78", "stroke-width": 1 }),
          svgEl("text", { x: box.x + 18, y: box.y + box.h - 14.5, fill: "#7dd3fc", "font-size": 10, "font-weight": 600 },
            truncate(`${hlChip.name} 路径 · ${chipDevsInBucket} 项 →`, 28))
        );
      } else if (box.h >= 76 && b.folded_skus > 0) {
        g.append(svgEl("text", { x: box.x + 13, y: box.y + box.h - 10, fill: "#64748b", "font-size": 10 }, `已折叠 ${b.folded_skus} 个同系变体/料号`));
      }
      g.addEventListener("click", () => {
        if (hlChip && !hlChip.is_pending && chipDevsInBucket > 0) openSankeyFocus(hlChip.key, b.id);
        else if (hlChip && !hlChip.is_pending) openSankeyFocus(hlChip.key);
      });
      gNodes.append(g);
    }

    // Col 3: Honest Device Buckets (distinguishing integrated hardware vs reference schemes vs compat lists!)
    for (const box of map3.values()) {
      const b = box.item;
      const isLit = !hlKey || hlDevBuckets.has(b.id);
      const chipDevsHere = hlDevs.filter(d => d.bucket_id === b.id).length;
      const isRef = Boolean(b.is_reference);
      const g = svgEl("g", { class: "sk-node" + (!isLit ? " is-dim" : ""), tabindex: 0, role: "button", "data-dev-bucket": b.id });
      g.append(
        svgEl("rect", {
          x: box.x, y: box.y, width: box.w, height: box.h, rx: 9,
          fill: isRef ? "#0e1522" : (isLit && hlKey ? "#201b14" : "#101827"),
          stroke: isRef ? (isLit && hlKey ? "#94a3b8" : "#2d3b54") : (isLit && hlKey ? "#fbbf24" : "#273349"),
          "stroke-width": isLit && hlKey ? 1.5 : 1,
          "stroke-dasharray": isRef ? "5 3" : null,
          class: "sk-card-bg",
        }),
        svgEl("rect", { x: box.x, y: box.y + 7, width: 3.5, height: Math.max(12, box.h - 14), rx: 2, fill: isRef ? "#64748b" : "#fbbf24" }),
        svgEl("text", { x: box.x + 13, y: box.y + 21, fill: isRef ? "#cbd5e1" : "#f8fafc", "font-size": 12.5, "font-weight": 700 }, b.name),
        svgEl("text", { x: box.x + box.w - 11, y: box.y + 21, fill: isRef ? "#94a3b8" : "#fcd34d", "font-size": 11.5, "font-weight": 700, "text-anchor": "end" }, `${b.device_count} 项`)
      );
      if (box.h >= 46) {
        const sub = isRef
          ? (b.id === "compat" ? "非预集成 · " : "文档组合 · ") + b.representatives.join(" · ")
          : (b.vendors.length ? b.vendors.join(" · ") : b.representatives.join(" · "));
        g.append(svgEl("text", { x: box.x + 13, y: box.y + 38, fill: "#94a3b8", "font-size": 10.5 }, truncate(sub, 28)));
      }
      if (box.h >= 72 && hlKey && chipDevsHere > 0) {
        g.append(
          svgEl("rect", { x: box.x + 11, y: box.y + box.h - 26, width: box.w - 22, height: 19, rx: 5, fill: isRef ? "#162033" : "#2e2415", stroke: isRef ? "#3d5070" : "#8f6c27", "stroke-width": 1 }),
          svgEl("text", { x: box.x + 18, y: box.y + box.h - 13, fill: isRef ? "#cbd5e1" : "#fde68a", "font-size": 10, "font-weight": 600 },
            truncate(`${hlChip.name} · ${chipDevsHere} 项（点击展开）`, 28))
        );
      }
      g.addEventListener("click", () => {
        if (hlChip && !hlChip.is_pending) openSankeyFocus(hlChip.key);
      });
      gNodes.append(g);
    }

    // Col 4: Honest Industry Buckets (ZERO fabrication; dashed slate card for unclassified!)
    for (const box of map4.values()) {
      const b = box.item;
      const isLit = !hlKey || hlIndBuckets.has(b.id);
      const isUncl = Boolean(b.is_unclassified);
      const g = svgEl("g", { class: "sk-node" + (!isLit ? " is-dim" : ""), tabindex: 0, role: "button", "data-ind-bucket": b.id });
      g.append(
        svgEl("rect", {
          x: box.x, y: box.y, width: box.w, height: box.h, rx: 9,
          fill: isUncl ? "#0d1320" : (isLit && hlKey ? "#231424" : "#101827"),
          stroke: isUncl ? "#3a4a66" : (isLit && hlKey ? "#f472b6" : "#2b253d"),
          "stroke-width": isLit && hlKey ? 1.5 : 1,
          "stroke-dasharray": isUncl ? "5 4" : null,
          class: "sk-card-bg",
        }),
        svgEl("rect", { x: box.x, y: box.y + 7, width: 3.5, height: Math.max(12, box.h - 14), rx: 2, fill: isUncl ? "#64748b" : "#f472b6" }),
        svgEl("text", { x: box.x + 13, y: box.y + 20, fill: isUncl ? "#cbd5e1" : "#f8fafc", "font-size": 12.5, "font-weight": 700 }, truncate(b.name, 16)),
        svgEl("text", { x: box.x + box.w - 11, y: box.y + 20, fill: isUncl ? "#94a3b8" : "#f9a8d4", "font-size": 10.5, "font-weight": 700, "text-anchor": "end" },
          b.case_count ? `${b.case_count} 案例 · ${b.device_count} 项` : `${b.device_count} 项`)
      );
      if (box.h >= 44) {
        const sub = isUncl
          ? "库内尚无显式行业依据 · 不主观臆断"
          : (b.representatives.join(" · ") || `${b.device_count} 款关联设备`);
        g.append(svgEl("text", { x: box.x + 13, y: box.y + 37, fill: "#94a3b8", "font-size": 10.5 }, truncate(sub, 28)));
      }
      g.addEventListener("click", () => {
        if (hlChip && !hlChip.is_pending) openSankeyDrawer(hlChip.key);
      });
      gNodes.append(g);
    }

    // Legend & Transparent Unlinked-Gap Footer
    const footer = $("#sankey-footer");
    const leg = el("div", "sk-legend");
    for (const [cls, txt] of [
      ["c1", "芯片平台"], ["c2", "模组/板卡"], ["c3", "集成整机"], ["c4", "实证行业"], ["c-uncl", "虚线：参考方案 / 兼容清单 / 未标注行业"],
    ]) {
      const it = el("span", "sk-lg-item");
      it.append(el("span", "sk-lg-dot " + cls), document.createTextNode(txt));
      leg.append(it);
    }
    const rightFoot = el("div", "hb-right");
    const uc = data.gaps?.unlinked_cases?.length || 0;
    const ud = data.gaps?.unlinked_devices?.length || 0;
    if (uc || ud) {
      rightFoot.append(btn(`另有 ${uc} 项案例 / ${ud} 款整机暂缺上游芯片边 → 查看缺口`, () => {
        setMode("ecosystem", { ecoTab: "vendors", ecoTier: "__gaps__" });
      }, "link-btn"));
    } else {
      rightFoot.append(el("span", "", "注：流带宽度代表已收录并核验的产品覆盖规模，非市场份额"));
    }
    footer.replaceChildren(leg, rightFoot);
  }

  function openSankeyFocus(chipKey, modBucket = "") {
    state.focusChip = chipKey;
    state.highlightChip = chipKey;
    state.focusModBucket = modBucket;
    state.drawerFilterKey = "";
    state.hoverDevice = null;
    state.sankeyStage = "focus";
    syncModeChrome();
    syncUrl();
    renderSankey();
  }

  function openSankeyDrawer(chipKey, modBucket = "") {
    state.focusChip = chipKey;
    state.highlightChip = chipKey;
    state.focusModBucket = modBucket;
    state.sankeyStage = "drawer";
    syncModeChrome();
    syncUrl();
    renderSankey();
  }

  // ── State 1B: Focus Compression + Single-Column Top-5 + Long-Tail Valve ──
  function renderSankeyFocus(data) {
    $("#sankey-kpis").hidden = true;
    $("#sankey-banner").hidden = true;
    $("#sankey-compact-bar").hidden = true;
    $("#sankey-drawer").hidden = true;

    const chip = data.chips.find(c => c.key === state.focusChip) || data.chips[0];
    if (!chip) return;
    state.focusChip = chip.key;

    const allChipDevs = devicesForChip(data, chip.key);
    const modBucketsPresent = data.buckets.modules
      .map(b => {
        const bDevs = allChipDevs.filter(d => d.module_bucket_ids.includes(b.id));
        const bMods = data.modules.filter(m => m.chip_keys.includes(chip.key) && m.bucket_id === b.id && !m.is_virtual_direct);
        return { ...b, chipDevs: bDevs, chipMods: bMods };
      })
      .filter(b => b.chipDevs.length > 0 || b.chipMods.length > 0);

    const scopedDevs = (state.focusModBucket
      ? allChipDevs.filter(d => d.module_bucket_ids.includes(state.focusModBucket))
      : [...allChipDevs]
    ).sort((a, b) => state.focusSort === "name" ? a.name.localeCompare(b.name) : (b.score - a.score || b.fact_count - a.fact_count));

    const TOP_K = 5;
    const topDevs = scopedDevs.slice(0, TOP_K);
    const tailDevs = scopedDevs.slice(TOP_K);
    const otherChips = data.chips.filter(c => c.key !== chip.key);

    const indPresent = data.buckets.industries
      .map(b => ({
        ...b,
        chipDevs: scopedDevs.filter(d => d.industry_ids.includes(b.id)),
        chipCases: data.cases.filter(c => c.chip_keys.includes(chip.key) && c.industry_id === b.id),
      }))
      .filter(b => b.chipDevs.length > 0 || b.chipCases.length > 0);

    const bar = $("#sankey-focus-bar");
    bar.hidden = false;
    const left = el("div", "fs-left");
    left.append(
      el("span", "filter-caption", "聚焦路径："),
      el("span", "fs-chip c-indigo", chip.name),
      el("span", "trace-sep", "›"),
      el("span", "fs-chip c-amber", `已展开：下游设备（Top ${Math.min(TOP_K, scopedDevs.length)}${tailDevs.length ? " + 长尾桶" : ""}）`)
    );
    if (state.focusModBucket) {
      const mb = modBucketsPresent.find(x => x.id === state.focusModBucket);
      left.append(btn(`模组筛选：${mb ? mb.name : state.focusModBucket} ×`, () => {
        state.focusModBucket = "";
        renderSankeyFocus(data);
      }, "fs-chip c-emerald"));
    }
    left.append(el("span", "fs-rule", "先显示前 5 项，全部设备可在明细中查看"));

    const right = el("div", "fs-right");
    const sortWrap = el("label", "fs-pill");
    sortWrap.append(document.createTextNode("排序："));
    const sortSel = el("select");
    sortSel.add(new Option("集成整机与依据优先", "score"));
    sortSel.add(new Option("名称 A–Z", "name"));
    sortSel.value = state.focusSort;
    sortSel.addEventListener("change", () => { state.focusSort = sortSel.value; renderSankeyFocus(data); });
    sortWrap.append(sortSel);

    const capPill = el("span", "fs-pill");
    capPill.append(document.createTextNode("上限："), el("strong", "", `Top ${Math.min(TOP_K, scopedDevs.length)} / ${scopedDevs.length} 项`));
    right.append(
      sortWrap,
      capPill,
      btn(`打开全部 ${allChipDevs.length} 项明细抽屉 →`, () => openSankeyDrawer(chip.key, state.focusModBucket), "atlas-btn solid")
    );
    bar.replaceChildren(left, right);

    const colHdrs = $("#sankey-col-headers");
    colHdrs.className = "sankey-col-headers";
    colHdrs.replaceChildren(
      colHeader("c1", "01", "聚焦芯片", `其他 ${otherChips.length} 个家族压缩至底部锚点`, "背景已收拢"),
      colHeader("c2", "02", `${chip.name} 模组`, `按物理形态 ${modBucketsPresent.length} 块收口 · 吸收 SKU`, "保持归拢"),
      colHeader("c3", "03", "下游搭载设备（已展开）", tailDevs.length ? `集成整机优先 · 其余 ${tailDevs.length} 项收口` : `共 ${scopedDevs.length} 项下游设备与方案`, `Top ${Math.min(TOP_K, scopedDevs.length)} + 长尾桶`, true),
      colHeader("c4", "04", "关联行业", "缺少行业依据的设备单独列出")
    );

    const svg = $("#sankey-svg");
    svg.setAttribute("viewBox", "0 0 1280 560");
    svg.setAttribute("preserveAspectRatio", "xMidYMid meet");
    svg.replaceChildren();
    addSankeyGradients(svg);

    const x1 = 8, w1 = 232;
    const x2 = 318, w2 = 234;
    const x3 = 630, w3 = 330;
    const x4 = 1038, w4 = 234;

    const mainChipH = otherChips.length ? 470 : 548;
    const map1 = new Map([[chip.key, { item: chip, x: x1, y: 6, w: w1, h: mainChipH }]]);
    const c2Boxes = stackColumn(modBucketsPresent, 548, 12, 86, b => Math.max(1, b.chipDevs.length));
    const map2 = new Map(c2Boxes.map(b => [b.item.id, { ...b, x: x2, w: w2, y: b.y + 6 }]));

    const devSlots = [...topDevs.map((d, i) => ({ type: "device", rank: i + 1, item: d, key: d.key }))];
    if (tailDevs.length) devSlots.push({ type: "tail", key: "__tail__", items: tailDevs });
    const c3Boxes = stackColumn(devSlots, 548, 10, 72, s => s.type === "tail" ? 1.35 : 1);
    const map3 = new Map(c3Boxes.map(b => [b.item.key, { ...b, x: x3, w: w3, y: b.y + 6 }]));

    const c4Boxes = stackColumn(indPresent, 548, 10, 56, b => b.is_unclassified ? Math.min(b.chipDevs.length, 6) : Math.max(1, b.chipDevs.length + b.chipCases.length));
    const map4 = new Map(c4Boxes.map(b => [b.item.id, { ...b, x: x4, w: w4, y: b.y + 6 }]));

    const edges12 = modBucketsPresent.map(b => ({ source: chip.key, target: b.id, weight: Math.max(1, b.chipDevs.length) }));
    const edges23 = [];
    for (const slot of devSlots) {
      if (slot.type === "device") {
        const mbs = slot.item.module_bucket_ids.filter(id => map2.has(id));
        const sources = state.focusModBucket ? mbs.filter(id => id === state.focusModBucket) : mbs;
        for (const mb of sources) edges23.push({ source: mb, target: slot.key, weight: 1, isTail: false });
      } else {
        const byMb = new Map();
        for (const d of slot.items) {
          for (const mb of d.module_bucket_ids) {
            if (map2.has(mb) && (!state.focusModBucket || state.focusModBucket === mb)) {
              byMb.set(mb, (byMb.get(mb) || 0) + 1);
            }
          }
        }
        for (const [mb, cnt] of byMb) edges23.push({ source: mb, target: "__tail__", weight: cnt, isTail: true });
      }
    }
    const edges34 = [];
    for (const slot of devSlots) {
      if (slot.type === "device") {
        for (const ik of slot.item.industry_ids) {
          if (map4.has(ik)) edges34.push({ source: slot.key, target: ik, weight: 1, isTail: false, isUncl: ik === "unclassified" });
        }
      } else {
        const byInd = new Map();
        for (const d of slot.items) {
          for (const ik of d.industry_ids) if (map4.has(ik)) byInd.set(ik, (byInd.get(ik) || 0) + 1);
        }
        for (const [ik, cnt] of byInd) edges34.push({ source: "__tail__", target: ik, weight: cnt, isTail: true, isUncl: ik === "unclassified" });
      }
    }

    const gRibbons = svgEl("g");
    const gNodes = svgEl("g");
    svg.append(gRibbons, gNodes);

    drawRibbonLayer(gRibbons, edges12, map1, map2, e => ({
      fill: !state.focusModBucket || e.target === state.focusModBucket ? "url(#g-hi-1)" : "url(#g-c1-c2)",
      cls: state.focusModBucket && e.target !== state.focusModBucket ? "is-dim" : "is-lit",
    }));
    drawRibbonLayer(gRibbons, edges23, map2, map3, e => ({
      fill: e.isTail ? "url(#g-tail)" : "url(#g-hi-2)",
      cls: e.isTail ? "" : "is-lit",
    }));
    drawRibbonLayer(gRibbons, edges34, map3, map4, e => ({
      fill: e.isUncl ? "url(#g-uncl)" : (e.isTail ? "url(#g-tail)" : "url(#g-hi-3)"),
      cls: e.isTail || e.isUncl ? "" : "is-lit",
    }));

    // Col 1 Focused Chip Card
    const cBox = map1.get(chip.key);
    const cg = svgEl("g", { class: "sk-node" });
    cg.append(
      svgEl("rect", { x: cBox.x, y: cBox.y, width: cBox.w, height: cBox.h, rx: 12, fill: "#101b2e", stroke: "#38bdf8", "stroke-width": 1.8 }),
      svgEl("rect", { x: cBox.x + 14, y: cBox.y + 16, width: 74, height: 20, rx: 5, fill: "#14344c" }),
      svgEl("text", { x: cBox.x + 51, y: cBox.y + 30, fill: "#7dd3fc", "font-size": 10.5, "font-weight": 700, "text-anchor": "middle" }, chip.role_label),
      svgEl("text", { x: cBox.x + 14, y: cBox.y + 66, fill: "#f8fafc", "font-size": 19, "font-weight": 700 }, truncate(chip.name, 14)),
      svgEl("text", { x: cBox.x + 14, y: cBox.y + 88, fill: "#94a3b8", "font-size": 11.5 },
        truncate(`${chip.vendor || ""}${chip.folded_count ? ` · 含 ${chip.folded_count} 项变体` : ""}`, 24))
    );
    cg.append(
      svgEl("rect", { x: cBox.x + 14, y: cBox.y + 104, width: cBox.w - 28, height: 64, rx: 8, fill: "#0c1424", stroke: "#1f2e48" }),
      svgEl("text", { x: cBox.x + 24, y: cBox.y + 123, fill: "#64748b", "font-size": 10.5 }, "核心算力与规格"),
      svgEl("text", { x: cBox.x + 24, y: cBox.y + 145, fill: "#f8fafc", "font-size": 14, "font-weight": 700 }, truncate(chip.headline_spec, 20)),
      svgEl("text", { x: cBox.x + 24, y: cBox.y + 161, fill: "#94a3b8", "font-size": 10.5 }, truncate(chip.badges.slice(2).join(" · ") || `${chip.fact_count} 条事实 · 核对 ${chip.verified_fact_count}`, 24))
    );
    cg.append(svgEl("text", { x: cBox.x + 14, y: cBox.y + 194, fill: "#94a3b8", "font-size": 11, "font-weight": 600 }, "模组形态分布（穿透统计）"));
    const totalChipDevs = Math.max(1, allChipDevs.length);
    modBucketsPresent.slice(0, 4).forEach((mb, idx) => {
      const by = cBox.y + 210 + idx * 34;
      const pct = Math.round((mb.chipDevs.length * 100) / totalChipDevs);
      const barW = Math.max(8, Math.round(((cBox.w - 28) * pct) / 100));
      cg.append(
        svgEl("text", { x: cBox.x + 14, y: by, fill: "#cbd5e1", "font-size": 11 }, truncate(mb.name, 12)),
        svgEl("text", { x: cBox.x + cBox.w - 14, y: by, fill: "#6ee7b7", "font-size": 11, "font-weight": 600, "text-anchor": "end" }, `${pct}% · ${mb.chipDevs.length} 项`),
        svgEl("rect", { x: cBox.x + 14, y: by + 6, width: cBox.w - 28, height: 6, rx: 3, fill: "#172338" }),
        svgEl("rect", { x: cBox.x + 14, y: by + 6, width: barW, height: 6, rx: 3, fill: idx === 0 ? "#34d399" : "#38bdf8" })
      );
    });
    const noteY = cBox.y + cBox.h - 100;
    if (noteY > cBox.y + 320) {
      cg.append(
        svgEl("rect", { x: cBox.x + 14, y: noteY, width: cBox.w - 28, height: 64, rx: 8, fill: "#0c1a2a", stroke: "#1d3852" }),
        svgEl("text", { x: cBox.x + 24, y: noteY + 20, fill: "#7dd3fc", "font-size": 11, "font-weight": 700 }, "口径透视"),
        svgEl("text", { x: cBox.x + 24, y: noteY + 38, fill: "#94a3b8", "font-size": 10.5 }, `集成硬件 ${chip.integrated_device_count} 款 / 全部 ${allChipDevs.length} 项`),
        svgEl("text", { x: cBox.x + 24, y: noteY + 54, fill: "#94a3b8", "font-size": 10.5 }, `含方案与兼容列表均明确标注`)
      );
    }
    cg.append(svgEl("text", { x: cBox.x + 14, y: cBox.y + cBox.h - 14, fill: "#64748b", "font-size": 10.5 },
      `共 ${allChipDevs.length} 项 · ${chip.industry_count} 实证行业 · ${chip.fact_count} 事实`));
    const detailBtn = svgEl("g", { class: "sk-action-hit", tabindex: 0, role: "button" });
    detailBtn.append(
      svgEl("rect", { x: cBox.x + cBox.w - 86, y: cBox.y + 15, width: 72, height: 22, rx: 5, fill: "#13233b", stroke: "#2d4c73" }),
      svgEl("text", { x: cBox.x + cBox.w - 50, y: cBox.y + 30, fill: "#7dd3fc", "font-size": 10.5, "font-weight": 600, "text-anchor": "middle" }, "芯片拓扑 ↗")
    );
    detailBtn.addEventListener("click", ev => {
      ev.stopPropagation();
      setMode("topology", { entityId: chip.id });
    });
    cg.append(detailBtn);
    gNodes.append(cg);

    if (otherChips.length) {
      const ay = cBox.y + cBox.h + 10;
      const ah = 548 - cBox.h - 10;
      const ag = svgEl("g", { class: "sk-node", tabindex: 0, role: "button", id: "compressed-chip-anchor" });
      ag.append(
        svgEl("rect", { x: x1, y: ay, width: w1, height: ah, rx: 10, fill: "#0c121e", stroke: "#283956", "stroke-dasharray": "5 4", class: "sk-card-bg" }),
        svgEl("text", { x: x1 + 14, y: ay + 24, fill: "#cbd5e1", "font-size": 12, "font-weight": 600 }, `已收拢其余 ${otherChips.length} 个芯片家族`),
        svgEl("text", { x: x1 + 14, y: ay + 44, fill: "#64748b", "font-size": 10.5 }, truncate(otherChips.slice(0, 3).map(x => x.name).join(" · "), 22)),
        svgEl("text", { x: x1 + w1 - 12, y: ay + ah - 14, fill: "#38bdf8", "font-size": 11, "font-weight": 600, "text-anchor": "end" }, "切换芯片 ▾")
      );
      ag.addEventListener("click", ev => {
        ev.stopPropagation();
        toggleChipSwitchPopover(otherChips);
      });
      gNodes.append(ag);
    }

    // Col 2: Module Buckets
    for (const box of map2.values()) {
      const b = box.item;
      const isSelected = state.focusModBucket === b.id;
      const pct = Math.round((b.chipDevs.length * 100) / totalChipDevs);
      const g = svgEl("g", { class: "sk-node" + (state.focusModBucket && !isSelected ? " is-dim" : ""), tabindex: 0, role: "button" });
      g.append(
        svgEl("rect", {
          x: box.x, y: box.y, width: box.w, height: box.h, rx: 10,
          fill: isSelected ? "#0e2b2b" : "#101e26",
          stroke: isSelected ? "#34d399" : "#22464b",
          "stroke-width": isSelected ? 2 : 1.2,
          class: "sk-card-bg",
        }),
        svgEl("rect", { x: box.x, y: box.y + 8, width: 3.5, height: Math.max(12, box.h - 16), rx: 2, fill: "#34d399" }),
        svgEl("text", { x: box.x + 14, y: box.y + 24, fill: "#f8fafc", "font-size": 13.5, "font-weight": 700 }, b.name),
        svgEl("text", { x: box.x + 14, y: box.y + 44, fill: "#6ee7b7", "font-size": 11.5, "font-weight": 600 },
          b.chipDevs.length ? `占比 ${pct}% · 承接 ${b.chipDevs.length} 项` : `${b.chipMods.length} 款模组 · 待补整机`)
      );
      if (box.h >= 94) {
        const repMods = b.chipMods.slice(0, 2).map(m => m.name).join(" · ") || b.desc;
        g.append(svgEl("text", { x: box.x + 14, y: box.y + 64, fill: "#94a3b8", "font-size": 10.5 }, truncate(repMods, 26)));
      }
      if (box.h >= 112) {
        g.append(
          svgEl("rect", { x: box.x + 12, y: box.y + box.h - 32, width: box.w - 24, height: 22, rx: 6, fill: isSelected ? "#134740" : "#0e2932", stroke: "#28726e" }),
          svgEl("text", { x: box.x + box.w / 2, y: box.y + box.h - 17, fill: "#6ee7b7", "font-size": 10.5, "font-weight": 600, "text-anchor": "middle" },
            isSelected ? "✓ 已仅看此模组（点击取消）" : "点击仅筛选此模组下游 →")
        );
      }
      g.addEventListener("click", () => {
        state.focusModBucket = isSelected ? "" : b.id;
        renderSankeyFocus(data);
      });
      gNodes.append(g);
    }

    // Col 3: Top-5 Devices + Long-Tail Valve
    for (const box of map3.values()) {
      const slot = box.item;
      if (slot.type === "device") {
        const d = slot.item;
        const g = svgEl("g", { class: "sk-node", tabindex: 0, role: "button", "data-device-id": d.id });
        g.append(
          svgEl("rect", { x: box.x, y: box.y, width: box.w, height: box.h, rx: 10, fill: "#141c2c", stroke: slot.rank === 1 ? "#fbbf24" : "#2b374d", "stroke-width": slot.rank === 1 ? 1.6 : 1, class: "sk-card-bg" }),
          svgEl("rect", { x: box.x + 10, y: box.y + 10, width: 26, height: 18, rx: 4, fill: slot.rank === 1 ? "#3d3017" : "#1d293e" }),
          svgEl("text", { x: box.x + 23, y: box.y + 23, fill: slot.rank === 1 ? "#fcd34d" : "#94a3b8", "font-size": 10.5, "font-weight": 700, "text-anchor": "middle" }, "#" + slot.rank),
          svgEl("text", { x: box.x + 42, y: box.y + 23, fill: "#f8fafc", "font-size": 13, "font-weight": 700 }, truncate(d.name, 26))
        );
        if (box.h >= 62) {
          const meta = [d.vendor || d.kind, d.bucket_name, d.host_chip ? "主控 " + d.host_chip : "", d.stage || d.integration_type].filter(Boolean).join(" · ");
          g.append(svgEl("text", { x: box.x + 12, y: box.y + 44, fill: "#94a3b8", "font-size": 11 }, truncate(meta, 38)));
        }
        if (box.h >= 76) {
          g.append(
            svgEl("text", { x: box.x + 12, y: box.y + box.h - 11, fill: "#fcd34d", "font-size": 10.5 }, `${d.fact_count} 条事实 · ${d.source_count} 来源`),
            svgEl("text", { x: box.x + box.w - 12, y: box.y + box.h - 11, fill: "#38bdf8", "font-size": 11, "font-weight": 600, "text-anchor": "end" }, "拆解 ↗")
          );
        }
        g.addEventListener("click", () => setMode("topology", { entityId: d.id }));
        gNodes.append(g);
      } else {
        const byType = new Map();
        for (const d of slot.items) byType.set(d.bucket_name, (byType.get(d.bucket_name) || 0) + 1);
        const mix = [...byType.entries()].slice(0, 3).map(([n, cnt]) => `${n.split(" ")[0]} ${cnt}`).join(" · ");
        const g = svgEl("g", { class: "sk-node", tabindex: 0, role: "button", id: "sankey-tail-valve" });
        g.append(
          svgEl("rect", { x: box.x, y: box.y, width: box.w, height: box.h, rx: 10, fill: "#0f1c30", stroke: "#38bdf8", "stroke-width": 1.5, "stroke-dasharray": "6 4", class: "sk-card-bg" }),
          svgEl("text", { x: box.x + 14, y: box.y + 24, fill: "#7dd3fc", "font-size": 13.5, "font-weight": 700 }, `＋ 其余 ${slot.items.length} 项长尾设备与方案`),
          svgEl("text", { x: box.x + 14, y: box.y + 44, fill: "#94a3b8", "font-size": 11 }, truncate("含：" + mix, 38))
        );
        if (box.h >= 72) {
          g.append(svgEl("text", { x: box.x + 14, y: box.y + box.h - 12, fill: "#38bdf8", "font-size": 11, "font-weight": 600 }, "点击查看完整排行与设备明细 →"));
        }
        g.addEventListener("click", () => openSankeyDrawer(chip.key, state.focusModBucket));
        gNodes.append(g);
      }
    }

    // Col 4: Honest Landing Industries
    for (const box of map4.values()) {
      const b = box.item;
      const isUncl = Boolean(b.is_unclassified);
      const pct = Math.round((b.chipDevs.length * 100) / Math.max(1, scopedDevs.length));
      const g = svgEl("g", { class: "sk-node", tabindex: 0, role: "button" });
      g.append(
        svgEl("rect", {
          x: box.x, y: box.y, width: box.w, height: box.h, rx: 10,
          fill: isUncl ? "#0d1320" : "#1b1426",
          stroke: isUncl ? "#3a4a66" : "#69365b",
          "stroke-width": 1.2,
          "stroke-dasharray": isUncl ? "5 4" : null,
          class: "sk-card-bg",
        }),
        svgEl("rect", { x: box.x, y: box.y + 8, width: 3.5, height: Math.max(12, box.h - 16), rx: 2, fill: isUncl ? "#64748b" : "#f472b6" }),
        svgEl("text", { x: box.x + 14, y: box.y + 23, fill: isUncl ? "#cbd5e1" : "#f8fafc", "font-size": 13, "font-weight": 700 }, truncate(b.name, 16)),
        svgEl("text", { x: box.x + 14, y: box.y + 42, fill: isUncl ? "#94a3b8" : "#f9a8d4", "font-size": 11, "font-weight": 600 }, `占 ${pct}% · ${b.chipDevs.length} 项${b.chipCases.length ? ` · ${b.chipCases.length} 案例` : ""}`)
      );
      if (box.h >= 74) {
        const rep = isUncl ? "库内无显式行业标注" : (b.chipCases.length ? b.chipCases[0].name : (b.chipDevs[0]?.name || ""));
        g.append(svgEl("text", { x: box.x + 14, y: box.y + box.h - 12, fill: "#94a3b8", "font-size": 10.5 }, truncate(rep, 24)));
      }
      g.addEventListener("click", () => openSankeyDrawer(chip.key, state.focusModBucket));
      gNodes.append(g);
    }

    const footer = $("#sankey-footer");
    const sp = el("div", "sk-strategy");
    for (const [n, title, desc] of [
      ["1", "整机优先", "按集成形态和证据数量排序"],
      ["2", "零行业臆造：", "无行业事实的设备归入虚线待标注桶"],
      ["3", "长尾收口阀门：", "其余设备移交右侧抽屉按口径/厂商独立排查"],
    ]) {
      const item = el("span", "sk-sp");
      item.append(el("span", "sk-sp-num", n), el("strong", "", title), document.createTextNode(desc));
      sp.append(item);
    }
    footer.replaceChildren(sp, btn("进入图 + 表联动明细 →", () => openSankeyDrawer(chip.key, state.focusModBucket), "link-btn"));
  }

  function toggleChipSwitchPopover(otherChips) {
    const pop = $("#chip-switch-popover");
    if (!pop.hidden) { pop.hidden = true; return; }
    pop.replaceChildren();
    for (const c of otherChips) {
      const item = el("button", "chip-switch-item");
      item.type = "button";
      item.append(
        el("span", "", `${c.name}${c.vendor ? " · " + c.vendor : ""}`),
        el("small", "", c.is_pending ? "待补充" : `${c.device_count} 项`)
      );
      item.addEventListener("click", () => {
        pop.hidden = true;
        state.focusChip = c.key;
        state.highlightChip = c.key;
        state.focusModBucket = "";
        state.drawerFilterKey = "";
        state.hoverDevice = null;
        syncModeChrome();
        syncUrl();
        renderSankey();
      });
      pop.append(item);
    }
    pop.hidden = false;
  }

  // ── State 1C: Split 3-Col Compact Sankey + Right Breakdown Drawer ────────
  function renderSankeyDrawer(data) {
    $("#sankey-kpis").hidden = true;
    $("#sankey-focus-bar").hidden = true;
    $("#sankey-banner").hidden = true;

    const chip = data.chips.find(c => c.key === state.focusChip) || data.chips[0];
    if (!chip) return;
    state.focusChip = chip.key;

    const allChipDevs = devicesForChip(data, chip.key);
    const otherChips = data.chips.filter(c => c.key !== chip.key);

    const cbar = $("#sankey-compact-bar");
    cbar.hidden = false;
    const cleft = el("div");
    cleft.append(el("span", "csb-tag", "设备明细"), document.createTextNode("选择模组或设备类别可筛选清单"));
    cbar.replaceChildren(cleft, btn("返回 4 列聚焦展开", () => openSankeyFocus(chip.key, state.focusModBucket), "link-btn"));

    const modBucketsPresent = data.buckets.modules
      .map(b => ({ ...b, chipDevs: allChipDevs.filter(d => d.module_bucket_ids.includes(b.id)) }))
      .filter(b => b.chipDevs.length > 0);
    const devBucketsPresent = data.buckets.devices
      .map(b => ({ ...b, chipDevs: allChipDevs.filter(d => d.bucket_id === b.id) }))
      .filter(b => b.chipDevs.length > 0);

    const colHdrs = $("#sankey-col-headers");
    colHdrs.className = "sankey-col-headers cols-3";
    colHdrs.replaceChildren(
      colHeader("c1", "01", "聚焦芯片", chip.name),
      colHeader("c2", "02", `模组形态 (${modBucketsPresent.length})`, state.focusModBucket ? "已按模组筛选" : "点击卡片筛选右侧清单"),
      colHeader("c3", "03", "下游形态与口径", "与右侧全量清单实时联动")
    );

    renderCompactSankeySvg(data, chip, otherChips, allChipDevs, modBucketsPresent, devBucketsPresent);

    $("#sankey-footer").replaceChildren(
      el("span", "", "● 悬停右侧任意卡片，左侧实时点亮「芯片 → 模组 → 形态」归属流带"),
      el("span", "mono", "可横向滚动查看完整图形")
    );

    const drawer = $("#sankey-drawer");
    drawer.hidden = false;
    drawer.replaceChildren();

    const dHead = el("div", "dr-head");
    const dHeadLeft = el("div");
    const eyebrow = el("div", "dr-eyebrow");
    eyebrow.append(
      el("span", "dr-badge", "下游收录全览"),
      document.createTextNode(`${chip.name} · 集成硬件 ${chip.integrated_device_count} 款 / 全部 ${allChipDevs.length} 项`)
    );
    dHeadLeft.append(
      eyebrow,
      el("div", "dr-title", `${chip.name} 下游搭载与兼容分布`),
      el("div", "dr-sub", "清晰区隔商业集成整机、评估套件、参考方案与兼容验证清单")
    );
    dHead.append(dHeadLeft, btn("× 收起抽屉", () => openSankeyFocus(chip.key, state.focusModBucket), "atlas-btn"));
    drawer.append(dHead);

    const dist = el("section", "dist-section");
    const distHead = el("div", "dist-head");
    distHead.append(el("span", "dist-title", `分布排行（共 ${allChipDevs.length} 项）`));
    const seg = el("div", "seg-group");
    for (const [key, label] of [["type", "按形态口径"], ["vendor", "按合作厂商"], ["stage", "按商业阶段"]]) {
      const sb = btn(label, () => {
        state.drawerGroupBy = key;
        state.drawerFilterKey = "";
        renderSankeyDrawer(data);
      }, "seg-btn");
      sb.setAttribute("aria-pressed", String(state.drawerGroupBy === key));
      seg.append(sb);
    }
    distHead.append(seg);
    dist.append(distHead);

    const groups = computeBreakdown(allChipDevs, state.drawerGroupBy);
    const barsWrap = el("div", "dist-bars");
    const maxCnt = Math.max(1, groups[0]?.count || 1);
    groups.slice(0, 6).forEach((grp, idx) => {
      const pct = Math.round((grp.count * 100) / Math.max(1, allChipDevs.length));
      const row = el("button", "dist-row" + (state.drawerFilterKey === grp.key ? " is-selected" : ""));
      row.type = "button";
      const svgBar = svgEl("svg", { class: "dist-svg", viewBox: "0 0 100 9", preserveAspectRatio: "none" });
      svgBar.append(
        svgEl("rect", { class: "dist-track", x: 0, y: 0, width: 100, height: 9, rx: 4.5 }),
        svgEl("rect", { class: "dist-fill-" + (idx % 5), x: 0, y: 0, width: Math.max(4, Math.round((grp.count * 100) / maxCnt)), height: 9, rx: 4.5 })
      );
      const valSpan = el("span", "dist-val");
      valSpan.append(el("strong", "", `${grp.count} 项`), document.createTextNode(` · ${pct}%`));
      row.append(el("span", "dist-lbl", grp.label), svgBar, valSpan);
      row.addEventListener("click", () => {
        state.drawerFilterKey = state.drawerFilterKey === grp.key ? "" : grp.key;
        renderSankeyDrawer(data);
      });
      barsWrap.append(row);
    });
    dist.append(barsWrap);
    drawer.append(dist);

    const fbar = el("div", "dr-filter-bar");
    const pills = el("div", "dr-pills");
    const allPill = btn(`全部 (${allChipDevs.length})`, () => {
      state.focusModBucket = "";
      renderSankeyDrawer(data);
    }, "dr-pill");
    allPill.setAttribute("aria-pressed", String(!state.focusModBucket));
    pills.append(allPill);
    for (const mb of modBucketsPresent) {
      const p = btn(`${mb.name.split(" ")[0]} (${mb.chipDevs.length})`, () => {
        state.focusModBucket = state.focusModBucket === mb.id ? "" : mb.id;
        renderSankeyDrawer(data);
      }, "dr-pill");
      p.setAttribute("aria-pressed", String(state.focusModBucket === mb.id));
      pills.append(p);
    }
    const sortSel = el("select", "dr-sort");
    sortSel.setAttribute("aria-label", "设备列表排序");
    sortSel.add(new Option("集成整机优先", "score"));
    sortSel.add(new Option("按名称 A–Z", "name"));
    sortSel.value = state.focusSort;
    sortSel.addEventListener("change", () => { state.focusSort = sortSel.value; renderSankeyDrawer(data); });
    fbar.append(pills, sortSel);
    drawer.append(fbar);

    let listDevs = allChipDevs.filter(d => {
      if (state.focusModBucket && !d.module_bucket_ids.includes(state.focusModBucket)) return false;
      if (state.drawerFilterKey) {
        if (state.drawerGroupBy === "type" && d.bucket_id !== state.drawerFilterKey) return false;
        if (state.drawerGroupBy === "vendor" && (d.vendor || "未注明厂商") !== state.drawerFilterKey) return false;
        if (state.drawerGroupBy === "stage" && (d.stage || d.integration_type) !== state.drawerFilterKey) return false;
      }
      return true;
    });
    listDevs.sort((a, b) => state.focusSort === "name" ? a.name.localeCompare(b.name) : (b.score - a.score || b.fact_count - a.fact_count));

    const listEl = el("div", "dr-list");
    if (!listDevs.length) {
      listEl.append(el("div", "m-empty", "当前组合筛选下没有记录，请点击清除筛选。"));
    }
    listDevs.forEach((d, idx) => {
      const card = el("article", "dr-card");
      card.dataset.devKey = d.key;
      const top = el("div", "dr-card-top");
      const titleGrp = el("div", "dr-card-title");
      titleGrp.append(el("span", "dr-rank", "#" + (idx + 1)), el("span", "dr-name", d.name));
      top.append(titleGrp);
      if (d.vendor) top.append(el("span", "dr-vendor", d.vendor));

      const tags = el("div", "dr-tags");
      const modLabel = d.module_bucket_ids.map(id => data.buckets.modules.find(b => b.id === id)?.name.split(" ")[0] || id).join(" / ");
      tags.append(
        el("span", "a-badge emerald", modLabel),
        el("span", "a-badge " + (d.bucket_id === "compat" || d.bucket_id === "scheme" ? "slate" : "amber"), d.bucket_name),
        el("span", "a-badge " + (d.integration_type === "已集成" ? "cyan" : "warn"), d.stage || d.integration_type)
      );
      if (d.host_chip) tags.append(el("span", "", "主控 " + d.host_chip));
      if (!d.has_explicit_industry) tags.append(el("span", "", "行业待标注"));

      const foot = el("div", "dr-card-foot");
      foot.append(el("span", "", `${d.fact_count} 条事实 · ${d.source_count} 份原文`));
      const acts = el("div", "dr-card-acts");
      acts.append(
        basketAction(d, "link-btn"),
        btn("单机拆解 ↗", () => setMode("topology", { entityId: d.id }), "link-btn")
      );
      foot.append(acts);
      card.append(top, tags, foot);

      card.addEventListener("mouseenter", () => {
        state.hoverDevice = d;
        card.classList.add("is-hovered");
        renderCompactSankeySvg(data, chip, otherChips, allChipDevs, modBucketsPresent, devBucketsPresent);
      });
      card.addEventListener("mouseleave", () => {
        state.hoverDevice = null;
        card.classList.remove("is-hovered");
        renderCompactSankeySvg(data, chip, otherChips, allChipDevs, modBucketsPresent, devBucketsPresent);
      });
      listEl.append(card);
    });
    drawer.append(listEl);

    const dFoot = el("footer", "dr-foot");
    dFoot.append(
      el("span", "", `当前显示：${listDevs.length} / ${allChipDevs.length} 项（可独立滚动）`),
      btn("进入生态级联分栏 →", () => setMode("drilldown", { chipKey: chip.key }), "link-btn")
    );
    drawer.append(dFoot);
  }

  function computeBreakdown(devs, groupBy) {
    const map = new Map();
    for (const d of devs) {
      let key, label;
      if (groupBy === "vendor") {
        key = label = d.vendor || "未注明厂商";
      } else if (groupBy === "stage") {
        key = label = d.stage || d.integration_type;
      } else {
        key = d.bucket_id;
        label = d.bucket_name;
      }
      const prev = map.get(key) || { key, label, count: 0 };
      prev.count += 1;
      map.set(key, prev);
    }
    return [...map.values()].sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
  }

  function renderCompactSankeySvg(data, chip, otherChips, allChipDevs, modBucketsPresent, devBucketsPresent) {
    const svg = $("#sankey-svg");
    svg.setAttribute("viewBox", "0 0 720 536");
    svg.setAttribute("preserveAspectRatio", "xMidYMid meet");
    svg.replaceChildren();
    addSankeyGradients(svg);

    const x1 = 6, w1 = 178;
    const x2 = 248, w2 = 198;
    const x3 = 512, w3 = 202;
    const mainH = otherChips.length ? 452 : 524;

    const map1 = new Map([[chip.key, { item: chip, x: x1, y: 6, w: w1, h: mainH }]]);
    const c2Boxes = stackColumn(modBucketsPresent, 524, 12, 74, b => Math.max(1, b.chipDevs.length));
    const map2 = new Map(c2Boxes.map(b => [b.item.id, { ...b, x: x2, w: w2, y: b.y + 6 }]));
    const c3Boxes = stackColumn(devBucketsPresent, 524, 10, 56, b => Math.max(1, b.chipDevs.length));
    const map3 = new Map(c3Boxes.map(b => [b.item.id, { ...b, x: x3, w: w3, y: b.y + 6 }]));

    const hd = state.hoverDevice;
    const litMbs = hd ? new Set(hd.module_bucket_ids) : (state.focusModBucket ? new Set([state.focusModBucket]) : null);
    const litDb = hd ? hd.bucket_id : (state.drawerGroupBy === "type" && state.drawerFilterKey ? state.drawerFilterKey : "");

    const edges12 = modBucketsPresent.map(b => ({ source: chip.key, target: b.id, weight: Math.max(1, b.chipDevs.length) }));
    const pair23 = new Map();
    for (const d of allChipDevs) {
      for (const mb of d.module_bucket_ids) {
        if (!map2.has(mb) || !map3.has(d.bucket_id)) continue;
        const k = mb + "|" + d.bucket_id;
        pair23.set(k, { source: mb, target: d.bucket_id, weight: (pair23.get(k)?.weight || 0) + 1 });
      }
    }
    const edges23 = [...pair23.values()];

    const gRibbons = svgEl("g");
    const gNodes = svgEl("g");
    svg.append(gRibbons, gNodes);

    drawRibbonLayer(gRibbons, edges12, map1, map2, e => {
      const lit = !litMbs || litMbs.has(e.target);
      return { fill: hd && lit ? "url(#g-cyan)" : "url(#g-hi-1)", cls: lit ? "is-lit" : "is-dim" };
    });
    drawRibbonLayer(gRibbons, edges23, map2, map3, e => {
      const lit = (!litMbs || litMbs.has(e.source)) && (!litDb || e.target === litDb);
      return { fill: hd && lit ? "url(#g-cyan)" : "url(#g-hi-2)", cls: lit ? "is-lit" : "is-dim" };
    });

    const cBox = map1.get(chip.key);
    const cg = svgEl("g", { class: "sk-node" });
    cg.append(
      svgEl("rect", { x: cBox.x, y: cBox.y, width: cBox.w, height: cBox.h, rx: 12, fill: "#101b2e", stroke: "#38bdf8", "stroke-width": 1.6 }),
      svgEl("rect", { x: cBox.x + 12, y: cBox.y + 16, width: 68, height: 18, rx: 4, fill: "#14344c" }),
      svgEl("text", { x: cBox.x + 46, y: cBox.y + 29, fill: "#7dd3fc", "font-size": 10, "font-weight": 700, "text-anchor": "middle" }, chip.role_label),
      svgEl("text", { x: cBox.x + 12, y: cBox.y + 62, fill: "#f8fafc", "font-size": 17.5, "font-weight": 700 }, truncate(chip.name, 12)),
      svgEl("text", { x: cBox.x + 12, y: cBox.y + 84, fill: "#94a3b8", "font-size": 11 }, truncate(chip.headline_spec, 20)),
      svgEl("line", { x1: cBox.x + 12, y1: cBox.y + 112, x2: cBox.x + cBox.w - 12, y2: cBox.y + 112, stroke: "#1f2e47" }),
      svgEl("text", { x: cBox.x + 12, y: cBox.y + 136, fill: "#64748b", "font-size": 11 }, "全生态汇总"),
      svgEl("text", { x: cBox.x + 12, y: cBox.y + 162, fill: "#6ee7b7", "font-size": 13, "font-weight": 700 }, `${modBucketsPresent.length} 类模组形态`),
      svgEl("text", { x: cBox.x + 12, y: cBox.y + 186, fill: "#fcd34d", "font-size": 13, "font-weight": 700 }, `集成 ${chip.integrated_device_count} / 共 ${allChipDevs.length}`),
      svgEl("text", { x: cBox.x + 12, y: cBox.y + 210, fill: "#f9a8d4", "font-size": 13, "font-weight": 700 }, `${chip.industry_count} 实证行业`)
    );
    if (hd) {
      cg.append(
        svgEl("rect", { x: cBox.x + 10, y: cBox.y + cBox.h - 76, width: cBox.w - 20, height: 60, rx: 8, fill: "#0e293d", stroke: "#38bdf8" }),
        svgEl("text", { x: cBox.x + 18, y: cBox.y + cBox.h - 54, fill: "#7dd3fc", "font-size": 10.5, "font-weight": 700 }, "联动高亮中"),
        svgEl("text", { x: cBox.x + 18, y: cBox.y + cBox.h - 32, fill: "#f8fafc", "font-size": 11.5, "font-weight": 600 }, truncate(hd.name, 16))
      );
    }
    gNodes.append(cg);

    if (otherChips.length) {
      const ay = cBox.y + cBox.h + 10;
      const ah = 524 - cBox.h - 10;
      const ag = svgEl("g", { class: "sk-node", tabindex: 0, role: "button" });
      ag.append(
        svgEl("rect", { x: x1, y: ay, width: w1, height: ah, rx: 10, fill: "#0c121e", stroke: "#283956", "stroke-dasharray": "5 4" }),
        svgEl("text", { x: x1 + 12, y: ay + 25, fill: "#cbd5e1", "font-size": 11.5, "font-weight": 600 }, `已收拢其余 ${otherChips.length} 家族`),
        svgEl("text", { x: x1 + 12, y: ay + 46, fill: "#38bdf8", "font-size": 11 }, "点击切换其他芯片 ▾")
      );
      ag.addEventListener("click", ev => { ev.stopPropagation(); toggleChipSwitchPopover(otherChips); });
      gNodes.append(ag);
    }

    const totalDevs = Math.max(1, allChipDevs.length);
    for (const box of map2.values()) {
      const b = box.item;
      const isLit = !litMbs || litMbs.has(b.id);
      const isGlow = hd && litMbs.has(b.id);
      const pct = Math.round((b.chipDevs.length * 100) / totalDevs);
      const g = svgEl("g", { class: "sk-node" + (!isLit ? " is-dim" : ""), tabindex: 0, role: "button" });
      g.append(
        svgEl("rect", {
          x: box.x, y: box.y, width: box.w, height: box.h, rx: 10,
          fill: isGlow ? "#0f2c3a" : "#101e26",
          stroke: isGlow ? "#38bdf8" : (state.focusModBucket === b.id ? "#34d399" : "#22464b"),
          "stroke-width": isGlow || state.focusModBucket === b.id ? 2 : 1.2,
          class: "sk-card-bg",
        }),
        svgEl("text", { x: box.x + 12, y: box.y + 24, fill: "#f8fafc", "font-size": 13, "font-weight": 700 }, b.name),
        svgEl("text", { x: box.x + 12, y: box.y + 44, fill: "#6ee7b7", "font-size": 11 }, `占 ${pct}% · 承接 ${b.chipDevs.length} 项`)
      );
      if (box.h >= 82 && isGlow) {
        g.append(svgEl("text", { x: box.x + 12, y: box.y + box.h - 14, fill: "#7dd3fc", "font-size": 10.5, "font-weight": 600 }, "联动路径经过此形态"));
      }
      g.addEventListener("click", () => {
        state.focusModBucket = state.focusModBucket === b.id ? "" : b.id;
        renderSankeyDrawer(data);
      });
      gNodes.append(g);
    }

    for (const box of map3.values()) {
      const b = box.item;
      const isLit = !litDb || litDb === b.id;
      const isGlow = hd && hd.bucket_id === b.id;
      const isRef = Boolean(b.is_reference);
      const pct = Math.round((b.chipDevs.length * 100) / totalDevs);
      const g = svgEl("g", { class: "sk-node" + (!isLit ? " is-dim" : ""), tabindex: 0, role: "button" });
      g.append(
        svgEl("rect", {
          x: box.x, y: box.y, width: box.w, height: box.h, rx: 10,
          fill: isGlow ? "#0f2c3a" : (isRef ? "#0e1522" : "#1c1814"),
          stroke: isGlow ? "#38bdf8" : (litDb === b.id ? "#fbbf24" : (isRef ? "#33425c" : "#3a3222")),
          "stroke-width": isGlow || litDb === b.id ? 2 : 1.2,
          "stroke-dasharray": isRef ? "5 3" : null,
          class: "sk-card-bg",
        }),
        svgEl("text", { x: box.x + 12, y: box.y + 22, fill: "#f8fafc", "font-size": 12.5, "font-weight": 700 }, truncate(b.name, 19)),
        svgEl("text", { x: box.x + 12, y: box.y + 41, fill: isRef ? "#94a3b8" : "#fcd34d", "font-size": 11.5, "font-weight": 600 }, `${b.chipDevs.length} 项（占 ${pct}%）`)
      );
      if (box.h >= 72) {
        g.append(svgEl("text", { x: box.x + 12, y: box.y + box.h - 11, fill: isGlow ? "#7dd3fc" : "#94a3b8", "font-size": 10.5 },
          isGlow ? "当前悬停条目归属此形态" : "点击筛选右侧列表 →"));
      }
      g.addEventListener("click", () => {
        state.drawerGroupBy = "type";
        state.drawerFilterKey = state.drawerFilterKey === b.id ? "" : b.id;
        renderSankeyDrawer(data);
      });
      gNodes.append(g);
    }
  }

  function kpiCard(tone, title, badge, num, unit, sub) {
    const card = el("article", "sk-kpi " + tone);
    const head = el("div", "sk-kpi-head");
    const t = el("span", "sk-kpi-title");
    t.append(el("span", "sk-kpi-dot"), document.createTextNode(title));
    head.append(t, el("span", "sk-kpi-badge", badge));
    const val = el("div", "sk-kpi-val");
    val.append(el("strong", "sk-kpi-num mono", num), el("span", "sk-kpi-unit", unit));
    card.append(head, val, el("div", "sk-kpi-sub", sub));
    return card;
  }

  function colHeader(cls, step, title, sub, badge = "", hot = false) {
    const box = el("div", "sk-ch " + cls);
    const top = el("div", "sk-ch-top");
    const left = el("span", "sk-ch-left");
    left.append(el("span", "sk-step", step), document.createTextNode(title));
    top.append(left);
    if (badge) top.append(el("span", "sk-ch-badge" + (hot ? " hot" : ""), badge));
    box.append(top, el("div", "sk-ch-sub", sub));
    return box;
  }

  // ═════════════════════════════════════════════════════════════════════════
  // MODE 2: ANTI-DIVERGENCE 4-COLUMN MILLER DRILLDOWN
  // ═════════════════════════════════════════════════════════════════════════
  function renderDrilldown() {
    const data = state.atlas;
    if (!data) return;

    const chips = data.chips;
    if (!chips.length) {
      $("#drill-trace").replaceChildren();
      $("#m-foot-2").textContent = "当前没有可用的下游模组";
      for (const count of $$("#miller-grid .col-badge")) count.textContent = "0";
      $("#m-col-1").replaceChildren(el("div", "m-empty", "当前筛选无芯片"));
      $("#m-col-2").replaceChildren();
      $("#m-col-3").replaceChildren();
      $("#m-col-4-cases").replaceChildren();
      $("#m-col-4-summary").replaceChildren();
      return;
    }

    const selChip = chips.find(c => c.key === state.drill.chipKey) || chips[0];
    state.drill.chipKey = selChip.key;

    const chipMods = data.modules.filter(m => m.chip_keys.includes(selChip.key));
    let selMod = chipMods.find(m => m.key === state.drill.modKey) || null;
    if (!selMod && chipMods.length && state.drill.modKey !== "__all__") {
      selMod = chipMods[0];
      state.drill.modKey = selMod.key;
    }

    const chipDevs = devicesForChip(data, selChip.key, selMod?.key);
    let selDev = chipDevs.find(d => d.key === state.drill.devKey) || chipDevs[0] || null;
    state.drill.devKey = selDev ? selDev.key : "";

    const displayCases = data.cases.filter(cs => {
      if (!cs.chip_keys.includes(selChip.key)) return false;
      if (selDev) return selDev.case_ids.includes(cs.id);
      return !selMod || cs.module_keys.includes(selMod.key);
    });

    const trace = $("#drill-trace");
    const chain = el("div", "trace-chain");
    chain.append(el("span", "trace-label", "当前追踪链路："), el("span", "trace-node t1", selChip.name));
    if (selMod) chain.append(el("span", "trace-sep", "›"), el("span", "trace-node t2", selMod.name));
    if (selDev) chain.append(el("span", "trace-sep", "›"), el("span", "trace-node t3", (selDev.vendor ? selDev.vendor + " " : "") + selDev.name));
    if (displayCases.length) chain.append(el("span", "trace-sep", "›"), el("span", "trace-node t4", truncate(displayCases[0].name, 22)));

    const targetId = selDev ? selDev.id : (selMod ? selMod.id : selChip.id);
    const targetName = selDev ? selDev.name : (selMod ? selMod.name : selChip.name);
    const acts = el("div", "trace-actions");
    acts.append(
      btn("在桑基中局部展开", () => setMode("sankey", { chipKey: selChip.key, sankeyStage: "focus" }), "atlas-btn"),
      btn(`打开 ${truncate(targetName, 16)} 架构拆解 ↗`, () => setMode("topology", { entityId: targetId }), "atlas-btn primary")
    );
    trace.replaceChildren(chain, acts);

    // Col 1: Chips
    $("#m-cnt-1").textContent = String(chips.length);
    const c1 = $("#m-col-1");
    c1.replaceChildren();
    for (const c of chips) {
      const card = el("button", "m-card" + (c.key === selChip.key ? " is-selected" : "") + (c.is_pending ? " is-muted" : ""));
      card.type = "button";
      const top = el("div", "m-card-top");
      top.append(el("span", "m-card-name", c.name), el("span", "a-badge " + (c.role_label.includes("GenAI") ? "cyan" : "indigo"), c.role_label));
      const sub = el("div", "m-card-sub", [c.vendor || "跟踪中", c.is_series_platform ? "系列平台" : "", c.folded_count ? `含 ${c.folded_count} 项变体` : ""].filter(Boolean).join(" · "));
      card.append(top, sub);
      if (c.badges.length) {
        const pills = el("div", "m-pills");
        c.badges.forEach(b => pills.append(el("span", "m-spec", b)));
        card.append(pills);
      }
      const foot = el("div", "m-card-foot");
      foot.append(
        el("span", c.is_pending ? "" : "m-rollup",
          c.is_pending ? "待补充下游整机与案例" : `${c.module_bucket_count} 形态 · 集成 ${c.integrated_device_count} / 共 ${c.device_count} · ${c.case_count} 案例`),
        el("span", "", "›")
      );
      card.append(foot);
      card.addEventListener("click", () => {
        state.drill.chipKey = c.key;
        state.drill.modKey = "";
        state.drill.devKey = "";
        syncUrl();
        renderDrilldown();
      });
      c1.append(card);
    }

    // Col 2: Modules
    $("#m-cnt-2").textContent = String(chipMods.length);
    const c2 = $("#m-col-2");
    c2.replaceChildren();
    if (!chipMods.length) {
      c2.append(el("div", "m-empty", selChip.is_pending ? "该芯片尚未收录下游模组，可发起定向研究。" : "暂无关联模组记录"));
    } else {
      const allBtn = el("button", "m-card" + (!selMod ? " is-selected" : ""));
      allBtn.type = "button";
      const allTop = el("div", "m-card-top");
      allTop.append(el("span", "m-card-name", "全部模组与直载"), el("span", "a-badge emerald", `${selChip.device_count} 项`));
      allBtn.append(allTop, el("div", "m-card-sub", `跨全部 ${chipMods.length} 个承载形态查看 ${selChip.name} 下游`));
      allBtn.addEventListener("click", () => {
        state.drill.modKey = "__all__";
        state.drill.devKey = "";
        renderDrilldown();
      });
      c2.append(allBtn);

      const groupedMods = groupByOrdered(chipMods, m => m.bucket_name);
      for (const [bName, items] of groupedMods) {
        const hdr = el("div", "m-group-hdr");
        hdr.append(el("span", "", bName), el("span", "", `${items.length} 款`));
        c2.append(hdr);
        for (const m of items) {
          const card = el("button", "m-card" + (selMod?.key === m.key ? " is-selected" : ""));
          card.type = "button";
          const top = el("div", "m-card-top");
          top.append(
            el("span", "m-card-name", m.name),
            el("span", "a-badge " + (m.is_first_party ? "emerald" : "slate"), m.is_first_party ? `${m.vendor} 原厂` : (m.vendor || m.kind))
          );
          const sub = el("div", "m-card-sub", [m.kind, m.folded_count ? `已折叠 ${m.folded_count} 个变体/料号` : ""].filter(Boolean).join(" · "));
          card.append(top, sub);
          if (m.badges.length) {
            const pills = el("div", "m-pills");
            m.badges.forEach(b => pills.append(el("span", "m-spec", b)));
            card.append(pills);
          }
          const foot = el("div", "m-card-foot");
          foot.append(el("span", "m-rollup", `→ 关联 ${m.device_count} 项下游设备与方案`), el("span", "", "›"));
          card.append(foot);
          card.addEventListener("click", () => {
            state.drill.modKey = m.key;
            state.drill.devKey = "";
            renderDrilldown();
          });
          c2.append(card);
        }
      }
    }
    $("#m-foot-2").textContent = `仅显示 ${selChip.name} 的直接下游模组`;

    // Col 3: Devices
    $("#m-cnt-3").textContent = String(chipDevs.length);
    const c3 = $("#m-col-3");
    c3.replaceChildren();
    if (!chipDevs.length) {
      c3.append(el("div", "m-empty", "当前路径暂未收录下游搭载整机。"));
    } else {
      const groupedDevs = groupByOrdered(chipDevs, d => d.bucket_name);
      for (const [bName, items] of groupedDevs) {
        const hdr = el("div", "m-group-hdr");
        hdr.append(el("span", "", bName), el("span", "", `${items.length} 项`));
        c3.append(hdr);
        for (const d of items) {
          const card = el("button", "m-card" + (selDev?.key === d.key ? " is-selected" : ""));
          card.type = "button";
          const top = el("div", "m-card-top");
          top.append(
            el("span", "m-card-name", d.name),
            el("span", "a-badge " + (d.vendor ? "amber" : "slate"), d.vendor || d.kind)
          );
          const subParts = [];
          if (d.host_chip) subParts.push("主控: " + d.host_chip);
          subParts.push(`${d.fact_count} 条事实`);
          if (d.folded_count) subParts.push(`含 ${d.folded_count} 变体`);
          card.append(top, el("div", "m-card-sub", subParts.join(" · ")));
          const pills = el("div", "m-pills");
          pills.append(el("span", "m-spec", d.integration_type));
          if (d.stage) pills.append(el("span", "m-spec", d.stage));
          if (d.ai_compute) pills.append(el("span", "m-spec", d.ai_compute));
          if (!d.has_explicit_industry) pills.append(el("span", "m-spec", "行业待标注"));
          card.append(pills);
          const foot = el("div", "m-card-foot");
          foot.append(
            el("span", "m-rollup", d.case_ids.length ? `→ ${d.case_ids.length} 项实证行业案例` : `→ ${d.source_count} 份原文依据`),
            el("span", "", "›")
          );
          card.append(foot);
          card.addEventListener("click", () => {
            state.drill.devKey = d.key;
            renderDrilldown();
          });
          c3.append(card);
        }
      }
    }

    // Col 4 Top: Cases
    $("#m-cnt-4").textContent = String(displayCases.length);
    const c4Cases = $("#m-col-4-cases");
    c4Cases.replaceChildren();
    if (!displayCases.length) {
      c4Cases.append(el("div", "m-empty", "当前路径暂无已收录终端案例"));
    } else {
      displayCases.forEach((cs, idx) => {
        const card = el("article", "case-card" + (idx === 0 ? " hl" : ""));
        const tags = el("div", "m-pills");
        tags.append(
          el("span", "a-badge " + (cs.has_explicit_industry ? "rose" : "slate"), cs.industry_name),
          el("span", "a-badge emerald", cs.stage)
        );
        card.append(
          tags,
          el("div", "case-title", cs.name),
          el("div", "case-meta", `${cs.vendors.slice(0, 3).join(" · ") || "公开案例"} · ${cs.fact_count} 条事实 · ${cs.source_count} 份原文`)
        );
        c4Cases.append(card);
      });
    }

    // Col 4 Bottom: Researcher 1-Page Summary (reconciled counts!)
    const sum = $("#m-col-4-summary");
    sum.replaceChildren();
    const activeObj = selDev || selMod || selChip;
    const isDev = Boolean(selDev);
    const head = el("div", "sum-head");
    const hLeft = el("div");
    hLeft.append(
      el("div", "sum-eyebrow", `当前选中 · ${activeObj.role_label || activeObj.kind} · #${activeObj.id}`),
      el("div", "sum-name", (activeObj.vendor && !activeObj.name.includes(activeObj.vendor) ? activeObj.vendor + " " : "") + activeObj.name),
      el("div", "sum-sub", isDev ? `${activeObj.bucket_name} · ${activeObj.integration_type}` : (activeObj.vendor || "边缘 AI 生态实体"))
    );
    head.append(hLeft, el("span", "ins-verified" + (activeObj.conflict_count ? " warn" : ""),
      activeObj.conflict_count ? `${activeObj.conflict_count} 冲突` : `核对 ${activeObj.verified_fact_count || 0} 条`));
    sum.append(head);

    const kpi2 = el("div", "kpi-2x2");
    const kpis = isDev ? [
      ["设备 AI 算力", activeObj.ai_compute || "—", activeObj.ai_compute ? "设备规格" : "暂无设备算力依据"],
      ["主控计算平台", activeObj.host_chip || "暂未收录", activeObj.host_arch || "待核对原文"],
      [activeObj.bucket_id === "compat" ? "兼容组件" : "关联组件", selMod?.name ||
        activeObj.module_bucket_ids.map(id => data.buckets.modules.find(b => b.id === id)?.name).join(" / "),
        selMod?.kind || activeObj.integration_type],
      ["事实与原文规模", `${activeObj.fact_count} 条事实`, `${activeObj.folded_count ? `本档 ${activeObj.own_fact_count} + 变体 · ` : ""}${activeObj.source_count} 原文`],
    ] : [
      ["芯片定位", selChip.role_label, selChip.vendor || "独立加速器"],
      ["核心参数", selChip.headline_spec || "—", selChip.badges.slice(2).join(" · ") || "规格已收录"],
      ["下游生态", `集成 ${selChip.integrated_device_count} / 共 ${selChip.device_count}`, `${selChip.module_count} 类模组 · ${selChip.case_count} 案例`],
      ["事实与原文规模", `${activeObj.fact_count} 条事实`, `${activeObj.source_count} 份原文 · 核对 ${activeObj.verified_fact_count || 0}`],
    ];
    for (const [l, v, s] of kpis) {
      const kb = el("div", "kbox");
      kb.append(el("div", "kbox-lbl", l), el("div", "kbox-val", truncate(v, 22)), el("div", "kbox-sub", truncate(s, 26)));
      kpi2.append(kb);
    }
    sum.append(kpi2);

    const sActs = el("div", "sum-actions");
    sActs.append(
      btn("打开架构拆解拓扑 ↗", () => setMode("topology", { entityId: activeObj.id }), "atlas-btn solid"),
      basketAction(activeObj.is_virtual_direct ? selChip : activeObj, "atlas-btn")
    );
    const fullLink = el("a", "atlas-btn", "完整档案");
    fullLink.href = "/map/entity/" + activeObj.id;
    const reqLink = el("a", "atlas-btn", "定向研究");
    reqLink.href = `/questions?target_kind=entity&target_id=${activeObj.id}`;
    sActs.append(fullLink, reqLink);
    sum.append(sActs);

    if (activeObj.variants && activeObj.variants.length > 1) {
      const acc = el("details", "sku-accordion");
      acc.append(el("summary", "", `同系列订购料号与变体档案（${activeObj.variants.length} 份）`));
      const ul = el("div", "sku-list");
      for (const v of activeObj.variants) {
        const row = el("div", "sku-row");
        row.append(
          btn(`${v.name}${v.variant ? " · " + v.variant : ""}`, () => setMode("topology", { entityId: v.id }), ""),
          el("small", "", `${v.kind} · #${v.id}`)
        );
        ul.append(row);
      }
      acc.append(ul);
      sum.append(acc);
    }
  }

  function groupByOrdered(items, keyFn) {
    const map = new Map();
    for (const item of items) {
      const k = keyFn(item);
      if (!map.has(k)) map.set(k, []);
      map.get(k).push(item);
    }
    return [...map.entries()];
  }

  // ═════════════════════════════════════════════════════════════════════════
  // MODE 3: ADAPTIVE CONVERGENT BOM TOPOLOGY + RECONSTRUCTED INSPECTOR
  // ═════════════════════════════════════════════════════════════════════════
  async function loadTopology(entityId) {
    if (!entityId) {
      $("#topo-empty").hidden = false;
      state.topoData = null;
      $("#topo-svg").replaceChildren();
      $("#topo-svg").setAttribute("hidden", "");
      $("#topo-empty").replaceChildren(el("strong", "", "暂无可拆解的硬件设备"), el("span", "", "请先在产业格局或生态下钻中选择一台设备、模组或芯片。"));
      $("#topo-dock").replaceChildren();
      $("#topo-inspector").replaceChildren();
      return;
    }
    const ticket = ++viewReqId;
    app.setAttribute("aria-busy", "true");
    clearNotice();
    try {
      const data = await api("topology/" + entityId);
      if (ticket !== viewReqId) return;
      state.topoEntityId = data.entity.id;
      state.topoData = data;
      state.topoAllModels = false;
      syncModeChrome();
      syncUrl();
      renderTopology(data);
    } catch (err) {
      if (ticket === viewReqId) showNotice(err);
    } finally {
      if (ticket === viewReqId) app.setAttribute("aria-busy", "false");
    }
  }

  function renderTopology(data) {
    $("#topo-empty").hidden = true;
    $("#topo-svg").removeAttribute("hidden");
    const role = data.entity.subject_role;
    if (role === "chip") {
      $("#topo-mode-badge").textContent = "芯片生态收敛视图";
      $("#topo-mode-desc").textContent = "原厂芯片本体 → 直接承载模组与板卡 → 代表性下游设备与案例";
    } else if (role === "module") {
      $("#topo-mode-badge").textContent = "模组 / 板卡架构视图";
      $("#topo-mode-desc").textContent = "上游独立芯片 → 模组本体（区分模组厂与芯片原厂）→ 下游搭载与兼容设备";
    } else if (role === "device") {
      $("#topo-mode-badge").textContent = "设备组件";
      $("#topo-mode-desc").textContent = "分别查看主控平台、加速组件及其关联依据";
    } else {
      $("#topo-mode-badge").textContent = data.entity.kind;
      $("#topo-mode-desc").textContent = "查看当前档案和上下游清单";
    }
    $("#topo-zoom-val").textContent = Math.round(state.topoZoom * 100) + "%";

    renderTopologySvg(data);
    const count = $$("#topo-svg .topo-node").length;
    $("#topo-node-count").textContent = `${count} 个图形节点`;
    renderTopologyDock(data);
    renderTopologyInspector(data);
  }

  function renderTopologySvg(data) {
    const svg = $("#topo-svg");
    const baseW = 920;
    const baseH = 440;
    svg.setAttribute("width", Math.round(baseW * state.topoZoom));
    svg.setAttribute("height", Math.round(baseH * state.topoZoom));
    svg.setAttribute("viewBox", `0 0 ${baseW} ${baseH}`);
    svg.setAttribute("preserveAspectRatio", "xMidYMid meet");
    svg.replaceChildren();

    const defs = svgEl("defs");
    for (const [id, color] of [["arr-cyan", "#38bdf8"], ["arr-em", "#34d399"], ["arr-in", "#818cf8"], ["arr-rose", "#f472b6"], ["arr-am", "#fbbf24"]]) {
      const mk = svgEl("marker", { id, viewBox: "0 0 10 10", refX: 8, refY: 5, markerWidth: 6, markerHeight: 6, orient: "auto" });
      mk.append(svgEl("path", { d: "M 0 1 L 9 5 L 0 9 z", fill: color }));
      defs.append(mk);
    }
    svg.append(defs);

    const role = data.entity.subject_role;
    if (role === "chip") {
      renderChipTopologySvg(svg, data);
      return;
    }
    if (role === "module") {
      renderModuleTopologySvg(svg, data);
      return;
    }
    if (role === "device") {
      renderDeviceTopologySvg(svg, data);
      return;
    }
    drawTopoCard(svg, {
      x: 290, y: 170, w: 340, h: 100, accent: "#38bdf8", fill: "#102035", stroke: "#38bdf8",
      eyebrow: `${data.entity.kind} · #${data.entity.id}`, title: data.entity.name,
      sub: `${data.entity.fact_count} 条事实 · 查看完整档案`,
      onClick: () => { window.location.href = "/map/entity/" + data.entity.id; },
    });
  }

  // Adaptive Layout 1: Chip Subject (ZERO empty left boxes!)
  function renderChipTopologySvg(svg, data) {
    const e = data.entity;
    const ds = data.downstream;
    // Left: Chip Vendor & Silicon Overview
    svg.append(
      svgEl("rect", { x: 20, y: 84, width: 236, height: 272, rx: 14, fill: "rgba(19,25,50,0.58)", stroke: "#324170", "stroke-dasharray": "6 4" }),
      svgEl("text", { x: 34, y: 108, fill: "#a5b4fc", "font-size": 12, "font-weight": 700 }, "上游原厂与芯片定位")
    );
    if (data.track_b.vendor) {
      drawTopoCard(svg, {
        x: 34, y: 124, w: 208, h: 86, accent: "#818cf8", fill: "#131932", stroke: "#475694",
        eyebrow: data.track_b.vendor.subtitle || "芯片原厂",
        title: data.track_b.vendor.name,
        sub: data.track_b.vendor.id ? `厂商档案 · #${data.track_b.vendor.id}` : "硅片原厂",
        onClick: data.track_b.vendor.id ? () => setMode("ecosystem", { ecoTab: "vendors", ecoSelectedId: data.track_b.vendor.id }) : null,
      });
      drawTopoWire(svg, 242, 167, 304, 200, "#818cf8", "url(#arr-in)", "厂商");
    }
    drawTopoCard(svg, {
      x: 34, y: 230, w: 208, h: 108, accent: "#38bdf8", fill: "#0e192b", stroke: "#233c5c",
      eyebrow: "合并变体与事实规模",
      title: `${e.fact_count} 条已发布事实`,
      sub: `本档 ${e.own_fact_count} 条 · ${data.inspector.variants.length} 变体 · ${e.source_count} 原文`,
      onClick: null,
    });

    // Center: Focus Chip
    const cx = 306, cy = 132, cw = 228, ch = 176;
    const cg = svgEl("g", { class: "topo-node" });
    cg.append(
      svgEl("rect", { x: cx, y: cy, width: cw, height: ch, rx: 14, fill: "#151c36", stroke: "#818cf8", "stroke-width": 2.2 }),
      svgEl("text", { x: cx + cw / 2, y: cy + 24, fill: "#a5b4fc", "font-size": 11, "font-weight": 700, "text-anchor": "middle" }, `焦点芯片 · ${e.kind} #${e.id}`),
      svgEl("text", { x: cx + cw / 2, y: cy + 68, fill: "#f8fafc", "font-size": 21, "font-weight": 700, "text-anchor": "middle" }, truncate(e.name, 15)),
      svgEl("text", { x: cx + cw / 2, y: cy + 100, fill: "#cbd5e1", "font-size": 11.5, "text-anchor": "middle" }, truncate(e.specs.join(" · ") || "暂无芯片规格", 26)),
      svgEl("text", { x: cx + cw / 2, y: cy + 132, fill: "#7dd3fc", "font-size": 11, "text-anchor": "middle" },
        `承载 ${ds.modules.length} 款模组 · ${ds.devices.length} 款直连设备 · ${ds.cases.length} 案例`),
      svgEl("text", { x: cx + cw / 2, y: cy + 156, fill: "#94a3b8", "font-size": 10.5, "text-anchor": "middle" }, `人工核对/确认 ${e.verified_fact_count} 条`)
    );
    svg.append(cg);

    // Right Top: Direct Modules; Right Bottom: Cases / Devices
    const rx = 594, rw = 304;
    svg.append(
      svgEl("rect", { x: rx - 10, y: 18, width: rw + 20, height: 210, rx: 14, fill: "rgba(15,34,38,0.48)", stroke: "#224d52", "stroke-dasharray": "5 4" }),
      svgEl("text", { x: rx + 4, y: 38, fill: "#6ee7b7", "font-size": 11.5, "font-weight": 700 }, `直接承载模组与板卡（${ds.modules.length}）`)
    );
    if (ds.modules.length) {
      ds.modules.slice(0, 3).forEach((m, i) => {
        const y = 48 + i * 56;
        drawTopoCard(svg, {
          x: rx, y, w: rw, h: 48, accent: "#34d399", fill: "#0f2328", stroke: "#26595b",
          eyebrow: m.kind, title: m.name, sub: "",
          onClick: () => loadTopology(m.id),
        });
        drawTopoCurve(svg, cx + cw, cy + 68, rx, y + 24, "#34d399", "url(#arr-em)", "", m.facts);
      });
    } else {
      svg.append(svgEl("text", { x: rx + rw / 2, y: 126, fill: "#64748b", "font-size": 11.5, "text-anchor": "middle" }, "暂无独立模组（芯片直载整机或待补充）"));
    }

    svg.append(
      svgEl("rect", { x: rx - 10, y: 244, width: rw + 20, height: 178, rx: 14, fill: "rgba(26,16,32,0.48)", stroke: "#4a2846", "stroke-dasharray": "5 4" }),
      svgEl("text", { x: rx + 4, y: 264, fill: "#f9a8d4", "font-size": 11.5, "font-weight": 700 }, ds.cases.length ? `关联案例（${ds.cases.length}）` : `直连下游整机（${ds.devices.length}）`)
    );
    const bottomItems = ds.cases.length ? ds.cases.slice(0, 2) : ds.devices.slice(0, 2);
    if (bottomItems.length) {
      bottomItems.forEach((it, i) => {
        const y = 272 + i * 72;
        const isCase = Boolean(ds.cases.length);
        drawTopoCard(svg, {
          x: rx, y, w: rw, h: 66,
          accent: isCase ? "#f472b6" : "#fbbf24",
          fill: isCase ? "#231426" : "#1d1914",
          stroke: isCase ? "#7a355f" : "#695224",
          eyebrow: isCase ? it.stage : it.kind,
          title: it.name,
          sub: `${it.sources || 1} 份原文依据`,
          onClick: isCase ? () => openEvidence(it.facts, it.name) : () => loadTopology(it.id),
        });
        drawTopoCurve(svg, cx + cw, cy + 124, rx, y + 33, isCase ? "#f472b6" : "#fbbf24", isCase ? "url(#arr-rose)" : "url(#arr-am)", "", it.facts);
      });
    } else {
      svg.append(svgEl("text", { x: rx + rw / 2, y: 338, fill: "#64748b", "font-size": 11.5, "text-anchor": "middle" }, "待补充下游整机与案例"));
    }
  }

  // Adaptive Layout 2: Module / Card / HAT / SOM Subject
  function renderModuleTopologySvg(svg, data) {
    const e = data.entity;
    const tb = data.track_b;
    const ta = data.track_a;
    const ds = data.downstream;

    // Left: Upstream Chip + Compatible Host Platforms
    svg.append(
      svgEl("rect", { x: 18, y: 24, width: 326, height: 190, rx: 14, fill: "rgba(19,25,50,0.58)", stroke: "#324170", "stroke-dasharray": "6 4" }),
      svgEl("text", { x: 32, y: 46, fill: "#a5b4fc", "font-size": 12, "font-weight": 700 }, "上游芯片原厂与核心芯片")
    );
    if (tb.chip) {
      if (tb.vendor) {
        drawTopoCard(svg, {
          x: 32, y: 66, w: 120, h: 86, accent: "#818cf8", fill: "#131932", stroke: "#3a457a",
          eyebrow: "独立加速器原厂", title: tb.vendor.name, sub: tb.vendor.id ? `#${tb.vendor.id}` : "原厂",
          onClick: tb.vendor.id ? () => setMode("ecosystem", { ecoTab: "vendors", ecoSelectedId: tb.vendor.id }) : null,
        });
        drawTopoWire(svg, 152, 109, 178, 109, "#818cf8", "url(#arr-in)", "");
      }
      drawTopoCard(svg, {
        x: tb.vendor ? 178 : 42, y: 66, w: tb.vendor ? 152 : 276, h: 86, accent: "#818cf8", fill: "#161d3a", stroke: "#818cf8",
        eyebrow: tb.chip.inferred ? "同系芯片（待补边）" : `芯片 · #${tb.chip.id}`,
        title: tb.chip.name, sub: tb.chip.specs.join(" · ") || "待补充芯片规格",
        onClick: () => loadTopology(tb.chip.id),
      });
      drawTopoCurve(svg, 330, 109, 392, 198, "#818cf8", "url(#arr-in)", "搭载芯片", tb.facts);
    } else {
      svg.append(svgEl("text", { x: 181, y: 120, fill: "#64748b", "font-size": 11.5, "text-anchor": "middle" }, "暂缺显式上游芯片关联边"));
    }

    svg.append(
      svgEl("rect", { x: 18, y: 232, width: 326, height: 184, rx: 14, fill: "rgba(13,22,38,0.58)", stroke: "#223654", "stroke-dasharray": "6 4" }),
      svgEl("text", { x: 32, y: 254, fill: "#38bdf8", "font-size": 12, "font-weight": 700 }, "兼容验证主机平台（SBC / 主板）")
    );
    const allHosts = [ta.host, ...(ta.others || [])].filter(Boolean);
    if (allHosts.length) {
      allHosts.slice(0, 2).forEach((h, i) => {
        const y = 268 + i * 68;
        drawTopoCard(svg, {
          x: 32, y, w: 298, h: 58, accent: "#38bdf8", fill: "#102035", stroke: "#2a4f78",
          eyebrow: h.compat ? "兼容验证主板" : h.kind, title: h.name, sub: h.specs.join(" · ") || "支持扩展接入",
          onClick: () => loadTopology(h.id),
        });
        drawTopoCurve(svg, 330, y + 29, 392, 250, "#38bdf8", "url(#arr-cyan)", i === 0 ? "兼容接入" : "", h.facts);
      });
    } else {
      svg.append(svgEl("text", { x: 181, y: 324, fill: "#64748b", "font-size": 11.5, "text-anchor": "middle" }, "暂无单独登记的兼容主机主板"));
    }

    // Center: Focus Module Card (with actual module maker inside!)
    const cx = 394, cy = 142, cw = 216, ch = 160;
    const centerG = svgEl("g", { class: "topo-node" });
    centerG.append(
      svgEl("rect", { x: cx, y: cy, width: cw, height: ch, rx: 14, fill: "#0f2328", stroke: "#34d399", "stroke-width": 2.2 }),
      svgEl("text", { x: cx + cw / 2, y: cy + 22, fill: "#6ee7b7", "font-size": 11, "font-weight": 700, "text-anchor": "middle" }, `焦点模组 · ${e.kind}`)
    );
    if (e.vendor) {
      centerG.append(
        svgEl("rect", { x: cx + 18, y: cy + 32, width: cw - 36, height: 22, rx: 6, fill: "#123438", stroke: "#2e7a78" }),
        svgEl("text", { x: cx + cw / 2, y: cy + 47, fill: "#6ee7b7", "font-size": 11, "font-weight": 600, "text-anchor": "middle" }, truncate("模组厂商：" + e.vendor, 22))
      );
    }
    centerG.append(
      svgEl("text", { x: cx + cw / 2, y: cy + 86, fill: "#f8fafc", "font-size": 17, "font-weight": 700, "text-anchor": "middle" }, truncate(e.name, 16)),
      svgEl("text", { x: cx + cw / 2, y: cy + 112, fill: "#cbd5e1", "font-size": 11, "text-anchor": "middle" }, truncate(e.specs.join(" · ") || `#${e.id}`, 24)),
      svgEl("text", { x: cx + cw / 2, y: cy + 138, fill: "#94a3b8", "font-size": 10.5, "text-anchor": "middle" }, `${e.fact_count} 条事实 · ${e.source_count} 份原文`)
    );
    svg.append(centerG);

    // Right: Downstream Devices
    const rx = 660, rw = 242;
    svg.append(
      svgEl("rect", { x: rx - 10, y: 52, width: rw + 20, height: 336, rx: 14, fill: "rgba(28,22,16,0.52)", stroke: "#5c4724", "stroke-dasharray": "5 4" }),
      svgEl("text", { x: rx + rw / 2, y: 74, fill: "#fcd34d", "font-size": 11.5, "font-weight": 700, "text-anchor": "middle" }, `下游搭载与兼容设备（${ds.devices.length}）`)
    );
    if (ds.devices.length) {
      ds.devices.slice(0, 5).forEach((dv, i) => {
        const y = 88 + i * 58;
        drawTopoCard(svg, {
          x: rx, y, w: rw, h: 50,
          accent: dv.compat ? "#94a3b8" : "#fbbf24",
          fill: dv.compat ? "#121926" : "#1c1814",
          stroke: dv.compat ? "#33425c" : "#6e5626",
          eyebrow: dv.compat ? `兼容 · ${dv.kind}` : `已集成 · ${dv.kind}`,
          title: dv.name, sub: "",
          onClick: () => loadTopology(dv.id),
        });
        drawTopoCurve(svg, cx + cw, cy + 80, rx, y + 25, dv.compat ? "#64748b" : "#fbbf24", "url(#arr-am)", "", dv.facts);
      });
    } else {
      svg.append(svgEl("text", { x: rx + rw / 2, y: 224, fill: "#64748b", "font-size": 11.5, "text-anchor": "middle" }, "暂未收录下游搭载整机"));
    }
  }

  // Adaptive Layout 3: Device / Kit / Scheme / SBC Dual-Track BOM (with Multi-Host + Compact Empty Track A!)
  function renderDeviceTopologySvg(svg, data) {
    const ta = data.track_a;
    const tb = data.track_b;
    const ds = data.downstream;
    const hasHost = Boolean(ta.host);
    const otherHosts = ta.others || [];

    const hostEndPt = { x: 416, y: 102 };
    if (hasHost) {
      const taH = otherHosts.length ? 168 : 146;
      svg.append(
        svgEl("rect", { x: 16, y: 16, width: 400, height: taH, rx: 14, fill: "rgba(13,22,38,0.58)", stroke: "#223654", "stroke-dasharray": "6 4" }),
        svgEl("text", { x: 30, y: 36, fill: "#38bdf8", "font-size": 12, "font-weight": 700 }, "轨道 A · 主控计算链路（Host）"),
        svgEl("text", { x: 402, y: 36, fill: "#64748b", "font-size": 10.5, "text-anchor": "end" }, otherHosts.length ? `共 ${1 + otherHosts.length} 项主控配置` : "CPU / SoC 独立解耦")
      );
      if (ta.vendor) {
        drawTopoCard(svg, {
          x: 30, y: 50, w: 124, h: 78, accent: "#38bdf8", fill: "#101b2e", stroke: "#29466a",
          eyebrow: ta.vendor.subtitle, title: ta.vendor.name, sub: "计算平台原厂",
          onClick: ta.vendor.id ? () => setMode("ecosystem", { ecoTab: "vendors", ecoSelectedId: ta.vendor.id }) : null,
        });
        drawTopoWire(svg, 154, 89, 200, 89, "#38bdf8", "url(#arr-cyan)", "提供");
      }
      const hx = ta.vendor ? 200 : 38;
      const hw = ta.vendor ? 202 : 356;
      drawTopoCard(svg, {
        x: hx, y: 50, w: hw, h: 78, accent: "#38bdf8", fill: "#102035", stroke: "#38bdf8",
        eyebrow: `主控 · ${ta.host.kind}`, title: ta.host.name,
        sub: ta.host.specs.join(" · ") || "待补充主控规格",
        onClick: () => loadTopology(ta.host.id),
      });
      hostEndPt.x = hx + hw;
      hostEndPt.y = 89;

      // 多个主控配置并列显示。
      if (otherHosts.length) {
        let ox = 30;
        const oy = 140;
        svg.append(svgEl("text", { x: ox, y: oy + 14, fill: "#64748b", "font-size": 10.5 }, "同系另配："));
        ox += 58;
        for (const oh of otherHosts.slice(0, 2)) {
          const bw = Math.min(156, Math.max(94, oh.name.length * 7.8 + 22));
          const og = svgEl("g", { class: "topo-node", tabindex: 0, role: "button" });
          og.append(
            svgEl("rect", { x: ox, y: oy, width: bw, height: 24, rx: 6, fill: "#112238", stroke: "#2d5a82" }),
            svgEl("text", { x: ox + bw / 2, y: oy + 15.5, fill: "#7dd3fc", "font-size": 10.5, "font-weight": 600, "text-anchor": "middle" }, truncate(oh.name, 18))
          );
          og.addEventListener("click", () => loadTopology(oh.id));
          svg.append(og);
          ox += bw + 8;
        }
      }
    } else {
      // Compact honest Track A bar (no wasted 40% empty gap!)
      svg.append(
        svgEl("rect", { x: 16, y: 18, width: 400, height: 52, rx: 12, fill: "rgba(13,20,32,0.45)", stroke: "#1f2e47", "stroke-dasharray": "5 4" }),
        svgEl("text", { x: 30, y: 40, fill: "#64748b", "font-size": 11.5, "font-weight": 600 }, "轨道 A · 主控平台：库内暂未收录原文主控芯片记录"),
        svgEl("text", { x: 30, y: 58, fill: "#475569", "font-size": 10.5 }, "不臆测主控型号 · 可通过右侧「定向研究」补充主控依据")
      );
    }

    // Track B Container (expands cleanly when Track A is compact!)
    const tbY = hasHost ? (otherHosts.length ? 196 : 178) : 86;
    const tbH = 424 - tbY;
    svg.append(
      svgEl("rect", { x: 16, y: tbY, width: 400, height: tbH, rx: 14, fill: "rgba(15,24,40,0.62)", stroke: "#273b5e", "stroke-dasharray": "6 4" }),
      svgEl("text", { x: 30, y: tbY + 22, fill: "#a5b4fc", "font-size": 12, "font-weight": 700 }, "轨道 B · 独立 AI 加速链路（NPU）"),
      svgEl("text", { x: 402, y: tbY + 22, fill: "#64748b", "font-size": 10.5, "text-anchor": "end" }, "芯片原厂 → 核心芯片 → 承载模组")
    );

    const npuEndPt = { x: 416, y: tbY + tbH / 2 };
    if (tb.chip || tb.module) {
      const chipY = tbY + 38;
      if (tb.vendor) {
        drawTopoCard(svg, {
          x: 30, y: chipY + 4, w: 122, h: 82, accent: "#818cf8", fill: "#131932", stroke: "#3a457a",
          eyebrow: tb.vendor.subtitle || "独立加速器原厂", title: tb.vendor.name, sub: tb.vendor.id ? `厂商 · #${tb.vendor.id}` : "原厂",
          onClick: tb.vendor.id ? () => setMode("ecosystem", { ecoTab: "vendors", ecoSelectedId: tb.vendor.id }) : null,
        });
        if (tb.chip) drawTopoWire(svg, 152, chipY + 45, 200, chipY + 45, "#818cf8", "url(#arr-in)", "原厂");
      }
      if (tb.chip) {
        drawTopoCard(svg, {
          x: 200, y: chipY, w: 202, h: 88, accent: "#818cf8", fill: "#161d3a", stroke: "#818cf8",
          eyebrow: tb.chip.inferred ? "同系芯片归属" : `关联芯片 · #${tb.chip.id}`, title: tb.chip.name,
          sub: tb.chip.specs.join(" · ") || "暂无芯片规格",
          onClick: () => loadTopology(tb.chip.id),
        });
        npuEndPt.x = 402;
        npuEndPt.y = chipY + 44;
      }
      if (tb.module) {
        const modY = tb.chip ? chipY + 108 : chipY + 28;
        if (tb.chip) drawTopoWire(svg, 300, chipY + 88, 300, modY, "#34d399", "url(#arr-em)", "封装搭载");
        const modEyebrow = [
          tb.module.kind,
          tb.module.vendor ? "模组厂 " + tb.module.vendor : "",
          tb.module.interface,
          tb.module.quantity ? "×" + tb.module.quantity : "",
        ].filter(Boolean).join(" · ");
        drawTopoCard(svg, {
          x: 200, y: modY, w: 202, h: 74, accent: "#34d399", fill: "#0f2429", stroke: "#34d399",
          eyebrow: modEyebrow, title: tb.module.name,
          sub: tb.module.specs.join(" · ") || (tb.folded_sku_count ? `已折叠 ${tb.folded_sku_count} 料号` : "标准硬件形态"),
          onClick: () => loadTopology(tb.module.id),
        });
        npuEndPt.x = 402;
        npuEndPt.y = modY + 37;
      }
    } else {
      svg.append(svgEl("text", { x: 216, y: tbY + tbH / 2, fill: "#64748b", "font-size": 12, "text-anchor": "middle" }, "暂无独立 AI 加速组件记录"));
    }

    // Center Convergent Focus Card
    const cx = 472, cy = 144, cw = 206, ch = 158;
    const centerG = svgEl("g", { class: "topo-node" });
    centerG.append(
      svgEl("rect", { x: cx, y: cy, width: cw, height: ch, rx: 14, fill: "#1e1a14", stroke: "#fbbf24", "stroke-width": 2.2 }),
      svgEl("text", { x: cx + cw / 2, y: cy + 22, fill: "#fcd34d", "font-size": 11, "font-weight": 700, "text-anchor": "middle" }, `收敛焦点 · ${data.entity.kind}`)
    );
    if (data.entity.vendor) {
      centerG.append(
        svgEl("rect", { x: cx + 18, y: cy + 32, width: cw - 36, height: 22, rx: 6, fill: "#10283d", stroke: "#2b678f" }),
        svgEl("text", { x: cx + cw / 2, y: cy + 47, fill: "#7dd3fc", "font-size": 11, "font-weight": 600, "text-anchor": "middle" }, truncate("品牌与厂商 · " + data.entity.vendor, 22))
      );
    }
    centerG.append(
      svgEl("text", { x: cx + cw / 2, y: cy + 84, fill: "#f8fafc", "font-size": 18, "font-weight": 700, "text-anchor": "middle" }, truncate(data.entity.name, 14)),
      svgEl("text", { x: cx + cw / 2, y: cy + 108, fill: "#cbd5e1", "font-size": 11.5, "text-anchor": "middle" }, truncate(data.entity.specs.join(" · ") || `${data.entity.kind} #${data.entity.id}`, 24)),
      svgEl("text", { x: cx + cw / 2, y: cy + 134, fill: "#94a3b8", "font-size": 10.5, "text-anchor": "middle" },
        `${data.entity.fact_count} 条事实 · ${data.entity.source_count} 份原文`)
    );
    svg.append(centerG);

    if (hasHost) drawTopoCurve(svg, hostEndPt.x, hostEndPt.y, cx, cy + 48, "#38bdf8", "url(#arr-cyan)", ta.edge_label, ta.facts);
    if (tb.chip || tb.module) drawTopoCurve(svg, npuEndPt.x, npuEndPt.y, cx, cy + 112, "#34d399", "url(#arr-em)", tb.edge_label, tb.facts);

    // Right Downstream Box
    const rx = 716, rw = 188;
    const hasCases = ds.cases.length > 0 || ds.industries.length > 0;
    const showDevs = !hasCases && ds.devices.length > 0;
    svg.append(
      svgEl("rect", { x: rx - 10, y: 112, width: rw + 20, height: 226, rx: 14, fill: "rgba(26,16,32,0.48)", stroke: "#4a2846", "stroke-dasharray": "5 4" }),
      svgEl("text", { x: rx + rw / 2, y: 134, fill: "#f9a8d4", "font-size": 11.5, "font-weight": 700, "text-anchor": "middle" }, showDevs ? "关联部署方案 / 整机" : "关联案例与行业")
    );

    if (showDevs) {
      ds.devices.slice(0, 3).forEach((dv, i) => {
        const y = 148 + i * 60;
        drawTopoCard(svg, {
          x: rx, y, w: rw, h: 52, accent: "#fbbf24", fill: "#1a1820", stroke: "#695224",
          eyebrow: dv.compat ? `兼容${dv.kind}` : dv.kind, title: dv.name, sub: "",
          onClick: () => loadTopology(dv.id),
        });
        drawTopoCurve(svg, cx + cw, cy + 78, rx, y + 26, "#fbbf24", "url(#arr-am)", "", dv.facts);
      });
    } else if (hasCases) {
      let y = 148;
      for (const cs of ds.cases.slice(0, 2)) {
        drawTopoCard(svg, {
          x: rx, y, w: rw, h: 74, accent: "#f472b6", fill: "#231426", stroke: "#8a3a6a",
          eyebrow: cs.stage, title: cs.name, sub: `${cs.sources} 份原文依据`,
          onClick: () => openEvidence(cs.facts, cs.name),
        });
        drawTopoCurve(svg, cx + cw, cy + 70, rx, y + 37, "#f472b6", "url(#arr-rose)", "", cs.facts);
        y += 84;
      }
      if (ds.industries.length && y < 310) {
        const shownIndustries = ds.industries.slice(0, 2);
        const indText = shownIndustries.map(i => i.name).join(" · ");
        const industryFacts = [...new Set(shownIndustries.flatMap(i => i.facts))];
        drawTopoCard(svg, {
          x: rx, y, w: rw, h: 64, accent: "#f472b6", fill: "#171426", stroke: "#50315c",
          eyebrow: "实证行业领域", title: indText, sub: "原文显式标注",
          onClick: () => openEvidence(industryFacts, indText),
        });
        if (!ds.cases.length) drawTopoCurve(svg, cx + cw, cy + 78, rx, y + 32, "#f472b6", "url(#arr-rose)", "", industryFacts);
      }
    } else {
      svg.append(svgEl("text", { x: rx + rw / 2, y: 224, fill: "#64748b", "font-size": 11.5, "text-anchor": "middle" }, "暂未收录显式行业或案例"));
    }
  }

  function drawTopoCard(svg, cfg) {
    const g = svgEl("g", { class: "topo-node", tabindex: cfg.onClick ? 0 : null, role: cfg.onClick ? "button" : null });
    g.append(
      svgEl("rect", { x: cfg.x, y: cfg.y, width: cfg.w, height: cfg.h, rx: 10, fill: cfg.fill, stroke: cfg.stroke, "stroke-width": 1.3 }),
      svgEl("rect", { x: cfg.x, y: cfg.y + 8, width: 3, height: Math.max(10, cfg.h - 16), rx: 1.5, fill: cfg.accent }),
      svgEl("text", { x: cfg.x + 12, y: cfg.y + 19, fill: cfg.accent, "font-size": 10, "font-weight": 600 }, truncate(cfg.eyebrow, Math.floor(cfg.w / 8.2))),
      svgEl("text", { x: cfg.x + 12, y: cfg.y + (cfg.sub ? 40 : 38), fill: "#f8fafc", "font-size": cfg.h >= 70 ? 13.5 : 12.5, "font-weight": 700 }, truncate(cfg.title, Math.floor(cfg.w / 9.8)))
    );
    if (cfg.sub) {
      g.append(svgEl("text", { x: cfg.x + 12, y: cfg.y + cfg.h - 10, fill: "#94a3b8", "font-size": 10.5 }, truncate(cfg.sub, Math.floor(cfg.w / 7.2))));
    }
    if (cfg.onClick) g.addEventListener("click", cfg.onClick);
    svg.append(g);
  }

  function drawTopoWire(svg, x1, y1, x2, y2, color, marker, label) {
    svg.append(svgEl("line", { x1, y1, x2, y2, stroke: color, "stroke-width": 1.8, "marker-end": marker }));
    if (label) {
      const mx = (x1 + x2) / 2;
      const my = (y1 + y2) / 2;
      const lw = label.length * 11 + 14;
      svg.append(
        svgEl("rect", { x: mx - lw / 2, y: my - 10, width: lw, height: 20, rx: 5, fill: "#0e1726", stroke: color, "stroke-opacity": 0.55 }),
        svgEl("text", { x: mx, y: my + 4, fill: "#e2e8f0", "font-size": 10, "font-weight": 600, "text-anchor": "middle" }, label)
      );
    }
  }

  function drawTopoCurve(svg, x1, y1, x2, y2, color, marker, label, facts) {
    const mx = (x1 + x2) / 2;
    const d = `M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}`;
    svg.append(svgEl("path", { d, fill: "none", stroke: color, "stroke-width": 2, "marker-end": marker }));
    if (label) {
      const lx = mx;
      const ly = (y1 + y2) / 2;
      const lw = label.length * 11 + 16;
      const g = svgEl("g", facts?.length ? { class: "sk-action-hit", tabindex: 0, role: "button" } : {});
      g.append(
        svgEl("rect", { x: lx - lw / 2, y: ly - 11, width: lw, height: 22, rx: 6, fill: "#0d1b2c", stroke: color }),
        svgEl("text", { x: lx, y: ly + 4, fill: "#e2e8f0", "font-size": 10.5, "font-weight": 600, "text-anchor": "middle" }, label)
      );
      if (facts?.length) g.addEventListener("click", () => openEvidence(facts, label));
      svg.append(g);
    }
  }

  function renderTopologyDock(data) {
    const dock = $("#topo-dock");
    dock.replaceChildren();
    const head = el("div", "dock-head");
    head.append(
      el("span", "", "适配软件与模型"),
      btn("在生态矩阵查看全部软件与版本 →", () => setMode("ecosystem", { ecoTab: "software" }), "link-btn")
    );
    dock.append(head);

    const swRow = el("div", "dock-row");
    swRow.append(el("span", "dock-cat", "软件生态"));
    if (!data.dock.software.length) {
      swRow.append(el("span", "dock-note", "暂无已确认软件支持记录"));
    } else {
      for (const sw of data.dock.software.slice(0, 10)) {
        const pill = el("button", "dock-pill" + (sw.link_type === "dep" ? " dep" : ""));
        pill.type = "button";
        pill.title = sw.link_type === "dep" ? "关联生态依赖工具（点击核对依据）" : "直接支持软件（点击核对依据）";
        pill.append(document.createTextNode(sw.name));
        if (sw.category) pill.append(el("span", "role", sw.category));
        pill.addEventListener("click", () => openEvidence(sw.facts, sw.name));
        swRow.append(pill);
      }
    }
    dock.append(swRow);

    const mRow = el("div", "dock-row");
    mRow.append(el("span", "dock-cat", "已验证模型"));
    if (!data.dock.models.length) {
      mRow.append(el("span", "dock-note", "暂无已验证 AI 模型记录"));
    } else {
      const limit = state.topoAllModels ? data.dock.models.length : 6;
      for (const m of data.dock.models.slice(0, limit)) {
        const pill = el("button", "dock-pill model");
        pill.type = "button";
        pill.append(document.createTextNode(m.name));
        if (m.task) pill.append(el("span", "role", m.task));
        pill.addEventListener("click", () => openEvidence(m.facts, m.name));
        mRow.append(pill);
      }
      if (data.dock.models.length > 6) {
        mRow.append(btn(
          state.topoAllModels ? "收起模型列表" : `+ 展开全部 ${data.dock.models.length} 个适配模型`,
          () => { state.topoAllModels = !state.topoAllModels; renderTopologyDock(data); },
          "dock-pill more"
        ));
      }
    }
    dock.append(mRow);
  }

  function renderTopologyInspector(data) {
    const ins = $("#topo-inspector");
    ins.replaceChildren();
    const e = data.entity;

    const head = el("header", "ins-head");
    const ey = el("div", "ins-eyebrow");
    ey.append(
      el("span", "ins-tag", `${e.kind} · #${e.id}`),
      el("span", "ins-verified" + (e.conflict_count ? " warn" : ""),
        e.conflict_count ? `${e.conflict_count} 冲突 · 核对 ${e.verified_fact_count}` : `核对 ${e.verified_fact_count} 条 · 0 冲突`)
    );
    head.append(
      ey,
      el("h2", "ins-title", (e.vendor && !e.name.includes(e.vendor) ? e.vendor + " " : "") + e.name),
      el("div", "ins-sub", e.summary || [e.vendor, e.kind, e.variant].filter(Boolean).join(" · "))
    );

    const acts = el("div", "ins-actions");
    const followBtn = btn(e.followed ? "已关注" : "关注", async () => {
      followBtn.disabled = true;
      try {
        const body = new URLSearchParams({
          id: String(e.id), stamp: e.updated_at, csrf: app.dataset.csrf,
          action: e.followed ? "unfollow" : "follow",
        });
        const res = await api("edits", { method: "POST", headers: { Accept: "application/json" }, body });
        e.followed = Boolean(res.followed);
        e.updated_at = res.updated_at;
        followBtn.textContent = e.followed ? "已关注" : "关注";
        followBtn.classList.toggle("is-active", e.followed);
      } catch (err) {
        showNotice(err);
      } finally {
        followBtn.disabled = false;
      }
    }, "ins-btn" + (e.followed ? " is-active" : ""));

    const qLink = el("a", "ins-btn", "定向研究");
    qLink.href = `/questions?target_kind=entity&target_id=${e.id}`;
    const fullLink = el("a", "ins-btn", "完整档案");
    fullLink.href = `/map/entity/${e.id}`;
    acts.append(followBtn, basketAction(e, "ins-btn"), qLink, fullLink);
    head.append(acts);
    ins.append(head);

    const tabs = el("nav", "ins-tabs");
    const specCount = data.inspector.specifications.reduce((s, sec) => s + sec.rows.length, 0);
    for (const [idx, label] of [[0, "研究概览"], [1, "上下游清单"], [2, `规格与依据 (${specCount})`]]) {
      const tb = btn(label, () => { state.topoTab = idx; renderTopologyInspector(data); }, "ins-tab");
      tb.setAttribute("aria-pressed", String(state.topoTab === idx));
      tabs.append(tb);
    }
    ins.append(tabs);

    const body = el("div", "ins-body");
    if (state.topoTab === 0) renderInspectorOverview(body, data);
    else if (state.topoTab === 1) renderInspectorRelations(body, data);
    else renderInspectorSpecs(body, data);
    ins.append(body);
  }

  function renderInspectorOverview(body, data) {
    const s1 = el("section");
    const h1 = el("div", "ins-sec-title");
    h1.append(document.createTextNode("首屏核心指标摘要"), el("small", "", "已去重并统一口径"));
    const kgrid = el("div", "kpi-2x2");
    for (const k of data.inspector.kpi_cards) {
      const box = k.facts.length ? btn("", () => openEvidence(k.facts, k.label), "kbox") : el("div", "kbox");
      box.title = [k.full_value, k.facts.length ? "查看依据" : ""].filter(Boolean).join(" · ");
      box.append(el("div", "kbox-lbl", k.label), el("div", "kbox-val", k.value), el("div", "kbox-sub", k.sub));
      kgrid.append(box);
    }
    s1.append(h1, kgrid);
    body.append(s1);

    const s2 = el("section");
    const h2 = el("div", "ins-sec-title");
    h2.append(document.createTextNode("产业链上下游结构"), el("small", "", "与画布节点一致"));
    const list = el("div", "struct-list");
    if (!data.inspector.structure.length) {
      list.append(el("div", "m-empty", "暂无已确认上下游结构"));
    }
    for (const item of data.inspector.structure) {
      const row = el("div", "struct-item");
      const left = el("div", "struct-left");
      const info = el("div");
      info.append(
        el("div", "struct-role", item.role),
        item.entity_id
          ? btn(item.name, () => openEntity(item.entity_id, item.entity_kind), "struct-name")
          : el("span", "struct-name", item.name)
      );
      left.append(el("span", "struct-dot " + item.tone), info);
      const badge = item.facts?.length
        ? btn(item.badge, () => openEvidence(item.facts, item.name), "struct-ev" + (item.is_ok ? " ok" : ""))
        : el("span", "a-badge slate", item.badge);
      row.append(left, badge);
      list.append(row);
    }
    s2.append(h2, list);
    body.append(s2);

    if (data.inspector.variants.length) {
      const acc = el("details", "sku-accordion");
      acc.append(el("summary", "", `同系列订购料号与变体档案（${data.inspector.variants.length} 份）`));
      const ul = el("div", "sku-list");
      for (const v of data.inspector.variants) {
        const row = el("div", "sku-row");
        row.append(
          btn(`${v.name}${v.variant ? " · " + v.variant : ""}`, () => loadTopology(v.id), ""),
          el("small", "", `${v.kind} · #${v.id}`)
        );
        ul.append(row);
      }
      acc.append(ul);
      body.append(acc);
    }
  }

  function specContext(detail) {
    const entries = [
      ["角色", detail.role], ["数量", detail.quantity], ["接口", detail.interface],
      ["日期", detail.date], ["验证等级", detail.level], ...Object.entries(detail.conditions || {}),
    ];
    return entries.filter(([, value]) => value).map(([key, value]) => `${key} ${value}`).join(" · ");
  }

  function renderInspectorRelations(body, data) {
    const groups = [
      ["上游供应与硬件组成", data.inspector.relations.upstream],
      ["下游搭载与应用", data.inspector.relations.downstream],
      ["软件与模型适配", data.inspector.relations.cross],
    ];
    let any = false;
    for (const [title, rows] of groups) {
      if (!rows.length) continue;
      any = true;
      const sec = el("section", "rel-group");
      const h = el("div", "ins-sec-title");
      h.append(document.createTextNode(title), el("small", "", `${rows.length} 项`));
      sec.append(h);
      for (const r of rows) {
        const row = el("div", "rel-row");
        const head = el("div", "rel-row-head");
        head.append(
          btn(`${r.peer_name} · ${r.peer_kind}`, () => openEntity(r.peer_id, r.peer_kind), "struct-name"),
          el("span", "a-badge slate", r.label)
        );
        const meta = el("div", "rel-row-meta");
        meta.append(
          el("span", "", `#${r.peer_id} · ${r.sources} 个来源`),
          btn("核对原文依据", () => openEvidence(r.facts, `${r.peer_name} · ${r.label}`), "link-btn")
        );
        const context = specContext(r.details);
        if (context) meta.append(el("span", "", context));
        if (r.conflict) meta.append(el("span", "spec-conflict", "存在冲突"));
        if (r.review) meta.append(el("span", "", r.review));
        row.append(head, meta);
        sec.append(row);
      }
      body.append(sec);
    }
    if (!any) body.append(el("div", "m-empty", "暂无已确认的上下游关系。"));
  }

  function renderInspectorSpecs(body, data) {
    const fRow = el("div", "ins-filter-row");
    const input = el("input");
    input.type = "search";
    input.placeholder = "筛选字段、参数值或条件...";
    const lbl = el("label");
    const chk = el("input");
    chk.type = "checkbox";
    lbl.append(chk, document.createTextNode("冲突优先"));
    fRow.append(input, lbl);
    body.append(fRow);

    const wrap = el("div");
    body.append(wrap);

    const draw = () => {
      wrap.replaceChildren();
      const term = input.value.trim().toLowerCase();
      let sections = data.inspector.specifications.map(sec => {
        const rows = sec.rows.filter(r => !term || JSON.stringify(r).toLowerCase().includes(term));
        if (chk.checked) rows.sort((a, b) => Number(Boolean(b.conflict)) - Number(Boolean(a.conflict)));
        return { name: sec.name, rows };
      }).filter(s => s.rows.length);

      if (!sections.length) {
        wrap.append(el("div", "m-empty", "暂无匹配的规格参数。"));
        return;
      }
      for (const sec of sections) {
        const tbl = el("table", "spec-table");
        tbl.append(el("caption", "", sec.name));
        const tb = el("tbody");
        for (const r of sec.rows) {
          const tr = tb.insertRow();
          tr.append(el("th", "", r.field || r.label || "参数"));
          const td = tr.insertCell();
          td.append(document.createTextNode(r.value || r.peer?.name || ""));
          const detail = r.peer ? r.details : r;
          const context = specContext(detail);
          if (context) td.append(el("div", "spec-context", context));
          for (const attr of detail.attributes || []) {
            const line = el("div", "spec-attribute");
            const title = `${attr.field} · ${attr.value}`;
            line.append(el("span", "", title), btn("查看依据", () => openEvidence(attr.facts, title), "link-btn"));
            td.append(line);
          }
          const meta = el("div", "spec-meta");
          if (r.conflict) meta.append(el("span", "spec-conflict", "冲突"));
          if (r.sources) meta.append(el("span", "", `${r.sources} 份原文`));
          const fids = r.facts;
          if (fids.length) meta.append(btn("查看依据", () => openEvidence(fids, `${r.field || r.label}: ${r.value || ""}`), "link-btn"));
          if (meta.childNodes.length) td.append(meta);
        }
        tbl.append(tb);
        wrap.append(tbl);
      }
      if (data.inspector.events.length) {
        const evSec = el("section", "rel-group");
        evSec.append(el("div", "ins-sec-title", "相关行业动态"));
        for (const ev of data.inspector.events) {
          const a = el("a", "struct-name", ev.title);
          a.href = "/events/" + ev.id;
          evSec.append(a);
        }
        wrap.append(evSec);
      }
    };
    input.addEventListener("input", draw);
    chk.addEventListener("change", draw);
    draw();
  }

  // ═════════════════════════════════════════════════════════════════════════
  function selectEco(tab, selectedId = null, vendorTierFilter = "") {
    Object.assign(state.eco, {
      tab, selectedId, vendorTierFilter, q: "", ecosystemFilter: "", categoryFilter: "", taskFilter: "",
    });
    $("#eco-filter-q").value = "";
  }

  async function loadEcosystem() {
    const ticket = ++viewReqId;
    app.setAttribute("aria-busy", "true");
    clearNotice();
    try {
      const p = new URLSearchParams({ evidence: state.filters.evidence });
      const data = await api("ecosystem?" + p);
      if (ticket !== viewReqId) return;
      state.eco.data = data;
      $("#eco-evidence").value = state.filters.evidence;
      const id = state.eco.selectedId;
      if (id) {
        const software = data.software.items.find(s => s.id === id || s.versions.some(v => v.id === id));
        if (software) {
          state.eco.tab = "software";
          state.eco.selectedId = software.id;
        } else if (data.models.rows.some(r => r.id === id)) {
          state.eco.tab = "models";
        } else if (data.vendors.items.some(v => v.ids.includes(id))) {
          state.eco.tab = "vendors";
        } else {
          showNotice(`当前证据口径下未收录档案 #${id}，请选择其他档案或更改证据口径。`);
        }
      }
      renderEcosystem();
    } catch (err) {
      if (ticket === viewReqId) showNotice(err);
    } finally {
      if (ticket === viewReqId) app.setAttribute("aria-busy", "false");
    }
  }

  function ecoSelection(items) {
    const id = state.eco.selectedId;
    const selected = id ? items.find(i => i.id === id || i.ids?.includes(id)) : items[0];
    if (selected) state.eco.selectedId = selected.id;
    syncUrl();
    return selected;
  }

  function renderEcosystem() {
    const data = state.eco.data;
    if (!data) return;

    for (const b of $$("#eco-subtabs .eco-subtab")) {
      b.setAttribute("aria-pressed", String(b.dataset.ecoTab === state.eco.tab));
    }
    const k = data.kpis;
    $("#eco-cnt-sw").textContent = String(k.software_count);
    $("#eco-cnt-md").textContent = String(k.model_count);
    $("#eco-cnt-vn").textContent = String(k.vendor_count);

    $("#eco-kpis").replaceChildren(
      kpiCard("t1", "软件与工具链", "按软件档案统计", k.software_count, "款软件", `含 ${k.version_count} 个已收录软件版本与依赖链`),
      kpiCard("t2", "AI 模型生态", "芯片适配矩阵", k.model_count, "个模型", `覆盖 ${data.models.chip_columns.length} 大芯片家族与工具链`),
      kpiCard("t3", "产业厂商", "按角色分组", k.vendor_count, "家厂商",
        k.duplicate_vendor_groups ? `${k.raw_vendor_records} 份档案 · ${k.duplicate_vendor_groups} 组名称待核对` : `${k.raw_vendor_records} 份档案 · 暂无名称待核对`),
      kpiCard("t4", "待补全上游链路", "透明呈现缺口", k.unlinked_case_count + k.unlinked_device_count, "项待补链",
        `${k.unlinked_case_count} 项待补充案例 · ${k.unlinked_device_count} 款缺芯片边整机`)
    );

    if (state.eco.tab === "software") renderEcoSoftware(data);
    else if (state.eco.tab === "models") renderEcoModels(data);
    else renderEcoVendors(data);
  }

  function renderEcoSoftware(data) {
    const main = $("#eco-main");
    const ins = $("#eco-inspector");
    main.replaceChildren();

    const strip = el("div", "eco-pill-strip");
    const mkEcoPill = (label, val) => {
      const p = btn(label, () => { state.eco.ecosystemFilter = val; state.eco.selectedId = null; renderEcoSoftware(data); }, "eco-pill");
      p.setAttribute("aria-pressed", String(state.eco.ecosystemFilter === val));
      return p;
    };
    strip.append(mkEcoPill(`全部生态 (${data.software.items.length})`, ""));
    for (const ec of data.software.ecosystems.slice(0, 6)) {
      strip.append(mkEcoPill(`${ec.name} (${ec.count})`, ec.name));
    }
    const catSel = el("select", "dr-sort");
    catSel.setAttribute("aria-label", "软件类别");
    catSel.add(new Option("全部软件类别", ""));
    for (const c of data.software.categories) catSel.add(new Option(`${c.name} (${c.count})`, c.name));
    catSel.value = state.eco.categoryFilter;
    catSel.addEventListener("change", () => { state.eco.categoryFilter = catSel.value; state.eco.selectedId = null; renderEcoSoftware(data); });
    strip.append(catSel);
    main.append(strip);

    const q = state.eco.q.trim().toLowerCase();
    const list = data.software.items.filter(s => {
      if (state.eco.ecosystemFilter && s.ecosystem !== state.eco.ecosystemFilter) return false;
      if (state.eco.categoryFilter && s.category !== state.eco.categoryFilter) return false;
      if (q && !(s.name.toLowerCase().includes(q) || s.ecosystem.toLowerCase().includes(q) || s.category.toLowerCase().includes(q))) return false;
      return true;
    });

    const selected = ecoSelection(list);

    const scroll = el("div", "eco-scroll");
    if (!list.length) {
      scroll.append(el("div", "m-empty", "当前筛选条件下没有软件记录。"));
    } else {
      const grid = el("div", "eco-grid");
      for (const s of list) {
        const card = el("button", "eco-card" + (selected?.id === s.id ? " is-selected" : ""));
        card.type = "button";
        const hd = el("div", "eco-card-head");
        hd.append(el("span", "eco-card-title", s.name), el("span", "a-badge indigo", s.category));
        const pills = el("div", "m-pills");
        pills.append(el("span", "a-badge cyan", s.ecosystem));
        if (s.version_count) pills.append(el("span", "a-badge emerald", `${s.version_count} 版本`));
        if (s.supported_hardware.length) pills.append(el("span", "a-badge amber", `${s.supported_hardware.length} 硬件`));
        if (s.supported_models.length) pills.append(el("span", "a-badge rose", `${s.supported_models.length} 模型`));
        const ft = el("div", "eco-card-foot");
        ft.append(
          el("span", "", `${s.fact_count} 条事实 · 依赖 ${s.depends_on.length} / 被依赖 ${s.depended_by.length}`),
          el("span", "", `#${s.id}`)
        );
        card.append(hd, pills, ft);
        card.addEventListener("click", () => { state.eco.selectedId = s.id; renderEcoSoftware(data); });
        grid.append(card);
      }
      scroll.append(grid);
    }
    main.append(scroll);

    // Right Inspector: Software Versions, Dependencies & Supported Hardware
    ins.replaceChildren();
    if (!selected) {
      ins.append(el("div", "m-empty", "点击左侧软件查看完整版本链与依赖关系。"));
      return;
    }
    const ih = el("header", "eco-ins-head");
    const ey = el("div", "ins-eyebrow");
    ey.append(el("span", "ins-tag", `软件 · #${selected.id}`), el("span", "a-badge cyan", selected.ecosystem));
    const acts = el("div", "sum-actions");
    const fullA = el("a", "atlas-btn solid", "完整软件档案 ↗");
    fullA.href = "/map/entity/" + selected.id;
    const reqA = el("a", "atlas-btn", "定向研究");
    reqA.href = `/questions?target_kind=entity&target_id=${selected.id}`;
    acts.append(fullA, reqA);
    ih.append(ey, el("h2", "ins-title", selected.name), el("div", "ins-sub", `${selected.category} · 含版本共 ${selected.fact_count} 条事实 · ${selected.source_count} 份原文`), acts);
    ins.append(ih);

    const ib = el("div", "eco-ins-body");
    const addSec = (title, count, contentNode) => {
      const sec = el("section");
      const h = el("div", "ins-sec-title");
      h.append(document.createTextNode(title), el("small", "", count));
      sec.append(h, contentNode);
      ib.append(sec);
    };

    // Versions
    if (selected.versions.length) {
      const vwrap = el("div", "ver-chip-list");
      for (const v of selected.versions) {
        const a = el("a", "ver-chip");
        a.href = "/map/entity/" + v.id;
        a.append(document.createTextNode(v.name));
        if (v.role) a.append(el("small", "", v.role));
        else if (v.fact_count) a.append(el("small", "", `${v.fact_count} 条`));
        vwrap.append(a);
      }
      addSec("发布版本与关联分支", `${selected.version_count} 个版本`, vwrap);
    } else {
      addSec("发布版本与关联分支", "0 个", el("div", "eco-card-sub", "暂未收录具体版本号档案"));
    }

    // Supported hardware
    if (selected.supported_hardware.length) {
      const hlist = el("div", "struct-list");
      for (const hw of selected.supported_hardware) {
        const row = el("div", "struct-item");
        const left = el("div", "struct-left");
        left.append(el("span", "struct-dot amber"), btn(`${hw.name} · ${hw.kind}`, () => setMode("topology", { entityId: hw.id }), "struct-name"));
        row.append(left, btn("核对依据", () => openEvidence(hw.facts, `${selected.name} → ${hw.name}`), "struct-ev"));
        hlist.append(row);
      }
      addSec("支持的芯片与硬件设备", `${selected.supported_hardware.length} 项`, hlist);
    }

    // Supported models
    if (selected.supported_models.length) {
      const mwrap = el("div", "ver-chip-list");
      for (const m of selected.supported_models) {
        const b = btn(m.name + (m.task ? ` · ${m.task}` : ""), () => openEvidence(m.facts, `${selected.name} 支持 ${m.name}`), "dock-pill model");
        mwrap.append(b);
      }
      addSec("支持的 AI 模型", `${selected.supported_models.length} 个`, mwrap);
    }

    // Dependencies
    if (selected.depends_on.length || selected.depended_by.length) {
      const dlist = el("div", "struct-list");
      for (const dep of selected.depends_on) {
        const row = el("div", "struct-item");
        row.append(btn(`依赖 → ${dep.name}`, () => { selectEco("software", dep.id); renderEcoSoftware(data); }, "struct-name"),
          btn("依据", () => openEvidence(dep.facts, `${selected.name} 依赖 ${dep.name}`), "struct-ev"));
        dlist.append(row);
      }
      for (const dep of selected.depended_by) {
        const row = el("div", "struct-item");
        row.append(btn(`被依赖 ← ${dep.name}`, () => { selectEco("software", dep.id); renderEcoSoftware(data); }, "struct-name"),
          btn("依据", () => openEvidence(dep.facts, `${dep.name} 依赖 ${selected.name}`), "struct-ev"));
        dlist.append(row);
      }
      addSec("软件依赖链路", `${selected.depends_on.length + selected.depended_by.length} 条`, dlist);
    }
    ins.append(ib);
  }

  function renderEcoModels(data) {
    const main = $("#eco-main");
    const ins = $("#eco-inspector");
    main.replaceChildren();

    const tasks = [...new Set(data.models.rows.map(r => r.task))];
    const strip = el("div", "eco-pill-strip");
    const mkTaskPill = (label, val) => {
      const p = btn(label, () => { state.eco.taskFilter = val; state.eco.selectedId = null; renderEcoModels(data); }, "eco-pill");
      p.setAttribute("aria-pressed", String(state.eco.taskFilter === val));
      return p;
    };
    strip.append(mkTaskPill(`全部模型 (${data.models.rows.length})`, ""));
    for (const t of tasks) {
      const cnt = data.models.rows.filter(r => r.task === t).length;
      strip.append(mkTaskPill(`${t} (${cnt})`, t));
    }
    main.append(strip);

    const q = state.eco.q.trim().toLowerCase();
    const rows = data.models.rows.filter(r => {
      if (state.eco.taskFilter && r.task !== state.eco.taskFilter) return false;
      if (q && !(r.name.toLowerCase().includes(q) || r.task.toLowerCase().includes(q))) return false;
      return true;
    });

    const selected = ecoSelection(rows);

    const mWrap = el("div", "matrix-wrap");
    if (!rows.length) {
      mWrap.append(el("div", "m-empty", "当前筛选条件下没有模型记录。"));
    } else {
      const tbl = el("table", "matrix-table");
      const thead = document.createElement("thead");
      const htr = thead.insertRow();
      htr.append(el("th", "", "AI 模型 / 任务类别"));
      for (const col of data.models.chip_columns) {
        const th = el("th", "num-col");
        th.append(el("div", "", col.name), el("small", "eco-card-sub", `${col.model_count} 模型`));
        htr.append(th);
      }
      tbl.append(thead);

      const tbody = document.createElement("tbody");
      for (const r of rows) {
        const tr = tbody.insertRow();
        if (selected?.id === r.id) tr.className = "is-selected";
        tr.addEventListener("click", () => { state.eco.selectedId = r.id; renderEcoModels(data); });

        const td0 = tr.insertCell();
        td0.append(el("span", "matrix-model-name", r.name));
        const sub = el("div", "m-pills");
        sub.append(el("span", "a-badge rose", r.task), el("span", "eco-card-sub", `${r.fact_count} 事实`));
        td0.append(sub);

        for (const col of data.models.chip_columns) {
          const td = tr.insertCell();
          td.className = "num-col";
          const cell = r.support[col.key];
          if (cell) {
            const label = cell.direct ? "直连芯片" : truncate(cell.via[0] || "已支持", 14);
            const b = btn(label, ev => {
              ev.stopPropagation();
              openEvidence(cell.facts, `${r.name} × ${col.name}`);
            }, "matrix-cell-btn" + (cell.direct ? "" : " via"));
            b.title = cell.via.length ? `经由：${cell.via.join(" / ")}（点击核对原文）` : "芯片直接支持（点击核对原文）";
            td.append(b);
          } else {
            td.append(el("span", "matrix-empty-dot", "—"));
          }
        }
      }
      tbl.append(tbody);
      mWrap.append(tbl);
    }
    main.append(mWrap);

    ins.replaceChildren();
    if (!selected) {
      ins.append(el("div", "m-empty", "点击左侧任意模型查看芯片与工具链适配明细。"));
      return;
    }
    const ih = el("header", "eco-ins-head");
    const ey = el("div", "ins-eyebrow");
    ey.append(el("span", "ins-tag", `AI 模型 · #${selected.id}`), el("span", "a-badge rose", selected.task));
    const acts = el("div", "sum-actions");
    const fullA = el("a", "atlas-btn solid", "完整模型档案 ↗");
    fullA.href = "/map/entity/" + selected.id;
    acts.append(fullA);
    ih.append(ey, el("h2", "ins-title", selected.name), el("div", "ins-sub", `已确认覆盖 ${selected.chip_count} 个芯片家族 · ${selected.fact_count} 条事实 · ${selected.source_count} 原文`), acts);
    ins.append(ih);

    const ib = el("div", "eco-ins-body");
    const slist = el("div", "struct-list");
    for (const col of data.models.chip_columns) {
      const cell = selected.support[col.key];
      if (!cell) continue;
      const row = el("div", "struct-item");
      const info = el("div");
      info.append(
        el("div", "struct-role", cell.direct ? "芯片直接支持" : `经由 ${cell.via.join(" / ")}`),
        btn(col.name, () => setMode("topology", { entityId: col.id }), "struct-name")
      );
      row.append(info, btn("核对原文", () => openEvidence(cell.facts, `${selected.name} × ${col.name}`), "struct-ev ok"));
      slist.append(row);
    }
    if (!slist.childNodes.length) {
      slist.append(el("div", "eco-card-sub", "暂未关联到芯片平台（可在完整档案中查看详情）"));
    }
    const sec = el("section");
    sec.append(el("div", "ins-sec-title", "已验证支持芯片与路径"), slist);
    ib.append(sec);
    ins.append(ib);
  }

  function renderEcoVendors(data) {
    const main = $("#eco-main");
    const ins = $("#eco-inspector");
    main.replaceChildren();

    const tiers = ["芯片与加速器原厂", "模组与板卡厂商", "整机与系统厂商", "应用与生态合作方", "待补充追踪厂商"];
    const strip = el("div", "eco-pill-strip");
    const mkTierPill = (label, val) => {
      const p = btn(label, () => { state.eco.vendorTierFilter = val; state.eco.selectedId = null; renderEcoVendors(data); }, "eco-pill");
      p.setAttribute("aria-pressed", String(state.eco.vendorTierFilter === val));
      return p;
    };
    strip.append(mkTierPill(`全部厂商 (${data.vendors.items.length})`, ""));
    for (const t of tiers) {
      const cnt = data.vendors.items.filter(v => v.tier === t).length;
      if (cnt) strip.append(mkTierPill(`${t} (${cnt})`, t));
    }
    const gapTotal = data.gaps.unlinked_cases.length + data.gaps.unlinked_devices.length + data.gaps.unmerged_vendors.length;
    strip.append(mkTierPill(`数据缺口与待合并 (${gapTotal})`, "__gaps__"));
    main.append(strip);

    const scroll = el("div", "eco-scroll");
    const q = state.eco.q.trim().toLowerCase();

    if (state.eco.vendorTierFilter === "__gaps__") {
      syncUrl();
      // Dedicated Transparent Data-Gap & Duplicate Audit View!
      const cSec = el("section", "gap-section");
      cSec.append(el("div", "gap-section-head", `1. 暂缺芯片/设备上游边的真实采用案例（${data.gaps.unlinked_cases.length} 项）`));
      for (const cs of data.gaps.unlinked_cases) {
        const row = el("div", "gap-row");
        const info = el("div", "gap-row-info");
        info.append(el("strong", "", cs.name), el("small", "", `${cs.stage} · ${cs.industry_name} · ${cs.reason}`));
        const acts = el("div", "gap-row-acts");
        const a1 = el("a", "link-btn", "查看案例档案");
        a1.href = "/map/entity/" + cs.id;
        const a2 = el("a", "link-btn", "定向补链");
        a2.href = `/questions?target_kind=entity&target_id=${cs.id}`;
        acts.append(a1, a2);
        row.append(info, acts);
        cSec.append(row);
      }
      scroll.append(cSec);

      const dSec = el("section", "gap-section");
      dSec.append(el("div", "gap-section-head", `2. 暂缺上游芯片关联边的整机与套件（${data.gaps.unlinked_devices.length} 项）`));
      for (const dv of data.gaps.unlinked_devices) {
        const row = el("div", "gap-row");
        const info = el("div", "gap-row-info");
        info.append(el("strong", "", `${dv.name} · ${dv.kind}`), el("small", "", `${dv.vendor || "厂商未注明"} · ${dv.fact_count} 条事实 · ${dv.reason}`));
        const acts = el("div", "gap-row-acts");
        const a1 = el("a", "link-btn", "架构/档案");
        a1.href = "/map/entity/" + dv.id;
        const a2 = el("a", "link-btn", "补采研究");
        a2.href = `/questions?target_kind=entity&target_id=${dv.id}`;
        acts.append(a1, a2);
        row.append(info, acts);
        dSec.append(row);
      }
      scroll.append(dSec);

      if (data.gaps.unmerged_vendors.length) {
        const uSec = el("section", "gap-section");
        const uHead = el("div", "gap-section-head");
        const revA = el("a", "link-btn", "前往待复核 →");
        revA.href = "/map?view=review";
        uHead.append(el("span", "", `3. 名称相似的厂商（${data.gaps.unmerged_vendors.length} 组）`), revA);
        uSec.append(uHead);
        for (const dup of data.gaps.unmerged_vendors) {
          const row = el("div", "gap-row");
          const info = el("div", "gap-row-info");
          info.append(
            el("strong", "", dup.entities[0].name),
            el("small", "", "待核对的档案 " + dup.entities.map(e => `#${e.id} ${e.name} (${e.facts} 事实)`).join(" / "))
          );
          const a = el("a", "link-btn", "查看档案");
          a.href = "/map/entity/" + dup.entities[0].id;
          row.append(info, a);
          uSec.append(row);
        }
        scroll.append(uSec);
      }
      main.append(scroll);

      ins.replaceChildren();
      const ih = el("header", "eco-ins-head");
      ih.append(el("h2", "ins-title", "待补充数据"), el("div", "ins-sub", "案例或设备缺少上游关系时，可从档案和原文继续核对。"));
      const ib = el("div", "eco-ins-body");
      const evs = data.gaps.evidence_stats;
      const evBox = el("div", "kbox");
      evBox.append(
        el("div", "kbox-lbl", "全库实时证据统计"),
        el("div", "kbox-val", `${evs.published} 条已发布事实`),
        el("div", "kbox-sub", `其中人工核对/多方确认 ${evs.verified} 条 · 冲突 ${evs.conflicts} 条`)
      );
      ib.append(
        evBox,
        el("div", "eco-card-sub", "从定向研究入口可核对研究对象和问题，再提交任务。"),
        el("div", "eco-card-sub", "疑似同名厂商需核对后手动合并，源档案可在主档案中分离。")
      );
      ins.append(ih, ib);
      return;
    }

    const list = data.vendors.items.filter(v => {
      if (state.eco.vendorTierFilter && v.tier !== state.eco.vendorTierFilter) return false;
      if (q && !(v.name.toLowerCase().includes(q) || v.tier.toLowerCase().includes(q) || v.cases.some(c => c.name.toLowerCase().includes(q)))) return false;
      return true;
    });

    const selected = ecoSelection(list);

    if (!list.length) {
      scroll.append(el("div", "m-empty", "当前筛选条件下没有厂商。"));
    } else {
      const grid = el("div", "eco-grid");
      for (const v of list) {
        const card = el("button", "eco-card" + (selected?.key === v.key ? " is-selected" : ""));
        card.type = "button";
        const hd = el("div", "eco-card-head");
        hd.append(el("span", "eco-card-title", v.name), el("span", "a-badge slate", v.tier.replace("厂商", "")));
        const pills = el("div", "m-pills");
        if (v.chips.length) pills.append(el("span", "a-badge indigo", `${v.chips.length} 芯片`));
        if (v.modules.length) pills.append(el("span", "a-badge emerald", `${v.modules.length} 模组`));
        if (v.devices.length) pills.append(el("span", "a-badge amber", `${v.devices.length} 设备`));
        if (v.software.length) pills.append(el("span", "a-badge cyan", `${v.software.length} 软件`));
        if (v.cases.length) pills.append(el("span", "a-badge rose", `${v.cases.length} 案例`));
        if (v.review_candidates.length) pills.append(el("span", "a-badge warn", `${v.review_candidates.length} 份名称待核对`));
        const ft = el("div", "eco-card-foot");
        ft.append(el("span", "", v.roles.join(" · ") || v.tier), el("span", "", `${v.fact_count} 事实`));
        card.append(hd, pills, ft);
        card.addEventListener("click", () => { state.eco.selectedId = v.id; renderEcoVendors(data); });
        grid.append(card);
      }
      scroll.append(grid);
    }
    main.append(scroll);

    // Vendor Right Inspector (including ALL vendor-linked cases like DAL-e Delivery & software!)
    ins.replaceChildren();
    if (!selected) {
      ins.append(el("div", "m-empty", "点击左侧任意厂商查看完整生态档案。"));
      return;
    }
    const ih = el("header", "eco-ins-head");
    const ey = el("div", "ins-eyebrow");
    ey.append(el("span", "ins-tag", `厂商 · #${selected.id}`), el("span", "a-badge cyan", selected.tier));
    const acts = el("div", "sum-actions");
    const fullA = el("a", "atlas-btn solid", "厂商完整档案 ↗");
    fullA.href = "/map/entity/" + selected.id;
    const reqA = el("a", "atlas-btn", "定向研究");
    reqA.href = `/questions?target_kind=entity&target_id=${selected.id}`;
    acts.append(fullA, reqA);
    ih.append(ey, el("h2", "ins-title", selected.name), el("div", "ins-sub", (selected.roles.join(" · ") || selected.tier) + ` · ${selected.fact_count} 条关联事实`), acts);
    ins.append(ih);

    const ib = el("div", "eco-ins-body");
    if (selected.review_candidates.length) {
      const warn = el("div", "gap-section");
      warn.append(
        el("div", "gap-section-head", "名称相似的厂商档案"),
        el("div", "eco-card-sub", selected.review_candidates.map(a => `#${a.id} ${a.name} (${a.facts} 事实)`).join(" · "))
      );
      ib.append(warn);
    }

    const addVList = (title, items, onItemClick, badgeFn) => {
      if (!items.length) return;
      const sec = el("section");
      const h = el("div", "ins-sec-title");
      h.append(document.createTextNode(title), el("small", "", `${items.length} 项`));
      const sl = el("div", "struct-list");
      for (const it of items) {
        const row = el("div", "struct-item");
        row.append(btn(it.name, () => onItemClick(it), "struct-name"), el("span", "a-badge slate", badgeFn(it)));
        sl.append(row);
      }
      sec.append(h, sl);
      ib.append(sec);
    };

    addVList("芯片与平台", selected.chips, it => setMode("topology", { entityId: it.id }), it => it.role_cls === "host" ? "主控" : "AI 芯片");
    addVList("模组与板卡", selected.modules, it => setMode("topology", { entityId: it.id }), it => it.kind);
    addVList("整机与设备", selected.devices, it => setMode("topology", { entityId: it.id }), it => it.unlinked ? "待补芯片边" : it.kind);
    addVList("软件与工具链", selected.software, it => setMode("ecosystem", { ecoTab: "software", ecoSelectedId: it.id }), it => it.version_count ? `${it.version_count} 版本` : it.category);
    addVList("参与案例（含仅关联厂商的案例）", selected.cases, it => { window.location.href = "/map/entity/" + it.id; }, it => `${it.stage} · ${it.industry_name}`);
    addVList("联合开发 / 合作伙伴", selected.partners, it => { selectEco("vendors", it.id); renderEcoVendors(data); }, it => it.predicate);

    if (!ib.childNodes.length) {
      ib.append(el("div", "m-empty", "该厂商目前为待补充追踪档案，尚无关联产品或案例。"));
    }
    ins.append(ib);
  }

  // ── Shared Evidence Modal ───────────────────────────────────────────────
  function evidenceCard(f) {
    const card = el("article", "ev-fact-card");
    const fHead = el("div", "ev-fact-head");
    const stmt = f.predicate === "规格"
      ? `${f.source} · ${f.details.field || "规格"} = ${f.details.value || ""}`
      : `${f.source} → ${f.predicate} → ${f.target}`;
    const factLink = el("a", "link-btn", `事实 #${f.id} →`);
    factLink.href = "/map/fact/" + f.id;
    fHead.append(el("span", "", stmt), factLink);
    card.append(fHead);
    const context = specContext(f.details);
    if (context) card.append(el("div", "spec-context", context));

    const seen = new Set();
    for (const r of f.references || []) {
      const key = `${r.version_id}|${r.chunk_id}|${r.excerpt}|${r.grade}|${r.verdict}|${r.verification}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const ref = el("div", "ev-ref");
      const docA = el("a", "", r.title || `文档 #${r.document_id}（版本 #${r.version_id}）`);
      docA.href = `/documents/${r.document_id}?version=${r.version_id}#chunk-${r.chunk_id}`;
      const pills = el("div", "m-pills");
      pills.append(
        el("span", "a-badge cyan", r.grade || "未标明等级"),
        el("span", r.current && r.verdict === "支持" ? "a-badge emerald" : "a-badge slate",
          [r.verdict, r.verification].filter(Boolean).join(" · ") || "未标明核验结论"),
        el("span", "a-badge slate", `${r.current ? "当前" : "历史"}版本 ${r.version_id} · 片段 ${r.chunk_id}`)
      );
      ref.append(docA, pills, el("blockquote", "", r.excerpt));
      card.append(ref);
    }
    return card;
  }

  function openEvidence(factIds, title = "核对原文依据") {
    const ids = [...new Set((factIds || []).filter(Boolean))];
    if (!ids.length) return;
    const ticket = ++evidenceReqId;
    const dlg = $("#evidence-dialog");
    $("#ev-eyebrow").textContent = `原文溯源 · 共 ${ids.length} 条事实`;
    $("#ev-title").textContent = title;
    const body = $("#ev-body");
    const more = btn("读取原文", loadMore);
    const status = el("div", "m-empty");
    body.replaceChildren(status, more);
    body.scrollTop = 0;
    if (!dlg.open) dlg.showModal();
    let offset = 0;
    async function loadMore() {
      more.disabled = true;
      status.hidden = false;
      status.textContent = "正在读取原文摘录…";
      try {
        const batch = ids.slice(offset, offset + 10);
        const records = await Promise.all(batch.map(id => api("facts/" + id)));
        if (ticket !== evidenceReqId || !dlg.open) return;
        status.before(...records.map(evidenceCard));
        offset += records.length;
        status.hidden = true;
        more.hidden = offset >= ids.length;
        more.textContent = `查看更多依据（已读 ${offset}/${ids.length}）`;
      } catch (err) {
        status.textContent = err.message || "无法读取原文依据";
        more.textContent = "重试";
      } finally {
        more.disabled = false;
      }
    }
    loadMore();
  }

  // ── Smart Search & Compare Basket ───────────────────────────────────────
  function updateBasketAction(button) {
    const selected = state.basket.has(Number(button.dataset.basketId));
    const compact = button.matches(".link-btn, .search-add");
    button.textContent = compact ? (selected ? "已在对比" : "+ 对比") : (selected ? "已加入对比" : "加入对比");
    button.classList.toggle("is-active", selected);
    button.setAttribute("aria-pressed", String(selected));
  }

  function basketAction(item, cls) {
    const button = btn("", () => toggleBasket(item), cls);
    button.dataset.basketId = item.id;
    button.disabled = !item.comparable;
    updateBasketAction(button);
    return button;
  }

  function toggleBasket(item) {
    if (state.basket.has(item.id)) {
      state.basket.delete(item.id);
    } else {
      if (state.basket.size >= 3) {
        showNotice("对比篮一次最多选择 3 项，请先移除一项再添加。");
        return;
      }
      state.basket.set(item.id, { id: item.id, name: item.name, kind: item.kind });
    }
    syncBasketButton();
    syncUrl();
    if (!$("#basket-popover").hidden) renderBasketPopover();
  }

  function syncBasketButton() {
    const params = new URLSearchParams({ view: "compare" });
    for (const id of state.basket.keys()) params.append("id", String(id));
    $("#manage-compare").href = "/map?" + params;
    $("#basket-label").textContent = `对比篮 ${state.basket.size}/3`;
    $("#basket-toggle").classList.toggle("is-active", state.basket.size > 0);
    $$("[data-basket-id]").forEach(updateBasketAction);
  }

  async function renderBasketPopover() {
    const ticket = ++basketReqId;
    const pop = $("#basket-popover");
    pop.replaceChildren();
    const head = el("div", "basket-head");
    head.append(el("strong", "", `对比篮（${state.basket.size} / 3）`), el("span", "", "优先推荐同类产品"));
    pop.append(head);

    const chips = el("div", "basket-chips");
    if (!state.basket.size) {
      chips.append(el("div", "search-empty", "尚未添加对比对象，可从下方推荐或卡片中加入。"));
    } else {
      for (const meta of state.basket.values()) {
        const row = el("div", "basket-item");
        row.append(
          el("span", "", `${meta.name} · ${meta.kind}`),
          btn("×", () => toggleBasket(meta), "")
        );
        chips.append(row);
      }
    }
    pop.append(chips);

    const firstKind = state.basket.values().next().value?.kind || "芯片";
    if (state.basket.size < 3) {
      try {
        const res = await api("search?" + new URLSearchParams({ view: "compare", prefer_kind: firstKind, limit: "10" }));
        if (ticket !== basketReqId) return;
        const recs = res.items.filter(n => !state.basket.has(n.id)).slice(0, 4);
        if (recs.length) {
          const recBox = el("div", "basket-recs");
          recBox.append(el("div", "basket-recs-title", `推荐同类型对比（${firstKind}优先）：`));
          for (const r of recs) {
            const rb = el("button", "basket-rec-btn");
            rb.type = "button";
            rb.append(el("span", "", r.name), el("span", "a-badge slate", `+ ${r.kind}`));
            rb.addEventListener("click", () => toggleBasket(r));
            recBox.append(rb);
          }
          pop.append(recBox);
        }
      } catch (err) {
        if (ticket !== basketReqId) return;
        pop.append(el("div", "search-empty", "推荐加载失败，" + err.message));
      }
    }

    const acts = el("div", "basket-actions");
    const openLink = el("a", "atlas-btn solid", "进入方案对比 →");
    openLink.href = $("#manage-compare").getAttribute("href");
    acts.append(openLink);
    if (state.basket.size) {
      acts.append(btn("清空", () => {
        state.basket.clear();
        syncBasketButton();
        syncUrl();
        renderBasketPopover();
      }, "atlas-btn"));
    }
    pop.append(acts);
  }

  function closeSearch() {
    clearTimeout(searchTimer);
    searchReqId++;
    $("#atlas-search-results").hidden = true;
  }

  async function runSearch() {
    const q = $("#atlas-search").value.trim();
    const pop = $("#atlas-search-results");
    if (!q) { pop.hidden = true; return; }
    const ticket = ++searchReqId;
    try {
      const res = await api("search?" + new URLSearchParams({ q, limit: "12" }));
      if (ticket !== searchReqId) return;
      pop.replaceChildren();
      if (!res.items.length) {
        pop.append(el("div", "search-empty", "没有匹配的芯片、模组、整机、软件或厂商"));
      } else {
        for (const item of res.items) {
          const row = el("div", "search-row");
          const hit = el("button", "search-hit");
          hit.type = "button";
          hit.append(
            el("strong", "", item.name),
            el("small", "", [item.kind, item.brand, item.variant, `#${item.id}`, item.degree ? `${item.degree} 条事实` : "待补充"].filter(Boolean).join(" · "))
          );
          hit.addEventListener("click", () => {
            closeSearch();
            if (item.kind === "芯片") {
              const fam = state.atlas?.chips.find(c => c.id === item.id || c.variants?.some(v => v.id === item.id));
              if (fam && !fam.is_pending) {
                setMode("sankey", { chipKey: fam.key, sankeyStage: "focus" });
                return;
              }
            }
            openEntity(item.id, item.kind);
          });
          row.append(hit);
          if (item.comparable) row.append(basketAction(item, "search-add"));
          pop.append(row);
        }
      }
      pop.hidden = false;
    } catch (err) {
      if (ticket === searchReqId) showNotice(err);
    }
  }

  function resetFilters() {
    state.filters = { chip_role: "discrete", scope: "all", evidence: "published", include_pending: false, task: "", software: "", stage: "", host: "" };
    state.focusModBucket = "";
    state.drawerFilterKey = "";
    syncUrl();
    loadAtlas();
  }

  // ── Event Wiring ────────────────────────────────────────────────────────
  for (const tb of $$("#mode-tabs .mode-tab")) {
    tb.addEventListener("click", () => setMode(tb.dataset.mode));
  }
  for (const st of $$("#eco-subtabs .eco-subtab")) {
    st.addEventListener("click", () => {
      selectEco(st.dataset.ecoTab);
      syncUrl();
      renderEcosystem();
    });
  }

  for (const [id, key] of [
    ["#f-chip-role", "chip_role"],
    ["#f-scope", "scope"],
    ["#f-evidence", "evidence"],
    ["#f-task", "task"],
    ["#f-software", "software"],
    ["#f-stage", "stage"],
    ["#f-host", "host"],
  ]) {
    $(id).addEventListener("change", ev => {
      state.filters[key] = ev.target.value;
      syncUrl();
      loadAtlas();
    });
  }
  $("#f-pending").addEventListener("change", ev => {
    state.filters.include_pending = ev.target.checked;
    syncUrl();
    loadAtlas();
  });
  $("#eco-evidence").addEventListener("change", ev => {
    state.filters.evidence = ev.target.value;
    syncUrl();
    loadEcosystem();
  });
  $("#eco-filter-q").addEventListener("input", ev => {
    state.eco.q = ev.target.value;
    state.eco.selectedId = null;
    if (state.eco.data) renderEcosystem();
  });

  $("#f-clear").addEventListener("click", resetFilters);
  $("#atlas-notice").addEventListener("click", clearNotice);

  $("#atlas-search").addEventListener("input", () => {
    closeSearch();
    searchTimer = setTimeout(runSearch, 160);
  });
  $("#atlas-search").addEventListener("focus", () => {
    if ($("#atlas-search").value.trim()) runSearch();
  });

  $("#basket-toggle").addEventListener("click", ev => {
    ev.stopPropagation();
    const pop = $("#basket-popover");
    pop.hidden = !pop.hidden;
    $("#basket-toggle").setAttribute("aria-expanded", String(!pop.hidden));
    if (!pop.hidden) renderBasketPopover();
  });

  $("#topo-zoom-in").addEventListener("click", () => {
    state.topoZoom = Math.min(1.4, +(state.topoZoom + 0.1).toFixed(2));
    if (state.topoData) renderTopology(state.topoData);
  });
  $("#topo-zoom-out").addEventListener("click", () => {
    state.topoZoom = Math.max(0.7, +(state.topoZoom - 0.1).toFixed(2));
    if (state.topoData) renderTopology(state.topoData);
  });

  $("#ev-close").addEventListener("click", () => $("#evidence-dialog").close());
  $("#evidence-dialog").addEventListener("click", ev => {
    if (ev.target === $("#evidence-dialog")) $("#evidence-dialog").close();
  });

  document.addEventListener("click", ev => {
    // 点击推荐项会同步替换子节点，使用事件原有路径判断点击位置。
    const path = ev.composedPath();
    if (!path.includes($("#atlas-search-wrap"))) closeSearch();
    if (!path.includes($("#basket-wrap"))) {
      $("#basket-popover").hidden = true;
      $("#basket-toggle").setAttribute("aria-expanded", "false");
    }
    if (!ev.target.closest("#chip-switch-popover") && !ev.target.closest("#compressed-chip-anchor")) {
      $("#chip-switch-popover").hidden = true;
    }
    const mg = $("#atlas-manage");
    if (mg?.open && !mg.contains(ev.target)) mg.open = false;
  });

  document.addEventListener("keydown", ev => {
    if (ev.key === "Escape") {
      closeSearch();
      $("#basket-popover").hidden = true;
      $("#basket-toggle").setAttribute("aria-expanded", "false");
      $("#chip-switch-popover").hidden = true;
    } else if ((ev.key === "Enter" || ev.key === " ") && ev.target.matches('#atlas-app svg [role="button"]')) {
      ev.preventDefault();
      ev.target.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    }
  });

  syncBasketButton();
  syncModeChrome();
  loadView();
  if ($("#atlas-search").value.trim()) runSearch();
})();
