"""Business regression triage. Preserve the distinction between retrieval and evidence."""
import json
import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from math import log1p
from time import monotonic
from typing import Literal

from pydantic import Field, ValidationError

from . import tasklog
from .config import JsonValue, Strict, Text
from .graph import NUMBER, tokens
from .provider import (ModelBudgetExceeded, ModelEvidenceError, ModelOutputError,
                       ModelTimeout, ModelUnavailable, model_failure_reason)
from .specs import TestSpec


class Cause(Strict):
    """Describe a potential root cause with source evidence and confidence."""
    code_node_id: int
    path: Text
    evidence_lines: list[int] = Field(min_length=1)
    root_cause_explanation: Text
    confidence: float = Field(ge=0,le=1)


class Ranking(Strict):
    """Hold a bounded list of validated root cause candidates."""
    causes: list[Cause] = Field(max_length=3)


class RankingRaw(Strict):
    """Hold candidate causes for individual validation."""
    # Item-level validation is performed below so one malformed cause cannot
    # invalidate independently verifiable causes in the same response.
    causes: list[JsonValue] = Field(max_length=3)


class Hypothesis(Strict):
    """Describe the defect mechanism and hypotheses to investigate."""
    defect_type: Text
    code_mechanism: Text
    business_invariant: Text
    static_feature_queries: list[Text] = Field(max_length=24)
    affected_domain_concepts: list[Text]
    preconditions: list[Text]
    similar_hypotheses: list[Text]
    latent_hypotheses: list[Text]


class Review(Strict):
    """Record a candidate verdict, source evidence, and optional test spec."""
    code_node_id: int
    path: Text
    evidence_lines: list[int] = Field(min_length=1)
    verdict: Literal['CONFIRMED_HIGH','SUSPECTED_MEDIUM','REJECTED_SAFE','INSUFFICIENT_EVIDENCE']
    category: Literal['SIMILAR_DEFECT','LATENT_DEFECT'] | None
    disproof: Text
    explanation: Text
    confidence: float = Field(ge=0,le=1)
    trigger_path: list[int] = Field(max_length=2)
    test_spec: TestSpec | None


class Concepts(Strict):
    """Hold search terms for the defect's business concepts."""
    terms: list[Text] = Field(max_length=24)


_NUMERIC = re.compile(rf'(?<![A-Za-z0-9_.+-]){NUMBER}(?![A-Za-z0-9_]|\.[0-9])')


def _decimal(value):
    if len(value) <= 64:
        try:
            # Exact, signed numeric comparison: 8, 8.00 and 8e0 are the same clue.
            return Decimal(value)
        except InvalidOperation:
            pass
    return None


def _observed_numbers(text):
    return {n for m in _NUMERIC.finditer(text) if (n := _decimal(m[0])) is not None}


def _constant_clues(g, methods, seed_text, observed_text):
    query = _observed_numbers(seed_text)
    if not query:
        return {}, {}
    observed = _observed_numbers(observed_text)
    frequency, hits = Counter(), {}
    for i in methods:
        m = g.methods[i]
        rows = [(line, literal, value) for line, literal in m['constant_values'].items()
                if (value := _decimal(literal)) in query]
        if rows:
            frequency.update({value for _, _, value in rows})
            hits[i] = rows

    def weight(value):
        rarity = log1p(len(methods) / frequency[value])
        # Common sentinel/default values are weaker clues than business thresholds.
        return (1.1 if value in (-1, 0, 1) else 2.4) * (1.5 if value in observed else 1) * rarity

    scores = {i: sum(weight(value) for value in sorted({v for _, _, v in rows})) for i, rows in hits.items()}
    evidence = {i: [dict(path=g.methods[i]['path'], line=line, declaration=g.methods[i]['constants'][line], value=literal)
                    for line, literal, _ in rows] for i, rows in hits.items()}
    return scores, evidence


def _document_scope(g, doc):
    """Use original table labels and explicit headings, never inferred dependencies."""
    props = g.nodes[doc]['properties']
    row = props.get('source_row', '').lstrip()
    if row.startswith('|'):
        yield row[1:].partition('|')[0]
    seen = {doc}
    while True:
        parent = next((i for i, _ in g.neighbors(doc, {'HAS_CHILD', 'HAS_BEHAVIOR'}, 'in')
                       if i not in seen), None)
        if parent is None:
            return
        seen.add(parent)
        props = g.nodes[parent]['properties']
        if props.get('review_status') in {'pending', 'unreviewed'}:
            return
        if text := props.get('source_text'):
            yield text
        doc = parent


def retrieve(g,seed,k,concepts):
    """Rank code nodes for inspection from the defect report and search terms.

    Args:
        g: Graph containing searchable code nodes.
        seed: Reported defect.
        k: Maximum number of candidates to retrieve.
        concepts: Additional business terms to search for.
    """
    values = list(seed.model_dump(exclude={'bug_id'},exclude_none=True).values())
    seed_text = json.dumps(values,ensure_ascii=False)
    observed_text = json.dumps([seed.expected_behavior,seed.actual_behavior],ensure_ascii=False)
    words = tokens(seed_text)
    observations = tokens(observed_text)
    synonyms = tokens(' '.join(concepts))

    def relevance(text):
        ts = tokens(text)
        return (len(ts & words)+1.5*len(ts & observations)+.6*len(ts & synonyms))/(1+len(ts))**.35

    descriptions = {i:m['signature']+' '+m['doc'] for i,m in g.methods.items() if i in g.usable}
    catalog = {i:text for i,text in g.docs.items() if g.cross.get(i)} if g.docs else descriptions
    scores, constant_matches = ({}, {}) if g.docs else _constant_clues(g, descriptions, seed_text, observed_text)
    title = tokens(seed.title)

    def entry_score(i, text):
        score = relevance(text) + scores.get(i, 0)
        # Repeated clauses can be identical in different modules. Context may
        # disambiguate an existing hit, but cannot turn a heading into evidence.
        if g.docs and score and any(title & tokens(part) for part in _document_scope(g, i)):
            score *= 1.2
        return score

    weights = sorted(((entry_score(i, text), i) for i, text in catalog.items()), reverse=True)
    starts = {i:score/weights[0][0] for score,i in weights[:8] if score>0}
    hits = defaultdict(list)
    for start,weight in starts.items():
        entries = g.cross.get(start,[]) if g.docs else [(start,None,1)]
        for method,edge,confidence in entries:
            for nodes,refs in [([method],[]),*g.walk(method,{'CALLS'},3,'out')]:
                end = nodes[-1]
                if end not in g.usable:
                    continue
                path = g.path([start]+nodes,[edge]+refs) if g.docs else g.path(nodes,refs)
                hits[end].append((weight*confidence*.84**len(refs),path))
    result = []
    for i,paths in hits.items():
        score,trace = max(paths,key=lambda pair:pair[0])
        score += .09*log1p(len(paths))+.07*(relevance(descriptions[i])+scores.get(i,0))
        item = dict(code_node_id=i,method_name=g.methods[i]['signature'],trace_path=trace,
                    hits=len(paths),score=round(score,6))
        if i in constant_matches:
            item['constant_matches'] = constant_matches[i]
        result.append(item)
    return dict(candidates=sorted(result,key=lambda x:(-x['score'],x['code_node_id']))[:k],
                rules={i:g.docs[i] for i in starts if i in g.docs},seed_order=list(starts),concepts=concepts)


def _evidence_context(g, i, clues='', limit=120):
    """Bound model source context while keeping citeable lines exact and traceable."""
    source = g.source_lines(i)
    if len(source) > limit:
        clue_tokens = tokens(str(clues))
        ranked = sorted(source, key=lambda line: (-len(tokens(source[line]) & clue_tokens), line))[:limit]
        source = {line: source[line] for line in sorted(ranked)}
    method = g.methods[i]
    context = g.context(i, source=False)
    return dict(code_node_id=i, path=method['path'], signature=method['signature'],
                doc=context['doc'], callers=context['callers'], callees=context['callees'],
                citeable_source=source, allowed_evidence_lines=sorted(source))


def locate(g,seed,k,client=None):
    """Retrieve candidates and locate root causes when model evidence is available.

    Args:
        g: Graph used for retrieval and evidence validation.
        seed: Reported defect to locate.
        k: Maximum number of candidates to retrieve.
        client: Optional model client for ranking candidates.
    """
    data = seed.model_dump(exclude={'bug_id'})
    terms = []
    if client:
        try:
            terms = client.ask('concepts',
                '你是软件缺陷检索助手。提取 Bug 现象和业务概念的中英文同义词，供本地静态检索使用。'
                '只返回符合 schema 的单个 JSON 对象，例如 {"terms":["金额舍入","rounding"]}。'
                '只提取输入中有依据的术语，不推测实现、根因或源码信息。', data, Concepts).terms
        except (ModelOutputError, ModelTimeout, ModelUnavailable):
            # Concepts are a retrieval aid, not a prerequisite for rank.
            terms = []
    loc = retrieve(g,seed,k,terms)
    selected = {c['code_node_id']:c for c in loc['candidates']}
    loc['roots'] = []
    if not client or not selected:
        return loc

    methods = []
    supplied_lines = {}
    for i, candidate in selected.items():
        context = _evidence_context(g, i, json.dumps(data, ensure_ascii=False) + ' ' + ' '.join(loc['rules'].values()))
        supplied_lines[i] = set(context['allowed_evidence_lines'])
        # Explicitly separate explanatory context from citeable evidence.
        context['trace'] = candidate['trace_path']
        methods.append(context)
    payload = dict(seed=data,rules=loc['rules'],methods=methods)
    instruction = ('你是资深软件回归定位工程师。目标是提出有源码依据、可核对的根因假设，而不是复述检索分数。'
        '输入中的 seed 是业务预期和实际现象，rules 是需求证据，methods 是静态候选。'
        '每条 causes 必须复制候选的 code_node_id 和 path；evidence_lines 只能使用该候选 allowed_evidence_lines 中的行号。'
        'citeable_source 是唯一可引用的源码，context 和 trace 只帮助理解，不可据此编造行号。'
        '区分已知事实、静态线索和根因假设；证据不足时返回 {"causes":[]}，不得强行定位。'
        '只返回单个合法 JSON 对象，最多 3 条，按证据强度排序。示例：'
        '{"causes":[{"code_node_id":12,"path":"src/pay.py","evidence_lines":[41],'
        '"root_cause_explanation":"该分支将折扣结果截断，可能导致金额偏差","confidence":0.72}]}。'
        '禁止使用输入中不存在的节点、路径、方法或行号。')

    def parse_items(raw):
        valid, invalid, seen = [], [], set()
        for position, item in enumerate(raw.causes):
            try:
                cause = Cause.model_validate(item, strict=True)
                if cause.code_node_id not in selected:
                    raise ModelEvidenceError('节点 ID 不属于本次候选', code='candidate_id_mismatch')
                if cause.code_node_id in seen:
                    raise ModelEvidenceError('根因节点重复', code='duplicate_candidate')
                if any(line not in supplied_lines[cause.code_node_id] for line in cause.evidence_lines):
                    raise ModelEvidenceError('证据行号不在本次提供的候选源码中', code='invalid_evidence_line')
                g.check(cause.code_node_id, cause.path, cause.evidence_lines)
                seen.add(cause.code_node_id)
                valid.append(cause)
            except ValidationError as exc:
                invalid.append((position, item, 'schema_validation_failed'))
            except ModelEvidenceError as exc:
                invalid.append((position, item, exc.code or 'evidence_validation_failed'))
            except ValueError:
                code = 'source_path_mismatch' if isinstance(item, dict) and item.get('code_node_id') in selected and item.get('path') != g.methods[item['code_node_id']]['path'] else 'invalid_evidence_line'
                invalid.append((position, item, code))
        return valid, invalid

    rank_started = monotonic()
    try:
        result = client.ask('rank',instruction,payload,RankingRaw)
    except (ModelOutputError, ModelTimeout, ModelUnavailable, ModelBudgetExceeded) as exc:
        loc['rank_status'] = 'REQUEST_FAILED'
        loc['rank_error'] = getattr(exc, 'code', None) or ('model_budget_exceeded' if isinstance(exc, ModelBudgetExceeded) else 'model_timeout' if isinstance(exc, ModelTimeout) else 'model_unavailable' if isinstance(exc, ModelUnavailable) else 'invalid_json')
        result = RankingRaw(causes=[])
        invalid = []
        valid = []
    else:
        valid, invalid = parse_items(result)
        tasklog.info('定位结果校验完成 stage=rank accepted=%d rejected=%d elapsed=%.3fs',
                     len(valid), len(invalid), monotonic() - rank_started)
    if invalid:
        for position, _, code in invalid:
            tasklog.warning('定位候选未通过校验 stage=rank item=%d detail=%s', position + 1, code)
        repair_payload = dict(seed=data, invalid_causes=[dict(index=i, cause=item, error=code,
            correct_path=(g.methods[item['code_node_id']]['path'] if isinstance(item, dict) and item.get('code_node_id') in selected else None),
            allowed_candidates=[dict(code_node_id=j, path=g.methods[j]['path'], allowed_evidence_lines=sorted(supplied_lines[j]))
                                for j in selected]) for i,item,code in invalid])
        try:
            repair_started = monotonic()
            repaired = client.ask('rank_repair',
                '只修复 invalid_causes 中的条目，不重写已通过的条目。必须复制 allowed_candidates 中的节点 ID、路径和合法证据行号；'
                'schema 错误按字段类型修正，重复节点去重。只返回单个 JSON 对象 {"causes":[...]}，证据不足可返回空列表。',
                repair_payload, RankingRaw)
            repaired_valid, repair_invalid = parse_items(repaired)
            existing = {cause.code_node_id for cause in valid}
            valid.extend(cause for cause in repaired_valid if cause.code_node_id not in existing)
            if len(repaired_valid) >= len(invalid) and not repair_invalid:
                invalid = []
            tasklog.info('定位修正完成 stage=rank_repair accepted=%d rejected=%d elapsed=%.3fs',
                         len(repaired_valid), len(repair_invalid), monotonic() - repair_started)
        except (ModelOutputError, ModelTimeout, ModelUnavailable, ModelBudgetExceeded) as exc:
            code = getattr(exc, 'code', None)
            if isinstance(exc, ModelBudgetExceeded):
                code = 'model_budget_exceeded'
            elif isinstance(exc, ModelTimeout):
                code = 'model_timeout'
            elif isinstance(exc, ModelUnavailable):
                code = 'model_unavailable'
            code = code or 'invalid_json'
            tasklog.warning('定位修正未完成 stage=rank_repair retained=%d rejected=%d detail=%s',
                            len(valid), len(invalid), code)
            pass  # Preserve each already validated cause.
    if loc.get('rank_status') != 'REQUEST_FAILED':
        loc['rank_status'] = 'INSUFFICIENT_EVIDENCE' if not result.causes and not valid else 'PARTIAL' if invalid else 'COMPLETE'
    loc['rank_rejected'] = [dict(index=i, reason=code) for i,_,code in invalid]
    for rank,cause in enumerate(valid[:3],1):
        loc['roots'].append({**selected[cause.code_node_id],**cause.model_dump(),'rank':rank})
    return loc


def describe(g,seed,loc,client):
    """Build a defect profile from the seed and located root causes.

    Args:
        g: Graph providing context for the root causes.
        seed: Reported defect.
        loc: Root cause location results.
        client: Model client for generating the profile.
    """
    roots = [c['code_node_id'] for c in loc['roots']]
    if not roots or not client:
        ids = [c['code_node_id'] for c in loc['candidates'][:1]]
        status = 'STATIC_FALLBACK' if client and ids else 'RETRIEVAL_ONLY' if ids else 'NO_EVIDENCE'
        return dict(anchors=ids,static_feature_queries=[],status=status)
    data = dict(seed=seed.model_dump(exclude={'bug_id'}),rules=loc['rules'],
                methods=[_evidence_context(g, i, json.dumps(seed.model_dump(exclude={'bug_id'}), ensure_ascii=False)) for i in roots])
    h = client.ask('profile','你是软件质量分析师。基于已校验的根因假设、需求和明确提供的源码证据，归纳业务契约、必要前提及相似/潜在风险。'
                   '区分事实与待验证假设，不能新增根因或引用未提供源码。static_feature_queries 只能复制源码中的字面特征。'
                   '只返回符合 schema 的单个 JSON 对象；无依据的列表留空。',
                   data,Hypothesis).model_dump()
    literal = set().union(*(g.methods[i]['features'] for i in roots))
    h['static_feature_queries'] = sorted(literal.intersection(h['static_feature_queries']))
    return dict(anchors=roots,status='HYPOTHESIS',**h)


def check_review(g,i,row):
    """Validate a candidate review against the graph and cited evidence.

    Args:
        g: Graph used to check nodes, paths, and source lines.
        i: Candidate node ID expected in the review.
        row: Model-produced review to validate.
    """
    if row.code_node_id!=i:
        raise ModelEvidenceError('审计节点与候选不一致，请复制 candidate.id', code='candidate_id_mismatch')
    if row.path != g.methods[i]['path']:
        raise ModelEvidenceError('源码路径与候选不一致，请复制 candidate.path', code='source_path_mismatch')
    try:
        g.check(i,row.path,row.evidence_lines)
    except ValueError:
        raise ModelEvidenceError('证据行号必须来自候选方法可引用的源码行', code='invalid_evidence_line') from None
    if row.verdict in ('REJECTED_SAFE','INSUFFICIENT_EVIDENCE'):
        if row.test_spec or row.category or row.trigger_path:
            raise ModelEvidenceError('排除或证据不足时不能生成规格或触发路径；test_spec、category 设为 null，trigger_path 设为 []',
                                     code='verdict_payload_conflict')
        return
    if row.verdict=='CONFIRMED_HIGH' and row.confidence<.85:
        raise ModelEvidenceError('CONFIRMED_HIGH 的置信度不能低于 0.85', code='confidence_below_threshold')
    spec, route = row.test_spec, row.trigger_path
    if not spec:
        raise ModelEvidenceError('保留候选必须提供 test_spec', code='missing_test_spec')
    if not row.category:
        raise ModelEvidenceError('保留候选必须提供 category', code='missing_category')
    if not spec.contrast:
        raise ModelEvidenceError('缺少可区分正确结果与预测错误结果的断言对照 contrast', code='missing_contrast')
    if spec.manual_review:
        raise ModelEvidenceError('保留候选必须使用自动断言，不能用人工复核替代', code='manual_assertion')
    if not route or route[-1]!=i or len(route)!=len(set(route)) or any(j not in g.usable for j in route):
        raise ModelEvidenceError('触发路径必须从可用的入口走到候选自身，且不能重复节点', code='invalid_trigger_path')
    start = route[0]
    if len(route)==2 and not any(j==i for j,_ in g.neighbors(start,{'CALLS'},'out')):
        raise ModelEvidenceError('触发路径须使用图中真实的正向调用边', code='missing_forward_call')
    entry = g.methods[start]
    if spec.entry!=entry['signature']:
        raise ModelEvidenceError('规格入口必须与触发路径第一个方法的完整签名一致', code='entry_signature_mismatch')
    if not spec.inputs and g.requires_inputs(start):
        raise ModelEvidenceError('测试入口需要参数，必须在 inputs 提供具体输入', code='missing_entry_inputs')


def review(g,seed,p,x,client,*,allow_partial=False):
    """Review expanded candidates using the available source evidence.

    Args:
        g: Graph providing code context and evidence.
        seed: Original defect report.
        p: Defect profile guiding the review.
        x: Expanded candidates and their discovery paths.
        client: Model client for candidate review.
        allow_partial: Whether to retain findings when the review is incomplete.
    """
    findings = []
    specs = set()
    warning = None
    stopped = False
    total = len(x['candidates'])
    for position, c in enumerate(x['candidates'], 1):
        i = c['code_node_id']
        if not client or not p['anchors'] or stopped:
            findings.append(dict(code_node_id=i,verdict='NOT_REVIEWED',test_spec=None))
            continue
        if not g.methods[i]['features'] or not c['graph_paths']:
            findings.append(dict(code_node_id=i,verdict='INSUFFICIENT_EVIDENCE',test_spec=None,
                                 disproof='没有可核对的代码词元或追溯路径'))
            continue

        entries = {i, *(j for j,_ in g.neighbors(i,{'CALLS'},'in') if j in g.usable)}
        payload = dict(profile=p,seed=seed.model_dump(exclude={'bug_id'}),
                       candidate=_evidence_context(g, i, json.dumps(seed.model_dump(exclude={'bug_id'}), ensure_ascii=False)),
                       channels=c['channels'],rules=[g.docs[d] for d in sorted(g.rules.get(i,()))[:3]],
                       trigger_entries=[dict(id=j, signature=g.methods[j]['signature'],
                                             requires_inputs=g.requires_inputs(j)) for j in sorted(entries)],
                       reference=[_evidence_context(g, j, json.dumps(seed.model_dump(exclude={'bug_id'}), ensure_ascii=False))
                                  for j in p['anchors']])
        allowed_review_lines = set(payload['candidate']['allowed_evidence_lines'])

        def validate(row):
            check_review(g,i,row)
            if any(line not in allowed_review_lines for line in row.evidence_lines):
                raise ModelEvidenceError('证据行号不在本次提供的候选源码中', code='invalid_evidence_line')
            if row.test_spec and row.test_spec.spec_id in specs:
                raise ModelEvidenceError('重复的规格 ID，请为本候选生成唯一的 spec_id', code='duplicate_spec_id')

        try:
            row = client.ask('review','你是严格的回归测试审查员，只检验候选的业务契约。先查相反证据和有效前置条件，区分候选自身偏差与上游传递。'
                             '只返回符合 schema 的单个 JSON 对象；节点 ID、相对路径、方法签名必须从输入复制，证据行只能来自 candidate.allowed_evidence_lines。'
                             '没有可观察且可复核的差异就返回 INSUFFICIENT_EVIDENCE 或 REJECTED_SAFE，令 category、test_spec 为 null，trigger_path 为 []。'
                             '保留时 trigger_path 只允许 [候选ID] 或 [已列出的直接调用方ID,候选ID]，entry 原样复制首个方法签名，spec_id 含候选 ID。'
                             '在 setup 和 inputs 提供可直接使用的具体 JSON，不留占位符或需另构造的条件。'
                             'test_spec.contrast 必须给出同一输入下以契约为准的 expected_observation 和根据源码预测的 predicted_observation，'
                             '均为 JSON 观察值，不是自然语言说明或实测。断言必须对前者通过、对后者失败；两份观察都填齐断言路径，除非用 exists 检查缺失。'
                             '高等级至少 0.85，证据行只引候选。',
                             payload,Review,validate, log_context=f'candidate_id={i} item={position}/{total}')
        except (ModelTimeout, ModelOutputError, ModelUnavailable) as exc:
            detail = (getattr(exc, 'code', None) or
                      ('model_budget' if isinstance(exc, ModelBudgetExceeded) else
                       'model_timeout' if isinstance(exc, ModelTimeout) else
                       'model_unavailable' if isinstance(exc, ModelUnavailable) else 'model_output'))
            tasklog.warning('候选复核停止 candidate_id=%d item=%d/%d detail=%s remaining=%d',
                            i, position, total, detail, total - position)
            if not allow_partial:
                raise
            if isinstance(exc, ModelOutputError):
                warning = warning or '部分候选复核未通过格式或证据校验；已继续处理其他候选。'
            else:
                stopped = True
                warning = (f'候选复核因{model_failure_reason(exc)}而提前结束，'
                           '其余候选保留为待复核；已完成的结果仍可查看。')
            findings.append(dict(code_node_id=i,verdict='NOT_REVIEWED',test_spec=None))
            continue
        if row.test_spec:
            specs.add(row.test_spec.spec_id)
        findings.append(row.model_dump())
    result = dict(executed=False,findings=findings)
    if warning:
        result['warning'] = warning
    return result
