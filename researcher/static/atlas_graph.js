/* global d3, dagre */
// 同一节点的连线按对端的纵坐标分配连接点。跨列时从节点之间的空隙通过。
class AtlasRoutes {
  constructor(nodes, edges, stride, headings) {
    this.stride = stride;
    this.obstacles = [...nodes.values(), ...headings];
    this.horizontal = [];
    this.vertical = new Map();
    const sides = new Map();
    const port = (node, other, side) => {
      const key = node.id + ":" + side;
      if (!sides.has(key)) sides.set(key, []);
      const point = {x:node.x + side*node.w/2, node, other, side};
      sides.get(key).push(point);
      return point;
    };
    const paths = edges.map(edge => {
      const a = nodes.get(edge.source), b = nodes.get(edge.target);
      const direction = Math.sign(b.x - a.x);
      const sameSide = a.layer === "产业组织" || a.layer === "芯片与计算" ? -1 : 1;
      return {edge, a:port(a,b,direction || sameSide), b:port(b,a,-direction || sameSide)};
    });
    for (const group of sides.values()) {
      group.sort((a,b) => a.other.y - b.other.y || a.other.x - b.other.x);
      const spacing = Math.min(14, (group[0].node.h-30) / Math.max(1,group.length-1));
      group.forEach((p,i) => { p.y = p.node.y + (i - (group.length-1)/2)*spacing; });
    }
    for (const {edge,a,b} of paths) edge.path = this.route(a,b);
  }

  // 相互覆盖的纵向线段分配到不同位置，短线段可以复用空闲位置。
  gutter(point, endY) {
    const middle = point.node.x + point.side * this.stride/2;
    if (!this.vertical.has(middle)) this.vertical.set(middle, []);
    const tracks = this.vertical.get(middle);
    const top = Math.min(point.y,endY), bottom = Math.max(point.y,endY);
    const busy = tracks.filter(t => t.top < bottom+8 && t.bottom > top-8);
    const slots = [0,-1,1,-2,2,-3,3,-4,4];
    const slot = d3.least(slots, s => busy.filter(t => t.slot === s).length);
    tracks.push({top,bottom,slot});
    return middle + slot*10;
  }

  crossing(x,middle) {
    const blocks = this.obstacles.filter(n => n.x === x);
    const used = this.horizontal.filter(row => row.x === x);
    for (let i=0; ; i++) {
      const y = middle + (i%2 ? -1 : 1)*Math.ceil(i/2)*12;
      if (blocks.some(n => Math.abs(n.y-y) < n.h/2+20) || used.some(row => Math.abs(row.y-y)<11)) continue;
      this.horizontal.push({x,y});
      return y;
    }
  }

  route(a,b) {
    const span = Math.abs(a.node.x-b.node.x);
    const path = d3.path();
    path.moveTo(a.x,a.y);
    if (span === this.stride && Math.abs(a.y-b.y) < 210) {
      const mid = (a.node.x+b.node.x)/2;
      path.bezierCurveTo(mid,a.y,mid,b.y,b.x,b.y);
    } else {
      const bends = [];
      // 各列的节点可能相互交错，逐列寻找靠近两端连线的空位。
      const steps = span / this.stride;
      let previous = a;
      for (let i=1; i<steps; i++) {
        const x = a.node.x + a.side*this.stride*i;
        const y = this.crossing(x,a.y+(b.y-a.y)*i/steps);
        if (previous.y !== y) {
          const track = this.gutter(previous,y);
          bends.push([track,previous.y],[track,y]);
        }
        previous = {node:{x},side:a.side,y};
      }
      if (previous.y !== b.y || !span) {
        const track = this.gutter(previous,b.y);
        bends.push([track,previous.y],[track,b.y]);
      }
      const points = [[a.x,a.y],...bends,[b.x,b.y]];
      for (let i=1; i<points.length-1; i++) {
        const [x,y] = points[i], next = points[i+1];
        const length = p => Math.hypot(p[0]-x,p[1]-y);
        path.arcTo(x,y,...next,Math.min(16,length(points[i-1])/2,length(next)/2));
      }
      path.lineTo(b.x,b.y);
    }
    return path.toString();
  }
}

class AtlasGraph {
  constructor(actions) {
    this.actions = actions;
    this.svg = d3.select("#atlas-canvas");
    this.world = d3.select("#world");
    this.mini = d3.select("#minimap");
    this.metrics = document.createElement("canvas").getContext("2d");
    this.font = getComputedStyle(this.svg.node()).fontFamily;
    this.tip = d3.select(".atlas-plot").append("div").attr("class","atlas-tip")
      .attr("role","tooltip").property("hidden",true);
    this.zoom = d3.zoom().scaleExtent([0.06, 4]).clickDistance(4)
      .on("start", event => {
        if (event.sourceEvent) {
          this.anchorId = event.sourceEvent.target.closest(".vertex")?.dataset.id;
          this.actions.beforeMove();
        }
      })
      .on("zoom", event => this.move(event.transform))
      .on("end", event => {
        if (event.sourceEvent) this.actions.afterMove();
      });
    this.svg.call(this.zoom).on("dblclick.zoom", null);
    this.mini.on("click", event => {
      this.actions.beforeMove();
      this.svg.call(this.zoom.translateTo, ...d3.pointer(event, this.mini.node()));
      this.actions.afterMove();
    });
    this.positions = {};
    this.transform = d3.zoomIdentity;
    this.size = this.measure();
    new ResizeObserver(() => {
      const size = this.measure();
      const {x, y, k} = this.transform;
      if (this.autoFit) this.fit();
      else this.setTransform({x: x + (size.w - this.size.w) / 2, y: y + (size.h - this.size.h) / 2, k});
      this.size = size;
    }).observe(this.svg.node());
  }

  measure() {
    const {clientWidth: w, clientHeight: h} = this.svg.node();
    return {w, h};
  }

  snapshot() {
    const {x, y, k} = this.transform;
    return {x, y, k, positions: structuredClone(this.positions), autoFit: this.autoFit};
  }

  setTransform({x, y, k}) {
    this.svg.call(this.zoom.transform, d3.zoomIdentity.translate(x, y).scale(k));
  }

  move(transform) {
    this.transform = transform;
    this.tip.property("hidden",true);
    this.world.attr("transform", transform);
    const compact = transform.k < .7;
    if (compact !== this.compact) {
      this.compact = compact;
      this.world.classed("compact",compact);
      this.world.selectAll(".vertex .name")
        .attr("y",n => compact ? 8 : 30-n.h/2)
        .attr("font-size",n => compact ? n.compactSize : n.nameSize);
    }
    d3.select("#atlas-scale").text(Math.round(transform.k * 100) + "%");
    const {w, h} = this.measure();
    this.mini.select(".view-box").attr("x", transform.invertX(0)).attr("y", transform.invertY(0))
      .attr("width", w / transform.k).attr("height", h / transform.k);
  }

  fit() {
    if (!this.bounds) return;
    this.autoFit = true;
    const {w, h} = this.measure();
    const {left, top, width, height} = this.bounds;
    const space = Math.min(h/3, this.mini.node().getBoundingClientRect().height + 24);
    const k = Math.max(0.06, Math.min(1.14, (w - 24) / width, (h - space) / height));
    this.setTransform({x: w / 2 - (left + width / 2) * k, y: (h - space) / 2 - (top + height / 2) * k, k});
    this.state.baseline = k / (1.35 ** this.state.level);
  }

  scale(factor) {
    this.anchorId = null;
    this.actions.beforeMove();
    this.svg.call(this.zoom.scaleBy, factor);
    this.actions.afterMove();
  }

  width(text, size, weight=400) {
    this.metrics.font = weight + " " + size + "px " + this.font;
    return Math.ceil(this.metrics.measureText(text).width);
  }

  sizeNode(n, overview, more) {
    const spec = n.specs?.[0];
    n.title = n.name + (n.count ? " · " + n.count : "");
    n.meta = n.count ? (n.owner ? "展开关联" : "展开分类") :
      [n.kind,n.variant || n.brand].filter(Boolean).join(" · ");
    n.extra = "";
    if (more && !n.count) {
      n.extra = spec ? [spec.field+" "+spec.value,spec.grades.join("/")].join(" · ") :
        [n.brand,n.variant,n.degree + " 条关联"].filter(Boolean).join(" · ");
    }
    n.fontSize = overview ? 21 : 17;
    n.w = Math.min(overview ? 224 : 280, Math.max(overview ? 178 : 198,
      this.width(n.title,n.fontSize,600)+60, this.width(n.meta,14)+82, this.width(n.extra,14)+30));
    n.h = n.extra ? 108 : 78;
  }

  // 只交换新出现的节点，缩短同一产业链各对象间的连线。
  orderNewNodes(data, columns, active) {
    const nodes = new Map(data.nodes.map(n => [n.id,n]));
    const neighbors = new Map(data.nodes.map(n => [n,[]]));
    for (const e of data.edges) {
      const a = nodes.get(e.source), b = nodes.get(e.target);
      if (a.y === undefined || b.y === undefined) continue;
      neighbors.get(a).push(b);
      neighbors.get(b).push(a);
    }
    const cost = (node, y, partner) => d3.sum(neighbors.get(node), other =>
      other === partner ? 0 : Math.abs(other.y-y) / (1+Math.abs(other.x-node.x)/this.stride));
    for (const rank of [...active,...[...active].reverse()]) {
      const fresh = columns.get(rank).filter(n => !this.positions[n.id]);
      for (const [i,a] of fresh.entries()) {
        for (const b of fresh.slice(i+1)) {
          if (cost(a,b.y,b)+cost(b,a.y,a)+1 < cost(a,a.y,b)+cost(b,b.y,a)) {
            [a.y,b.y] = [b.y,a.y];
          }
        }
      }
    }
  }

  // Dagre 负责同层排序，产业环节决定横向位置。保留已显示对象的坐标，只给新对象寻找空位。
  layout(data, state) {
    const global = !state.center && !state.common;
    const order = ["产业组织", "芯片与计算", "模组与板卡", "系统与设备", "下游市场"];
    const graph = new dagre.graphlib.Graph().setGraph({rankdir: "LR", ranksep: 70, nodesep: 26})
      .setDefaultEdgeLabel(() => ({}));
    const columns = new Map();
    const more = state.level === 3;
    const compatibility = data.edges.some(edge => edge.predicate === "兼容设备");
    const overview = global && state.level === 0 && data.nodes.length <= 22;
    const splitBoards = compatibility && (!global || state.level >= 2 ||
      data.nodes.filter(n => n.layer === "模组与板卡").length > 6);
    for (const n of data.nodes) {
      let rank = order.indexOf(n.layer)*2;
      if (splitBoards && ["加速卡","加速模组","扩展板"].includes(n.kind)) rank++;
      if (!global) {
        if (n.kind === "采用案例") rank--;
        if (n.kind === "计算架构") rank--;
      }
      delete n.y;
      if (!columns.has(rank)) columns.set(rank, []);
      columns.get(rank).push(n);
      this.sizeNode(n,overview,more);
      graph.setNode(String(n.id), {width: n.w, height: n.h});
    }
    for (const e of data.edges) graph.setEdge(String(e.source), String(e.target));
    if (data.nodes.length) dagre.layout(graph);
    const lanes = [];
    const active = [...columns.keys()].filter(i => i >= 0).sort((a, b) => a - b);
    if (state.view === "market") active.reverse();
    const focusIndex = active.findIndex(rank => columns.get(rank).some(n => n.id === state.center));
    const origin = global ? (active.length-1)/2 : Math.max(0,focusIndex);
    let bottom = 0;
    const stride = this.stride = overview ? 338 : 406;
    const gap = 168;
    for (const [i, rank] of active.entries()) {
      const nodes = columns.get(rank).sort((a,b) =>
        graph.node(String(a.id)).y - graph.node(String(b.id)).y);
      const occupied = [];
      const x = (i - origin) * stride;
      let heading = global ? nodes[0].layer : [...new Set(nodes.map(n => n.kind))].join(" / ");
      if (global && splitBoards && rank === 4) heading = "主板与核心板";
      if (global && splitBoards && rank === 5) heading = "加速与扩展";
      const previous = n => this.positions[n.id] || this.positions["kind-" + n.kind];
      for (const n of nodes) {
        const pos = this.positions[n.id];
        if (pos && !pos.software && occupied.every(y => Math.abs(y-pos.y) >= gap-1)) {
          n.y = pos.y;
          occupied.push(n.y);
        }
      }
      for (const [j, n] of nodes.entries()) {
        n.x = x;
        if (n.y === undefined) {
          const saved = previous(n);
          const preferred = saved ? saved.y : (j - (nodes.length - 1) / 2) * gap;
          let y = preferred;
          for (let step = 1; occupied.some(value => Math.abs(y - value) < gap - 1); step++) {
            y = preferred + (step % 2 ? 1 : -1) * Math.ceil(step / 2) * gap;
          }
          n.y = y;
          occupied.push(y);
        }
        bottom = Math.max(bottom, n.y + n.h / 2);
      }
      lanes.push({x, name: heading, layer: nodes[0].layer});
    }
    this.orderNewNodes(data,columns,active);
    const software = columns.get(-2) || [];
    const span = Math.max(1, active.length);
    for (const [j,n] of software.entries()) {
      const start = Math.floor(j / span) * span;
      n.x = (Math.floor((span - Math.min(software.length - start, span)) / 2) + j - start - origin) * stride;
      n.y = bottom + 176 + Math.floor(j / span) * gap;
    }
    const top = d3.min(data.nodes, n => n.y - n.h / 2) ?? 0;
    for (const lane of lanes) lane.y = top - 40;
    if (software.length) lanes.push({name: "软件与模型", layer: "软件与模型", x: software[0].x, y: bottom + 78});
    this.positions = Object.fromEntries(data.nodes.map(n => [n.id, {x:n.x, y:n.y, software:n.layer === "软件与模型"}]));
    const labels = d3.select("#lanes").selectAll("g").data(lanes).join("g")
      .attr("transform", d => "translate(" + d.x + " " + d.y + ")").attr("data-layer", d => d.layer);
    labels.selectAll("text").data(d => [d]).join("text").attr("text-anchor","middle")
      .text(d => d.name.length > 16 ? d.layer : d.name);
    labels.selectAll("line").data(d => [d]).join("line").attr("x1",-90).attr("x2",90).attr("y1",10).attr("y2",10);
    this.headings = lanes.map(lane => ({x:lane.x,y:lane.y-4,w:210,h:34}));
  }

  // 先排数量和接口，再排关系名称。标签与卡片、标题或已排标签相交时沿线换位置。
  captions(groups,lines) {
    const occupied = [...this.data.nodes,...this.headings];
    const overview = this.state.level === 0 && !this.state.center;
    const size = overview ? 17 : 14;
    const candidates = groups.nodes().map((el,i) => {
      const g = d3.select(el), edge = g.datum();
      const info = edge.details, count = edge.facts.length;
      const params = [info.role,info.interface,info.quantity && "× " + info.quantity,info.level,info.date]
        .filter(Boolean).join(" · ");
      const tally = count > 1 ? "× " + count : "";
      edge.description = [edge.label,params,tally,edge.grades.join(" / ")].filter(Boolean).join(" · ");
      const important = info.quantity || info.interface || info.role;
      const show = this.state.level === 3 || (important && (this.state.center || this.state.view === "deployment"));
      const caption = [edge.label,params,tally].filter(Boolean).join(" · ");
      const choices = show ? [caption,params || tally || edge.label] : [tally || edge.label];
      g.classed("summary",Boolean(important || tally));
      return {note:g,line:lines[i],choices,always:Boolean(show || tally),priority:important ? 2 : tally ? 1 : 0};
    });
    for (const {note,line,choices,always} of candidates.sort((a,b) => b.priority-a.priority)) {
      const length = line.getTotalLength();
      note.attr("display",null).classed("labeled",always);
      const text = note.select("text").attr("font-size",size);
      let placed = false;
      for (const label of new Set(choices)) {
        const w = this.width(label,size,500)+18, h = size+11;
        for (const ratio of [.5,.37,.63,.25,.75,.15,.85,.08,.92]) {
          const {x,y} = line.getPointAtLength(length*ratio);
          if (occupied.some(b => Math.abs(b.x-x)<(w+b.w)/2+7 && Math.abs(b.y-y)<(h+b.h)/2+7)) continue;
          occupied.push({x,y,w,h});
          note.attr("transform","translate("+x+" "+y+")");
          note.select("rect").attr("x",-w/2).attr("y",-h/2).attr("width",w).attr("height",h);
          text.text(label);
          placed = true;
          break;
        }
        if (placed) break;
      }
      if (!placed) {
        text.text("");
        note.attr("display","none");
      }
    }
  }

  // 提示采用屏幕坐标，缩小全景时仍能读到完整型号、版本和关系条件。
  describe(event, title, description) {
    const node = this.tip.node();
    const stage = node.parentElement.getBoundingClientRect();
    const item = event.currentTarget.getBoundingClientRect();
    const x = (event.type === "focus" ? item.x+item.width/2 : event.clientX)-stage.x;
    const y = (event.type === "focus" ? item.y+item.height/2 : event.clientY)-stage.y;
    node.hidden = false;
    node.replaceChildren();
    this.tip.append("strong").text(title);
    this.tip.append("span").text(description);
    const left = x+18+node.offsetWidth < stage.width ? x+18 : x-18-node.offsetWidth;
    const vertex = event.currentTarget.classList.contains("vertex");
    const below = vertex ? item.bottom-stage.y+10 : y+18;
    const above = vertex ? item.top-stage.y-10 : y-18;
    const top = below+node.offsetHeight < stage.height ? below : above-node.offsetHeight;
    node.style.left = Math.max(6,Math.min(stage.width-node.offsetWidth-6,left))+"px";
    node.style.top = Math.max(6,Math.min(stage.height-node.offsetHeight-6,top))+"px";
  }

  writeText(text, value, width, fontSize) {
    text.text(value).attr("font-size",fontSize);
    if (!value) return;
    const target = text.node();
    const length = target.getComputedTextLength();
    if (length <= width) return;
    const size = Math.max(13,Math.floor(fontSize*width/length));
    text.attr("font-size",size);
    if (target.getComputedTextLength() <= width) return;
    let low = 0, high = value.length;
    while (low+1 < high) {
      const mid = Math.floor((low+high)/2);
      text.text(value.slice(0,mid)+"…");
      if (target.getComputedTextLength() <= width) low = mid;
      else high = mid;
    }
    text.text(value.slice(0,low)+"…");
  }

  draw(data, state, mode, restore) {
    this.data = data;
    this.state = state;
    if (restore) this.positions = restore.positions;
    if (mode === "new") this.positions = {};
    const anchor = mode === "zoom" && this.positions[this.anchorId];
    this.layout(data,state);
    const byId = new Map(data.nodes.map(n => [n.id,n]));
    new AtlasRoutes(byId,data.edges,this.stride,this.headings);
    const matches = (data.matches || []).filter(m => m.scope === "共同" &&
      (!state.category || m.category === state.category) && (!state.scope || m.scope === state.scope));
    const shared = new Set(matches.map(m => m.id));
    const sharedFacts = new Set(matches.flatMap(m => m.facts));
    for (const edge of data.edges) edge.shared = edge.facts.some(id => sharedFacts.has(id));
    // 分别沿供应和采用方向追踪，兼容与合作不会延伸出采用路径。
    const path = new Set();
    for (const [from,to] of [["source","target"],["target","source"]]) {
      const seen = new Set(state.selected);
      const queue = [...seen];
      for (const id of queue) {
        for (const e of data.edges) {
          if (e[from] !== id || e.style !== "direct") continue;
          path.add(e);
          if (!seen.has(e[to])) {
            seen.add(e[to]);
            queue.push(e[to]);
          }
        }
      }
    }
    const edgeKey = d => d.facts.join(",");
    const lanes = d3.select("#atlas-wires").selectAll("g.connection").data(data.edges,edgeKey)
      .join(enter => {
        const g = enter.append("g").attr("tabindex",0).attr("role","button");
        g.append("path").attr("class","target");
        g.append("path").attr("class","wire");
        return g;
      })
      .attr("class", d => ["connection",d.style,d.shared && "shared"].filter(Boolean).join(" "))
      .classed("path",d => !state.common && path.has(d))
      .attr("aria-label", d => byId.get(d.source).name + " " + d.label + " " + byId.get(d.target).name)
      .on("keydown", activate);
    // 标签统一绘制在连线之上，交叉处的其他连线不会遮盖文字。
    const notes = d3.select("#atlas-labels").selectAll("g.annotation").data(data.edges,edgeKey)
      .join(enter => {
        const note = enter.append("g").attr("class","annotation").attr("aria-hidden","true");
        note.append("rect").attr("rx",7);
        note.append("text").attr("dy",".35em");
        return note;
      });
    d3.selectAll("#connections .connection, #connections .annotation")
      .attr("data-fact",d => d.facts[0])
      .on("click", (event,d) => this.actions.evidence(d.facts))
      .on("mouseenter focus", (event,d) => {
        this.highlight(null,d);
        this.describe(event,byId.get(d.source).title+" → "+byId.get(d.target).title,d.description);
      })
      .on("mouseleave blur", () => this.highlight());
    // select 让子元素继承当前关系数据，重用的连线及其点击区域必须同时更新。
    lanes.select(".target").attr("d",d => d.path);
    const lines = lanes.select(".wire").attr("d",d => d.path);
    this.captions(notes,lines.nodes());
    const graph = this;
    this.compact = undefined;
    this.world.classed("compact",false);
    const vertices = d3.select("#vertices").selectAll("g.vertex").data(data.nodes, d => d.id)
      .join(enter => {
        const g = enter.append("g").attr("class","vertex").attr("tabindex",0).attr("role","button");
        g.append("rect").attr("class","tile").attr("rx",11);
        g.append("use").attr("width",16).attr("height",16);
        for (const key of ["name","meta","extra"]) g.append("text").attr("class",key);
        const toggle = g.append("g").attr("class","toggle").attr("role","button");
        toggle.append("circle").attr("r",12);
        toggle.append("text").attr("text-anchor","middle").attr("y",6);
        return g;
      })
      .attr("transform", n => "translate(" + n.x + " " + n.y + ")")
      .attr("data-layer",n => n.layer).attr("data-id",n => n.id).attr("data-kind",n => n.kind)
      .attr("aria-label", n => [n.name,n.kind,n.brand,n.variant,n.count].filter(Boolean).join(" · "))
      .classed("selected", n => state.selected.includes(n.id) || state.center === n.id)
      .classed("shared",n => shared.has(n.id))
      .on("mouseenter focus", (event,n) => {
        this.highlight(n.id);
        const info = n.count ? n.layer : [n.kind,n.brand,n.variant,n.specs?.length && n.extra,n.degree+" 条关系"]
          .filter(Boolean).join(" · ");
        if (this.transform.k < 1 || event.currentTarget.textContent.includes("…") || n.variant)
          this.describe(event,n.title,info);
      })
      .on("mouseleave blur", () => this.highlight())
      .on("keydown",activate)
      .on("click",(event,n) => {
        if (event.detail > 1) return;
        if (n.count) this.actions.toggle(n);
        else this.actions.select(n,event.shiftKey);
      })
      .on("dblclick",(event,n) => { if (!n.count) this.actions.focus(n.id); });
    vertices.each(function(n) {
      const g = d3.select(this);
      const left = -n.w/2, top = -n.h/2;
      const opened = graph.actions.opened(n);
      g.select(".tile").attr("x",left).attr("y",top).attr("width",n.w).attr("height",n.h);
      g.select("use").attr("href","#atlas-icon-" + n.layer).attr("x",left+14).attr("y",top+44);
      graph.writeText(g.select(".name").attr("x",left+14).attr("y",top+30),n.title,n.w-58,n.fontSize);
      n.nameSize = Number(g.select(".name").attr("font-size"));
      n.compactSize = Math.max(n.nameSize,Math.min(25,Math.floor((n.w-60)*n.nameSize /
        Math.max(1,g.select(".name").node().getComputedTextLength()))));
      graph.writeText(g.select(".meta").attr("x",left+37).attr("y",top+58),n.meta,n.w-80,14);
      graph.writeText(g.select(".extra").attr("x",left+14).attr("y",top+87),n.extra,n.w-28,14);
      const visible = n.count || (!state.common && (n.degree || state.branches[n.id]));
      const toggle = g.select(".toggle").attr("transform","translate("+(n.w/2-22)+" 0)")
        .attr("display",visible ? null : "none").attr("tabindex",visible ? 0 : -1)
        .attr("aria-label",(opened ? "收起" : "展开") + n.name)
        .on("click",event => { event.stopPropagation(); graph.actions.toggle(n); })
        .on("dblclick", event => event.stopPropagation()).on("keydown",activate);
      toggle.select("text").text(opened ? "−" : "＋");
    });
    this.highlight();
    const box = this.world.node().getBBox();
    this.bounds = {left:box.x-18, top:box.y-20, width:box.width+36, height:box.height+40};
    this.mini.attr("viewBox",[box.x-30,box.y-30,box.width+60,box.height+60].join(" "));
    this.mini.selectAll("rect.dot").data(data.nodes).join("rect").attr("class","dot")
      .attr("data-layer",n => n.layer).attr("x",n => n.x-n.w/2).attr("y",n => n.y-n.h/2)
      .attr("width",n => n.w).attr("height",n => n.h).attr("rx",8);
    this.mini.selectAll(".view-box").data([0]).join("rect").attr("class","view-box").raise();
    if (restore) {
      this.autoFit = restore.autoFit;
      this.setTransform(restore);
    } else if (mode === "new" || mode === "fit" || this.autoFit && mode !== "zoom") this.fit();
    else if (anchor && this.positions[this.anchorId]) {
      const next = this.positions[this.anchorId];
      const {x,y,k} = this.transform;
      this.setTransform({x:x+(anchor.x-next.x)*k, y:y+(anchor.y-next.y)*k, k});
    } else this.move(this.transform);

    function activate(event) {
      if (!["Enter"," "].includes(event.key)) return;
      event.stopPropagation();
      event.preventDefault();
      event.currentTarget.dispatchEvent(new MouseEvent("click",{bubbles:true,shiftKey:event.shiftKey}));
    }
  }

  highlight(id, edge) {
    this.tip.property("hidden",true);
    const active = new Set(id ? [id] : edge ? [edge.source,edge.target] : []);
    const enabled = active.size > 0;
    const selected = new Set(this.state.common ? [] : this.state.selected);
    const linked = e => id ? [e.source,e.target].includes(id) : e === edge;
    d3.selectAll("#connections .connection, #connections .annotation").each(function(e) {
      const near = linked(e);
      if (near) { active.add(e.source); active.add(e.target); }
      d3.select(this).classed("dim",enabled && !near)
        .classed("near",near)
        .classed("chosen",!enabled && (selected.has(e.source) || selected.has(e.target)));
    });
    d3.selectAll("#vertices .vertex").classed("dim",n => enabled && !active.has(n.id))
      .classed("near",n => active.has(n.id));
    if (enabled) d3.selectAll("#connections .near").raise();
  }
}
