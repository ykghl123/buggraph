const $ = id => document.getElementById(id);
const palette = {
  code: {ink: '#2862c4', wash: '#e8f0ff', guide: '#d7e5fa'},
  prd: {ink: '#087f70', wash: '#ddf4ed', guide: '#ccebe2'},
  cross: {ink: '#7846bd'},
};
const kinds = {Project: '项目', Folder: '目录', File: '文件', Module: '模块', Class: '类', Interface: '接口',
  ExternalModule: '外部模块', Function: '函数', Method: '方法', Document: '文档', Section: '章节', TextBlock: '原文',
  Requirement: '需求', Rule: '规则', AcceptanceCase: '验收', Case: '用例', Concept: '概念', Action: '业务动作',
  FunctionalArea: '功能域', Feature: '功能', Scenario: '场景', Behavior: '行为', Precondition: '前置条件', Constraint: '约束'};
const levels = {
  anchor: {r: 46, font: 14, weight: 730, stroke: 2.2, name: '定位线索'},
  key: {r: 37, font: 12.5, weight: 680, stroke: 1.7, name: '关键实体'},
  normal: {r: 26, font: 10.5, weight: 620, stroke: 1.15, name: '普通实体'},
};
const compactAt = 620;
const overviewAt = 50;
const overviewLimits = {desktop: 320, mobile: 128};
function svg(tag, attr, text) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, val] of Object.entries(attr)) {
    el.setAttribute(key, val);
  }
  if (text !== undefined) {
    el.textContent = text;
  }
  return el;
}
function html(tag, text, cls='') {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = cls;
  return el;
}
const linkTypes = {IMPLEMENTED_BY: '可能实现于', EXERCISES: '可能覆盖', CALLS: '调用', VERIFIES: '验收',
  HAS_CHILD: '包含', HAS_BEHAVIOR: '业务行为', SOURCE_EVIDENCE: '文件证据', CONFIG_CONTEXT: '配置线索',
  SHARES_FIELD: '共享字段', APPLIES_TO: '适用', USES_FIELD: '使用字段', AFFECTS: '影响', SHARES_RULE: '共享规则', SAME_CONCEPT: '同一概念',
  HAS_CANDIDATE: '语义候选', REQUIRES: '需要', CONSTRAINS: '约束', DEPENDS_ON: '依赖',
  DEFINES: '定义', DEFINES_METHOD: '定义方法', DEFINES_FUNCTION: '定义函数', CONTAINS_SECTION: '包含章节',
  CONTAINS_REQUIREMENT: '包含需求', CONTAINS_CASE: '包含用例', CONTAINS_BLOCK: '包含正文',
  CONTAINS_MODULE: '包含模块', CONTAINS_FILE: '包含文件', CONTAINS_FOLDER: '包含目录', REFERENCES_CASE: '引用用例',
  IMPORTS: '导入', INSTANTIATES: '实例化', ACCEPTS: '接收参数类型', RETURNS: '返回类型', OVERRIDES: '覆写', IMPLEMENTS: '实现接口'};
const strategies = {FIELD_OPERATION: '字段操作', VERIFIED_CALL_PATH: '调用核验', MODEL_CITATION: '模型举证'};
const relationName = kind => linkTypes[kind] || kind;
function relationKinds(e) {
  if (!Array.isArray(e?.kinds)) {
    throw new TypeError('图谱连线缺少关系类型列表');
  }
  return e.kinds;
}
function relationRecords(e) {
  if (!Array.isArray(e?.records)) {
    throw new TypeError('图谱连线缺少关系记录列表');
  }
  return e.records;
}
const rank = e => (e?.cross ? 0 : relationKinds(e).includes('CALLS') ? 1 : 2);
const addRelationCount = (sum, e) => sum+relationRecords(e).length;

function bundleRelations(edges) {
  const sources = new Map();
  const bundles = [];
  for (const row of edges) {
    if (!sources.has(row.a)) {
      sources.set(row.a, new Map());
    }
    const targets = sources.get(row.a);
    if (!targets.has(row.b)) {
      const bundle = {a: row.a, b: row.b, records: [], seen: new Set()};
      bundles.push(bundle);
      targets.set(row.b, bundle);
    }
    const bundle = targets.get(row.b);
    // Keep distinct evidence and review status even if the relationship type is the same.
    const signature = JSON.stringify([row.kind, !!row.cross, !!row.pending, row.strategy, row.confidence, row.path, row.line,
      row.code, row.reason, row.quote, row.route, [...new Set(row.terms ?? [])].sort()]);
    if (bundle.seen.has(signature)) {
      continue;
    }
    bundle.seen.add(signature);
    bundle.records.push(row);
  }
  for (const e of bundles) {
    e.records.sort((a, b) => Number(!!a.pending)-Number(!!b.pending) || (b.confidence ?? 0)-(a.confidence ?? 0));
    e.cross = e.records.some(row => row.cross);
    e.kinds = [...new Set(e.records.map(row => row.kind))];
    e.pending = e.records.every(row => row.pending);
    e.mixed = !e.pending && e.records.some(row => row.pending);
    e.reverse = e.a !== e.b && sources.get(e.b)?.has(e.a);
    delete e.seen;
  }
  return bundles;
}

function nameLines(name, measure, r, lineHeight) {
  const text = name.trim().replace(/\s+/g, ' ');
  if (measure(text) <= 2*r-8) {
    return [text];
  }
  const narrow = 2*Math.sqrt(r*r-(lineHeight+5)**2)-8;
  const tagged = text.match(/^([A-Z]{1,6}-\d+)\s*·\s*(.+)$/);
  const tag = tagged && measure(tagged[1]) <= narrow+6 ? tagged[1] : '';
  const chars = [...(tag ? tagged[2] : text)];
  const width = 2*r-16;
  if (tag && measure(tagged[2]) <= width) {
    return [tag, tagged[2]];
  }
  let split;
  let score = Infinity;
  for (let i=1; !tag && i<chars.length; i++) {
    const left = chars.slice(0, i).join('').trimEnd();
    const right = chars.slice(i).join('').trimStart();
    const a = measure(left);
    const b = measure(right);
    if (a > width || b > width) {
      continue;
    }
    const boundary = /[\s_.:/-]/.test(chars[i-1]) || /\s/.test(chars[i])
      || /[a-z\d]/.test(chars[i-1]) && /[A-Z]/.test(chars[i]);
    const cost = Math.abs(a-b) + (boundary ? 0 : 28);
    if (cost < score) {
      split = [left, right];
      score = cost;
    }
  }
  if (split) {
    return split;
  }
  // Longer names can use a third line; the full text remains available on hover and in details.
  function take(start, maxWidth, suffix='') {
    let end = start;
    while (end < chars.length && measure(chars.slice(start, end+1).join('')+suffix) <= maxWidth) {
      end++;
    }
    return end;
  }
  const a = tag ? 0 : take(0, narrow);
  const b = take(a, 2*r-12);
  const rest = chars.slice(b).join('').trim();
  const end = measure(rest) <= narrow ? chars.length : take(b, narrow, '…');
  return [tag || chars.slice(0, a).join('').trim(), chars.slice(a, b).join('').trim(),
    chars.slice(b, end).join('').trim()+(end < chars.length ? '…' : '')].filter(Boolean);
}

function radialLayout(ids, edges, focus, size) {
  if (!ids.length) {
    return {points: new Map(), guide: 0};
  }
  const center = ids.length === 1 || ids.length >= 4;
  const pinned = center ? focus ?? ids[0] : null;
  const largest = Math.max(0, ...ids.filter(id => (id !== pinned)).map(size));
  const spacing = largest*2+19;
  const slots = center ? [{x: 0, y: 0}] : [];
  const count = ids.length - Number(center);
  const inner = count >= 9 ? Math.min(6, Math.round(count*.29)) : 0;
  const centerGap = (pinned != null ? size(pinned) : largest)+largest+16;
  const innerR = inner ? Math.max(centerGap, spacing/(2*Math.sin(Math.PI/inner))) : 0;
  const base = count ? Math.max(inner ? innerR+spacing : centerGap,
    spacing/(2*Math.sin(Math.PI/Math.max(2, count-inner)))) : 0;
  function ring(size, r, phase) {
    for (let i=0; i<size; i++) {
      const a=phase+i*2*Math.PI/size;
      slots.push({x: r*Math.cos(a), y: r*Math.sin(a)});
    }
  }
  ring(inner, innerR, -Math.PI/2);
  ring(count-inner, base, -Math.PI/2+(inner ? Math.PI/(count-inner) : 0));

  const assigned = [...ids];
  if (pinned != null) {
    assigned.splice(0, 0, assigned.splice(assigned.indexOf(pinned), 1)[0]);
  }
  const positions = new Map(assigned.map((id, i) => [id, i]));
  const neighbors = new Map(assigned.map(id => [id, new Map()]));
  for (const e of edges) {
    if (e.a === e.b) {
      continue;
    }
    const weight = e.cross ? (e.pending ? 1.5 : 4) : rank(e) === 1 ? 1.6 : 1;
    const total = Math.max(neighbors.get(e.a).get(e.b) ?? 0, weight);
    neighbors.get(e.a).set(e.b, total);
    neighbors.get(e.b).set(e.a, total);
  }
  const distance = slots.map(a => slots.map(b => Math.hypot(a.x-b.x, a.y-b.y)));
  function cost(id, from, to, ignore) {
    if (from < 0 || from >= distance.length || to < 0 || to >= distance.length) {
      throw new RangeError('图谱布局交换位置越界');
    }
    let change = 0;
    for (const [peer, weight] of neighbors.get(id)) {
      if (peer === ignore) {
        continue;
      }
      const j = positions.get(peer);
      if (j == null || j < 0 || j >= distance.length) {
        throw new RangeError('图谱邻居位置越界');
      }
      change += weight*(distance[to][j]-distance[from][j]);
    }
    return change;
  }
  // Share one set of slots. Swap positions to shorten related edges, prioritizing cross-graph links.
  for (let pass=0; pass<32; pass++) {
    let best = -.01;
    let pair;
    for (let i=Number(center); i<assigned.length; i++) {
      for (let j=i+1; j<assigned.length; j++) {
        const a=assigned[i];
        const b=assigned[j];
        const change=cost(a, i, j, b)+cost(b, j, i, a);
        if (change < best) {
          best=change;
          pair=[i, j];
        }
      }
    }
    if (!pair) {
      break;
    }
    const [i, j]=pair;
    const a=assigned[i];
    const b=assigned[j];
    assigned[i]=b;
    assigned[j]=a;
    positions.set(a, j);
    positions.set(b, i);
  }
  const points = new Map(assigned.map((id, i) => {
    if (i >= slots.length) {
      throw new RangeError('图谱布局位置不足');
    }
    return [id, slots[i]];
  }));
  return {points, guide: base+(count ? largest : size(pinned))+9};
}

// Count distinct peers, not the number of evidence records or edge directions.
function overviewIndex(visible, edges) {
  const peers = new Map(visible.map(n => [n.id, new Set()]));
  for (const {a, b} of edges) {
    if (a !== b) {
      peers.get(a).add(b);
      peers.get(b).add(a);
    }
  }
  const degree = new Map([...peers].map(([id, neighbors]) => [id, neighbors.size]));
  const byDegree = (a, b) => degree.get(b)-degree.get(a) || a-b;
  return {peers, degree, byDegree, ranked: [...peers.keys()].sort(byDegree)};
}

// Only shorten the canvas caption. Keep the original name and evidence in the inspector.
function overviewCaption(node) {
  if (typeof node?.name !== 'string') {
    throw new TypeError('图谱节点名称必须是字符串');
  }
  let text = node.name.trim();
  if (node.group === 'prd') {
    const plain = text.replace(/<[^>]*>|[|*`>#]/g, ' ').trim().replace(/\s+/g, ' ');
    text = plain.replace(/^元素说明\s*/, '').replace(/^\d+(?:\.\d+)*(?:[.、](?!\d)|(?=影响范围))\s*/, '')
      .replace(/^影响范围[：:]\s*/, '') || plain;
    const phrase = text.split(/[，。；：]/, 1)[0];
    if (phrase.length >= 4 && phrase.length <= 12) {
      return phrase;
    }
    if (text.length > 12 && text.lastIndexOf('、', 12) >= 5) {
      return text.slice(0, text.lastIndexOf('、', 12))+'…';
    }
  }
  const chars = [...text];
  const max = node.group === 'prd' ? 12 : 17;
  return chars.slice(0, max).join('')+(chars.length > max ? '…' : '');
}

function overviewSlice(visible, edges, index, get, selected, limit) {
  if (!index?.degree) {
    throw new TypeError('图谱概览缺少节点度数索引');
  }
  const {peers, degree, byDegree, ranked} = index;
  const groups = new Map();
  for (const id of ranked) {
    const group = get(id).group;
    if (!groups.has(group)) {
      groups.set(group, []);
    }
    groups.get(group).push(id);
  }
  const prd = Math.min(groups.get('prd')?.length ?? 0, Math.round(limit*.25));
  const code = Math.min(groups.get('code')?.length ?? 0, limit-prd);
  const ids = new Set();
  for (const [group, all] of groups) {
    const cap = groups.size === 1 ? limit : group === 'code' ? code : limit-code;
    const chosen = new Set();
    const add = id => {
      if (chosen.size < cap && get(id)?.group === group) {
        chosen.add(id);
      }
    };
    add(selected);
    for (const n of visible) {
      if (n.role === 'anchor') {
        add(n.id);
      }
    }
    for (const n of visible) {
      if (n.role === 'candidate' && chosen.size < Math.ceil(cap*.13)) {
        add(n.id);
      }
    }
    for (const id of all.slice(0, Math.ceil(cap*.60))) {
      add(id);
    }
    for (const id of chosen) {
      ids.add(id);
    }
  }
  const counts = new Map([...groups.keys()].map(group => [group, 0]));
  for (const id of ids) {
    counts.set(get(id).group, counts.get(get(id).group)+1);
  }
  const remainingFor = group => (group === 'code' ? code : limit-code)-counts.get(group);
  if (groups.size > 1) {
    const bridges = edges.filter(e => e.cross && !e.pending && get(e.a).group !== get(e.b).group);
    bridges.sort((a, b) => Number(b.a === selected || b.b === selected)-Number(a.a === selected || a.b === selected)
      || Number(ids.has(b.a))+Number(ids.has(b.b))-Number(ids.has(a.a))-Number(ids.has(a.b))
      || (degree.get(b.a)+degree.get(b.b))-(degree.get(a.a)+degree.get(a.b)));
    let pairs = 0;
    for (const e of bridges) {
      if (pairs >= 16) {
        break;
      }
      const missing = [e.a, e.b].filter(id => !ids.has(id));
      if (!missing.length || missing.some(id => (remainingFor(get(id).group) <= 0))) {
        continue;
      }
      for (const id of missing) {
        ids.add(id);
        counts.set(get(id).group, counts.get(get(id).group)+1);
      }
      pairs++;
    }
  }
  // Fill the rest with nodes connected to the core before adding unrelated hubs.
  const support = new Map();
  for (const id of ids) {
    for (const neighbor of peers.get(id)) {
      if (!ids.has(neighbor)) {
        support.set(neighbor, (support.get(neighbor) ?? 0)+1);
      }
    }
  }
  for (const [group, all] of groups) {
    const cap = groups.size === 1 ? limit : group === 'code' ? code : limit-code;
    let remaining = cap - all.filter(id => ids.has(id)).length;
    const linked = all.filter(id => support.has(id)).sort((a, b) => support.get(b)-support.get(a) || byDegree(a, b));
    for (const id of [...linked, ...all]) {
      if (remaining <= 0) {
        break;
      }
      if (!ids.has(id)) {
        ids.add(id);
        remaining--;
      }
    }
  }
  const available = edges.filter(e => ids.has(e.a) && ids.has(e.b));
  const ordered = available.sort((a, b) => Number(a.pending)-Number(b.pending)
    || rank(a)-rank(b) || Number(b.a === selected || b.b === selected)-Number(a.a === selected || a.b === selected)
    || byDegree(a.a, b.a) || byDegree(a.b, b.b));
  const parent = new Map([...ids].map(id => [id, id]));
  function root(id) {
    while (parent.get(id) !== id) {
      parent.set(id, parent.get(parent.get(id)));
      id = parent.get(id);
    }
    return id;
  }
  // Keep a real connecting backbone before spending the line budget on secondary links.
  const shown = new Set();
  for (const e of ordered) {
    const a = root(e.a);
    const b = root(e.b);
    if (a !== b) {
      parent.set(a, b);
      shown.add(e);
    }
  }
  for (const e of ordered) {
    if (shown.size >= ids.size*2) {
      break;
    }
    shown.add(e);
  }
  return {ids, edges: [...shown]};
}

function overviewLayout(ids, edges, byDegree, selected, compact) {
  const order = [...ids].sort(byDegree);
  const neighbors = new Map(order.map(id => [id, new Map()]));
  for (const e of edges) {
    if (e.a !== e.b) {
      const weight = e.cross ? 4 : rank(e) === 1 ? 2 : 1;
      neighbors.get(e.a).set(e.b, weight);
      neighbors.get(e.b).set(e.a, weight);
    }
  }
  const leads = new Set();
  const n = Math.min(compact ? 6 : 9, Math.ceil(order.length/16));
  if (ids.has(selected)) {
    leads.add(selected);
  }
  const priority = [...order].sort((a, b) => neighbors.get(b).size-neighbors.get(a).size || byDegree(a, b));
  for (const id of priority) {
    if (leads.size >= n) {
      break;
    }
    if (![...leads].some(lead => neighbors.get(lead).has(id))) {
      leads.add(id);
    }
  }
  for (const id of priority) {
    if (leads.size >= n) {
      break;
    }
    leads.add(id);
  }
  const families = [...leads].map(id => [id]);
  const assigned = new Map([...leads].map((id, i) => [id, i]));
  const quota = Math.ceil(order.length/n);
  function place(id, fallback) {
    const affinity = families.map(() => 0);
    for (const [peer, weight] of neighbors.get(id)) {
      const cluster = assigned.get(peer);
      if (cluster !== undefined) {
        affinity[cluster] += weight;
      }
    }
    let best = -1;
    for (let i=0; i<families.length; i++) {
      if (families[i].length >= quota || !fallback && !affinity[i]) {
        continue;
      }
      if (best < 0 || affinity[i] > affinity[best]
          || affinity[i] === affinity[best] && families[i].length < families[best].length) {
        best = i;
      }
    }
    if (best >= 0) {
      families[best].push(id);
      assigned.set(id, best);
    }
  }
  for (const fallback of [false, false, true]) {
    for (const id of priority) {
      if (!assigned.has(id)) {
        place(id, fallback);
      }
    }
  }
  const points = new Map();
  // Put the focus in the middle, then distribute hubs around it. Positions are
  // deterministic; relax only the sampled nodes, never the entire graph.
  families.forEach(([lead, ...members], cluster) => {
    const angle = 2*Math.PI*(cluster-1)/(families.length-1) - .2;
    const x = cluster ? (compact ? 106 : 243)*Math.cos(angle) : 0;
    const y = cluster ? (compact ? 139 : 137)*Math.sin(angle) : 0;
    points.set(lead, {x, y, hub: true});
    members.forEach((id, i) => {
      const a = i*2.4 + cluster;
      const r = 16*Math.sqrt(i+2);
      points.set(id, {x: x+r*Math.cos(a), y: y+.85*r*Math.sin(a), cx: x, cy: y});
    });
  });
  const list = [...points.values()];
  const springs = edges.map(e => [points.get(e.a), points.get(e.b)]);
  for (let pass=0; pass<52; pass++) {
    for (const p of list) {
      p.dx = 0;
      p.dy = 0;
    }
    if (pass<42) {
      for (const [a, b] of springs) {
        const dx = b.x-a.x;
        const dy = b.y-a.y;
        const factor = Math.min(.023, 2.2/Math.max(1, Math.sqrt(dx*dx+dy*dy)));
        a.dx+=dx*factor;
        a.dy+=dy*factor;
        b.dx-=dx*factor;
        b.dy-=dy*factor;
      }
      for (const p of list) {
        if (!p.hub) {
          p.x+=Math.max(-4, Math.min(4, p.dx*.65+(p.cx-p.x)*.016));
          p.y+=Math.max(-4, Math.min(4, p.dy*.65+(p.cy-p.y)*.016));
        }
      }
    }
    for (let i=0; i<list.length; i++) {
      for (let j=0; j<i; j++) {
        const a=list[i];
        const b=list[j];
        const dx=b.x-a.x;
        const dy=b.y-a.y;
        const d2=dx*dx+dy*dy;
        const min = a.hub || b.hub ? 30 : pass<40 ? 24 : 20;
        if (d2 >= min*min) {
          continue;
        }
        const d = d2 === 0 ? .001 : Math.sqrt(d2);
        const k=(min-d)/d*(a.hub || b.hub ? 1 : .5);
        if (!a.hub) {
          a.x-=dx*k;
          a.y-=dy*k;
        }
        if (!b.hub) {
          b.x+=dx*k;
          b.y+=dy*k;
        }
      }
    }
  }
  return {points, guide: 0, leads};
}

function edgeGeometry(a, b, offset) {
  const dx=b.x-a.x;
  const dy=b.y-a.y;
  const length=Math.hypot(dx, dy);
  if (length < a.r+b.r+9) {
    // A self-loop or two circles overlapping while dragged: route above the circles.
    const start = a.x-a.r*.7;
    const end = b.x+b.r*.65;
    const ay = a.y-a.r*.74;
    const by = b.y-b.r*.86;
    const top = Math.min(ay, by)-34-Math.abs(offset)*.75;
    return {d: `M${start} ${ay} C${start-20} ${top},${end+20} ${top},${end} ${by}`,
      x: (start+end)/2, y: (ay+by)/8+top*.75-6};
  }
  const cx=(a.x+b.x)/2-dy/length*offset;
  const cy=(a.y+b.y)/2+dx/length*offset;
  const from=Math.hypot(cx-a.x, cy-a.y);
  const to=Math.hypot(cx-b.x, cy-b.y);
  const ax=a.x+(cx-a.x)/from*(a.r+2);
  const ay=a.y+(cy-a.y)/from*(a.r+2);
  const bx=b.x+(cx-b.x)/to*(b.r+5);
  const by=b.y+(cy-b.y)/to*(b.r+5);
  return {d: `M${ax} ${ay} Q${cx} ${cy},${bx} ${by}`, x: (ax+2*cx+bx)/4, y: (ay+2*cy+by)/4-7};
}

export function createGraph(inspect) {
  const canvas = $('graph');
  const scope = $('scope');
  const detail = $('detail');
  const stage = $('graphStage');
  const measureContext = document.createElement('canvas').getContext('2d');
  const moved = new Map();
  const viewCache = new Map();
  const focusControls = $('graphFocus');
  const layoutButtons = [...focusControls.children];
  let data;
  let nodes;
  let adj;
  let connections;
  let importance;
  let view='merged';
  let selected;
  let focusedEdge;
  let layer;
  let points;
  let guide;
  let compact;
  let overviewMode=true;
  let overview=false;
  let overviewData;
  let nodeEls;
  let edgeEls;
  let x=0;
  let y=0;
  let scale=1;
  let fitScale=1;
  let drag;
  const name = id => nodes?.get(id)?.name || String(id);
  const included = n => view === 'merged' || view === n.group;
  const other = (e, id) => (e.a === id ? e.b : e.a);
  const related = id => adj.get(id).filter(e => included(nodes.get(other(e, id))));
  const size = id => levels[importance.get(id)].r;
  const positionKey = () => `${view}:${overview}:${overview && compact}`;
  const number = new Intl.NumberFormat('zh-CN');

  function clear() {
    stopDrag();
    data = nodes = adj = connections = importance = selected = focusedEdge = layer = points = nodeEls = edgeEls = drag = null;
    moved.clear();
    viewCache.clear();
    canvas.replaceChildren();
    detail.replaceChildren();
    scope.replaceChildren(html('h2', '节点详情'), html('p', '点击节点可查看名称、来源、行号和关联依据。'));
    $('noGraph').hidden = false;
    $('graphTools').hidden = $('legend').hidden = focusControls.hidden = true;
    $('totals').textContent = $('search').value = '';
    $('search').disabled = true;
  }
  function load(raw) {
    const list = raw?.nodes;
    if (!Array.isArray(list) || !Array.isArray(raw?.edges)) {
      throw new TypeError('图谱节点和连线必须是数组');
    }
    const nextNodes = new Map(list.map(n => {
      if (n?.id == null || typeof n.name !== 'string') {
        throw new TypeError('图谱节点缺少标识或名称无效');
      }
      return [n.id, n];
    }));
    for (const edge of raw.edges) {
      if (!nextNodes.has(edge?.a) || !nextNodes.has(edge.b)) {
        throw new TypeError('图谱连线引用了不存在的节点');
      }
    }
    const nextConnections = bundleRelations(raw.edges);
    moved.clear();
    viewCache.clear();
    overviewMode = true;
    data = raw;
    nodes = nextNodes;
    adj = new Map(list.map(n => [n.id, []]));
    connections = nextConnections;
    for (const e of connections) {
      adj.get(e.a).push(e);
      if (e.a !== e.b) {
        adj.get(e.b).push(e);
      }
    }
    for (const edges of adj.values()) {
      edges.sort((a, b) => rank(a)-rank(b) || Number(!!a.pending)-Number(!!b.pending));
    }
    const requirements = new Set(['Requirement', 'Rule', 'Behavior', 'Scenario']);
    importance = new Map(list.map(n => {
      if (n.role === 'anchor') {
        return [n.id, 'anchor'];
      }
      const direct = adj.get(n.id).some(e => nodes.get(other(e, n.id)).role === 'anchor'
        && relationRecords(e).some(row => !row.pending && (row.cross || n.role === 'candidate' && row.kind === 'CALLS')));
      return [n.id, !n.pending && (requirements.has(n.kind) || direct) ? 'key' : 'normal'];
    }));
    $('noGraph').hidden = true;
    $('graphTools').hidden = $('legend').hidden = $('search').disabled = false;
    open('merged');
  }
  function transform() {
    layer?.setAttribute('transform', `translate(${x} ${y}) scale(${scale})`);
    if (overview && !drag) {
      overviewLabels();
    }
    $('zoomLevel').textContent = `${Math.round(scale*100)}%`;
  }
  function fit() {
    const w=canvas.clientWidth;
    const h=canvas.clientHeight;
    if (!layer || !w || !h) {
      return;
    }
    let left=-guide;
    let right=guide;
    let top=-guide;
    let bottom=guide;
    for (const p of points.values()) {
      const padding = p.r+12;
      left=Math.min(left, p.x-padding);
      right=Math.max(right, p.x+padding);
      top=Math.min(top, p.y-padding);
      bottom=Math.max(bottom, p.y+padding);
    }
    fitScale = scale = Math.min(overview ? 2 : 1.25, Math.max(1, w-20)/Math.max(1, right-left), Math.max(1, h-20)/Math.max(1, bottom-top));
    x = (w-(left+right)*scale)/2;
    y = (h-(top+bottom)*scale)/2;
    transform();
  }
  function resize() {
    if (!layer || !canvas.clientWidth) {
      return;
    }
    if (drag) {
      return;
    }
    if (compact !== (canvas.clientWidth < compactAt)) {
      draw();
    } else {
      fit();
    }
  }
  function zoom(factor, cx=canvas.clientWidth/2, cy=canvas.clientHeight/2) {
    if (!layer || drag) {
      return;
    }
    const next = Math.min(3, Math.max(fitScale*.65, scale*factor));
    x = cx - (cx-x)*next/scale;
    y = cy - (cy-y)*next/scale;
    scale=next;
    transform();
  }
  function pick(id, reveal=false) {
    if (!included(nodes.get(id))) {
      return open('merged', id);
    }
    focusedEdge = null;
    selected = id;
    if (!points.has(id)) {
      draw();
    } else {
      highlight();
      describe();
    }
    const p = points.get(id);
    const revealScale = overview ? 1.5 : .88;
    if ((reveal && scale < revealScale) || p.x*scale+x < 48 || p.x*scale+x > canvas.clientWidth-48
        || p.y*scale+y < 48 || p.y*scale+y > canvas.clientHeight-48) {
      if (reveal) {
        scale = Math.max(revealScale, scale);
      }
      x = canvas.clientWidth/2 - p.x*scale;
      y = canvas.clientHeight/2 - p.y*scale;
      transform();
    }
  }
  function ref(id, subtitle) {
    const btn = html('button', name(id), 'chip');
    btn.dataset.id = id;
    btn.append(html('small', subtitle));
    btn.onclick = () => pick(id, true);
    return btn;
  }
  function relationStatus(e) {
    return e.pending ? '待审' : e.mixed ? '部分待审' : '';
  }
  function relationLabel(e) {
    const types = relationKinds(e);
    const records = relationRecords(e);
    const names = types.slice(0, 2).map(relationName).join(' · ');
    return types.length > 2 ? `${names} +${types.length-2}`
      : types.length === 1 && records.length > 1 ? `${names} ×${records.length}` : names;
  }
  function relationEvidence(row) {
    const notes = [relationName(row.kind), row.pending && '待审', row.cross && (strategies[row.strategy] || row.strategy),
      Number.isFinite(row.confidence) && `匹配分 ${row.confidence.toFixed(2)}`, row.terms?.slice(0, 8).join('、')];
    const evidence = [row.path && (row.line ? `${row.path}:${row.line}` : row.path), row.code, row.reason, row.quote,
      row.route?.length > 1 && row.route.map(name).join(' → ')].filter(Boolean);
    const entry = html('div', '', 'relation-record');
    entry.append(html('small', notes.filter(Boolean).join(' · ')));
    if (evidence.length) {
      entry.append(html('p', evidence.join(' · '), 'excerpt'));
    }
    return entry;
  }
  function describeEdge(e) {
    const types = relationKinds(e);
    const records = relationRecords(e);
    focusedEdge = e;
    highlight();
    detail.replaceChildren(html('h3', '连线详情'),
      ref(e.a, '起点'), ref(e.b, '终点'),
      html('p', [types.map(relationName).join(' · '), `${records.length} 项关系`, relationStatus(e)].filter(Boolean).join(' / '),
        'relation-overview'));
    for (const row of records) {
      detail.append(relationEvidence(row));
    }
  }
  function describe() {
    detail.replaceChildren();
    if (selected == null) {
      detail.append(html('h3', '查看节点'), html('p', '点击节点查看原文、文件位置和关联依据。拖动节点可调整位置，拖动空白处可平移。'));
      return;
    }
    const n = nodes.get(selected);
    const edges = related(selected);
    const ask = html('button', '在对话中解释此节点', 'primary');
    ask.onclick = () => inspect(selected);
    const index = viewCache.get(view)?.index;
    const peers = index && `连接 ${number.format(index.degree.get(selected))} 个不同节点`;
    const meta = [kinds[n.kind] || n.kind, levels[importance.get(selected)].name, `#${selected}`];
    if (overview) {
      meta.push(peers);
    }
    detail.append(html('h3', n.name), html('small', meta.join(' · ')));
    if (n.path) {
      detail.append(html('p', n.path + (n.line ? ':' + n.line : '')));
    }
    if (n.text) {
      const first = n.text.trim().split(/\n\s*\n|\n\s*@\w+/, 1)[0];
      if (overview && n.group === 'code' && first && first !== n.text.trim()) {
        const original = html('details', '', 'node-original');
        original.append(html('summary', '查看完整原文'), html('p', n.text, 'excerpt'));
        detail.append(html('p', first, 'excerpt'), original);
      } else {
        detail.append(html('p', n.text, 'excerpt'));
      }
    }
    if (n.pending) {
      detail.append(html('p', '待审语义节点 · 定位只使用独立源码证据', 'warning'));
    }
    if (n.role) {
      detail.append(html('p', n.role === 'anchor' ? '定位线索 · 非实测结论' : '回归候选 · 待验证'));
    }
    const count = edges.reduce(addRelationCount, 0);
    detail.append(ask, html('h3', `相邻关系 · ${edges.length} 条连线`));
    if (index && !overview) {
      detail.append(html('small', peers));
    }
    if (count !== edges.length) {
      detail.append(html('small', `共 ${count} 项去重关系`));
    }
    let offset = 0;
    const more = html('button', '加载更多关系', 'plain');
    more.onclick = () => {
      more.remove();
      for (const e of edges.slice(offset, offset+15)) {
        const notes = [(e.a === selected ? '→ ' : '← ')+e.kinds.map(relationName).join(' · '), relationStatus(e)];
        detail.append(ref(other(e, selected), notes.filter(Boolean).join(' · ')));
        if (e.records.length === 1) {
          detail.append(relationEvidence(e.records[0]));
        } else {
          const disclosure = html('details', '', 'relation-disclosure');
          disclosure.append(html('summary', `展开 ${e.records.length} 项关系与证据`));
          for (const row of e.records) {
            disclosure.append(relationEvidence(row));
          }
          detail.append(disclosure);
        }
      }
      offset += 15;
      if (offset < edges.length) {
        detail.append(more);
      }
    };
    more.click();
  }
  function search() {
    if (!Array.isArray(data?.nodes) || !points) {
      return;
    }
    const query = $('search').value.trim().toLowerCase();
    scope.replaceChildren();
    if (!query) {
      if (overview) {
        const stats = html('div', '', 'overview-stats');
        const metric = (type, title, value) => {
          const item = html('div');
          item.dataset.type = type;
          item.append(html('strong', number.format(value)), html('small', title));
          stats.append(item);
        };
        const ids = [...points.keys()];
        const code = ids.filter(id => (nodes.get(id).group === 'code')).length;
        if (view !== 'prd') {
          metric('code', '代码节点', code);
        }
        if (view !== 'code') {
          metric('prd', '需求节点', ids.length-code);
        }
        if (view === 'merged') {
          metric('cross', '跨图连线', overviewData.crossCount);
        } else {
          metric(view, '可见连线', edgeEls.size);
        }
        scope.append(html('h2', '当前画布'), stats,
          html('p', '优先展示连接多的节点和代表性连线。点击节点查看全部相邻关系，搜索覆盖当前图的所有节点。'));
        if (view === 'merged' && !connections.some(e => e.cross)) {
          scope.append(html('p', '未匹配到跨图关系。', 'warning'));
        }
        return;
      }
      const info = {merged: '绿色 PRD 节点和蓝色代码节点在同一张图中按关联排布。紫色虚线连接需求与候选实现，紫色点线表示待审跨图关系。',
                    code: '蓝色圆点代表代码实体，箭头表示定义、调用等关系。',
                    prd: '绿色圆点代表文档、需求与验收用例；点线表示待审语义关系。'};
      scope.append(html('h2', '图谱说明'), html('p', info[view]));
      scope.append(html('p', '圆越大越值得优先查看。同方向关系合并为一条线，点击连线可查看全部类型与证据。'));
      if (view === 'merged' && !connections.some(e => e.cross)) {
        scope.append(html('p', '未匹配到跨图关系。', 'warning'));
      }
      if (data.nodes.some(n => included(n) && !points.has(n.id))) {
        scope.append(html('p', '画布只显示局部；搜索覆盖当前图中所有节点，点击结果可跳转到画布未显示的节点。'));
      }
      return;
    }
    const found = data.nodes.filter(n => included(n) && `${n.name} ${n.path} ${n.text}`.toLowerCase().includes(query));
    scope.append(html('h2', `匹配节点 · ${found.length}`));
    let offset = 0;
    const more = html('button', '更多结果', 'plain');
    more.onclick = () => {
      more.remove();
      for (const n of found.slice(offset, offset+8)) {
        scope.append(ref(n.id, n.path || n.kind));
      }
      offset += 8;
      if (offset < found.length) {
        scope.append(more);
      }
    };
    more.click();
  }
  function open(mode, id) {
    stopDrag();
    view = mode;
    stage.dataset.view = mode;
    for (const btn of $('tabs').children) {
      btn.setAttribute('aria-pressed', btn.dataset.view === view);
    }
    if (!Array.isArray(data?.nodes)) {
      return;
    }
    $('search').value = '';
    const first = connections.find(e => e.cross && !e.pending) ?? connections.find(e => e.cross);
    const anchor = data.nodes.find(n => n.role === 'anchor' && included(n));
    const relatedId = first && [first.a, first.b].find(i => (nodes.get(i).group === (mode === 'prd' ? 'prd' : 'code')));
    selected = id ?? anchor?.id ?? relatedId;
    draw();
    if (id != null) {
      pick(id, true);
    }
  }

  function getView() {
    if (!Array.isArray(data?.nodes)) {
      throw new TypeError('图谱视图缺少节点列表');
    }
    if (!viewCache.has(view)) {
      const visible = data.nodes.filter(included);
      const edges = connections.filter(e => included(nodes.get(e.a)) && included(nodes.get(e.b)));
      const relations = edges.reduce(addRelationCount, 0);
      const index = visible.length > overviewAt ? overviewIndex(visible, edges) : null;
      viewCache.set(view, {visible, edges, relations, index});
    }
    return viewCache.get(view);
  }

  function draw() {
    stopDrag();
    focusedEdge = null;
    const {visible, edges: visibleEdges, relations, index} = getView();
    compact = canvas.clientWidth > 0 && canvas.clientWidth < compactAt;
    overview = Boolean(index && overviewMode);
    focusControls.hidden = !index;
    for (const btn of layoutButtons) {
      btn.setAttribute('aria-pressed', overview === (btn.dataset.layout === 'overview'));
    }
    stage.dataset.layout = overview ? 'overview' : 'neighborhood';
    $('sizeLegend').textContent = overview ? '圆越大连接越多' : '圆越大越重要';
    let edges;
    if (overview) {
      const limit = overviewLimits[compact ? 'mobile' : 'desktop'];
      const slice = overviewSlice(visible, visibleEdges, index, id => nodes.get(id), selected, limit);
      const layout = overviewLayout(slice.ids, slice.edges, index.byDegree, selected, compact);
      ({points, guide} = layout);
      overviewData = {leads: layout.leads, degree: index.degree};
      edges = slice.edges;
    } else {
      overviewData = null;
      edges = drawNeighborhood(visible, visibleEdges);
    }
    const positions = moved.get(positionKey());
    for (const [id, p] of points) {
      const d = index?.degree.get(id) ?? 0;
      const r = overview ? nodes.get(id).role === 'anchor' ? 9 : Math.min(8.8, 2.4+Math.log2(1+d)*.55) : size(id);
      Object.assign(p, positions?.get(id), {r});
    }
    layer = svg('g', {});
    if (guide) {
      const tint = palette[view] || {wash: '#eef1ff', guide: '#dce1f1'};
      layer.append(svg('circle', {class: 'graph-guide', r: guide, fill: tint.wash, 'fill-opacity': .26, stroke: tint.guide,
        'aria-hidden': 'true', 'pointer-events': 'none'}));
    }
    const local = points.size < visible.length || edges.length < visibleEdges.length;
    const count = (shown, total) => (local ? `${number.format(shown)} / ${number.format(total)}` : number.format(total));
    $('totals').textContent = `${local ? '局部 / 总计' : '全部'}：${count(points.size, visible.length)} 节点 · `
      + `${number.format(edges.length)} 条可见连线 · ${count(edges.reduce(addRelationCount, 0), relations)} 项去重关系`;
    const defs = svg('defs', {});
    for (const [type, {ink}] of Object.entries(palette)) {
      const marker = svg('marker', {id: `arrow-${type}`, markerUnits: 'userSpaceOnUse', markerWidth: 8, markerHeight: 8, refX: 7, refY: 4, orient: 'auto'});
      marker.append(svg('path', {d: 'M0 0 L8 4 L0 8 L2 4Z', fill: ink}));
      defs.append(marker);
    }
    canvas.replaceChildren(defs, layer);
    render(edges);
    highlight();
    fit();
    describe();
    if (!$('search').value.trim()) {
      search();
    }
  }

  function drawNeighborhood(visible, visibleEdges) {
    const groups = view === 'merged' ? ['prd', 'code'] : [view];
    const limit = compact ? (groups.length === 2 ? 7 : 12) : (groups.length === 2 ? 11 : 17);
    const slices = new Map(groups.map(group => [group, new Set()]));
    const roots = new Map(visible.filter(n => ['Project', 'Document'].includes(n.kind)).map(n => [n.group, n.id]));
    function add(id, cap=limit) {
      const set = slices.get(nodes.get(id)?.group);
      if (set && set.size < cap) {
        set.add(id);
      }
    }
    add(selected);
    for (const id of roots.values()) {
      add(id);
    }
    if (selected != null) {
      for (const e of related(selected)) {
        add(other(e, selected), limit-2);
      }
    }
    for (const n of visible) {
      if (n.role === 'anchor') {
        add(n.id);
      }
    }
    for (const e of visibleEdges) {
      if (e.cross && !e.pending) {
        add(e.a, limit-1);
        add(e.b, limit-1);
      }
    }
    for (const n of visible) {
      if (n.role === 'candidate') {
        add(n.id);
      }
    }
    for (const seen of slices.values()) {
      for (const id of [...seen]) {
        for (const e of related(id)) {
          add(other(e, id));
        }
      }
    }
    for (const n of visible) {
      add(n.id);
    }

    const ids = new Set([...slices.values()].flatMap(set => [...set]));
    const edges = visibleEdges.filter(e => ids.has(e.a) && ids.has(e.b));
    const focus = ids.has(selected) ? selected : roots.get(view);
    ({points, guide} = radialLayout([...ids], edges, focus, size));
    return edges;
  }
  function render(edges) {
    const paths = svg('g', {class: 'edges'});
    const labels = svg('g', {class: 'edge-labels', 'pointer-events': 'none'});
    layer.append(paths, labels);
    nodeEls = new Map();
    edgeEls = new Map();
    for (const e of edges) {
      const types = relationKinds(e);
      const records = relationRecords(e);
      const type = e.cross ? 'cross' : nodes.get(e.a).group;
      const ink = palette[type].ink;
      const status = relationStatus(e);
      const title = `${name(e.a)} → ${name(e.b)}\n${types.map(relationName).join(' · ')} · ${records.length} 项关系${status ? ' · '+status : ''}`;
      const group = svg('g', {class: 'edge', 'data-type': type, 'data-from': e.a, 'data-to': e.b,
        'data-relations': records.length, role: 'button', 'aria-label': title});
      const path = svg('path', {class: 'edge-line', fill: 'none', stroke: ink, 'stroke-linecap': 'round', 'pointer-events': 'none',
        'stroke-dasharray': e.pending ? '2 5' : e.cross ? overview ? '4 3' : '6 4' : 'none'});
      if (!overview) {
        path.setAttribute('marker-end', `url(#arrow-${type})`);
      }
      const hit = svg('path', {fill: 'none', stroke: 'transparent', 'stroke-width': overview ? 6 : 11, class: 'edge-hit'});
      group.append(svg('title', {}, title), path, hit);
      group.onclick = () => {
        if (!drag?.moved) {
          describeEdge(e);
        }
      };
      group.onkeydown = event => {
        if (['Enter', ' '].includes(event.key)) {
          event.preventDefault();
          describeEdge(e);
        }
      };
      paths.append(group);
      // Reverse edges travel in opposite directions, so the same signed normal bends to opposite sides.
      edgeEls.set(e, {path, hit, group, ink, offset: e.reverse ? overview ? 7 : 25 : 0});
      updateEdge(e);
    }
    for (const [id, p] of points) {
      const n=nodes.get(id);
      const {ink, wash}=palette[n.group];
      const kind=kinds[n.kind] || n.kind;
      const level = importance.get(id);
      const {font: baseFont, weight, stroke} = levels[level];
      const width = overview ? 0 : textWidth(baseFont, weight)(n.name);
      const singleLineFont = baseFont*(2*p.r-8)/Math.max(1, width);
      const font = overview ? 11 : singleLineFont >= baseFont*.88 ? Math.min(baseFont, singleLineFont) : baseFont;
      const lineHeight = font+1.5;
      const group = svg('g', {class: 'node', 'data-group': n.group, tabindex: 0, role: 'button', 'aria-label': `${n.name} · ${kind}`,
        'data-id': id, 'data-level': level, transform: `translate(${p.x} ${p.y})`});
      if (overview) {
        group.dataset.degree = overviewData.degree.get(id);
        if (overviewData.leads.has(id)) {
          group.dataset.lead = '';
        }
      }
      const core = svg('circle', {class: 'node-core', r: p.r, fill: wash, stroke: ink, 'stroke-width': stroke,
        'stroke-dasharray': n.pending ? '3 2.5' : 'none'});
      const label = svg('text', {class: 'node-label', 'font-weight': weight, 'font-size': font, 'text-anchor': 'middle', fill: ink});
      if (overview) {
        label.textContent = overviewCaption(n);
        label.dataset.group = n.group;
        label.dataset.id = id;
        group.append(svg('circle', {class: 'node-target', r: Math.max(p.r+2, 7), fill: 'transparent'}));
      } else {
        const lines = nameLines(n.name, textWidth(font, weight), p.r, lineHeight);
        lines.forEach((line, i) => label.append(svg('tspan', {x: 0, y: font*.32+(i-(lines.length-1)/2)*lineHeight}, line)));
      }
      group.append(svg('title', {}, `${n.name} · ${kind}${n.pending ? ' · 待审' : ''}`),
        svg('circle', {class: 'node-halo', r: p.r+(overview ? 2.5 : 5), fill: wash, stroke: ink, 'stroke-width': 1.25, 'pointer-events': 'none'}), core, label);
      if (n.role === 'anchor') {
        const mark = overview ? 3.8 : 6;
        group.append(svg('path', {d: `M${p.r*.7} ${-p.r*.7-mark}l${mark} ${mark}-${mark} ${mark}-${mark}-${mark}z`,
          fill: '#d8871c', stroke: 'white', 'stroke-width': overview ? 1 : 1.4}));
      }
      group.onclick = () => {
        if (!drag?.moved) {
          pick(id);
        }
      };
      group.onkeydown = e => {
        if (['Enter', ' '].includes(e.key)) {
          e.preventDefault();
          pick(id);
        }
      };
      nodeEls.set(id, {group, core, label});
      layer.append(group);
    }
    if (overview) {
      const names = svg('g', {class: 'overview-labels', 'pointer-events': 'none'});
      layer.append(names);
      for (const {label} of nodeEls.values()) {
        names.append(label);
      }
      const hubs = [...points.keys()].sort((a, b) =>
        Number(points.get(b).hub)-Number(points.get(a).hub) || overviewData.degree.get(b)-overviewData.degree.get(a));
      const cross = edges.filter(e => e.cross);
      overviewData.crossCount = cross.length;
      const bridges = new Map();
      for (const e of cross) {
        if (!e.pending) {
          for (const id of [e.a, e.b]) {
            if (nodes.get(id).group === 'prd') {
              bridges.set(id, (bridges.get(id) ?? 0)+1);
            }
          }
        }
      }
      const requirements = hubs.filter(id => (nodes.get(id).group === 'prd'))
        .sort((a, b) => (bridges.get(b) ?? 0)-(bridges.get(a) ?? 0));
      // Give business context a place alongside the highest-degree code hubs.
      overviewData.priority = view === 'merged' ? [...requirements.slice(0, compact ? 1 : 2), ...hubs] : hubs;
    }
  }
  function overviewLabels() {
    const rects = [];
    const captions = new Set();
    const w = canvas.clientWidth;
    const h = canvas.clientHeight;
    const measure = textWidth(12, 650);
    const ratio = scale / fitScale;
    const budget = (compact ? 5 : 9)*Math.max(1, Math.floor(ratio*ratio));
    const gap = ratio < 1.4 ? (compact ? 34 : 48) : 22;
    const shown = new Set();
    for (const id of new Set([selected, ...overviewData.priority])) {
      if (rects.length >= budget) {
        break;
      }
      if (!nodeEls.has(id)) {
        continue;
      }
      const {label} = nodeEls.get(id);
      const p=points.get(id);
      const px = p.x*scale+x;
      const py = p.y*scale+y;
      const caption = label.textContent;
      if (!caption || px<0 || px>w || py<0 || py>h || captions.has(caption)) {
        continue;
      }
      const width = measure(caption)+10;
      const left = Math.min(w-width-3, Math.max(3, px-width/2));
      const top = [py-p.r*scale-23, py+p.r*scale+4].find(t => t>=0 && t+19<=h
        && !rects.some(r => left<r.right+6 && left+width>r.left-6 && Math.abs(r.top-t)<gap));
      if (top === undefined) {
        continue;
      }
      shown.add(id);
      captions.add(caption);
      rects.push({left, top, right: left+width});
      label.setAttribute('transform', `translate(${(left+width/2-x)/scale} ${(top+14-y)/scale}) scale(${1/scale})`);
      label.setAttribute('font-size', 12);
    }
    for (const [id, {label}] of nodeEls) {
      label.style.display = shown.has(id) ? '' : 'none';
    }
  }
  function textWidth(font, weight) {
    if (measureContext) {
      measureContext.font = `${weight} ${font}px -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft Yahei",sans-serif`;
    }
    return text => measureContext?.measureText(text).width ?? [...text].length*font;
  }
  function updateEdge(e) {
    const item = edgeEls.get(e);
    if (!item) {
      return;
    }
    const a=points.get(e.a);
    const b=points.get(e.b);
    const {d, x, y} = overview && a !== b && !item.offset
      ? {d: `M${a.x} ${a.y}L${b.x} ${b.y}`, x: (a.x+b.x)/2, y: (a.y+b.y)/2} : edgeGeometry(a, b, item.offset);
    item.x=x;
    item.y=y;
    item.path.setAttribute('d', d);
    item.hit.setAttribute('d', d);
  }
  function highlight() {
    const nearby = new Set(focusedEdge ? [focusedEdge.a, focusedEdge.b] : [selected]);
    const paths = layer.querySelector('.edges');
    const edgeOrder = [];
    for (const [e, {path, group}] of edgeEls) {
      const adjacent = e.a === selected || e.b === selected;
      const active = focusedEdge ? e === focusedEdge : adjacent;
      if (active && !focusedEdge) {
        nearby.add(e.a);
        nearby.add(e.b);
      }
      group.setAttribute('tabindex', adjacent || active ? 0 : -1);
      group.setAttribute('aria-pressed', e === focusedEdge);
      path.setAttribute('opacity', overview ? active ? .82 : focusedEdge ? .12 : e.cross ? .32 : .18
        : active ? .96 : focusedEdge ? .18 : e.cross ? .46 : selected == null ? .5 : .27);
      path.setAttribute('stroke-width', overview ? active ? 1.35 : e.cross ? .85 : .65 : active ? 2.15 : e.cross ? 1.5 : 1.25);
      edgeOrder.push({group, order: active ? 3 : e.cross ? 2 : rank(e) === 1 ? 1 : 0});
    }
    edgeOrder.sort((a, b) => a.order-b.order);
    const children = paths?.children;
    if (children) {
      const keyboardFocus = paths.contains(document.activeElement) ? document.activeElement : null;
      for (const [i, {group}] of edgeOrder.entries()) {
        const current = children[i] ?? null;
        if (current !== group) {
          paths.insertBefore(group, current);
        }
      }
      if (keyboardFocus && document.activeElement !== keyboardFocus) {
        keyboardFocus.focus({preventScroll: true});
      }
    }
    for (const [id, {group, core, label}] of nodeEls) {
      const {ink, wash} = palette[nodes.get(id).group];
      const active = !focusedEdge && id === selected;
      group.setAttribute('aria-pressed', active);
      const prominent = overview && (group.hasAttribute('data-lead') || nodes.get(id).role === 'anchor');
      core.setAttribute('fill', active || prominent ? ink : overview ? nodes.get(id).group === 'prd' ? '#3ac4a6' : '#73a5f9' : wash);
      label.setAttribute('fill', !overview && active ? 'white' : ink);
      group.setAttribute('opacity', (!focusedEdge && selected == null) || nearby.has(id) ? 1 : .83);
    }
    labelEdges();
    if (overview && !drag) {
      overviewLabels();
    }
  }
  function labelEdges() {
    const labels = layer.querySelector('.edge-labels');
    labels.replaceChildren();
    if (overview && !focusedEdge) {
      return;
    }
    // Show a handful of readable labels for the focus; full relationships remain in the inspector.
    const used = [];
    const measure = textWidth(11, 650);
    for (const e of focusedEdge ? [focusedEdge] : selected != null ? related(selected) : []) {
      const item = edgeEls.get(e);
      if (!item) {
        continue;
      }
      const {ink, x, y} = item;
      const text = relationLabel(e);
      const half = measure(text)/2+6;
      if ([...points.values()].some(p => (Math.hypot(Math.max(0, Math.abs(x-p.x)-half), Math.max(0, Math.abs(y-3-p.y)-9)) < p.r+4))
          || used.some(p => Math.abs(x-p.x) < half+p.half+4 && Math.abs(y-p.y) < 20)) {
        continue;
      }
      labels.append(svg('rect', {x: x-half, y: y-13, width: half*2, height: 19, rx: 6, fill: '#fdfdff', stroke: ink, 'stroke-opacity': .24}),
        svg('text', {x, y, class: 'edge-label', 'font-size': 11, 'font-weight': 650, fill: ink, 'text-anchor': 'middle'}, text));
      used.push({x, y, half});
      if (used.length === (compact ? 3 : 5)) {
        break;
      }
    }
  }
  function stopDrag() {
    if (!drag) {
      return;
    }
    const {pointer, node, moved: didMove} = drag;
    drag = null;
    if (canvas.hasPointerCapture(pointer)) {
      canvas.releasePointerCapture(pointer);
    }
    canvas.classList.remove('is-dragging');
    if (node != null && didMove) {
      const {x, y} = points.get(node);
      const key = positionKey();
      if (!moved.has(key)) {
        moved.set(key, new Map());
      }
      moved.get(key).set(node, {x, y});
      nodeEls.get(node).group.classList.remove('is-dragging');
      labelEdges();
    }
    if (overview) {
      overviewLabels();
    }
  }
  for (const btn of $('tabs').children) {
    btn.onclick = () => open(btn.dataset.view);
  }
  for (const btn of layoutButtons) {
    btn.onclick = () => {
      const next = btn.dataset.layout === 'overview';
      if (!data || overviewMode === next) {
        return;
      }
      overviewMode = next;
      if (!overviewMode && selected == null) {
        selected = getView().index?.ranked[0];
      }
      draw();
    };
  }
  $('search').oninput = search;
  $('search').onkeydown = e => {
    if (e.key === 'Enter') {
      scope.querySelector('button')?.click();
    }
  };
  $('plus').onclick = () => zoom(1.25);
  $('minus').onclick = () => zoom(.8);
  $('fit').onclick = fit;
  canvas.onwheel = e => {
    if (!layer) {
      return;
    }
    e.preventDefault();
    const rect = canvas.getBoundingClientRect();
    zoom(e.deltaY > 0 ? .9 : 1.1, e.clientX-rect.left, e.clientY-rect.top);
  };
  canvas.onpointerdown = e => {
    if (!layer || drag || !e.isPrimary || e.button !== 0) {
      return;
    }
    const element = e.target;
    if (typeof element?.closest !== 'function') {
      return;
    }
    const target = element.closest('.node');
    const node = target ? Number(target.dataset.id) : null;
    const p = points.get(node);
    drag={pointer: e.pointerId, node, px: e.clientX, py: e.clientY, x: p?.x ?? x, y: p?.y ?? y, moved: false};
    if (!target && !element.closest('.edge')) {
      canvas.setPointerCapture(e.pointerId);
    }
  };
  canvas.onpointermove = e => {
    if (drag?.pointer !== e.pointerId || !e.buttons) {
      return;
    }
    const dx=e.clientX-drag.px;
    const dy=e.clientY-drag.py;
    if (!drag.moved && Math.hypot(dx, dy) >= 5) {
      drag.moved = true;
      canvas.setPointerCapture(e.pointerId);
      canvas.classList.add('is-dragging');
      if (drag.node != null) {
        const {group} = nodeEls.get(drag.node);
        group.classList.add('is-dragging');
        layer.insertBefore(group, layer.querySelector('.overview-labels'));
        layer.querySelector('.edge-labels')?.replaceChildren();
        if (overview) {
          nodeEls.get(drag.node).label.style.display = 'none';
        }
      }
    }
    if (!drag.moved) {
      return;
    }
    if (drag.node == null) {
      x=drag.x+dx;
      y=drag.y+dy;
      transform();
      return;
    }
    const p = points.get(drag.node);
    p.x=drag.x+dx/scale;
    p.y=drag.y+dy/scale;
    nodeEls.get(drag.node).group.setAttribute('transform', `translate(${p.x} ${p.y})`);
    for (const edge of adj.get(drag.node)) {
      updateEdge(edge);
    }
  };
  canvas.onpointerup = canvas.onpointercancel = canvas.onlostpointercapture = e => {
    if (drag?.pointer === e.pointerId) {
      stopDrag();
    }
  };
  canvas.onpointerleave = e => {
    if (drag?.pointer === e.pointerId && !canvas.hasPointerCapture(e.pointerId)) {
      stopDrag();
    }
  };
  new ResizeObserver(resize).observe(canvas);
  clear();
  return {load, clear, open, resize, name};
}
