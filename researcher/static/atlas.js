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
    view:"vendor", pages:{}, center:null, selected:[], level:0, branches:{}, kinds:{}, hidden:[],
    filter:{}, hops:1, common:false, category:"", scope:"", detail:null, tab:0, baseline:1, reading:false
  });
  let state = {...initial(), view:app.dataset.view, center:Number(app.dataset.center) || null,
    filter:Object.fromEntries(new FormData(filters))};
  const params = new URLSearchParams(location.search);
  state.selected = [...new Set(params.getAll("id").map(Number).filter(i => Number.isSafeInteger(i) && i>0))].slice(0,3);
  state.hidden = params.getAll("hidden");
  state.kinds = Object.fromEntries(params.getAll("kinds").map(k => [k,true]));
  for (const value of params.getAll("branch")) {
    const [id,flag,...name] = value.split(":");
    if (/^[1-9]\d*$/.test(id)) (state.branches[id] ??= {})[name.join(":")] = flag==="1";
  }
  for (const value of params.getAll("page")) {
    const [page,...key] = value.split(":");
    if (/^\d{1,6}$/.test(page)) state.pages[key.join(":")] = Number(page);
  }
  state.common = params.has("common") && state.selected.length>=2;
  state.hops = params.get("hops")==="2" ? 2 : 1;
  state.scope = params.get("scope") || "";
  state.category = params.get("category") || "";
  let data = {nodes:[],edges:[]};

  function saveView() {
    const url = new URL(location.href);
    const p = new URLSearchParams({view:state.view});
    if (state.center) p.set("center",state.center);
    if (state.common) {
      p.set("common",1);
      p.set("hops",state.hops);
      if (state.scope) p.set("scope",state.scope);
      if (state.category) p.set("category",state.category);
    }
    for (const [k,v] of Object.entries(state.filter)) if (v && !(k==="date_kind" && v==="business")) p.set(k,v);
    for (const [kind,open] of Object.entries(state.kinds)) if (open) p.append("kinds",kind);
    for (const [key,page] of Object.entries(state.pages)) if (page) p.append("page",page+":"+key);
    for (const [id,groups] of Object.entries(state.branches))
      for (const [name,flag] of Object.entries(groups)) p.append("branch",[id,Number(flag),name].join(":"));
    state.hidden.forEach(v=>p.append("hidden",v));
    state.selected.forEach(v=>p.append("id",v));
    url.search = p;
    window.history.replaceState(null,"",url);
  }

  function directoryEntries() {
    const list = $("#category-list"), term = $("#category-query").value.trim().toLowerCase();
    list.replaceChildren();
    for (const n of data.nodes) {
      if (!n.count && !term) continue;
      if (![n.name,n.kind,n.brand,n.software_name,n.variant].join(" ").toLowerCase().includes(term)) continue;
      list.append(button(n.name + (n.related_facts ? " · 查看关系" : n.count ? " · 展开 "+n.count : " #"+n.id),()=>{
        if (n.count) toggle(n);
        else { remember(); graph.locate(n); inspect(n.id); }
      },"text-action"));
    }
    for (const [kind,open] of Object.entries(state.kinds))
      if (open && kind.toLowerCase().includes(term)) list.append(button("收起"+kind,()=>changeKind(kind,false)));
  }
  let requestId = 0, panelId = 0, searchId = 0, moving, searchTimer, clickTimer, picking = false;
  const graph = new AtlasGraph({select, focus, toggle, opened, evidence, beforeMove, afterMove, scaleChanged});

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
    history.push({state:structuredClone(state), camera:graph.snapshot(), directory:directory.hidden,
      scroll:panel.scrollTop, expanded:all("#panel-content details[open]").map(d => d.dataset.fact)});
    if (history.length > 70) history.shift();
    $("#atlas-back").disabled = false;
  }
  function back() {
    const saved = history.pop();
    if (!saved) return;
    state = saved.state;
    directory.hidden = saved.directory;
    syncPanel(saved);
    load("restore",saved.camera);
  }
  function previousDetail() {
    return history.findLastIndex(h => h.state.detail && JSON.stringify(h.state.detail) !== JSON.stringify(state.detail));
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
    if (moving.k !== k) scaleChanged(k);
    moving = null;
  }
  function scaleChanged(k) {
    const ratio = k/state.baseline;
    state.level = ratio >= 2.25 ? 3 : ratio >= 1.64 ? 2 : ratio >= 1.2 ? 1 : 0;
    const label = $("#atlas-trail b");
    if (label) label.textContent = levels[state.level];
  }
  function controls() {
    $("#atlas-back").disabled = !history.length;
    for (const item of all("#atlas-views button")) item.setAttribute("aria-pressed",item.dataset.view === state.view);
    for (const input of all("#directory input[type=checkbox]")) input.checked = !state.hidden.includes(input.value);
    for (const input of filters.elements) if (input.name) {
      const value = state.filter[input.name] || (input.name==="date_kind" ? "business" : "");
      if (input.name==="facet" && value && ![...input.options].some(o=>o.value===value))
        input.add(new Option(value,value));
      input.value = value;
    }
    const counts = new Map();
    for (const n of data.nodes) {
      const parts = n.layer_counts || {[n.layer]:n.count || 1};
      for (const [layer,count] of Object.entries(parts)) counts.set(layer,(counts.get(layer) || 0) + count);
    }
    for (const a of all(".industry-groups a")) {
      const layer = a.parentNode.dataset.layer;
      a.classList.toggle("active",layer === state.filter.group);
      a.querySelector("b").textContent = counts.get(layer) || 0;
    }
    $("#filters summary").classList.toggle("active",Object.entries(state.filter).some(([k,v])=>v && k!=="date_kind"));
    $("#directory-toggle").setAttribute("aria-expanded",!directory.hidden);
    const trail = $("#atlas-trail"), actions = $("#atlas-actions");
    const name = id => objects.get(id)?.name || "#" + id;
    trail.replaceChildren(element("b",levels[state.level]));
    actions.replaceChildren();
    if (state.view==="software" && !state.center && !state.common) {
      const category = filters.elements.classification.cloneNode(true);
      category.removeAttribute("name");
      category.setAttribute("aria-label","按软件类别或模型任务浏览");
      category.options[0].textContent = "全部软件与模型";
      category.value = state.filter.classification || "";
      category.onchange = () => {
        remember();
        state.filter.classification = category.value;
        state.kinds = {};
        state.pages = {};
        load("new");
      };
      actions.append(category);
      for (const [kind,open] of Object.entries(state.kinds))
        if (open) actions.append(button("收起"+kind,()=>changeKind(kind,false)));
    }
    if (state.center || state.common) trail.append(button("全局",reset,"text-action"));
    if (state.common) trail.append(" / 共同关系");
    else if (state.center) trail.append(" / " + name(state.center));
    else trail.append($("#atlas-views [aria-pressed=true]").textContent);
    saveView();
    directoryEntries();
    const selection = state.selected.map(id => objects.get(id) || {id,name:"#"+id});
    actions.append(button("对比篮 "+selection.length+"/3 · 添加",event=>{
      event.stopPropagation();
      picking=true;
      query.value="";
      query.focus();
    }));
    for (const item of selection) actions.append(button(item.name+" ×",()=>multi(item.id)));
    if (state.center) actions.append(button("定位中心",()=>{
      const n = data.nodes.find(n=>n.id===state.center);
      if (n) { remember(); graph.locate(n); }
    }));
    if (selection.length >= 2) {
      actions.append(button("共同关系 · " + selection.length,() => {
        remember();
        state.common = true;
        state.category = state.scope = "";
        state.detail = "common";
        syncPanel();
        load("new");
      },"button primary"));
      if (selection.every(n => n.comparable || ["厂商","软件"].includes(n.kind))) {
        const params = new URLSearchParams({view:"compare"});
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
    }
    for (const p of data.pages || []) {
      if (p.count <= 12) continue;
      const move = delta => {
        remember();
        state.pages[p.key] = p.start/12 + delta;
        load("fit");
      };
      const prev = button("‹",()=>move(-1)), next = button("›",()=>move(1));
      prev.disabled = !p.start;
      next.disabled = p.start+12 >= p.count;
      prev.setAttribute("aria-label",p.name+"上一页");
      next.setAttribute("aria-label",p.name+"下一页");
      actions.append(prev,element("small",p.name+" "+(p.start+1)+"–"+Math.min(p.count,p.start+12)+"/"+p.count),next);
    }
    const total = data.edges.reduce((sum,e) => sum + e.relations,0);
    const facts = data.edges.reduce((sum,e) => sum + e.facts.length,0);
    const count = [...counts.values()].reduce((sum,n) => sum + n,0);
    $("#atlas-status").textContent = count + " 个对象 · " + total + " 条关系 · " + facts + " 条事实" +
      (state.hidden.length ? " · 隐藏 " + state.hidden.length + " 个图层" : "");
  }

  async function load(mode="keep", restore=null) {
    const ticket = ++requestId;
    app.setAttribute("aria-busy","true");
    $("#map-notice").hidden = true;
    const {view,center,selected,level,kinds,branches,hidden,filter,common,category,scope} = state;
    try {
      const params = new URLSearchParams({category,scope,hops:state.hops,...filter});
      hidden.forEach(layer => params.append("hidden",layer));
      for (const [kind,open] of Object.entries(kinds)) if (open) params.append("kinds",kind);
      selected.forEach(id => params.append("id",id));
      const next = common ? await api("common?" + params) : await api("network",{
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({view,center,selected,level,kinds,branches,hidden,pages:state.pages,...filter})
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
      else if (typeof state.detail === "number" && state.tab === 1) updateGroups();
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
    if (state.view === "software" && !state.center && !state.common) {
      state.kinds = {};
      state.pages = {};
    }
    state.kinds[kind] = value;
    state.locating = kind;
    load("fit");
  }
  function changeBranch(id,group,open) {
    remember();
    state.reading = false;
    reading();
    const local = !state.center || state.common || !data.nodes.some(n => n.id === id);
    if (local) {
      state.center = id;
      state.branches = {};
    }
    const entries = group === "*" ? {} : state.branches[id] || {};
    state.branches[id] = {...entries,[group]:open};
    state.common = false;
    if (state.detail === "common") closePanel();
    load(local ? "new" : "fit");
  }
  function toggle(n) {
    if (n.related_facts) return evidence(n.related_facts);
    if (n.count && !n.owner) changeKind(n.expand_key || n.kind,true);
    else changeBranch(n.owner || n.id,n.count ? n.branch : "*",!opened(n));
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
    state = {...initial(),view:state.view};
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
    state.branches = {};
    state.view = view;
    state.pages = {};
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
    clickTimer = setTimeout(() => inspect(n.id),210);
  }
  function inspect(id) {
    remember();
    state.detail = id;
    state.tab = 0;
    syncPanel();
    graph.draw(data,state);
    controls();
  }
  function multi(id) {
    if (!state.selected.includes(id) && state.selected.length >= 3) return notice("一次最多选择三个对象。");
    remember();
    state.selected = state.selected.includes(id) ? state.selected.filter(i => i !== id) : [...state.selected,id];
    if (state.common) {
      state.common = state.selected.length>=2;
      if (!state.common) closePanel();
      load("new");
    } else {
      controls();
      graph.highlight();
    }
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
    state.reading = false;
    syncPanel();
  }
  function reading() {
    panel.classList.toggle("reading",state.reading);
    $("#panel-expand").setAttribute("aria-expanded",state.reading);
    $("#panel-expand").textContent = state.reading ? "收起阅读" : "展开阅读";
  }
  function syncPanel(saved) {
    const ticket = ++panelId;
    panel.hidden = !state.detail;
    reading();
    $("#panel-back").hidden = previousDetail() === -1;
    if (panel.hidden) return;
    if (app.clientWidth <= 1050) directory.hidden = true;
    header("读取中…","");
    if (state.detail === "common") return;
    async function restore() {
      if (!saved || ticket !== panelId) return;
      const expanded = all("#panel-content details").filter(d => d.reopen && saved.expanded.includes(d.dataset.fact));
      await Promise.all(expanded.map(d => d.reopen()));
      if (ticket === panelId) panel.scrollTop = saved.scroll;
    }
    if (Array.isArray(state.detail)) return renderEvidence(state.detail,ticket).then(restore).catch(notice);
    const id = state.detail;
    api("branch?center=" + id).then(profile => {
      if (ticket !== panelId) return;
      objects.set(id,{...objects.get(id),...profile});
      renderProfile(profile);
      controls();
      return restore();
    }).catch(notice);
  }

  const dateText = value => new Date(value).toLocaleString("zh-CN");
  function qualifiers(d) {
    return [["职责", d.role],["数量",d.quantity],["接口",d.interface],["验证等级",d.level],["日期",d.date],
      ...Object.entries(d.conditions || {})].filter(([,v]) => v);
  }
  function peerLink(n) {
    const title = [n.name,n.kind,n.software_name || n.variant,n.brand,"#" + n.id].filter(Boolean).join(" · ");
    const el = button(title,() => inspect(n.id),"text-action");
    el.title = [n.kind,n.brand,n.software_name || n.variant,"#" + n.id].filter(Boolean).join(" · ");
    return el;
  }
  function parameter(table, name, value, fact, extra) {
    const row = table.insertRow();
    const label = element("th",name);
    label.scope = "row";
    row.append(label);
    const cell = row.insertCell();
    cell.append(value);
    if (extra) for (const [k,v] of qualifiers(extra)) cell.append(element("small",k+" · "+v));
    if (extra?.sources) cell.append(element("small",extra.sources+" 份原文"));
    if (fact) cell.append(proof(fact, null, extra?.facts));
    for (const attribute of extra?.attributes || []) {
      cell.append(element("small",attribute.field+" · "+attribute.value),proof(attribute.facts[0],null,attribute.facts));
    }
  }
  function proof(id, entry, ids=[id]) {
    const box = element("details","","proof");
    box.dataset.fact = id;
    box.append(element("summary","查看依据"));
    let loading;
    const fill = async () => {
      const seen = new Set();
      for (const fid of ids) {
      const f = entry || await api("facts/"+fid);
      for (const r of f.references) {
        const key = [r.version_id,r.chunk_id,r.excerpt].join("|");
        if (seen.has(key)) continue;
        seen.add(key);
        const body = element("div","","reference");
        body.append(link(r.title || "文档 #"+r.document_id+"（版本 #"+r.version_id+"）","/documents/"+r.document_id+"?version="+r.version_id+"#chunk-"+r.chunk_id),
          element("small",["版本 "+r.version_id,"片段 "+r.chunk_id,r.current ? "当前版本" : "历史版本"].join(" · ")),
          element("small",[r.grade,r.verdict,r.verification].join(" · ")),element("blockquote",r.excerpt));
        if (r.reason) body.append(element("span",r.reason));
        box.append(body);
      }
      box.append(element("strong","修订记录"));
      for (const h of f.history) box.append(element("small",dateText(h.created_at)+" · "+h.action));
      box.append(link("完整事实与修订记录 #"+fid,"/map/fact/"+fid));
      }
    };
    box.reopen = () => {
      box.open = true;
      return loading ??= fill();
    };
    box.ontoggle = () => { if (box.open) box.reopen().catch(notice); };
    return box;
  }
  function catalogGroups(n) {
    if (!n.directory?.length) return;
    const vendor = n.kind === "厂商";
    const section = element("section","","atlas-catalog");
    const search = element("input");
    search.type = "search";
    search.placeholder = "筛选品牌、形态、型号或料号";
    const list = element("div");
    const supply = element("input");
    supply.type = "checkbox";
    supply.checked = vendor;
    section.append(element("h3",vendor ? "供应产品与品牌目录" : "同型号档案与订购料号"));
    if (vendor) {
      const label = element("label");
      label.append(supply," 仅显示已确认供应的产品");
      section.append(label);
    }
    section.append(search,list);
    function render() {
      list.replaceChildren();
      const term = search.value.toLowerCase().trim();
      for (const group of n.directory) {
        const entries = group.filter(e => (!supply.checked || e.supply) &&
          [e.name,e.brand,e.kind,e.variant,e.capacity,"#"+e.id].join(" ").toLowerCase().includes(term));
        if (!entries.length) continue;
        const first = entries[0];
        const box = element("details","","model-group");
        box.open = !vendor || Boolean(term);
        box.append(element("summary",[first.name,first.kind,first.brand,entries.length+" 份档案"].filter(Boolean).join(" · ")));
        for (const e of entries) {
          const row = element("div","","catalog-entry");
          row.append(button([e.name,e.variant,e.capacity,"#"+e.id].filter(Boolean).join(" · "),()=>inspect(e.id),"text-action"));
          if (vendor) row.append(element("small",e.supply ? "有供货依据" : "仅按品牌收录"));
          for (const r of e.related) {
            row.append(button([r.outgoing ? r.predicate : "上级档案",r.name,r.variant,"#"+r.id].filter(Boolean).join(" · "),
              ()=>inspect(r.id),"text-action"),button(r.basis+" · 核对依据",()=>evidence(r.facts),"relation-link"));
          }
          box.append(row);
        }
        list.append(box);
      }
      if (!list.children.length) list.append(element("small","当前范围没有匹配档案。"));
    }
    search.oninput = supply.onchange = render;
    render();
    content.append(section);
  }
  function overview(n) {
    catalogGroups(n);
    const table = element("table","","parameters overview");
    parameter(table, n.comparable ? "产品类型" : "类别",n.kind);
    if (n.alias_names.length) parameter(table,"别名",n.alias_names.join("、"));
    if (n.brand) parameter(table,"品牌",n.brand);
    if (n.software_name) parameter(table,"所属软件",n.software_name);
    else if (n.variant) parameter(table,"变体或版本",n.variant);
    if (n.classification) parameter(table,"分类",n.classification.join(" · "));
    const grouped = Map.groupBy(n.overview,e => e.label);
    for (const [name,items] of grouped) {
      const values = element("div","","peer-list");
      for (const e of items) {
        const row = element("div");
        row.append(peerLink(e.peer),button((e.conflict ? "冲突 · " : "")+e.sources+" 个来源 · "+e.facts.length+" 条依据",()=>evidence(e.facts),"text-action"));
        if (e.review) row.append(element("small",e.review));
        for (const chip of e.chips || []) {
          const part = element("small","搭载 · ");
          part.append(peerLink(chip));
          row.append(part);
        }
        for (const [key,value] of qualifiers(e.details)) {
          if (value !== e.peer.name) row.append(element("small",key+" · "+value));
        }
        values.append(row);
      }
      if (items.length > 5 || (state.view==="vendor" && (name==="开发示例" || items.every(e=>["软件","模型","软件版本"].includes(e.peer.kind))))) {
        const box = element("details");
        box.append(element("summary","查看 "+items.length+" 项"),values);
        parameter(table,name,box);
      } else parameter(table,name,values);
    }
    content.append(table);
    const specs = n.specifications.flatMap(s => s.rows.filter(r => r.field));
    for (const s of n.key_specs) parameter(table,s.field,s.value,null,s);
    if (specs.length) content.append(button("查看全部 "+specs.length+" 项规格与适配条件",() => {
      state.tab = 2;
      renderProfile(n);
    },"text-action"));
    if (n.summary) content.append(element("p",n.summary));
    if (!n.facts.length) content.append("暂无已确认的资料。");
    if (n.alternatives.length) {
      content.append(element("h3","同平台可选组件"));
      const alternatives = Map.groupBy(n.alternatives,a => a.id);
      for (const [id,items] of alternatives) content.append(button(items[0].name + " · " +
        items.map(a => a.platform).join("、"),() => multi(id),"text-action"));
      content.append(element("small","共同兼容平台无法证明可以直接替换。"));
    }
  }
  function updateGroups() {
    for (const el of all("#panel-content [data-group]")) {
      const id = state.detail, name = el.dataset.group;
      const setting = state.branches[id] || {};
      const open = !state.common && (id === state.center ? data.groups?.find(g => g.name === name)?.opened :
        setting[name] ?? setting["*"]);
      el.textContent = open ? "在画布收起" : "在画布展开";
      el.onclick = () => changeBranch(id,name,!open);
    }
  }
  function relations(n) {
    if (!n.groups.length) content.append("暂无已确认的上下游关系。");
    for (const group of n.groups) {
      const head = element("div","","panel-head");
      const toggle = element("button","","text-action");
      toggle.dataset.group = group.name;
      head.append(element("h3",group.name+" · "+group.count),toggle);
      content.append(head);
      for (const member of group.members) {
        const row = element("section","","panel-row");
        row.append(peerLink(member));
        for (const r of member.relations) {
          const from = r.outgoing ? n : member, to = r.outgoing ? member : n;
          const text = [from.name,r.predicate,to.name].join(" → ");
          row.append(button(text+" · "+r.sources+" 个来源"+(r.conflict ? " · 冲突":""),() => evidence(r.facts),"relation-link"));
          if (r.review) row.append(element("small",r.review));
          for (const [k,v] of qualifiers(r.details)) row.append(element("small",k+" · "+v));
        }
        content.append(row);
      }
    }
    updateGroups();
  }
  function parameters(n) {
    if (!n.specifications.length) content.append("暂无已确认的规格、版本或适配条件。");
    for (const section of n.specifications) {
      const table = element("table","","parameters");
      table.append(element("caption",section.name));
      for (const r of section.rows) {
        if (r.peer) parameter(table,r.label,peerLink(r.peer),r.fact,r.details);
        else parameter(table,r.field,r.value,r.fact,r);
      }
      content.append(table);
    }
  }
  function timeline(n) {
    if (n.events.length) content.append(element("h3","相关动态"));
    for (const e of n.events) content.append(link(e.title,"/events/"+e.id));
    content.append(element("h3","证据与修订 · "+n.facts.length));
    for (const f of [...n.facts].sort((a,b) => (n.priority && b.conflict-a.conflict) || b.updated_at.localeCompare(a.updated_at))) {
      const row = element("section","","panel-row");
      const title = f.predicate === "规格" ? f.details.field+" · "+f.details.value : [f.source,f.predicate,f.target].join(" → ");
      row.append(element("strong",(f.conflict ? "冲突 · ":"")+title),element("small","更新于 "+dateText(f.updated_at)+" · 修订 "+f.revision),proof(f.id,null,f.facts));
      content.append(row);
    }
  }
  function renderProfile(n) {
    if (!n?.facts) return;
    header(n.name,[n.kind,n.brand,n.software_name || n.variant,"#" + n.id].filter(Boolean).join(" · "),n.layer);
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
    actions.append(follow);
    if (n.groups.length) actions.append(button("聚焦",() => focus(n.id,n.layer==="软件与模型" ? "software" : state.view)));
    if (n.groups.length || n.comparable) actions.append(button("加入对比",event => {
        if (!state.selected.includes(n.id)) multi(n.id);
        else {
          event.stopPropagation();
          picking = true;
          query.value = "";
          query.focus();
        }
      }));
    actions.append(link("定向研究","/questions?target_kind=entity&target_id="+n.id,"button"),
      link("完整档案","/map/entity/"+n.id,"button"));
    const navigation = element("nav","","panel-tabs");
    for (const [index,label] of tabs.entries()) {
      const tab = button(label,() => { state.tab = index; renderProfile(n); },"");
      tab.setAttribute("aria-pressed",index === state.tab);
      navigation.append(tab);
    }
    content.append(actions,navigation);
    if (state.tab < 2) return [overview,relations][state.tab](n);
    const filter = element("input");
    filter.placeholder = "筛选料号、字段、出处或版本";
    filter.type = "search";
    const priority = element("label"), check = element("input");
    check.type = "checkbox";
    priority.append(check," 冲突优先");
    content.append(filter,priority);
    const render = () => {
      while (priority.nextSibling) priority.nextSibling.remove();
      const facts = n.facts.filter(f=>JSON.stringify(f).toLowerCase().includes(filter.value.trim().toLowerCase()));
      const byId = new Map(facts.map(f=>[f.id,f]));
      const specifications = n.specifications.map(s=>({...s,rows:s.rows.filter(r=>byId.has(r.fact)).map(r=>
        byId.get(r.fact).conflict ? {...r,field:"冲突 · "+(r.field || r.label)} : r)})).filter(s=>s.rows.length);
      if (check.checked) {
        for (const s of specifications) s.rows.sort((a,b)=>byId.get(b.fact).conflict-byId.get(a.fact).conflict);
        specifications.sort((a,b)=>byId.get(b.rows[0].fact).conflict-byId.get(a.rows[0].fact).conflict);
      }
      (state.tab===2 ? parameters : timeline)({...n,facts,specifications,priority:check.checked});
    };
    filter.oninput = check.onchange = render;
    render();
  }
  function evidence(ids) {
    remember();
    state.detail = ids;
    syncPanel();
  }
  async function renderEvidence(ids,ticket,offset=0) {
    const entries = await Promise.all(ids.slice(offset,offset+12).map(id => api("facts/"+id)));
    if (ticket !== panelId) return;
    header(ids.length === 1 ? entries[0].predicate : "关系清单","关系详情 · " + ids.length + " 条事实");
    if (ids.length > 12) {
      const move = delta => renderEvidence(ids,++panelId,offset+delta).catch(notice);
      const prev = button("上一页",()=>move(-12)), next = button("下一页",()=>move(12));
      prev.disabled = !offset;
      next.disabled = offset+12 >= ids.length;
      const pager = element("nav","","actions");
      pager.append(prev,element("span",(offset+1)+"–"+(offset+entries.length)+" / "+ids.length),next);
      content.append(pager);
    }
    for (const f of entries) {
      const row = element("section","","panel-row");
      const table = element("table","","parameters");
      parameter(table,f.source_kind,peerLink({id:f.subject,name:f.source,kind:f.source_kind,brand:f.source_brand,variant:f.source_variant}));
      parameter(table,"关系类型",f.predicate);
      parameter(table,f.target_kind,peerLink({id:f.object,name:f.target,kind:f.target_kind,brand:f.target_brand,variant:f.target_variant}));
      if (f.details.field) parameter(table,f.details.field,f.details.value);
      for (const [name,value] of qualifiers(f.details)) parameter(table,name,String(value));
      for (const r of f.requirements || []) parameter(table,f.target+" · "+r.details.field,r.details.value,r.id,r.details);
      row.append(table,element("small","更新于 "+dateText(f.updated_at)),proof(f.id,f));
      content.append(row);
    }
  }
  function commonPanel() {
    header("共同关系与差异",state.selected.map(i => objects.get(i)?.name).join(" · "));
    const matches = data.matches;
    content.append(button(state.hops===2 ? "切换为直接关系" : "包含两跳证据路径",()=>{
      remember();
      state.hops = state.hops===2 ? 1 : 2;
      state.category="";
      load("new");
    }),element("small","共同平台和 OEM 不代表终端客户。独有仅指已收录依据，不能推断排他合作。"));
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
      row.append(button(item.name+" · "+item.scope,() => inspect(item.id),"text-action"),
        element("small",item.category+" · "+item.owners.map(id => objects.get(id)?.name || "#"+id).join("、")),
        button("查看依据",() => evidence(item.facts),"text-action"));
      for (const path of item.paths || []) {
        const steps = element("details");
        steps.append(element("summary",path.role+" · 经 #"+path.via));
        for (const step of path.steps) steps.append(link(step.label,"/map/fact/"+step.id));
        row.append(steps);
      }
      content.append(row);
    }
  }

  async function search(offset=0) {
    const ticket = ++searchId;
    const params = new URLSearchParams({q:query.value,limit:50,offset});
    const list = await api("search?"+params);
    if (ticket !== searchId) return;
    results.replaceChildren();
    if (!list.items.length) results.append("没有匹配的档案。");
    if (state.selected.length) results.append(element("small",picking ? "选择对象加入对比篮" : "按住 Shift 选择结果可加入对比"));
    for (const n of list.items) {
      if (picking && (state.selected.includes(n.id) || !n.degree)) continue;
      const item = n.degree ? button(n.name,event => {
        const add = event.shiftKey || picking;
        hideMenus();
        if (add) {
          objects.set(n.id,{...objects.get(n.id),...n});
          multi(n.id);
        }
        else if (["软件","软件版本","模型"].includes(n.kind)) focus(n.id,"software");
        else if (n.canvas_degree) focus(n.id,state.view==="software" ? "vendor" : state.view);
        else inspect(n.id);
      },"") : link(n.name,"/map/entity/"+n.id);
      item.append(element("small",[n.kind,n.brand,n.software_name || n.variant,"#"+n.id,n.degree ? n.degree+" 条事实" : "待补充"].filter(Boolean).join(" · ")));
      objects.set(n.id,{...objects.get(n.id),...n});
      results.append(item);
      if (n.degree && !state.selected.includes(n.id) && !picking) results.append(button("＋ 加入对比篮 · #"+n.id,()=>{
        multi(n.id); hideMenus();
      },"text-action"));
    }
    if (picking && !results.querySelector("button")) results.append("没有其他匹配的对象。");
    if (offset) results.append(button("上一页",()=>search(offset-50).catch(notice)));
    if (list.remaining) results.append(button("下一页 · 还有 "+list.remaining+" 项",()=>search(offset+50).catch(notice)));
    results.scrollTop = 0;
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
  $("#panel-back").onclick = () => {
    const index = previousDetail();
    if (index < 0) return;
    history.length = index + 1;
    back();
  };
  $("#panel-expand").onclick = () => { state.reading = !state.reading; reading(); };
  $("#zoom-in").onclick = () => graph.scale(1.35);
  $("#zoom-out").onclick = () => graph.scale(1/1.35);
  $("#atlas-fit").onclick = () => {
    remember();
    graph.fit();
  };
  for (const el of all("#directory a[data-id]")) el.onclick = event => {
    event.preventDefault();
    if (Number(el.dataset.links)) focus(Number(el.dataset.id),"vendor");
    else inspect(Number(el.dataset.id));
  };
  for (const el of all("#directory input[type=checkbox]")) el.onchange = () => {
    remember();
    state.hidden = all("#directory input[type=checkbox]:not(:checked)").map(input => input.value);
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
    if (state.view==="software" || el.dataset.view==="software") state.kinds = {};
    state.view = el.dataset.view;
    state.pages = {};
    state.branches = {};
    if ((state.view === "software" && objects.get(state.center)?.layer !== "软件与模型") ||
        (state.view === "vendor" && objects.get(state.center)?.layer === "软件与模型")) {
      state.center = null;
      closePanel();
    }
    if (state.common) { state.common = false; closePanel(); }
    load(state.center ? "keep" : "fit");
  };
  let facetTicket = 0, facetTimer, facetOffset = 0;
  async function loadFacets(offset=0) {
    const ticket = ++facetTicket;
    const params = new URLSearchParams({q:$("#facet-query").value,offset});
    const list = await api("facets?"+params);
    if (ticket!==facetTicket) return;
    const select = filters.elements.facet;
    const previous = select.value;
    if (!offset) select.replaceChildren(new Option("全部",""));
    for (const option of list.items) select.add(new Option(option.label,option.value));
    if (previous && ![...select.options].some(o=>o.value===previous)) select.add(new Option(previous,previous));
    select.value = previous;
    facetOffset = offset+list.items.length;
    $("#more-facets").hidden = !list.remaining;
  }
  $("#filters").ontoggle = () => { if ($("#filters").open) loadFacets().catch(notice); };
  $("#facet-query").oninput = () => {
    clearTimeout(facetTimer);
    facetTimer = setTimeout(()=>loadFacets().catch(notice),180);
  };
  $("#more-facets").onclick = () => loadFacets(facetOffset).catch(notice);
  filters.onsubmit = event => {
    event.preventDefault();
    remember();
    state.pages = {};
    if (state.view==="software") state.kinds = {};
    state.filter = Object.fromEntries(new FormData(filters));
    hideMenus();
    load("fit");
  };
  filters.onreset = event => {
    event.preventDefault();
    remember();
    state.filter = {};
    if (state.view==="software") state.kinds = {};
    state.pages = {};
    $("#facet-query").value = "";
    hideMenus();
    load("fit");
  };
  directory.hidden = app.clientWidth <= 1050;
  $("#category-query").oninput = directoryEntries;
  for (const id of state.selected) api("branch?center="+id).then(n=>{ objects.set(id,n); controls(); }).catch(notice);
  if (state.center || state.common) {
    state.detail = state.common ? "common" : state.center;
    syncPanel();
  }
  if (query.value) search().catch(notice);
  load("new");
})();
