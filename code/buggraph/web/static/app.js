import {createGraph} from './graph.js';

const $ = id => document.getElementById(id);
function requiredChild(id, selector) {
  const node = $(id)?.querySelector(selector);
  if (!node) {
    throw new Error(`缺少页面元素：#${id} ${selector}`);
  }
  return node;
}
const stages = {code: '代码建图', prd: '需求解析', prd_semantics: 'PRD 语义抽取', merge: '双图融合', graph_alignment: '双图语义对齐', locate: '检索定位',
                profile: '缺陷画像', expand: '裂变召回', review: '候选复核', report: '生成报告'};
const prebuiltStages = {card: '读取 Bug 卡片', graph: '加载已建图谱',
  locate: stages.locate, profile: stages.profile, expand: stages.expand, review: stages.review, report: stages.report};
const inputs = ['title', 'expected', 'actual', 'steps', 'description'];
const original = Object.fromEntries(['codeDrop', 'prdDrop'].map(id => [id, requiredChild(id, 'span').cloneNode(true)]));
let source;
let prd = '';
let imported = {};
let jobId;
let result;
let busy = false;
let asking = false;
let timer;
let graph = createGraph(inspect);
let preset;
let modelName;
const usingPreset = () => ($('graphMode').value === 'prebuilt');
const stageLabels = {prd_function_hierarchy: '功能树', prd_atomic_behaviors: '原子行为',
  prd_cross_function_links: '跨功能关系', graph_alignment: '源码证据对齐',
  concepts: '概念提取', rank: '根因定位', profile: '缺陷画像', review: '候选复核'};

function updateMode() {
  const enabled = $('online').checked;
  const nextOnly = enabled && result && !result.online;
  $('mode').textContent = nextOnly ? '下次分析使用模型' : enabled ? '模型辅助' : '仅本地';
  $('hint').textContent = 'Enter 发送 · Shift + Enter 换行　｜　' + (nextOnly ? '当前结果仅支持本地查询，请重新分析'
    : enabled ? '默认使用模型构建 PRD 语义与双图关联；不会运行上传的代码' : '已关闭模型调用，仅使用本地静态图谱');
}
$('online').onchange = updateMode;

function element(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) {
    node.textContent = text;
  }
  if (cls) {
    node.className = cls;
  }
  return node;
}
function button(text, action, cls='chip') {
  const b = element('button', text, cls);
  b.type = 'button';
  b.addEventListener('click', () => Promise.resolve(action()).catch(showError));
  return b;
}
function showError(error) {
  $('toast').textContent = error.message || String(error);
  $('toast').hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => $('toast').hidden = true, 5600);
}
async function request(path, body, text=false) {
  const options = body === undefined ? {} : {method: 'POST', headers: {'X-BugSeed': 'local'}, body};
  if (body !== undefined && !(body instanceof FormData)) {
    options.body = JSON.stringify(body);
    options.headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error || `请求失败（${response.status}），请检查本地服务。`);
  }
  return text ? response.text() : response.json();
}
const api = (action, body={}, text=false) => request(`/api/jobs/${jobId}/${action}`, body, text);

function switchPage(onGraph) {
  $('home').hidden = onGraph;
  $('graphs').hidden = !onGraph;
  $('homeTab').setAttribute('aria-pressed', !onGraph);
  $('graphTab').setAttribute('aria-pressed', onGraph);
  if (onGraph) {
    graph.resize();
  }
  window.scrollTo(0, 0);
}
$('homeTab').onclick = $('back').onclick = () => switchPage(false);
$('graphTab').onclick = () => switchPage(true);
function openGraph(id) {
  switchPage(true);
  graph.open('merged', id);
}
function scrollChat() {
  $('conversation').scrollTop = $('conversation').scrollHeight;
}
function message(text, role='agent') {
  $('welcome').hidden = true;
  const node = element('div', text, role);
  $('messages').append(node);
  scrollChat();
  return node;
}
function suggestions(list) {
  $('suggestions').replaceChildren(...list.map(q => button(q, () => ask(q))));
}
const initial = ['怎么上传代码？', 'PRD 怎么写？', 'Bug 需要哪些信息？'];
const cardHelp = ['怎么提供 Bug 卡片？', '可以粘贴正文吗？'];
suggestions(initial);
function guide(q) {
  if (usingPreset()) {
    return '可以贴卡片详情页链接，也可以只填卡片编号，如 demo-space-123。没有链接时，直接贴卡片标题和正文。点击「开始分析」即可复用已建图谱。';
  }
  if (/代码|源码|zip/i.test(q)) {
    return '在项目代码处选择 ZIP 或单个 Java / Python / Go / JS / TS 文件。请使用 UTF-8 编码，ZIP 里保留源码目录结构即可。';
  }
  if (/需求|prd|文档/i.test(q)) {
    return '上传 Markdown、TXT 或粘贴 PRD。写清实际业务规则，可在正文中保留相关方法名。支持 FR-1、AC-1 等编号的 Markdown 表格。';
  }
  if (/bug|缺陷|问题/i.test(q)) {
    return '填写标题、预期和实际结果，或导入 BugSeed JSON（bug_id、title、expected_behavior、actual_behavior）。还可以补充复现步骤。';
  }
  return '先提供代码、PRD 和已知 Bug，点击「开始分析」。完成后可以查定位线索、关联需求、回归候选和测试计划。';
}
async function ask(q, selected) {
  if (!q.trim() || asking) {
    return;
  }
  if (busy) {
    return showError('分析进行中，完成后就能提问。');
  }
  message(q, 'user');
  $('question').value = '';
  if (!result || initial.includes(q)) {
    return message(guide(q));
  }
  asking = $('send').disabled = $('start').disabled = true;
  const pending = message('正在查询本次分析…');
  try {
    const response = await api('ask', {question: q, selected, online: $('online').checked});
    pending.textContent = response.answer;
    const refs = element('div', undefined, 'actions');
    for (const key of response.ids) {
      refs.append(button(graph.name(key), () => openGraph(key)));
    }
    pending.append(refs);
  } catch (error) {
    pending.textContent = error.message;
  } finally {
    asking = $('send').disabled = $('start').disabled = false;
    scrollChat();
  }
}
function inspect(id) {
  switchPage(false);
  $('conversation').scrollIntoView({block: 'nearest'});
  ask(`解释这个节点的关联依据：${graph.name(id)}`, id);
}
$('ask').onsubmit = event => {
  event.preventDefault();
  ask($('question').value.trim());
};
$('question').onkeydown = event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $('ask').requestSubmit();
  }
};

function update() {
  const hasBug = inputs.slice(0, 3).every(id => $(id).value.trim());
  $('count').textContent = usingPreset() ? `${Number(!!$('cardInput').value.trim())} / 1`
    : `${Number(!!source) + Number(!!prd.trim()) + Number(hasBug)} / 3`;
  if (result && !busy) {
    $('sessionStatus').textContent = '资料已修改 · 对话仍基于上次结果';
  }
}
function updateSource() {
  const reuse = usingPreset();
  $('cardInputs').hidden = !reuse;
  $('uploadInputs').hidden = reuse;
  $('cardInput').required = reuse;
  for (const key of inputs.slice(0, 3)) {
    $(key).required = !reuse;
  }
  if (!result && !busy) {
    suggestions(reuse ? cardHelp : initial);
  }
  $('modelLabel').textContent = reuse ? '使用模型辅助 Bug 分析' : '使用模型构建 PRD 语义与双图关联';
  $('intro').textContent = reuse ? '只填一张 Bug 卡片，直接用已建图谱找定位线索和回归范围。'
    : '上传代码、PRD 和一个已知 Bug。我会关联需求和代码，标出值得复查的方法。';
  if (modelName) {
    $('notice').textContent = reuse
      ? `模型辅助可能向 ${modelName} 发送候选源码和 Bug 信息。取消勾选可仅用预建图谱分析。`
      : `上传 PRD 建图必须启用模型，会向 ${modelName} 发送需求正文、候选源码和 Bug 信息，可能计费。`;
  }
  update();
}
$('graphMode').onchange = updateSource;
function setFile(id, name, size) {
  const control = $(id);
  const label = control.querySelector('span');
  control.classList.toggle('ready', !!name);
  if (!name) {
    label.replaceWith(original[id].cloneNode(true));
  } else {
    label.replaceChildren(document.createTextNode(name), element('small', size + ' · 点击替换'));
  }
  update();
}
function setPrd(text, name) {
  if (new Blob([text]).size > 1048576) {
    throw new Error('PRD 请控制在 1 MB 以内。');
  }
  prd = text;
  setFile('prdDrop', text.trim() ? name : '', `${text.length} 字符`);
}
function setCode(file) {
  const ext = file.name.slice(file.name.lastIndexOf('.'));
  const allowed = $('sourceFile').accept.split(',').includes(ext.toLowerCase() === '.zip' ? '.zip' : ext);
  if (!allowed || file.size > 20*1048576 || !file.size) {
    throw new Error('请选择不超过 20 MB 的非空 ZIP、Java、Python、Go、JS 或 TS 文件。');
  }
  source = file;
  setFile('codeDrop', file.name, `${Math.ceil(file.size/1024)} KB`);
}
async function readText(file, max=1048576) {
  if (file.size > max) {
    throw new Error('文件过大，请缩小输入。');
  }
  try {
    return new TextDecoder('utf-8', {fatal: true}).decode(await file.arrayBuffer());
  } catch {
    throw new Error('请使用 UTF-8 文本。');
  }
}
function bindFile(controlId, inputId, load) {
  const ctrl = $(controlId);
  const input = $(inputId);
  async function handle(file) {
    if (busy || !file) {
      return;
    }
    try {
      await load(file);
    } catch (error) {
      showError(error);
    }
    input.value = '';
  }
  ctrl.onclick = () => input.click();
  input.onchange = () => handle(input.files[0]);
  ctrl.ondragover = event => {
    event.preventDefault();
    ctrl.classList.add('over');
  };
  ctrl.ondragleave = () => ctrl.classList.remove('over');
  ctrl.ondrop = event => {
    event.preventDefault();
    ctrl.classList.remove('over');
    handle(event?.dataTransfer?.files?.[0]);
  };
}
bindFile('codeDrop', 'sourceFile', setCode);
bindFile('prdDrop', 'prdFile', async file => {
  if (!/\.(md|markdown|txt)$/i.test(file.name)) {
    throw new Error('请上传 Markdown 或 TXT，或直接粘贴正文。');
  }
  setPrd(await readText(file), file.name);
});
$('paste').onclick = () => {
  $('prdText').value = prd;
  $('editor').returnValue = '';
  $('editor').showModal();
};
requiredChild('editor', 'form').onsubmit = event => {
  if (event.submitter?.value === 'save') {
    try {
      setPrd($('prdText').value, '粘贴的 PRD');
    } catch (e) {
      showError(e);
    }
  }
};
const fields = {title: 'title', expected: 'expected_behavior', actual: 'actual_behavior', steps: 'repro_steps', description: 'description'};
const stringify = value => (typeof value === 'string' ? value : JSON.stringify(value));
function fillBug(data) {
  if (!data || !data.title || !('expected_behavior' in data) || !('actual_behavior' in data)) {
    throw new Error('Bug JSON 需要 title、expected_behavior 和 actual_behavior。');
  }
  imported = data;
  for (const [id, key] of Object.entries(fields)) {
    $(id).value = key in data ? stringify(data[key]) : '';
  }
  $('more').open = !!($('steps').value || $('description').value);
  $('importBug').textContent = data.bug_id ? `${String(data.bug_id).slice(0, 15)} · 替换` : '导入 JSON';
  update();
}
bindFile('importBug', 'bugFile', async file => fillBug(JSON.parse(await readText(file, 256000))));
function seed() {
  const data = {bug_id: 'WEB-1', ...imported};
  for (const [id, key] of Object.entries(fields)) {
    const val = $(id).value.trim();
    if (key in imported && stringify(imported[key]) === val) {
      continue;
    }
    if (val) {
      data[key] = val;
    } else {
      delete data[key];
    }
  }
  return data;
}
$('fields').oninput = update;
function resetMaterials(mode, online=$('online').checked) {
  $('upload').reset();
  $('graphMode').value = mode;
  $('online').checked = online;
  source = undefined;
  prd = '';
  imported = {};
  $('importBug').textContent = '导入 JSON';
  $('more').open = false;
  setFile('codeDrop');
  setFile('prdDrop');
  updateSource();
  updateMode();
}
$('resetFields').onclick = () => resetMaterials($('graphMode').value);
$('example').onclick = () => {
  if ((source || prd || $('cardInput').value || inputs.some(k => $(k).value)) && !confirm('用示例替换当前表单里的资料？')) {
    return;
  }
  resetMaterials('upload', $('online').checked);
  setCode(new File([`class Playlist {
    int playTrack(int index) {
        return index + 1;
    }
    int previewTrack(int index) {
        return index + 1;
    }
    int repeatTrack(int index) {
        return playTrack(index);
    }
}`], 'Playlist.java'));
  setPrd('# 播放列表\n\n| 编号 | 需求 | 对应需求 |\n| --- | --- | --- |\n| FR-1 | 播放 playTrack 应返回选中的曲目索引 | |\n| FR-2 | 预览 previewTrack 和重播 repeatTrack 应保持曲目不变 | |\n| AC-1 | 播放 playTrack 选择第一首曲目时索引为 0 | FR-1 |', '播放列表.md');
  fillBug({bug_id: 'DEMO-1', title: '播放选中曲目时跳到下一首', expected_behavior: 'playTrack 选择第一首，索引为 0', actual_behavior: '返回索引 1'});
  $('start').scrollIntoView({block: 'nearest'});
};

async function download(action, name) {
  const blob = new Blob([await api(action, {}, true)], {type: 'text/plain;charset=utf-8'});
  const link = element('a');
  link.href = URL.createObjectURL(blob);
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
$('observations').onchange = async event => {
  const input = event?.target;
  if (!input?.files) {
    return;
  }
  const file = input.files[0];
  input.value = '';
  if (!file || busy) {
    return;
  }
  const current = jobId;
  try {
    const body = JSON.parse(await readText(file));
    if (current !== jobId) {
      return;
    }
    const rows = await api('compare', body);
    if (current === jobId) {
      const results = rows?.results;
      if (!Array.isArray(results) || results.some(r => !r?.spec_id || !r?.status)) {
        throw new Error('实测断言结果格式错误。');
      }
      message('外部实测断言结果（未在本机运行上传代码）：\n'
        + results.map(r => `${r.spec_id} · ${r.status}`).join('\n'));
    }
  } catch (e) {
    showError(e);
  }
};
function displayResult(data) {
  if (!data || !Array.isArray(data.roots) || !Array.isArray(data.locations)
    || !Array.isArray(data.warnings) || !Array.isArray(data.candidates)) {
    throw new Error('分析结果格式错误：定位、警告或候选列表缺失或无效。');
  }
  const root = data.roots[0];
  if ((data.roots.length && !root) || data.candidates.some(c => !Array.isArray(c?.channels))) {
    throw new Error('分析结果格式错误：定位假设或候选渠道无效。');
  }
  const status = data.partial ? '已生成部分结果。' : '分析完成。';
  const card = message(`「${data.title}」${status}${root ? '模型定位假设仍需实测。' : '以下是静态检索结果，尚未执行测试。'}`);
  if (data.prebuilt) {
    card.append(element('small', `已复用图谱：${preset.name}`));
  }
  if (data.online && data.modelStages?.length) {
    const done = [...new Set(data.modelStages)].map(k => stageLabels[k] || k);
    card.append(element('small', `模型已完成：${done.join('、')}（${data.modelStages.length} 项结果通过校验${data.partial ? '，部分步骤未完成' : ''}）`));
  }
  const metrics = element('div', undefined, 'metrics');
  for (const [label, value] of [['扫描方法', data.methods], ['跨图关联', data.links], ['回归候选', data.candidates.length], ['测试规格', data.specCount]]) {
    const entry = element('div');
    entry.append(element('strong', value), element('small', label));
    metrics.append(entry);
  }
  card.append(metrics);
  if (data.linkStrategies) {
    const labels = {FIELD_OPERATION: '字段操作', VERIFIED_CALL_PATH: '调用核验', MODEL_CITATION: '模型举证'};
    const summary = Object.entries(data.linkStrategies).map(([k, v]) => `${labels[k] || k} ${v}`).join(' · ');
    card.append(element('small', `跨图证据：${summary || '无'}。`));
    card.append(element('small', `待审跨功能关系 ${data.pendingRules} · 待审跨图线索 ${data.pendingLinks}，均不参与定位。`));
  }
  data.warnings.forEach(w => card.append(element('div', w, 'warning')));
  if (root) {
    card.append(element('h3', '定位假设'), element('p', root.root_cause_explanation));
  } else if (data.locations.length) {
    card.append(element('h3', '首条定位线索'));
  }
  const location = root || data.locations[0];
  const path = location?.trace_path?.nodes;
  if (Array.isArray(path)) {
    const trace = element('div', undefined, 'actions');
    for (const id of path) {
      if (trace.childElementCount) {
        trace.append(' → ');
      }
      trace.append(button(graph.name(id), () => openGraph(id)));
    }
    card.append(trace);
  }
  if (location?.constant_matches?.length) {
    card.append(element('p', '命中的数值常量（定位线索，非根因证明）'));
    for (const c of location.constant_matches.slice(0, 5)) {
      card.append(element('small', `${c.path}:${c.line} · ${c.declaration}`));
    }
  }
  const invariant = data.profile?.business_invariant;
  if (invariant) {
    card.append(element('p', invariant));
  }
  if (data.candidates.length) {
    const list = element('div');
    card.append(element('h3', '建议复查的入口'), list);
    for (const c of data.candidates) {
      const row = button('', () => openGraph(c.id), 'listRow');
      row.append(element('span', c.name), element('small', `${c.channels.join(' · ')} / ${c.verdict}`));
      list.append(row);
    }
  }
  const actions = element('div', undefined, 'actions');
  actions.append(button('查看融合图谱', () => openGraph(), 'primary'),
                 button('下载报告', () => download('report', 'fission_report.md')));
  if (data.specCount) {
    actions.append(button('下载测试规格', () => download('specs', 'test_specs.json')),
                                     button('导入实测 JSON', () => $('observations').click()));
  }
  card.append(actions);
  suggestions(['定位线索是什么？', '有哪些裂变候选？', '未关联需求', '怎么测试？']);
  card.scrollIntoView({block: 'start'});
}
function showStage(box, stage, incomplete = []) {
  let passed = stage !== 'queued';
  box.replaceChildren();
  const online = $('online').checked;
  const activeStages = usingPreset() ? prebuiltStages : stages;
  const labels = online ? activeStages : {...activeStages, profile: '选取线索', review: '待复核清单'};
  for (const [key, title] of Object.entries(labels)) {
    if (!online && ['prd_semantics', 'graph_alignment'].includes(key)) {
      continue;
    }
    if (key === stage) {
      passed = false;
    }
    const partial = incomplete.includes(key);
    box.append(element('span', partial ? `${title} · 未完成` : title,
      partial ? 'incomplete' : passed ? 'complete' : key === stage ? 'active' : ''));
  }
}
async function track(id, box) {
  while (true) {
    const state = await request(`/api/jobs/${id}`);
    showStage(box, state.stage, state.result?.incompleteStages);
    if (state.error) {
      throw new Error(state.error);
    }
    if (state.result) {
      const raw = await api('graph');
      graph.load(raw);
      result = state.result;
      updateMode();
      $('sessionStatus').textContent = result.partial ? '已分析 · 部分模型步骤未完成' : result.online ? '已分析 · 模型辅助' : '已分析 · 本地检索';
      displayResult(result);
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 650));
  }
}
$('upload').onsubmit = async event => {
  event.preventDefault();
  if (busy || asking) {
    return;
  }
  const reuse = usingPreset();
  let data;
  if (reuse) {
    const card = $('cardInput').value.trim();
    if (!card) {
      return showError('请粘贴卡片链接或卡片正文。');
    }
    data = {card, online: $('online').checked};
  } else {
    if (!modelName || !$('online').checked) {
      return showError('上传 PRD 建图需要启用并配置 LLM；无模型时请使用预建图谱。');
    }
    if (!source || !prd.trim() || !inputs.slice(0, 3).every(id => $(id).value.trim())) {
      return showError('请先补全代码、PRD 和 Bug 的三个必填项。');
    }
    data = new FormData();
    data.set('engine', $('codeEngine').value);
    data.set('code', source);
    data.set('prd', prd);
    data.set('seed', JSON.stringify(seed()));
    data.set('online', $('online').checked);
  }
  busy = $('start').disabled = $('resetFields').disabled = $('fields').disabled = $('online').disabled = true;
  $('sessionStatus').textContent = '分析进行中';
  $('messages').replaceChildren();
  $('suggestions').replaceChildren();
  graph.clear();
  result = jobId = null;
  updateMode();
  message(reuse ? `使用「${preset.name}」分析 Bug 卡片` : `分析 ${source.name} · ${$('title').value}`, 'user');
  const box = element('div', undefined, 'progress');
  message('正在处理本次资料…').append(box);
  showStage(box, 'queued');
  $('conversation').scrollIntoView({block: 'nearest'});
  try {
    const submitted = await request('/api/jobs', data);
    jobId = submitted.id;
    await track(jobId, box);
    box.parentElement.firstChild.textContent = result.partial ? '已保留部分结果' : '处理完成';
  } catch (error) {
    box.parentElement.firstChild.textContent = '处理已中止';
    $('sessionStatus').textContent = '分析未完成';
    message(error.message).classList.add('warning');
    suggestions(reuse ? cardHelp : initial);
  } finally {
    busy = $('start').disabled = $('resetFields').disabled = $('fields').disabled = $('online').disabled = false;
  }
};
request('/config').then(async ({model, prebuiltGraph, uploadAvailable, engines}) => {
  modelName = model;
  for (const option of $('codeEngine').options) {
    option.disabled = !engines.includes(option.value);
    if (option.disabled) {
      option.textContent += '（未安装）';
    }
    option.defaultSelected = option.value === engines[0];
  }
  if (engines.length) {
    $('codeEngine').value = engines[0];
  }
  if (prebuiltGraph) {
    preset = prebuiltGraph;
    const option = element('option', `使用已建图谱 · ${preset.name}`);
    option.value = 'prebuilt';
    $('graphMode').prepend(option);
    $('graphMode').value = 'prebuilt';
    $('sourceMode').hidden = false;
    if (!uploadAvailable) {
      requiredChild('graphMode', '[value="upload"]').disabled = true;
      $('example').hidden = true;
    }
    $('sessionStatus').textContent = `正在载入 ${preset.name} 图谱`;
    const raw = await request('/api/graph/preset');
    graph.load(raw);
    switchPage(true);
    $('sessionStatus').textContent = `${preset.name} · 默认图谱`;
  }
  updateSource();
  if (model) {
    $('modelOption').hidden = false;
    $('online').checked = true;
  }
  updateMode();
}).catch(showError);
