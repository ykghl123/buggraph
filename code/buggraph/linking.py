"""Fuse hierarchical requirements with verified lines, not token-only edges."""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
import json
from math import log
from typing import Annotated

from pydantic import Field

from . import tasklog
from .config import Strict, Text
from .evidence import Anchor, collect, _edge
from .graph import CALLABLE, CROSS, Graph, tokens
from .prd_semantics import _visible_markdown
from .provider import ModelBudgetExceeded, ModelEvidenceError, ModelOutputError, ModelTimeout, ModelUnavailable


ALIGNMENT_METHODS = 6
ALIGNMENT_LINES = 6
ALIGNMENT_MATCHES_PER_DOC = 4
ALIGNMENT_FAILURES = {
    'unknown_document': '需求编号不在本批候选中',
    'unknown_method': '方法编号不在该需求的候选中',
    'unknown_line': '行号不在该方法提供的可引用源码中',
    'duplicate_match': '同一需求重复引用同一方法',
    'source_mismatch': '引用与索引源码不一致',
    'invalid_json': '响应不是有效 JSON',
    'schema': '响应字段或类型不符合要求',
    'prompt_limit': '输入超出请求长度限制',
    'model_output': '模型响应未通过格式或证据校验',
    'model_timeout': '模型请求超时',
    'model_unavailable': '模型服务请求失败',
    'model_budget': '模型时间预算已用完',
}


class Match(Strict):
    """Represent an alignment between a requirement and a code node."""
    document_id: int
    method_id: int
    line: int
    confidence: float = Field(ge=.85, le=1.)
    reason: Annotated[Text, Field(max_length=240)]


class Alignment(Strict):
    """Hold the model's proposed requirement-to-code matches."""
    matches: list[Match] = Field(max_length=12)


def _weight(words, frequency, size):
    return sum(1 + log((size + 1) / (frequency[t] + 1)) for t in words)


def _align(g, edition, coverage, selected, hints, client, validated, skipped=None, workers=1, progress=None):
    """Retrieve a bounded catalog per requirement, then ask for closed-set citations."""
    processed = 0

    def advance(count):
        nonlocal processed
        processed += count
        if progress:
            progress('LLM 对齐节点', processed, len(selected))

    advance(0)
    terms = {i: tokens(m['signature']+' '+m['doc']) for i,m in g.methods.items() if i in g.usable}
    source_words = {i: tokens(' '.join(g.methods[i]['features'])) for i in terms}
    combined = {i: words | source_words[i] for i, words in terms.items()}
    frequency = Counter(t for bag in combined.values() for t in bag)
    paused = None

    def request(rows):
        allowed = {r['document_id']: {m['id']: m for m in r['methods']} for r in rows}
        tasklog.info('对齐批次 documents=%s candidates=%d', ','.join(map(str, allowed)),
                     sum(map(len, allowed.values())))

        def reject(code):
            raise ModelEvidenceError(ALIGNMENT_FAILURES[code], code=code)

        def check(result):
            seen = set()
            for row in result.matches:
                pair = row.document_id, row.method_id
                if row.document_id not in allowed:
                    reject('unknown_document')
                method = allowed[row.document_id].get(row.method_id)
                if method is None:
                    reject('unknown_method')
                if row.line not in method['line_numbers']:
                    reject('unknown_line')
                if pair in seen:
                    reject('duplicate_match')
                try:
                    g.check(row.method_id, method['path'], [row.line])
                except ValueError:
                    reject('source_mismatch')
                seen.add(pair)

        answer = client.ask('graph_alignment', '逐条按原文的业务领域、适用范围、字段和操作核对候选源码。'
                            '只选有证据的直接实现；仅配置、字段同名、模块相似不能证明结果。'
                            '实现有偏差也可关联，但不可声称验收成功。每条原文最多 4 个不同方法，'
                            'document_id 必须来自本批；method_id 原样复制该 document_id 下的候选 id。'
                            'line 必须是该候选 line_numbers 中的一个整数，不能用行的序号或其他方法的行号。'
                            '同一个 (document_id, method_id) 只返回一次。低于 .85 或无法举证就省略。',
                            rows, Alignment, check)
        validated.append(len(rows))
        by_document = {}
        for row in answer.matches:
            by_document.setdefault(row.document_id, []).append(row)
        # All rows have passed the same strict checks, including rows beyond the
        # output quota. Bound publication locally instead of rejecting the batch.
        retained = []
        for doc, matches in by_document.items():
            if len(matches) > ALIGNMENT_MATCHES_PER_DOC:
                tasklog.info('对齐结果裁剪 document=%d verified=%d retained=%d',
                             doc, len(matches), ALIGNMENT_MATCHES_PER_DOC)
                matches = sorted(matches, key=lambda row: (-row.confidence, row.method_id))
            retained.extend(matches[:ALIGNMENT_MATCHES_PER_DOC])
        for row in retained:
            i, doc = row.method_id, row.document_id
            intent = coverage[doc]
            anchor = Anchor(i, row.line, g.methods[i]['lines'][row.line], intent['role'],
                            intent['domain'], intent['scope'])
            edge = _edge(g, edition, doc, anchor, 'IMPLEMENTED_BY', row.reason, row.confidence)
            edge['properties']['match_strategy'] = 'MODEL_CITATION'
            yield edge

    def record(rows, reason):
        ids = [row['document_id'] for row in rows]
        skipped.update(dict.fromkeys(ids, reason))
        tasklog.warning('跳过语义对齐 documents=%s reason=%s', ','.join(map(str, ids)), reason)

    def run_batch(rows):
        nonlocal paused
        if paused:
            record(rows, paused)
            return
        try:
            yield from request(rows)
        except (ModelOutputError, ModelTimeout, ModelUnavailable) as exc:
            if skipped is None:
                raise
            if isinstance(exc, ModelBudgetExceeded):
                paused = 'model_budget'
            elif isinstance(exc, ModelUnavailable):
                paused = 'model_unavailable'
            elif len(rows) > 1:
                # One smaller probe; if it also times out, don't queue more requests in this stage.
                tasklog.warning('语义对齐拆批 documents=%s', ','.join(str(row['document_id']) for row in rows))
                for row in rows:
                    yield from run_batch([row])
                return
            elif isinstance(exc, ModelTimeout):
                paused = 'model_timeout'
            record(rows, paused or (exc.code if exc.code in ALIGNMENT_FAILURES else 'model_output'))

    def batches():
        batch = []
        for doc in selected:
            text = g.docs[doc]
            aliases = tokens(' '.join(sorted(hints.get(doc, ()))))
            words = tokens(text)
            relevant = words | aliases

            def rank(i):
                # Prefer names/docs to common words in method bodies. Translated PRD
                # terms are search hints only, not validation evidence.
                return ((2 * _weight(relevant & terms[i], frequency, len(terms)) +
                         _weight(relevant & source_words[i], frequency, len(terms))) /
                        (1 + len(combined[i])) ** .35)

            scores = [(rank(i), i) for i in combined]
            positive = [(score, i) for score, i in scores if score > 0]
            if positive:
                catalog = sorted(positive, key=lambda item: (-item[0], item[1]))
            else:
                # A Chinese PRD and English code can have no shared tokens even
                # after query expansion. Probe a small set of documented/connected methods.
                def fallback(item):
                    _, i = item
                    degree = len(g.neighbors(i, {'CALLS'}))
                    return (-bool(g.methods[i]['doc']), -degree, i)
                catalog = sorted(scores, key=fallback)
            methods = []
            for _, i in catalog:
                lines = g.source_lines(i)
                if not lines:
                    continue
                picked = {min(lines)}
                picked.update(sorted(lines.keys() - picked, key=lambda j: (-len(tokens(lines[j]) & relevant), j))
                              [:ALIGNMENT_LINES - 1])
                m = g.methods[i]
                methods.append(dict(id=i, signature=m['signature'][:260], path=m['path'], doc=m['doc'][:260],
                                    line_numbers=sorted(picked), lines={j: lines[j][:160] for j in sorted(picked)}))
                if len(methods) == ALIGNMENT_METHODS:
                    break
            if not methods:
                advance(1)
                continue
            if len(text) > 2600:
                text = text[:1900] + '\n[中间原文略]\n' + text[-650:]
            row = dict(document_id=doc, prd=text, intent=coverage[doc], methods=methods)
            if batch and (len(batch) == 2 or len(json.dumps([*batch, row], ensure_ascii=False)) > 35500):
                yield batch
                batch = []
            batch.append(row)
        if batch:
            yield batch

    def collect(rows):
        return list(run_batch(rows))

    # Parallel callers opt in; keep at most one in-flight batch per worker
    # and emit results in PRD order to avoid changing graph node/edge references.
    with (ThreadPoolExecutor(max_workers=workers) if workers > 1 else nullcontext()) as pool:
        pending = deque()
        for batch in batches():
            if pool is None:
                yield from run_batch(batch)
                advance(len(batch))
            else:
                pending.append((pool.submit(copy_context().run, collect, batch), len(batch)))
                if len(pending) == workers:
                    future, count = pending.popleft()
                    yield from future.result()
                    advance(count)
        while pending:
            future, count = pending.popleft()
            yield from future.result()
            advance(count)


def _document_node(node, i, remap):
    labels = list(node['labels'])
    if CALLABLE.intersection(labels) or 'File' in labels:
        raise ValueError('文档图不能声明源码节点')
    p = dict(node['properties'])
    for key in ('parent_id', 'owner_id'):
        if p.get(key) is not None:
            if p[key] not in remap:
                raise ValueError(f'无效文档引用：{key}')
            p[key] = remap[p[key]]
    for kind, alias in [('Behavior', 'Rule'), ('Scenario', 'Case')]:
        if kind in labels and alias not in labels:
            labels.append(alias)
    if {'Requirement', 'Behavior', 'Scenario', 'Rule', 'Case'}.intersection(labels):
        quote = p.get('evidence')
        if isinstance(quote, str) and quote.strip():
            row = p.get('source_row', p.get('source_text', ''))
            if quote not in row and not _visible_markdown(row, quote):
                raise ValueError(f'文档节点 {i} 引文不在原文中')
            p.update(source_row=row, source_text=quote)
    return dict(node, node_id=remap[i], labels=labels, properties=p)


class AlignmentUnavailable(ValueError):
    """A new fusion graph cannot be published without a validated alignment batch."""


def join(code, document, project, *, client, hints=None, allow_partial_alignment=False,
         alignment_workers=1, progress=None):
    """Fuse code and requirement graphs using model-assisted alignment."""
    if client is None:
        raise ValueError('新建融合图必须经过 LLM 对齐；没有模型时请加载预建融合图。')
    return _join(code, document, project, client=client, hints=hints,
                 allow_partial_alignment=allow_partial_alignment,
                 alignment_workers=alignment_workers, progress=progress)


def join_local(code, document, project, *, progress=None):
    """Fuse with generic local source evidence, without model alignment or domain rules."""
    return _join(code, document, project, client=None, progress=progress)


def _join(code, document, project, *, client, hints=None, allow_partial_alignment=False,
          alignment_workers=1, progress=None):
    local = client is None
    if progress:
        progress('源码索引与校验', 0, None)
    nodes = [dict(n,node_id=n.get('node_id',n.get('id'))) for n in code['nodes']]
    edges = list(code['relationships'])
    used = {n['node_id'] for n in nodes}
    doc_ids = [n.get('node_id',n.get('id')) for n in document['nodes']]
    if len(doc_ids)!=len(set(doc_ids)) or any(type(i) is not int for i in doc_ids):
        raise ValueError('文档节点编号无效')
    offset = max(used.union(doc_ids),default=0)+1
    remap = {i:offset+j if i in used else i for j,i in enumerate(doc_ids)}
    nodes.extend(_document_node(n, i, remap) for i,n in zip(doc_ids,document['nodes'],strict=True))
    for edge in document['relationships']:
        edges.append(dict(edge,from_id=remap[edge['from_id']],to_id=remap[edge['to_id']]))
    raw: dict = dict(nodes=nodes,relationships=edges)
    g = Graph(raw,project.source_root,suffixes=project.suffixes,exclude=project.exclude_unreviewed)
    edition = project.mode.removeprefix('dual_')
    if progress:
        progress('收集本地证据', 0, None)
    extra, coverage = collect(g, used, edition)
    skipped = {} if allow_partial_alignment else None
    validated = []
    if client is not None:
        selected = list(g.docs)
        if not g.usable or not selected:
            raise AlignmentUnavailable('没有可供 LLM 对齐的需求节点或源码方法。')
        merged_hints = {remap[i]: words for i, words in (hints or {}).items() if i in remap}
        extra.extend(_align(g, edition, coverage, selected, merged_hints, client, validated, skipped,
                            alignment_workers, progress))
        if not validated:
            raise AlignmentUnavailable('LLM 对齐没有通过校验的批次，未生成融合图。')
    if progress:
        progress('组装融合图', 0, None)
    cross = [e for e in extra if e['type'] in CROSS]
    for edge in extra:
        if edge['from_id'] in coverage:
            counts = coverage[edge['from_id']]['links']
            counts[edge['type']] = counts.get(edge['type'], 0) + 1
    edges.extend(extra)
    unmatched = sorted(g.docs.keys() - {edge['from_id'] for edge in cross})
    raw['metadata'] = dict(total_nodes=len(nodes),total_relationships=len(edges),
                           document_id_map=remap,
                           document_node_ids=sorted(remap.values()),
                           unmatched=unmatched,
                           cross_strategies=dict(Counter(e['properties']['match_strategy'] for e in cross)),
                           pending_cross_links=sum(e['properties'].get('review_status') == 'pending' for e in extra),
                           added_relations=dict(Counter(e['type'] for e in extra)), coverage=coverage,
                           mode=project.mode, strategy='field_operation_source_evidence',
                           validated_alignment_batches=len(validated),
                           projects=sorted({n['properties']['source_project'] for n in code['nodes']
                                            if n.get('properties', {}).get('source_project')}),
                           prd=document.get('metadata', {}),
                           pending_semantic_relations=document.get('metadata', {}).get('pending_semantic_relations', 0),
                           score_note='Ranking weights only, not acceptance or defect probabilities.')
    if local:
        raw['metadata'].update(fusion_mode='local', llm_aligned=False)
    if skipped:
        raw['metadata']['alignment_skipped'] = [dict(document_id=i, reason=reason) for i, reason in sorted(skipped.items())]
    return raw
