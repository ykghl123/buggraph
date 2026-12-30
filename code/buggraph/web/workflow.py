"""Adapt the existing analysis outputs for the local question and graph views."""
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import pipeline
from ..codebuild import SUFFIXES
from ..config import Project, Seed, read_json, write
from ..expansion import A, B, C, D, E
from ..graph import CROSS
from ..linking import ALIGNMENT_FAILURES, AlignmentUnavailable, join
from ..evidence import SUPPORT
from ..provider import Client
from .ingest import InputError, code_graph, document_graph, extract

CHANNELS = {A: '调用关系', B: '相似代码', C: '同级方法', D: '共享数据', E: '关联需求'}
VERDICTS = {'NOT_REVIEWED': '待复核', 'INSUFFICIENT_EVIDENCE': '证据不足',
            'REJECTED_SAFE': '已排除', 'SUSPECTED_MEDIUM': '模型怀疑', 'CONFIRMED_HIGH': '模型高置信'}
WEB_MODEL_REQUEST_SECONDS = 45
WEB_MODEL_BUDGET_SECONDS = 180


def graph_view(raw, profile, candidates, *, prebuilt=False):
    """Use merged IDs for every view, including when code/doc IDs had collided."""
    metadata = raw['metadata']
    document_ids = metadata.get('document_node_ids')
    if document_ids is None:
        document_ids = metadata.get('document_id_map', {}).values()
    docs = set(document_ids)
    nodes, edges = [], []
    selected = {c['code_node_id'] for c in candidates}
    for node in raw['nodes']:
        key, label, props = node['node_id'], node['labels'][0], node['properties']
        text = props.get('source_text') or props.get('docstring') or ''
        name = props.get('name') or text.strip() or props.get('path') or label
        if label == 'Project' and not prebuilt:
            name = '上传的代码库'
        tag = props.get('requirement_id') or props.get('case_id') or ''
        if tag and name != tag:
            name = f'{tag} · {name}'
        role = 'anchor' if key in profile['anchors'] else 'candidate' if key in selected else ''
        path = props.get('path') or ''
        nodes.append(dict(id=key, group='prd' if key in docs else 'code', kind=label,
                          name=name[:180], path='' if Path(path).is_absolute() else path,
                          line=props.get('start_line'), text=text[:1600], role=role,
                          pending=props.get('review_status') == 'pending',
                          searchable=bool({'Requirement', 'AcceptanceCase', 'Rule', 'Case', 'Behavior', 'Scenario'}
                                          & set(node['labels']))))
    for edge in raw['relationships']:
        props = edge.get('properties', {})
        pending = props.get('review_status') in ('pending', 'unreviewed') or props.get('depends_on_unreviewed_edge', False)
        item = dict(a=edge['from_id'], b=edge['to_id'], kind=edge['type'], pending=pending)
        if isinstance(props.get('evidence'), str):
            item['quote'] = props['evidence']
        if edge['type'] in CROSS | SUPPORT:
            evidence = props.get('evidence', {})
            item.update(cross=edge['type'] in CROSS, terms=evidence.get('shared_terms', []),
                        confidence=props.get('confidence'), strategy=props.get('match_strategy'),
                        path=evidence.get('path'), line=evidence.get('line'),
                        code=evidence.get('code'), reason=evidence.get('reason'), quote=evidence.get('quote'),
                        route=props.get('call_path'), source=props.get('source'), field=props.get('field'))
        edges.append(item)
    return dict(nodes=nodes, edges=edges)


def analyze(upload, tools, model, progress):
    """Analyze a fresh upload or reuse a prebuilt graph.

    Args:
        upload: Validated job inputs or prebuilt graph reference.
        tools: Available graph-building tools.
        model: Optional model selection and configuration path.
        progress: Callback that receives stage updates.
    """
    if upload.get('graph_path'):
        return analyze_prebuilt(upload, model, progress)
    if not model:
        raise InputError('上传源码和 PRD 新建融合图必须启用 LLM；没有模型时请使用预建图。')
    seed = Seed.model_validate(upload['seed'])
    cgr, _ = tools
    with TemporaryDirectory(prefix='bugseed-') as tmp:
        folder = Path(tmp).resolve()
        repo = folder / 'repo'
        progress('code')
        count = extract(repo, upload['name'], upload['code'])
        engine = upload.get('engine', 'cgr')
        code = code_graph(cgr, folder, engine)
        if not any({'Method', 'Function'} & set(n['labels']) for n in code['nodes']):
            raise InputError('没有索引到函数或方法，请确认上传的是完整的业务源码。')
        progress('prd')
        client = Client(model=model[0], config_path=model[1], cache=folder/'model-cache', offline=False,
                        request_timeout=WEB_MODEL_REQUEST_SECONDS, budget_seconds=WEB_MODEL_BUDGET_SECONDS)
        online_client = client
        incomplete = []
        progress('prd_semantics')
        doc = document_graph(upload['prd'], client=client)
        if doc['metadata'].get('semantic_stop_reason'):
            raise InputError('PRD 模型阶段未完成，无法继续 LLM 对齐；请重试或使用预建融合图。')
        progress('merge')
        write(folder / 'seed.json', seed.model_dump())
        edition = 'dual_semantic'
        project = Project(project='web', source_root=repo, runs=folder / 'runs', seed=folder / 'seed.json',
                          graphs={'code_only': folder / 'code.json', edition: folder / 'merged.json'},
                          mode=edition, suffixes=SUFFIXES, model=model[0] if model else None,
                          model_config_file=model[1] if model else None)
        progress('graph_alignment')
        try:
            merged = join(code, doc, project, client=client, allow_partial_alignment=True)
        except AlignmentUnavailable as exc:
            raise InputError(str(exc)) from exc
        meta = merged['metadata']
        strategies = meta['cross_strategies']
        links = sum(strategies.values())
        pending_rules = doc['metadata'].get('pending_semantic_relations', 0)
        pending_links = meta['pending_cross_links']
        warnings = doc['metadata'].get('warnings', [])[:4]
        semantic_warning = doc['metadata'].get('semantic_warning')
        if semantic_warning:
            warnings.append(semantic_warning)
            incomplete.append('prd_semantics')
        skipped = meta.get('alignment_skipped', [])
        if skipped:
            incomplete.append('graph_alignment')
            by_id = {node['node_id']: node['properties'] for node in merged['nodes']}
            details = []
            for item in skipped[:4]:
                i = item['document_id']
                props = by_id[i]
                label = props.get('requirement_id') or props.get('case_id') or f'节点 {i}'
                details.append(f'{label}：{ALIGNMENT_FAILURES[item["reason"]]}')
            more = '；其余未完成项已省略' if len(skipped) > 4 else ''
            warnings.append(f'双图语义对齐有 {len(skipped)} 项未完成（{"；".join(details)}{more}）。'
                            '已保留本地图谱和有效的跨图关联。')
            if any(item['reason'] in ('model_budget', 'model_unavailable') for item in skipped):
                online_client = None
                incomplete.extend(['locate', 'profile', 'review'])
        if not links:
            # A disconnected pair is useful for inspection but is NOT a dual-graph run.
            project.mode = 'code_only'
            warnings.append('没有可用于定位的跨图关系，本次只按代码检索。请在 PRD 正文和 Bug 中补充业务术语或对应的方法名。')
        else:
            write(project.graph, merged)
        out = pipeline.run(project, inference='online' if online_client else 'none', client=online_client,
                           progress=progress, allow_partial_review=True, allow_partial_analysis=True)
        loc = read_json(out / '01_localization.json')
        profile = read_json(out / '02_defect_profile.json')
        expansion = read_json(out / '03_fission_candidates.json')
        review = read_json(out / '04_verified_findings.json')
        reviewed = review['findings']
        specs = read_json(out / 'test_specs.json')
        manifest = read_json(out / 'manifest.json')
        analysis_warnings = manifest.get('warnings', [])
        warnings.extend(analysis_warnings)
        incomplete.extend(manifest.get('incomplete_stages', []))
        model_stages = [call['stage'] for call in client.requests] if client else []
        candidates = [dict(id=c['code_node_id'], name=c['method_name'],
                           channels=[CHANNELS[k] for k in c['channels']], verdict=VERDICTS[r['verdict']],
                           reason=r.get('explanation', ''), disproof=r.get('disproof', ''))
                      for c, r in zip(expansion['candidates'], reviewed, strict=True)]
        if not loc['candidates']:
            warnings.append('没有检索到相关方法。请给 Bug 补充能在需求或方法签名中找到的关键词，再重新分析。')
        elif online_client and not loc['roots'] and not analysis_warnings:
            warnings.append('模型未找到足够的根因证据，未生成画像或测试规格。下方仅展示检索线索。')
        graph = graph_view(merged, profile, expansion['candidates'])
        report = (out / 'fission_report.md').read_text(encoding='utf-8')
        report += '\n## 需求图与跨图证据\n\n'
        report += f'代码构图：{engine}。\n'
        report += '用于定位的跨图边：' + ('、'.join(f'{k} {n}' for k, n in strategies.items()) or '无') + '。\n'
        report += (f"文件证据 {meta['added_relations'].get('SOURCE_EVIDENCE', 0)} 条，"
                   f'待审跨功能关系 {pending_rules} 条，待审配置或同字段线索 {pending_links} 条；不用于本次定位。\n')
        if warnings:
            report += '\n## 分析提示\n\n' + '\n'.join(f'- {pipeline._prose(w)}' for w in warnings) + '\n'
        if review.get('warning'):
            warnings.append(review['warning'])
            incomplete.append('review')
        return dict(title=seed.title, engine=engine, online=bool(client), modelStages=model_stages, partial=bool(incomplete),
                    incompleteStages=incomplete, files=count, links=links,
                    linkStrategies=strategies, pendingRules=pending_rules, pendingLinks=pending_links,
                    methods=expansion['methods_scanned'], unmatched=len(merged['metadata']['unmatched']),
                    rules=len(loc['rules']), locations=loc['candidates'], roots=loc['roots'],
                    profile=profile, candidates=candidates, warnings=warnings,
                    graph=graph, report=report, specs=specs)


def analyze_prebuilt(upload, model, progress):
    """Analyze a trusted, already fused graph against its existing source tree."""
    seed = Seed.model_validate(upload['seed'])
    graph_path, source_root = upload['graph_path'], upload['source_root']
    progress('graph')
    with TemporaryDirectory(prefix='bugseed-prebuilt-') as tmp:
        folder = Path(tmp).resolve()
        seed_path = folder / 'seed.json'
        write(seed_path, seed.model_dump())
        project = Project(project='prebuilt', source_root=source_root, runs=folder / 'runs',
                          seed=seed_path, graphs={'dual_semantic': graph_path},
                          mode='dual_semantic', suffixes=SUFFIXES)
        client = Client(model=model[0], config_path=model[1], cache=folder/'model-cache', offline=False,
                        request_timeout=WEB_MODEL_REQUEST_SECONDS, budget_seconds=WEB_MODEL_BUDGET_SECONDS) if model else None
        inputs = []
        out = pipeline.run(project, inference='online' if client else 'none', client=client,
                           progress=progress, allow_partial_review=True,
                           allow_partial_analysis=True, on_graph=inputs.append)
        raw = inputs.pop()
        metadata = raw.get('metadata', {})
        loc = read_json(out / '01_localization.json')
        profile = read_json(out / '02_defect_profile.json')
        expansion = read_json(out / '03_fission_candidates.json')
        review = read_json(out / '04_verified_findings.json')
        specs = read_json(out / 'test_specs.json')
        manifest = read_json(out / 'manifest.json')
        incomplete = manifest.get('incomplete_stages', [])
        warnings = manifest.get('warnings', [])
        candidates = [dict(id=c['code_node_id'], name=c['method_name'],
                           channels=[CHANNELS[k] for k in c['channels']],
                           verdict=VERDICTS[r['verdict']],
                           reason=r.get('explanation', ''), disproof=r.get('disproof', ''))
                      for c, r in zip(expansion['candidates'], review['findings'], strict=True)]
        if review.get('warning'):
            warnings.append(review['warning'])
            incomplete.append('review')
        if not loc['candidates']:
            warnings.append('没有检索到相关方法。可在 Bug 卡片中补充关键业务术语、接口名或操作步骤。')
        elif client and not loc['roots'] and not incomplete:
            warnings.append('模型未找到足够的根因证据，本次仅展示检索线索。')
        graph = graph_view(raw, profile, expansion['candidates'], prebuilt=True)
        return dict(title=seed.title, online=bool(client),
                    modelStages=[call['stage'] for call in client.requests] if client else [],
                    partial=bool(incomplete), incompleteStages=incomplete,
                    prebuilt=True, links=manifest['graph']['links'],
                    linkStrategies=metadata.get('cross_strategies', {}),
                    pendingRules=metadata.get('pending_semantic_relations', 0),
                    pendingLinks=metadata.get('pending_cross_links', 0),
                    methods=expansion['methods_scanned'], unmatched=len(manifest['graph']['unmatched']),
                    rules=len(loc['rules']), locations=loc['candidates'], roots=loc['roots'],
                    profile=profile, candidates=candidates, warnings=warnings, graph=graph,
                    report=(out / 'fission_report.md').read_text(encoding='utf-8'), specs=specs)
