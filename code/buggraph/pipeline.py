"""Prepare graph inputs and report the results of regression analysis."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from unicodedata import category
from uuid import uuid4

from .analysis import describe, locate, review
from .config import Project, Seed, read_json, snapshot, write
from .expansion import expand
from .evidence import artifact_path
from .graph import Graph
from .linking import join
from .provider import Client, ModelOutputError, ModelTimeout, ModelUnavailable, model_failure_reason


def _repositories(project, files):
    """Namespace independent CGR exports without inventing calls between repositories."""
    nodes, edges, used = [], [], set()
    for repo, path in project.repositories.items():
        files['graph/'+repo] = path
        part = read_json(path)
        ids = [n.get('node_id', n.get('id')) for n in part['nodes']]
        if any(type(i) is not int for i in ids) or len(set(ids)) != len(ids):
            raise ValueError(f'{repo}: 代码节点编号无效')
        offset = max(used.union(ids), default=0)+1
        mapping = {i: offset+j if i in used else i for j, i in enumerate(ids)}
        used.update(mapping.values())
        for i, n in zip(ids, part['nodes'], strict=True):
            props = dict(n.get('properties', {}), source_project=repo)
            if props.get('path'):
                rel = Path(props['path'])
                if rel.is_absolute() or '..' in rel.parts:
                    raise ValueError(f'{repo}: 非法仓库相对路径')
                props['path'] = (Path(repo)/rel).as_posix()
            nodes.append(dict(n, node_id=mapping[i], properties=props))
        for edge in part['relationships']:
            row = dict(edge, from_id=mapping[edge['from_id']], to_id=mapping[edge['to_id']])
            if 'relationship_id' in row or 'id' in row:
                row['relationship_id'] = f"{repo}:{row.get('relationship_id', row.get('id'))}"
            edges.append(row)
    return dict(nodes=nodes, relationships=edges)


def inputs(project, *, client=None, progress=lambda stage: None, on_document=None):
    """Load or build the graphs and record the input artifacts.

    Args:
        project: Analysis project configuration.
        client: Optional model client for document extraction and alignment.
        progress: Callback that receives stage labels.
        on_document: Optional callback for the prepared document graph.
    """
    files = {'seed': project.seed}
    if project.mode in project.documents and (project.mode != 'dual_semantic' or client is None):
        raise ValueError('新建融合图需要 [documents].dual_semantic 和 LLM；请使用 run --inference online/offline，'
                         '或通过 [graphs] 加载预建融合图。')
    if project.repositories and project.mode not in project.graphs:
        raw = _repositories(project, files)
    else:
        files['graph'] = project.graph
        raw = read_json(project.graph)
    if not isinstance(raw,dict) or not isinstance(raw.get('nodes'),list):
        raise ValueError('需要 CGR 导出图')
    # Files used for evidence must participate in the same integrity snapshot.
    for n in raw['nodes']:
        if project.mode in project.documents and 'File' in n['labels'] and n['properties'].get('path'):
            path = n['properties']['path']
            artifact = artifact_path(project.source_root, path, project.suffixes)
            if artifact:
                files['source/'+path] = artifact
        if not {'Method','Function'}.intersection(n['labels']):
            continue
        rel = Path(n['properties']['path'])
        source = (project.source_root/rel).resolve(strict=True)
        if (rel.is_absolute() or '..' in rel.parts or not source.is_relative_to(project.source_root)
                or source.suffix not in project.suffixes or not source.is_file()):
            raise ValueError('图节点指向未授权源码')
        files['source/'+rel.as_posix()] = source
    if project.mode in project.documents:
        files['document'] = project.documents[project.mode]
    before = snapshot(files)
    if 'document' in files:
        path = files['document']
        if path.suffix.lower() == '.json':
            doc = read_json(path)
        else:
            from .prd_graph import parse_document
            progress('prd_semantics')
            doc = parse_document(path.read_text(encoding='utf-8-sig'), path.name, client=client)
        if on_document is not None:
            on_document(doc)
        progress('merge')
        raw = join(raw, doc, project, client=client)
    g = Graph(raw,project.source_root,exclude=project.exclude_unreviewed,
              suffixes=project.suffixes,pairs=project.pairs)
    if not g.usable:
        raise ValueError('无可分析源码节点')
    if project.mode=='code_only' and (g.docs or g.cross or any(
            {'Document','TextBlock','Rule','Case','Requirement','AcceptanceCase'}.intersection(n['labels'])
            for n in raw['nodes'])):
        raise ValueError('纯代码模式禁止混入文档图或跨图边')
    if project.mode!='code_only' and (not g.docs or not any(g.cross.values())):
        raise ValueError('双图模式未找到可定位的方法证据，请核对需求、字段与操作或指定已合并图')
    return g,Seed.model_validate(read_json(project.seed)),files,before,raw


def summary(g):
    """Summarize the graph's node, method, document, and link coverage."""
    return dict(nodes=len(g.nodes),methods=len(g.methods),eligible=len(g.usable),documents=len(g.docs),
                links=sum(map(len,g.cross.values())),unmatched=[i for i in g.docs if not g.cross.get(i)])


# Only use explicit inputs, and mask recognizable credentials in the Markdown copy.
_REDACTED = '[REDACTED]'
_SECRET_KEY = (r'(?:[a-z0-9]+[_-])*(?:api[_-]?key|password|passwd|authorization|'
               r'client[_-]?secret|private[_-]?key|secret|token)')
_SECRET_FIELD = re.compile(_SECRET_KEY, re.I)
_SECRET_ASSIGNMENT = re.compile(
    rf'''(\b{_SECRET_KEY}\b["']?[ \t]*[:=][ \t]*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}}]+)''',
    re.I,
)
_SECRET_VALUE = re.compile(
    r'\b(?:Bearer|Basic) +[\w./+=~-]+|\b(?:sk-|gh[pousr]_)[\w-]{16,}|\bAKIA[A-Z0-9]{16}\b'
    r'|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----', re.I,
)


def _redact(text):
    return _SECRET_ASSIGNMENT.sub(r'\g<1>' + _REDACTED, _SECRET_VALUE.sub(_REDACTED, text))


def _visible(text):
    return ''.join(json.dumps(c, ensure_ascii=True)[1:-1]
                   if c not in '\n\t' and category(c) in {'Cc', 'Cf', 'Cs'} else c for c in text)


def _inline(value):
    text = _visible(_redact(str(value))).replace('\n', r'\n').replace('\t', r'\t')
    fence = '`' * (1 + max(map(len, re.findall(r'`+', text)), default=0))
    pad = ' ' if text[:1] in (' ', '`') or text[-1:] in (' ', '`') else ''
    return f'{fence}{pad}{text}{pad}{fence}' if text else '（空）'


def _prose(value):
    text = _visible(' '.join(_redact(str(value)).split()))
    return re.sub(r'([\\`*_~\[\]<>&#|@:])', r'\\\1', text)


def _block(text, language):
    fence = '`' * max(3, 1 + max(map(len, re.findall(r'`+', text)), default=0))
    return ['', fence + language, _visible(text), fence, '']


def _report_json(value):
    if isinstance(value, dict):
        return {_redact(k): _REDACTED if _SECRET_FIELD.fullmatch(k) else _report_json(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return list(map(_report_json, value))
    return _redact(value) if isinstance(value, str) else value


def _node(g, i):
    if g is not None:
        if i in g.methods:
            return f"{_inline(g.methods[i]['signature'])} (#{i})"
        if i in g.nodes:
            node = g.nodes[i]
            props = node['properties']
            label = '/'.join(node['labels']) or '节点'
            name = next((props[k] for k in ('requirement_id', 'case_id', 'name')
                         if isinstance(props.get(k), str) and props[k]), None)
            return f'{_inline(label)}{(" " + _inline(name)) if name else ""} (#{i})'
    return f'节点 #{i}' if type(i) is int else f'节点 {_inline(i)}'


def _edge(g, index, kind=None, reverse=None):
    details = [f"{_inline(kind)} #{index}" if kind else f'#{index}']
    if reverse is not None:
        details.append('反向' if reverse else '正向')
    if g is not None:
        props = g.edges.get(index, {}).get('properties', {})
        if isinstance(props.get('match_strategy'), str):
            details.append(_inline(props['match_strategy']))
        if type(props.get('confidence')) in (int, float):
            details.append(f"置信度 {props['confidence']}")
        if index in g.pending:
            details.append('待审')
    return ' · '.join(details)


def _path_text(g, path):
    nodes, steps = path.get('nodes', []), path.get('steps', [])
    if not nodes:
        return '无路径'
    pending = '（含待审边）' if path.get('unreviewed') else ''
    if len(nodes) != len(steps) + 1:
        return ' → '.join(_node(g, i) for i in nodes) + '（缺少边明细）' + pending
    route = [_node(g, nodes[0])]
    for a, b, step in zip(nodes, nodes[1:], steps):
        if 'inferred' in step:
            reason = step['inferred']
            detail = ' · '.join(_inline(v) for k in ('kind', 'tokens', 'package', 'pair', 'types')
                                if (v := reason.get(k)) is not None)
            description = f'推断（非图边）：{detail}'
        else:
            description = '图中边：' + _edge(g, step['edge_index'], step['type'], step['reverse'])
            alternatives = []
            for index in step.get('parallel_edges', ()):
                edge = g.edges.get(index) if g is not None else None
                if edge and {a, b} == {edge['from_id'], edge['to_id']}:
                    alternatives.append(_edge(g, index, edge['type'], edge['from_id'] != a))
                elif g is None:
                    alternatives.append(f'#{index}')
            if alternatives:
                description += '；并行边：' + '、'.join(alternatives)
        route.extend((f' → [{description}] → ', _node(g, b)))
    return ''.join(route) + pending


def _representatives(paths):
    """Shortest route per evidence kind and pending status; keep first on ties."""
    chosen = {}
    for path in paths:
        key = bool(path.get('unreviewed')), any('inferred' in s for s in path.get('steps', ()))
        if key not in chosen or path['hops'] < chosen[key]['hops']:
            chosen[key] = path
    return [chosen[key] for key in sorted(chosen)]


def _evidence(g, row):
    if 'evidence_lines' not in row:
        return []
    if g is None:
        return ['- 源码证据：未提供源码索引，无法核对引用。']
    i, path, numbers = row.get('code_node_id'), row.get('path'), row['evidence_lines']
    try:
        g.check(i, path, numbers)
    except ValueError:
        return ['- 源码证据：引用与源码索引不一致，未展示。']
    numbers = sorted(set(numbers))
    source = g.source_lines(i)
    excerpt = '\n'.join(f'{n} | {source[n]}' for n in numbers)
    language = {'.py': 'python', '.java': 'java', '.go': 'go'}.get(Path(path).suffix, 'text')
    return [f"- 源码证据：{_inline(path)} · 第 {', '.join(map(str, numbers))} 行",
            *_block(_redact(excerpt), language)]


def _constant_clues(g, row):
    method = g.methods.get(row.get('code_node_id')) if g is not None else None
    if not method:
        return []
    path, indexed = method['path'], method['constants']
    numbers = {n for match in row.get('constant_matches', ())
               if type(n := match.get('line')) is int and n in indexed
               and match.get('path', path) == path and match.get('declaration') == indexed[n]}
    return [f'  - 索引常量线索（检索匹配，非模型引用）：{_inline(f"{path}:{n}")} · {_inline(indexed[n])}'
            for n in sorted(numbers)]


def _trigger(g, route, candidate):
    if g is None:
        return ' → '.join(_node(g, i) for i in route) + '（未核对调用边）'
    if len(route) not in (1, 2) or route[-1] != candidate or any(i not in g.methods for i in route):
        return '未能与候选方法核对'
    refs = []
    if len(route) == 2:
        start, end = route
        calls = [k for i, k in g.neighbors(start, {'CALLS'}, 'out') if i == end]
        if not calls:
            return '未能核对正向调用边'
        refs = [min(calls, key=lambda k: (k in g.pending, k))]
    return _path_text(g, g.path(route, refs))


def report(seed, loc, p, x, v, g: Graph | None = None):
    """Render the regression analysis and evidence as Markdown.

    Args:
        seed: Original defect report.
        loc: Suspected root locations.
        p: Defect profile and analysis status.
        x: Candidate expansion results.
        v: Candidate review results.
        g: Optional graph used to enrich evidence references.
    """
    lines = ['# ' + _prose(seed.title), '',
             f"分析状态：{_inline(p['status'])}。本报告没有执行被测程序。", '',
             '## 检索与定位', '']
    rejected = loc.get('rank_rejected', [])
    if loc.get('rank_status') == 'REQUEST_FAILED':
        lines += ['模型定位请求失败；以下仅为静态检索线索，不是根因结论。', '']
    elif loc.get('rank_status') == 'INSUFFICIENT_EVIDENCE':
        lines += ['模型完成定位但未找到足够的源码证据；以下仅为静态检索线索。', '']
    elif loc.get('rank_status') == 'PARTIAL':
        lines += [f'模型定位部分完成：保留 {len(loc["roots"])} 条通过校验的假设，另有 {len(rejected)} 条未通过校验。', '']
    for c in loc['candidates']:
        lines += [f"- {_inline(c['method_name'])} · 检索分 {c['score']}",
                  f"  - 检索路径：{_path_text(g, c['trace_path'])}", *_constant_clues(g, c)]
    if not loc['candidates']:
        lines += ['没有检索到相关方法。']
    lines.append('')
    for root in loc['roots']:
        name = root.get('method_name') or root.get('code_node_id', '未知')
        lines += [f'### 定位假设：{_inline(name)}', '',
                  f"- 解释：{_prose(root['root_cause_explanation'])}"]
        if root.get('confidence') is not None:
            lines.append(f"- 置信度：{root['confidence']}")
        lines.extend(_evidence(g, root))
        if lines[-1]:
            lines.append('')
    if p.get('business_invariant'):
        lines += ['业务契约：' + _prose(p['business_invariant']), '']
    else:
        lines += ['没有模型证据时只提供回归范围，不推断缺陷。', '']
    lines += ['## 影响范围', '',
              f"扫描 {x['methods_scanned']}，去重召回 {x['unique_recalled']}，保留 {len(x['candidates'])}。", '']
    for channel, stats in x['stats'].items():
        selected = f"，保留 {stats['selected']}" if 'selected' in stats else ''
        lines.append(f"- {_inline(channel)}：召回 {stats['recalled']}{selected}")
    if x['stats']:
        lines.append('')
    lines += ['## 审核与测试计划', '', '图路径是检索线索，审核结论不代表实测。', '']
    if v.get('warning'):
        lines += ['审核提示：' + _prose(v['warning']), '']
    if not x['candidates']:
        lines += ['没有待审核候选。', '']
    for c, f in zip(x['candidates'], v['findings'], strict=True):
        i = c.get('code_node_id')
        if i is not None and f.get('code_node_id', i) != i:
            raise ValueError('候选与审核节点不一致')
        lines += [f"### {_inline(c['method_name'])}", '', f"- 审核结论：{_inline(f['verdict'])}"]
        method = g.methods.get(i) if g is not None else None
        if method:
            lines.append(f"- 候选源码：{_inline(method['path'])}")
        if f.get('category'):
            lines.append(f"- 类别：{_inline(f['category'])}")
        if f.get('confidence') is not None:
            lines.append(f"- 置信度：{f['confidence']}")
        for channel in c['channels']:
            paths = c.get('graph_paths', {}).get(channel, [])
            representatives = _representatives(paths)
            count = f'代表路径（{len(representatives)}/{len(paths)}）' if paths else '无记录路径'
            lines += [f'- {_inline(channel)} · {count}',
                      *(f'  - {_path_text(g, path)}' for path in representatives)]
        for key, label in [('disproof', '反证'), ('explanation', '解释')]:
            if f.get(key):
                lines.append(f'- {label}：{_prose(f[key])}')
        lines.extend(_evidence(g, f))
        if f.get('trigger_path'):
            lines.append('- 触发路径：' + _trigger(g, f['trigger_path'], i))
        if spec := f.get('test_spec'):
            lines.append(f"- 待执行：{_inline(spec['spec_id'])}（报告中的明显凭据已遮盖）")
            if spec.get('contrast') is not None:
                lines.append('- 同一输入的对照：`expected_observation` 是契约预期；'
                             '`predicted_observation` 是模型预测，未执行、并非实测。')
            lines.extend(_block(json.dumps(_report_json(spec), ensure_ascii=False, indent=2), 'json'))
        if lines[-1]:
            lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def run(project: Project, *, inference='none', client=None, progress=lambda stage: None,
        allow_partial_review=False, allow_partial_analysis=False, on_graph=None):
    """Run the configured regression analysis and write its artifacts.

    Args:
        project: Analysis project configuration.
        inference: Inference mode to use for the analysis.
        client: Optional model client for inference.
        progress: Callback that receives stage labels.
        allow_partial_review: Whether to retain results from incomplete candidate review.
        allow_partial_analysis: Whether to retain results from incomplete analysis.
        on_graph: Optional callback for the prepared graph.
    """
    if inference not in {'none','offline','online'}:
        raise ValueError('未知推理模式')
    base = project.runs/project.project
    if (base.is_symlink() or (base/'cache').is_symlink() or base.resolve().is_relative_to(project.source_root)
            or project.source_root.is_relative_to(base.resolve())):
        raise ValueError('输出或缓存目录不能是符号链接')
    if inference!='none' and not client:
        if not project.model:
            raise ValueError('模型模式需要在项目配置中声明 model')
        client = Client(model=project.model,offline=inference=='offline',config_path=project.model_config_file,
                        cache=base/'cache')
    documents = []
    g,seed,files,before,raw = inputs(project, client=client, progress=progress, on_document=documents.append)
    if on_graph is not None:
        on_graph(raw)
    out = base/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+uuid4().hex[:10])
    out.mkdir(parents=True,exist_ok=False)
    warnings, incomplete = [], []
    try:
        write(out/'00_seed.json',seed.model_dump())
        if 'document' in files:
            write(out/'prd_graph.json', documents.pop())
            write(out/'merged_graph.json',raw)
        progress('locate')
        try:
            loc = locate(g,seed,project.top_k,client)
        except (ModelOutputError, ModelTimeout, ModelUnavailable) as exc:
            if not allow_partial_analysis:
                raise
            warnings.append(f'模型定位未完成（{model_failure_reason(exc)}），已保留静态检索线索。')
            incomplete.extend(['locate', 'profile', 'review'])
            loc = locate(g,seed,project.top_k)
            client_for_review = None
        else:
            client_for_review = client
            if loc.get('rank_status') == 'PARTIAL':
                warnings.append(f"模型定位部分完成：保留 {len(loc['roots'])} 条通过源码证据校验的假设，"
                                f"{len(loc.get('rank_rejected', []))} 条未通过校验。")
                incomplete.append('locate')
            elif loc.get('rank_status') == 'INSUFFICIENT_EVIDENCE':
                warnings.append('模型已完成定位但未找到足够的源码证据；后续使用静态检索候选扩展，不将其视为根因。')
                client_for_review = None
            elif loc.get('rank_status') == 'REQUEST_FAILED':
                reason = {
                    'invalid_json': '响应不是单个合法 JSON 对象',
                    'schema_validation_failed': '响应字段结构不符合要求',
                    'missing_field': '响应缺少必需字段',
                    'invalid_field_type': '响应字段类型不正确',
                    'model_timeout': '模型请求超时',
                    'model_budget_exceeded': '模型时间预算已用完',
                    'model_unavailable': '模型服务不可用',
                    'prompt_limit': '输入超出模型长度限制',
                }.get(loc.get('rank_error'), '模型响应或证据校验失败')
                warnings.append(f'模型定位请求未完成（{reason}）；已降级为静态检索，并继续可用的本地分析。')
                incomplete.append('locate')
                client_for_review = None
        write(out/'01_localization.json',loc)
        progress('profile')
        try:
            p = describe(g,seed,loc,client_for_review)
        except (ModelOutputError, ModelTimeout, ModelUnavailable) as exc:
            if not allow_partial_analysis:
                raise
            warnings.append(f'缺陷画像未完成（{model_failure_reason(exc)}），已保留定位假设和静态回归线索。')
            incomplete.extend(['profile', 'review'])
            p = dict(anchors=[c['code_node_id'] for c in loc['roots']],
                     static_feature_queries=[], status='HYPOTHESIS_ONLY')
            client_for_review = None
        write(out/'02_defect_profile.json',p)
        progress('expand')
        x = expand(g,loc,p,project.top_m) if p['anchors'] else dict(
            methods_scanned=len(g.methods),unique_recalled=0,candidates=[],stats={})
        write(out/'03_fission_candidates.json',x)
        progress('review')
        v = review(g,seed,p,x,client_for_review,allow_partial=allow_partial_review)
        write(out/'04_verified_findings.json',v)
        write(out/'test_specs.json',dict(version=1,specs=[r['test_spec'] for r in v['findings'] if r['test_spec']]))
        progress('report')
        write(out/'fission_report.md',report(seed,loc,p,x,v,g))
    finally:
        after = snapshot(files)
        write(out/'integrity.json',dict(before=before,after=after,unchanged=before==after))
        if before!=after:
            raise RuntimeError('运行期间输入发生变化，结果不可用')
    status = 'partial_analysis' if warnings else 'partial_review' if v.get('warning') else 'complete'
    write(out/'manifest.json',dict(version=1,project=project.project,mode=project.mode,graph=summary(g),
          inference=inference,top_k=project.top_k,top_m=project.top_m,exclude_unreviewed=project.exclude_unreviewed,
          requests=client.requests if client else [],status=status,
          **({'warnings': warnings, 'incomplete_stages': incomplete} if warnings else {})))
    return out
