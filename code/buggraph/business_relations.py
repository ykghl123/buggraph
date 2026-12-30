"""Conservative feature links from the PRD graph, never from the seed or source code."""
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
import math
import re
from typing import Annotated, Any, Literal
from unicodedata import normalize

from pydantic import Field

from .config import Strict, Text
from .graph import HIERARCHY, tokens
from .provider import ModelEvidenceError, ModelOutputError, ModelTimeout, ModelUnavailable, model_failure_reason

KINDS = {'SIMILAR_TO', 'PARALLEL_WITH', 'SHARES_RULE', 'SHARES_ENTITY', 'SYMMETRIC_WITH', 'DEPENDS_ON'}
SYMMETRIC = KINDS - {'DEPENDS_ON'}
LABELS = {'Requirement', 'Rule', 'Behavior', 'Scenario', 'AcceptanceCase', 'Case'}
# These characterize a half of a rule, not a product-specific requirement vocabulary.
_NORMATIVE = re.compile(r'必须|不得|禁止|仅当|至少|至多|不超过|保持|一致|唯一|应当|校验|必填|'
                       r'\b(?:must|required|only if|shall|at least|at most|unique|never|validate)\b', re.I)
_MAPPING = re.compile(r'(?<![\w.])([0-9]{2,}|[A-Z][A-Z0-9_]{2,})\s*[:：=]\s*([^、,，;；|<>\n]{2,80})')
_SPACE = re.compile(r'\s+')
_MAX_NEIGHBORS = 6


def transfer_relation(row):
    """Identify transferable relations by type or extraction method."""
    return row.get('type') in SYMMETRIC or row.get('extraction_method') in ('citation_heuristic', 'semantic_inference')


def _normalize(text):
    """Normalize rule text for comparison."""
    return _SPACE.sub(' ', normalize('NFKC', text).casefold()).strip(' .。;；')


def _overlap(a, b):
    """Measure how much the two collections overlap."""
    return len(a & b) / math.sqrt(max(1, len(a) * len(b)))


def _values(text):
    """Extract values mentioned in a rule."""
    return {_normalize(label): value for value, label in _MAPPING.findall(text)}


@dataclass
class Rule:
    """Represent a rule's evidence and normalized matching features."""

    evidence: dict
    norm: str
    fields: dict
    words: set
    values: dict


def _rule(node):
    """Extract matching features and evidence from a rule node."""
    p = node.get('properties', {})
    path, line = p.get('path'), p.get('start_line')
    raw = p.get('source_row') or p.get('source_text')
    text = p.get('evidence') or p.get('source_text')
    if not (isinstance(path, str) and path and type(line) is int and line > 0
            and isinstance(raw, str) and isinstance(text, str) and text.strip()):
        return None
    if text not in raw:
        # Some exports quote visible Markdown rather than the literal markup.
        from .prd_semantics import _visible_markdown
        if not _visible_markdown(raw, text):
            return None
    fields = {k: v for k in ('action', 'outcome', 'trigger', 'condition', 'applies_to', 'default', 'exception')
              if isinstance(v := p.get(k), str) and v.strip()}
    evidence: dict[str, Any] = dict(document_id=path, line=line, text=text[:560])
    if isinstance(section := p.get('section'), str):
        evidence['section'] = section
    if isinstance(stable_key := p.get('stable_key'), str):
        evidence['stable_key'] = stable_key
    return Rule(evidence, _normalize(text), fields, tokens(text), _values(text))


def _same_citation(a, b):
    """Check whether two rules cite the same source."""
    return all(a[k] == b[k] for k in ('document_id', 'line', 'text'))


def _catalog(nodes, edges, allow_pending):
    """Collect rule evidence under the corresponding feature ancestors."""
    features, evidence = set(), {}
    for node in nodes:
        p = node.get('properties', {})
        if p.get('review_status') in ('denied', 'rejected') or (
                not allow_pending and p.get('review_status') in ('pending', 'unreviewed')):
            continue
        labels = node.get('labels', ())
        i = node.get('node_id', node.get('id'))
        if 'Feature' in labels:
            features.add(i)
        if ('Feature' in labels or LABELS.intersection(labels)) and (rule := _rule(node)):
            evidence[i] = rule
    parents = defaultdict(list)
    for e in edges:
        p = e.get('properties', {})
        if e['type'] not in HIERARCHY or p.get('review_status') in ('rejected', 'denied') or (
                not allow_pending and (p.get('depends_on_unreviewed_edge') or
                                       p.get('review_status') in ('pending', 'unreviewed'))):
            continue
        parents[e['to_id']].append(e['from_id'])
    groups = defaultdict(list)
    for i, rule in evidence.items():
        queue, seen = deque([i]), {i}
        while queue:
            j = queue.popleft()
            if j in features:
                groups[j].append(rule)
                continue  # Do not inherit a child Feature's rules into its parent.
            for parent in parents.get(j, ()):
                if parent not in seen and len(seen) < 48:
                    seen.add(parent)
                    queue.append(parent)
    for i, group in groups.items():
        # The repeated generic requirement/behavior rows common to extracted graphs add no evidence.
        unique = {}
        for row in sorted(group, key=lambda r: (r.evidence['document_id'], r.evidence['line'], r.norm)):
            key = (row.evidence['document_id'], row.evidence['line'], row.norm, tuple(row.fields.items()))
            unique[key] = row
        groups[i] = list(unique.values())
    return groups


def _signals(rules):
    """Collect matching signals from a group of rules."""
    result = set()
    for r in rules:
        if len(r.norm) >= 16 and _NORMATIVE.search(r.norm):
            result.add(('rule', r.norm))
        result.update(('value', v) for v in r.values)
        for field in ('action', 'outcome'):
            result.update((field, w) for w in tokens(r.fields.get(field, '')))
        result.update(('body', w) for w in r.words if not w.isnumeric())
    return result


def _pairs(groups):
    """Identify candidate feature pairs using shared signals."""
    index, per_feature = defaultdict(list), {}
    for i in sorted(groups):
        per_feature[i] = _signals(groups[i])
        for key in per_feature[i]:
            index[key].append(i)
    pairs = set()
    for i, keys in per_feature.items():
        scores = Counter()
        for key in sorted(keys):
            matches = index[key]
            if 1 < len(matches) <= 24:
                for j in matches:
                    if j != i:
                        scores[j] += {'rule': 18, 'value': 10, 'action': 3, 'outcome': 3, 'body': 1}[key[0]]
        pairs.update((min(i, j), max(i, j)) for j, score in
                     sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:12] if score >= 5)
    return sorted(pairs)


def _delta(a, b):
    """Describe differences between the two rules."""
    labels = {'trigger': '触发', 'condition': '条件', 'applies_to': '适用范围', 'default': '默认值', 'exception': '例外'}
    result = []
    for k, label in labels.items():
        x, y = a.fields.get(k, ''), b.fields.get(k, '')
        if _normalize(x) != _normalize(y):
            result.append(f'{label}原文抽取值：{x or "未注明"} / {y or "未注明"}')
    return result[:5]


def _evidence(a, b):
    """Label the evidence from each side of a rule pair."""
    return [dict(a.evidence, side='source'), dict(b.evidence, side='target')]


def _judge(a, b) -> dict[str, Any] | None:
    """Infer a relation from rule evidence when the signals suffice."""
    if _same_citation(a.evidence, b.evidence):
        return None  # A reused citation alone is not independent support for two endpoints.
    delta = _delta(a, b)
    if a.norm == b.norm and len(a.norm) >= 16 and _NORMATIVE.search(a.norm):
        return dict(kind='SHARES_RULE', confidence=.9, reason='两个功能的需求引用了相同的约束文本',
                    shared_rules=[a.evidence['text']], differences=delta,
                    transferable_constraints=[a.evidence['text']] if not delta else [], evidence=_evidence(a, b))
    common = a.values.keys() & b.values.keys()
    if len(common) >= 3 and len(common) / max(len(a.values), len(b.values)) >= .55:
        differences = delta + (['共有项的编号或取值不同，必须使用目标原文的值']
                               if any(a.values[k] != b.values[k] for k in common) else [])
        if a.values.keys() != b.values.keys():
            differences.append('条目集合不同，不复制源功能的集合')
        return dict(kind='PARALLEL_WITH' if differences else 'SIMILAR_TO', confidence=.85,
                    reason='两条需求给出了结构一致且有多个共用条目的键值映射', shared_rules=[],
                    differences=differences,
                    transferable_constraints=['检查目标实现能否覆盖目标 PRD 自身定义的键值条目'],
                    evidence=_evidence(a, b))
    action, outcome = (_overlap(tokens(a.fields.get(k, '')), tokens(b.fields.get(k, '')))
                       for k in ('action', 'outcome'))
    if action >= .5 and outcome >= .5 and _overlap(a.words, b.words) >= .36 and (
            min(len(a.words), len(b.words)) >= 5):
        return dict(kind='SIMILAR_TO', confidence=.7, reason='原子行为的动作和结果均相近，且双方原文支持',
                    shared_rules=[], differences=delta, transferable_constraints=[], evidence=_evidence(a, b))
    return None


class Judgment(Strict):
    """Describe the proposed relation and supporting evidence for one pair."""

    pair: int
    kind: Literal['SIMILAR_TO', 'PARALLEL_WITH', 'SHARES_RULE', 'SHARES_ENTITY', 'SYMMETRIC_WITH', 'DEPENDS_ON']
    confidence: float = Field(ge=.55, le=1)
    reason: Annotated[Text, Field(max_length=240)]
    source_evidence: int = Field(ge=0)
    target_evidence: int = Field(ge=0)
    shared_rules: list[Annotated[Text, Field(max_length=260)]] = Field(default_factory=list, max_length=2)
    differences: list[Annotated[Text, Field(max_length=200)]] = Field(default_factory=list, max_length=3)
    transferable_constraints: list[Annotated[Text, Field(max_length=240)]] = Field(default_factory=list, max_length=2)
    reverse: bool = False


class Judgments(Strict):
    """Validate a batch of proposed business relations."""

    relations: list[Judgment] = Field(max_length=16)


def _edge(a, b, props, method):
    """Build a relation edge with its extraction method."""
    props = dict(props)
    kind = props.pop('kind')
    return dict(from_id=a, to_id=b, type=kind, properties=dict(props,
                extraction_method=method, review_status='pending'))


def enrich(raw, *, allow_pending=True, client=None, model_pairs=0, batch_size=4):
    """Return new edges and build statistics without modifying the graph.

    Args:
        raw: Input graph with nodes and relationships.
        allow_pending: Whether to include pending evidence.
        client: Optional model client for unresolved pairs.
        model_pairs: Maximum pairs to evaluate, or -1 for all pairs.
        batch_size: Number of pairs per model request.
    """
    if not 1 <= batch_size <= 16 or model_pairs < -1:
        raise ValueError('关系批次大小应为 1–16，预算应为 -1（全部）或非负数')
    retries = getattr(client, 'retry_count', 0)
    groups = _catalog(raw['nodes'], raw['relationships'], allow_pending)
    pairs = _pairs(groups)
    present, degrees = set(), Counter()
    for e in raw['relationships']:
        a, b, kind = e['from_id'], e['to_id'], e['type']
        if a not in groups or b not in groups:
            continue
        if kind == 'SAME_CONCEPT':
            kind = 'SIMILAR_TO'
        if kind in KINDS:
            present.add((min(a, b), max(a, b), kind) if kind in SYMMETRIC else (a, b, kind))
            if e.get('properties', {}).get('extraction_method') in ('citation_heuristic', 'semantic_inference'):
                degrees[a] += 1
                degrees[b] += 1

    def key(e):
        """Compute the identity used to deduplicate edges."""
        a, b, kind = e['from_id'], e['to_id'], e['type']
        return (min(a, b), max(a, b), kind) if kind in SYMMETRIC else (a, b, kind)

    proposals, unresolved = [], []
    for a, b in pairs:
        best = None
        # Use bounded, pair-specific evidence with the most shared terms, not the first PRD lines.
        words_a = set().union(*(r.words for r in groups[a]))
        words_b = set().union(*(r.words for r in groups[b]))
        rows_a = sorted(groups[a], key=lambda r: -len(r.words & words_b))[:12]
        rows_b = sorted(groups[b], key=lambda r: -len(r.words & words_a))[:12]
        for left in rows_a:
            for right in rows_b:
                if (match := _judge(left, right)) and (best is None or match['confidence'] > best['confidence']):
                    best = match
        if best:
            proposals.append(_edge(a, b, best, 'citation_heuristic'))
        elif not any(x[:2] == (a, b) for x in present):
            unresolved.append((len(words_a & words_b), a, b, rows_a[:4], rows_b[:4]))

    selected, reasons = [], []

    def admit(proposed):
        """Filter proposed relations before adding them to the result."""
        for e in sorted(proposed, key=lambda e: (-e['properties']['confidence'], key(e))):
            a, b, _ = key(e)
            if key(e) in present or max(degrees[a], degrees[b]) >= _MAX_NEIGHBORS:
                continue
            present.add(key(e))
            degrees[a] += 1
            degrees[b] += 1
            selected.append(e)

    admit(proposals)
    unresolved.sort(key=lambda r: (-r[0], r[1], r[2]))
    candidates = len(unresolved)
    if model_pairs != -1:
        unresolved = unresolved[:model_pairs]
    batches = judged = 0
    inferred = []
    total = (len(unresolved) + batch_size - 1) // batch_size
    for start in range(0, len(unresolved) if client is not None else 0, batch_size):
        batch = unresolved[start:start + batch_size]
        payload = [dict(pair=i, source=[r.evidence for r in row[3]], target=[r.evidence for r in row[4]])
                   for i, row in enumerate(batch)]

        def check(answer):
            """Validate the model's judgments against the current batch."""
            seen = set()
            errors = []
            for index, r in enumerate(answer.relations):
                location = f'relations[{index}]'
                if r.pair not in range(len(batch)):
                    errors.append(('invalid_feature_pair', f'{location}.pair 只能使用本批 0–{len(batch) - 1}'))
                    continue
                if r.pair in seen:
                    errors.append(('duplicate_feature_pair', f'{location} 重复返回同一功能对，只保留一条'))
                seen.add(r.pair)
                if r.reverse and r.kind != 'DEPENDS_ON':
                    errors.append(('invalid_relation_direction', f'{location} 非 DEPENDS_ON 时 reverse 必须为 false'))
                cites = payload[r.pair]
                left_count, right_count = len(cites['source']), len(cites['target'])
                if r.source_evidence >= left_count or r.target_evidence >= right_count:
                    errors.append(('invalid_feature_citation_index', f'{location} 的 source_evidence 用 0–{left_count - 1}，'
                                   f'target_evidence 用 0–{right_count - 1}，不要填写原文行号'))
                elif _same_citation(cites['source'][r.source_evidence], cites['target'][r.target_evidence]):
                    errors.append(('same_feature_citation', f'{location} 双端选中了同一原文，请选独立证据；没有就省略本条'))
                if r.kind == 'SHARES_RULE' and not r.shared_rules:
                    errors.append(('missing_shared_rule', f'{location} 的 SHARES_RULE 需填写双端支持的 shared_rules；没有就省略'))
            if errors:
                raise ModelEvidenceError('；'.join(message for _, message in errors[:6]), code=errors[0][0])

        batches += 1
        try:
            result = client.ask('prd_feature_relations', '为每个候选功能对选至多一种业务关系。'
                                '分别引用双方给出的原文索引（从 0 起）；仅根据共同主题或名称不能建边。'
                                '解释共享规则、业务差异和可以迁移的检查。缺少双端证据就省略。'
                                '依赖默认是 source 依赖 target，反向时 reverse=true。', payload, Judgments, check,
                                log_context=f'batch={batches}/{total}')
        except (FileNotFoundError, ModelTimeout, ModelUnavailable, ModelOutputError) as exc:
            reasons.append('offline_cache_miss' if isinstance(exc, FileNotFoundError) else model_failure_reason(exc))
            if isinstance(exc, (FileNotFoundError, ModelTimeout, ModelUnavailable)):
                break
            continue
        judged += len(batch)
        for r in result.relations:
            _, a, b, aa, bb = batch[r.pair]
            left, right = aa[r.source_evidence], bb[r.target_evidence]
            if r.reverse:
                a, b, left, right = b, a, right, left
            props = r.model_dump(exclude={'pair', 'source_evidence', 'target_evidence', 'reverse'})
            props.update(evidence=_evidence(left, right), confidence=min(.84, r.confidence))
            inferred.append(_edge(a, b, props, 'semantic_inference'))
    admit(inferred)
    return selected, dict(feature_pairs=len(pairs), evidence_links=sum(
        e['properties']['extraction_method'] == 'citation_heuristic' for e in selected),
        semantic_links=sum(e['properties']['extraction_method'] == 'semantic_inference' for e in selected),
        unresolved_pairs=candidates, judged_pairs=judged, batch_size=batch_size,
        filtered=len(pairs) - len(selected), retries=getattr(client, 'retry_count', 0) - retries,
        model_batches=batches, model_warnings=reasons)


def augment(raw, *, client=None, model_pairs=0, batch_size=4):
    """Append inferred relations in place and return build statistics.

    Args:
        raw: Graph whose relationships and metadata are updated.
        client: Optional model client for pair judgments.
        model_pairs: Pair budget for model evaluation.
        batch_size: Number of pairs per request.
    """
    added, stats = enrich(raw, client=client, model_pairs=model_pairs, batch_size=batch_size)
    raw['relationships'].extend(added)
    meta = raw.setdefault('metadata', {})
    meta.setdefault('stage_stats', {})['prd_feature_relations'] = dict(
        nodes=0, relationships=len(added), filtered=stats['filtered'], retries=stats['retries'],
        batches=stats['model_batches'])
    meta['total_relationships'] = len(raw['relationships'])
    meta['pending_semantic_relations'] = meta.get('pending_semantic_relations', 0) + len(added)
    meta['feature_relation_build'] = stats
    return stats


def relation_details(g, i, reverse) -> dict[str, Any]:
    """Describe an edge with evidence oriented along the traversal.

    Args:
        g: Graph containing the edge.
        i: Edge index.
        reverse: Whether to swap the source and target evidence roles.
    """
    e = g.edges[i]
    p = e['properties']
    confidence = p.get('confidence')
    evidence = p.get('evidence', [])
    if not isinstance(evidence, list):
        evidence = []
    evidence = [dict(row, side={'source': 'target', 'target': 'source'}.get(str(row.get('side')), 'relation'))
                if reverse else row for row in evidence if isinstance(row, dict)]
    if not evidence and isinstance(p.get('path'), str) and isinstance(p.get('evidence'), str):
        evidence = [dict(document_id=p['path'], line=p.get('start_line'), text=p['evidence'], side='relation')]
    return dict(type=e['type'], edge_index=i, reverse=reverse,
                confidence=confidence if type(confidence) in (int, float) and 0 <= confidence <= 1 else None,
                extraction_method=p.get('extraction_method', p.get('origin', 'existing_graph')),
                review_status='pending' if i in g.pending else p.get('review_status', 'unspecified'),
                reason=p.get('reason', ''), shared_rules=p.get('shared_rules', []), differences=p.get('differences', []),
                transferable_constraints=p.get('transferable_constraints', []), evidence=evidence)
