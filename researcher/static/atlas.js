/* global AtlasGraph */
(() => {
  const $ = selector => document.querySelector(selector);
  const all = selector => [...document.querySelectorAll(selector)];
  const app = $("#network");
  const filters = $("#filters form");
  const panel = $("#atlas-panel");
  const content = $("#panel-content");
  const results = $("#atlas-results");
  const query = $("#atlas-query");
  const directory = $("#directory");
  const levels = ["全局总览","产业分布","产品关系","详细信息"];
  const tabs = ["概览","上下游","规格与适配","证据与动态"];
  const history = [];
  const objects = new Map();
  const initial = () => ({
    view:"overview", center:null, selected:[], level:0, branches:{}, kinds:{}, hidden:[],
    filter:{}, common:false, category:"", scope:"", detail:null, tab:0, baseline:1
  });
  let state = {...initial(), view:app.dataset.view, center:Number(app.dataset.center) || null,
    filter:Object.fromEntries(new FormData(filters))};
  let data = {nodes:[],edges:[]};
  let requestId = 0, panelId = 0, searchId = 0, moving, searchTimer, clickTimer, picking = false;
  const graph = new AtlasGraph({select, focus, toggle, opened, evidence, beforeMove, afterMove});

  function element(tag, text, cls) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text) el.textContent = text;
    return el;
  }
  function button(label, fn, cls="button") {
    const el = element("button",label,cls);
    el.type = "button";
    el.onclick = fn;
    return el;
  }
  function link(label, url, cls="") {
    const el = element("a",label,cls);
    el.href = url;
    return el;
  }
  function notice(error) {
    const box = $("#map-notice");
    box.textContent = error.message || error;
    box.hidden = false;
    box.onclick = () => { box.hidden = true; };
  }
  async function api(path, options) {
    const response = await fetch("/api/industry/" + path,options);
    if (!response.ok) {
      const reason = response.headers.get("content-type")?.includes("json") ?
        (await response.json()).detail : await response.text();
      throw new Error(typeof reason === "string" ? reason : "地图查询失败，请检查筛选条件。");
    }
    return response.json();
  }
  function remember() {
    history.push({state:structuredClone(state), camera:graph.snapshot(), directory:directory.hidden});
    if (history.length > 70) history.shift();
    $("#atlas-back").disabled = false;
  }
  function back() {
    const saved = history.pop();
    if (!saved) return;
    state = saved.state;
    directory.hidden = saved.directory;
    syncPanel();
    load("restore",saved.camera);
  }
  function beforeMove() {
    moving = graph.snapshot();
  }
  function afterMove() {
    const {x,y,k} = graph.transform;
    if (!moving || (x === moving.x && y === moving.y && k === moving.k)) return;
    remember();
    history.at(-1).camera = moving;
    graph.autoFit = false;
    if (moving.k !== k) {
      const ratio = k/state.baseline;
      const level = ratio >= 2.25 ? 3 : ratio >= 1.64 ? 2 : ratio >= 1.2 ? 1 : 0;
      if (level !== state.level) {
        const refit = moving.autoFit && level < state.level;
        state.level = level;
        load(refit ? "new" : "zoom");
      }
    }
    moving = null;
  }
  function controls() {
    $("#atlas-back").disabled = !history.length;
    for (const item of all("#atlas-views button")) item.setAttribute("aria-pressed",item.dataset.view === state.view);
    for (const input of all("#directory input")) input.checked = !state.hidden.includes(input.value);
    for (const input of filters.elements) if (input.name) input.value = state.filter[input.name] || "";
    for (const a of all(".industry-groups a")) a.classList.toggle("active",a.parentNode.dataset.layer === state.filter.group);
    $("#filters summary").classList.toggle("active",Object.values(state.filter).some(Boolean));
    $("#directory-toggle").setAttribute("aria-expanded",!directory.hidden);
    const trail = $("#atlas-trail"), actions = $("#atlas-actions");
    const name = id => objects.get(id)?.name || "#" + id;
    trail.replaceChildren(element("b",levels[state.level]));
    actions.replaceChildren();
    if (state.center || state.common) trail.append(button("全局",reset,"text-action"));
    if (state.common) trail.append(" / 共同关系");
    else if (state.center) trail.append(" / " + name(state.center));
    else trail.append($("#atlas-views [aria-pressed=true]").textContent);
    const selection = state.selected.map(id => objects.get(id)).filter(Boolean);
    if (selection.length >= 2) {
      actions.append(button("共同关系 · " + selection.length,() => {
        remember();
        state.common = true;
        state.category = state.scope = "";
        state.detail = "common";
        syncPanel();
        load("new");
      },"button primary"));
      if (selection.every(n => n.kind === selection[0].kind && n.comparable)) {
        const params = new URLSearchParams({view:"compare",kind:selection[0].kind});
        for (const id of state.selected) params.append("id",id);
        actions.append(link("方案对比","/map?" + params,"button"));
      }
      actions.append(button("清除多选",() => {
        remember();
        state.selected = [];
        state.common = false;
        state.detail = null;
        syncPanel();
        load("new");
      }));
    }
    if (!state.common) {
      for (const g of data.groups || []) {
        actions.append(button((g.opened ? "− " : "＋ ") + g.name + " · " + g.count,
          () => changeBranch(state.center,g.name,!g.opened)));
      }
      if (!state.center) {
        for (const [kind,open] of Object.entries(state.kinds)) {
          if (open) actions.append(button("− " + kind,() => changeKind(kind,false)));
        }
      }
    }
    const total = data.edges.reduce((sum,e) => sum + e.facts.length,0);
    const count = data.nodes.reduce((sum,n) => sum + (n.count || 1),0);
    $("#atlas-status").textContent = count + " 个对象 · " + total + " 条关系" +
      (state.hidden.length ? " · 隐藏 " + state.hidden.length + " 个图层" : "");
  }

  async function load(mode="keep", restore=null) {
    const ticket = ++requestId;
    app.setAttribute("aria-busy","true");
    $("#map-notice").hidden = true;
    const {view,center,selected,level,kinds,branches,hidden,filter,common,category,scope} = state;
    try {
      const params = new URLSearchParams({category,scope,...filter});
      hidden.forEach(layer => params.append("hidden",layer));
      selected.forEach(id => params.append("id",id));
      const next = common ? await api("common?" + params) : await api("network",{
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({view,center,selected,level,kinds,branches,hidden,...filter})
      });
      if (ticket !== requestId) return;
      data = next;
      for (const n of data.nodes) if (!n.count) objects.set(n.id,{...objects.get(n.id),...n});
      graph.draw(data,state,mode,restore);
      const empty = $(".atlas-empty");
      empty.hidden = data.nodes.length > 0;
      if (!empty.hidden) {
        empty.replaceChildren("当前范围没有可展示的已确认关系。",link("查看资料或补充原文","/map?view=sources"));
      }
      controls();
      if (state.detail === "common") commonPanel();
      else if (typeof state.detail === "number" && state.tab === 1) renderProfile(objects.get(state.detail));
    } catch (error) {
      if (ticket === requestId) notice(error);
    } finally {
      if (ticket === requestId) app.setAttribute("aria-busy","false");
    }
  }

  function opened(n) {
    if (n.count) return false;
    if (n.id === state.center) return data.groups?.some(g => g.opened);
    return Object.values(state.branches[n.id] || {}).some(Boolean);
  }
  function changeKind(kind,value) {
    remember();
    state.kinds[kind] = value;
    load();
  }
  function changeBranch(id,group,open) {
    remember();
    if (state.common && ![state.center,...Object.keys(state.branches).map(Number)].includes(id)) {
      state.center = id;
      state.selected = [id];
    }
    const entries = group === "*" ? {} : state.branches[id] || {};
    state.branches[id] = {...entries,[group]:open};
    if (!state.center && !open && group === "*") delete state.branches[id];
    state.common = false;
    if (state.detail === "common") closePanel();
    load();
  }
  function toggle(n) {
    if (n.count && !n.owner) changeKind(n.kind,true);
    else changeBranch(n.owner || n.id,n.count ? n.name : "*",!opened(n));
  }
  function hideMenus() {
    for (const menu of all(".atlas-popup")) menu.open = false;
    results.hidden = true;
    picking = false;
    searchId++;
    clearTimeout(searchTimer);
  }
  function reset() {
    remember();
    state = initial();
    hideMenus();
    query.value = "";
    directory.hidden = app.clientWidth <= 1050;
    syncPanel();
    load("new");
  }
  function focus(id,view=state.view) {
    clearTimeout(clickTimer);
    remember();
    hideMenus();
    state.center = id;
    state.view = view;
    state.selected = [id];
    state.filter = {};
    state.hidden = [];
    state.common = false;
    state.level = 0;
    state.tab = 0;
    state.detail = id;
    if (app.clientWidth <= 1050) directory.hidden = true;
    syncPanel();
    load("new");
  }
  function select(n,shift=false) {
    clearTimeout(clickTimer);
    if (shift) return multi(n.id);
    const show = () => {
      remember();
      if (!state.common) state.selected = [n.id];
      state.detail = n.id;
      state.tab = 0;
      syncPanel();
      graph.draw(data,state);
      controls();
    };
    if (panel.hidden) clickTimer = setTimeout(show,210);
    else show();
  }
  function multi(id) {
    if (!state.selected.includes(id) && state.selected.length >= 3) return notice("一次最多选择三个对象。");
    remember();
    state.selected = state.selected.includes(id) ? state.selected.filter(i => i !== id) : [...state.selected,id];
    state.common = state.selected.length > 1;
    state.category = state.scope = "";
    state.detail = state.common ? "common" : state.selected[0] || null;
    state.tab = 0;
    syncPanel();
    load("new");
  }

  function header(title,meta,layer="") {
    const head = $("#atlas-panel header div");
    head.dataset.layer = layer;
    head.replaceChildren(element("small",meta),element("h2",title));
    content.replaceChildren();
    panel.scrollTop = 0;
  }
  function closePanel() {
    state.detail = null;
    syncPanel();
  }
  function syncPanel() {
    const ticket = ++panelId;
    panel.hidden = !state.detail;
    if (panel.hidden) return;
    if (app.clientWidth <= 1050) directory.hidden = true;
    header("读取中…","");
    if (state.detail === "common") return;
    if (Array.isArray(state.detail)) {
      renderEvidence(state.detail,ticket).catch(notice);
      return;
    }
    const id = state.detail;
    api("branch?center=" + id).then(profile => {
      if (ticket !== panelId) return;
      objects.set(id,{...objects.get(id),...profile});
      renderProfile(profile);
      controls();
    }).catch(notice);
  }

  function details(d) {
    return [d.field,d.value,d.role,d.interface,d.quantity && "× " + d.quantity,d.level,d.date,
      ...Object.entries(d.conditions || {}).map(([k,v]) => k + " " + v)].filter(Boolean).join(" · ");
  }
  function factRow(f) {
    const row = element("section","","panel-row");
    const label = f.predicate === "规格" ? f.source + " · 规格" : [f.source,f.predicate,f.target].join(" → ");
    row.append(element("strong",label));
    if (details(f.details)) row.append(element("span",details(f.details)));
    row.append(button("查看原文与证据",() => evidence([f.id]),"text-action"));
    return row;
  }
  function renderProfile(n) {
    if (!n?.facts) return;
    header(n.name,[n.kind,n.brand,n.variant,"#" + n.id].filter(Boolean).join(" · "),n.layer);
    const actions = element("div","","actions");
    const follow = button(n.followed ? "取消关注" : "关注",async () => {
      follow.disabled = true;
      const body = new URLSearchParams({id:n.id,stamp:n.updated_at,csrf:app.dataset.csrf,canvas:"1",
        action:n.followed ? "unfollow" : "follow"});
      try {
        Object.assign(n,await api("edits",{method:"POST",body}));
        objects.set(n.id,n);
        follow.textContent = n.followed ? "取消关注" : "关注";
      } catch (error) { notice(error); }
      finally { follow.disabled = false; }
    });
    actions.append(follow,button("聚焦",() => focus(n.id)),
      button("加入对比",event => {
        if (!state.selected.includes(n.id)) multi(n.id);
        else {
          event.stopPropagation();
          picking = true;
          query.value = "";
          query.focus();
        }
      }),link("定向研究","/questions?target_kind=entity&target_id="+n.id,"button"),
      link("完整档案","/map/entity/"+n.id,"button"));
    const navigation = element("nav","","panel-tabs");
    for (const [index,label] of tabs.entries()) {
      const tab = button(label,() => { state.tab = index; renderProfile(n); },"");
      tab.setAttribute("aria-pressed",index === state.tab);
      navigation.append(tab);
    }
    content.append(actions,navigation);
    const links = n.facts.filter(f => f.predicate !== "规格");
    const specs = n.facts.filter(f => f.predicate === "规格");
    if (state.tab === 0) {
      if (n.summary) content.append(element("p",n.summary));
      content.append(element("h3","资料覆盖"),element("span",links.length+" 条关系 · "+specs.length+" 项规格 · "+n.events.length+" 条动态"));
      if (n.aliases.length) content.append(element("p","关联档案 · "+n.aliases.map(a => a.name).join("、")));
      if (!links.length) content.append(element("p","暂无已确认的上下游关系。"));
      else if (n.comparable && !links.some(f => f.object === n.id && ["采用产品","采用方案"].includes(f.predicate)))
        content.append(element("small","尚未收录直接采用该对象的具名案例。"));
      for (const f of links.filter(f => ["承担角色","商业进展","包含组件","搭载芯片","提供产品"].includes(f.predicate)).slice(0,5)) {
        content.append(factRow(f));
      }
      if (specs.length) content.append(factRow(specs[0]));
      if (n.alternatives.length) {
        content.append(element("h3","同平台可选组件"));
        const alternatives = new Map();
        for (const a of n.alternatives) {
          if (!alternatives.has(a.id)) alternatives.set(a.id,{name:a.name,platforms:[]});
          alternatives.get(a.id).platforms.push(a.platform);
        }
        for (const [id,a] of alternatives) content.append(button(a.name + " · " + a.platforms.join("、"),() => multi(id),"text-action"));
        content.append(element("small","共同兼容平台无法证明可以直接替换。"));
      }
    } else if (state.tab === 1) {
      if (!links.length) content.append("尚无已确认关系。");
      for (const name of new Set(links.map(f => f.branch))) {
        const group = links.filter(f => f.branch === name);
        const setting = state.branches[n.id] || {};
        const open = (n.id === state.center && data.groups?.find(g => g.name === name)?.opened) ||
          (n.id !== state.center && (setting[name] ?? setting["*"]));
        content.append(button((open ? "− 收起" : "＋ 展开") + name + " · " + group.length,
          () => changeBranch(n.id,name,!open)));
        for (const f of group) content.append(factRow(f));
      }
    } else if (state.tab === 2) {
      const items = [...specs,...links.filter(f => details(f.details) ||
        ["依赖软件","支持设备","发布版本","兼容设备","搭载芯片","包含组件"].includes(f.predicate))];
      if (!items.length) content.append("暂无规格、版本或适配依据。");
      for (const f of items) content.append(factRow(f));
    } else {
      content.append(element("h3","相关动态"));
      for (const e of n.events) content.append(link(e.title,"/events/"+e.id));
      if (!n.events.length) content.append("暂无关联动态。");
      for (const f of n.facts) {
        const row = factRow(f);
        row.append(element("small","更新于 " + new Date(f.updated_at).toLocaleString("zh-CN")));
        content.append(row);
      }
    }
  }
  function evidence(ids) {
    remember();
    state.detail = ids;
    syncPanel();
  }
  async function renderEvidence(ids,ticket) {
    const entries = await Promise.all(ids.map(id => api("facts/"+id)));
    if (ticket !== panelId) return;
    header(entries.length === 1 ? entries[0].predicate : "关系依据","原文核验 · " + entries.length + " 条事实");
    for (const f of entries) {
      const row = factRow(f);
      row.querySelector("button").remove();
      row.append(element("small",f.reason + " · " + new Date(f.updated_at).toLocaleString("zh-CN")));
      for (const r of f.references) {
        row.append(element("small",[r.grade,r.verdict,r.verification,r.current ? "当前版本" : "历史版本"].join(" · ")),
          element("blockquote",r.excerpt),
          link(r.title,"/documents/"+r.document_id+"?version="+r.version_id+"#chunk-"+r.chunk_id));
      }
      row.append(link("完整事实与修订记录","/map/fact/"+f.id,"button"));
      content.append(row);
    }
  }
  function commonPanel() {
    header("共同关系与差异",state.selected.map(i => objects.get(i)?.name).join(" · "));
    const matches = data.matches;
    for (const [key,title,choices] of [["category","关联类别",new Set(matches.map(m => m.category))],
      ["scope","关联范围",["共同","独有","部分共有"]]]) {
      const select = element("select");
      select.setAttribute("aria-label",title);
      select.add(new Option("全部" + title,""));
      if (key === "category" && state.category) choices.add(state.category);
      for (const value of choices) select.add(new Option(value,value));
      select.value = state[key];
      select.onchange = () => { remember(); state[key] = select.value; load("new"); };
      content.append(select);
    }
    const rows = matches.filter(m => (!state.category || state.category === m.category) && (!state.scope || state.scope === m.scope));
    content.append(element("small","共同平台仅说明存在兼容依据，替换前仍需核对性能、接口和软件适配。"));
    if (!rows.length) content.append("没有符合条件的关联。");
    for (const item of rows) {
      const row = element("div","","panel-row");
      row.append(button(objects.get(item.id).name+" · "+item.scope,() => focus(item.id),"text-action"),
        element("small",item.category+" · "+item.owners.map(id => objects.get(id).name).join("、")),
        button("查看依据",() => evidence(item.facts),"text-action"));
      content.append(row);
    }
  }

  async function search() {
    const ticket = ++searchId;
    const params = new URLSearchParams({q:query.value,limit:50});
    if (picking) params.set("kind",objects.get(state.selected[0]).kind);
    const list = await api("search?"+params);
    if (ticket !== searchId) return;
    results.replaceChildren();
    if (!list.items.length) results.append("没有匹配的档案。");
    if (state.selected.length) results.append(element("small",picking ? "选择同类对象加入对比" : "按住 Shift 选择结果可加入对比"));
    for (const n of list.items) {
      if (picking && (state.selected.includes(n.id) || !n.degree)) continue;
      const item = n.degree ? button(n.name,event => {
        const add = event.shiftKey || picking;
        hideMenus();
        if (add) multi(n.id);
        else focus(n.id);
      },"") : link(n.name,"/map/entity/"+n.id);
      item.append(element("small",[n.kind,n.brand,n.variant,n.degree ? n.degree+" 条事实" : "待补充"].filter(Boolean).join(" · ")));
      results.append(item);
    }
    if (picking && !results.querySelector("button")) results.append("没有其他可对比的同类对象。");
    results.hidden = false;
  }
  query.oninput = () => {
    clearTimeout(searchTimer);
    searchId++;
    results.hidden = true;
    searchTimer = setTimeout(() => search().catch(notice),150);
  };
  query.onfocus = () => search().catch(notice);
  query.onkeydown = async event => {
    if (event.key === "Enter" || event.key === "ArrowDown") {
      event.preventDefault();
      if (results.hidden) {
        clearTimeout(searchTimer);
        try { await search(); } catch (error) { notice(error); return; }
      }
      const first = results.querySelector("button,a");
      if (event.key === "Enter" && first && !results.hidden) first.click();
      else first?.focus();
    }
  };
  document.addEventListener("click",event => {
    if (!event.target.closest(".atlas-search")) {
      results.hidden = true;
      picking = false;
      searchId++;
      clearTimeout(searchTimer);
    }
    for (const popup of all(".atlas-popup")) if (!popup.contains(event.target)) popup.open = false;
  });
  document.addEventListener("keydown",event => {
    if (event.key !== "Escape" || $("dialog[open]")) return;
    if (!results.hidden || $(".atlas-popup[open]")) hideMenus();
    else if (!panel.hidden) closePanel();
    else if (state.center || state.common) reset();
  });
  $("#directory-toggle").onclick = () => {
    directory.hidden = !directory.hidden;
    if (!directory.hidden && app.clientWidth <= 1050) closePanel();
    controls();
  };
  $("#atlas-fullscreen").onclick = () => (document.fullscreenElement ? document.exitFullscreen() : app.requestFullscreen()).catch(notice);
  $("#atlas-reset").onclick = reset;
  $("#atlas-back").onclick = back;
  $("#panel-close").onclick = closePanel;
  $("#zoom-in").onclick = () => graph.scale(1.35);
  $("#zoom-out").onclick = () => graph.scale(1/1.35);
  $("#atlas-fit").onclick = () => {
    remember();
    graph.fit();
  };
  for (const el of all("#directory a[data-id]")) el.onclick = event => {
    event.preventDefault();
    focus(Number(el.dataset.id),"vendor");
  };
  for (const el of all("#directory input")) el.onchange = () => {
    remember();
    state.hidden = all("#directory input:not(:checked)").map(input => input.value);
    load("fit");
  };
  for (const el of all(".industry-groups a")) el.onclick = event => {
    event.preventDefault();
    remember();
    const layer = el.parentNode.dataset.layer;
    state.filter.group = state.filter.group === layer ? "" : layer;
    if (app.clientWidth <= 1050) directory.hidden = true;
    load("fit");
  };
  for (const el of all("#atlas-views button")) el.onclick = () => {
    remember();
    state.view = el.dataset.view;
    if (state.common) { state.common = false; closePanel(); }
    if (!state.center && state.selected.length === 1) {
      state.center = state.selected[0];
      load("new");
      return;
    }
    load(state.center ? "keep" : "fit");
  };
  filters.onsubmit = event => {
    event.preventDefault();
    remember();
    state.filter = Object.fromEntries(new FormData(filters));
    hideMenus();
    load("fit");
  };
  filters.onreset = event => {
    event.preventDefault();
    remember();
    state.filter = {};
    hideMenus();
    load("fit");
  };
  directory.hidden = app.clientWidth <= 1050;
  if (state.center) {
    state.selected = [state.center];
    state.detail = state.center;
    syncPanel();
  }
  if (query.value) search().catch(notice);
  load("new");
})();
