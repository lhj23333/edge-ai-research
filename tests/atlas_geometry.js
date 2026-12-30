// 从实际 SVG 读取几何信息，检查重排后连线、文字和节点是否仍然匹配。
() => {
  const world = document.querySelector("#world");
  const box = el => {
    const b = el.getBBox();
    const {e:x, f:y} = world.getCTM().inverse().multiply(el.getCTM());
    return {x:b.x+x,y:b.y+y,w:b.width,h:b.height};
  };
  const overlap = (a,b,pad=0) => a.x < b.x+b.w+pad && b.x < a.x+a.w+pad &&
    a.y < b.y+b.h+pad && b.y < a.y+a.h+pad;
  const issues = {ends:[],through:[],cards:[],text:[],labels:[],shortened:[]};
  const nodes = new Map();
  for (const g of world.querySelectorAll(".vertex")) {
    const card = box(g.querySelector(".tile"));
    const id = g.dataset.id;
    for (const [key,other] of nodes) if (overlap(card,other)) issues.cards.push([id,key]);
    nodes.set(id,card);
    const control = g.querySelector(".toggle circle");
    for (const t of g.querySelectorAll(".name,.meta,.extra")) {
      if (!t.textContent || !t.getClientRects().length) continue;
      const r = box(t);
      if (r.x < card.x || r.x+r.w > card.x+card.w || r.y < card.y || r.y+r.h > card.y+card.h ||
          (control.getClientRects().length && overlap(r,box(control),2))) issues.text.push(t.textContent);
      if (t.textContent.endsWith("…")) issues.shortened.push(t.textContent);
    }
  }
  const labels = [...world.querySelectorAll("#lanes text")].map(box);
  for (const g of world.querySelectorAll(".connection")) {
    const line = g.querySelector(".wire");
    const length = line.getTotalLength();
    const {source,target} = g.__data__;
    const fact = g.dataset.fact;
    if (g.querySelector(".target").getAttribute("d") !== line.getAttribute("d")) issues.ends.push(fact);
    for (const [id,distance] of [[source,0],[target,length]]) {
      const b = nodes.get(String(id));
      const p = line.getPointAtLength(distance);
      const dx = Math.abs(p.x-b.x-b.w/2)-b.w/2;
      const dy = Math.abs(p.y-b.y-b.h/2)-b.h/2;
      if (Math.abs(Math.max(dx,dy)) > 2) issues.ends.push([fact,id]);
    }
    for (let i=3;i<length;i+=3) {
      const p = line.getPointAtLength(i);
      if ([...nodes.values()].some(r => p.x>r.x+1 && p.x<r.x+r.w-1 && p.y>r.y+1 && p.y<r.y+r.h-1)) {
        issues.through.push(fact);
        break;
      }
    }
  }
  for (const note of world.querySelectorAll(".annotation")) {
    const t = note.querySelector("text");
    if (!t.getClientRects().length || getComputedStyle(t).visibility === "hidden") continue;
    const r = box(note.querySelector("rect"));
    if ([...nodes.values(),...labels].some(b => overlap(r,b,2))) issues.labels.push([note.dataset.fact,t.textContent]);
    labels.push(r);
  }
  return issues;
}
