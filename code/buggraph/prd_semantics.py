"""Document-wide functional hierarchy, section-local claims and cited cross-links."""
from html import unescape
import re
from typing import Annotated, Literal

from pydantic import Field

from .config import Strict, Text
from .provider import (ModelEvidenceError, ModelOutputError, ModelTimeout,
                       ModelUnavailable, model_failure_reason)

NodeKind = Literal["FunctionalArea", "Module", "Feature", "Requirement", "Scenario"]
# Keep the base extraction protocol replayable. The separate enrichment pass
# derives SIMILAR_TO/PARALLEL_WITH and other semantic relations with dual citations.
LinkKind = Literal[
    "DEPENDS_ON", "APPLIES_TO", "USES_FIELD", "AFFECTS", "SHARES_RULE", "SAME_CONCEPT",
]


class FunctionalNode(Strict):
    key: Annotated[Text, Field(max_length=48)]
    parent_key: Annotated[Text, Field(max_length=48)] | None = None
    kind: NodeKind
    name: Annotated[Text, Field(max_length=140)]
    evidence_line: int = Field(ge=1)
    evidence_quote: Annotated[Text, Field(max_length=500)]


class HierarchyPart(Strict):
    nodes: list[FunctionalNode] = Field(max_length=140)


class Hierarchy(Strict):
    nodes: list[FunctionalNode] = Field(min_length=1, max_length=140)


class Behavior(Strict):
    owner_key: Annotated[Text, Field(max_length=48)]
    actor: str = Field(default="", max_length=120)
    trigger: str = Field(default="", max_length=180)
    condition: str = Field(default="", max_length=240)
    action: Annotated[Text, Field(max_length=240)]
    outcome: str = Field(default="", max_length=240)
    default: str = Field(default="", max_length=180)
    exception: str = Field(default="", max_length=220)
    applies_to: str = Field(default="", max_length=180)
    evidence_line: int = Field(ge=1)
    evidence_quote: Annotated[Text, Field(max_length=500)]


class BehaviorBatch(Strict):
    behaviors: list[Behavior] = Field(max_length=80)


class CrossLink(Strict):
    source_key: Annotated[Text, Field(max_length=64)]
    target_key: Annotated[Text, Field(max_length=64)]
    relation: LinkKind
    evidence_line: int = Field(ge=1)
    evidence_quote: Annotated[Text, Field(max_length=500)]


class CrossLinks(Strict):
    relations: list[CrossLink] = Field(max_length=160)


HIERARCHY_INSTRUCTION = (
    "根据完整 PRD 抽取业务功能树，不是普通实体关系清单。只输出有业务意义的层级节点："
    "FunctionalArea（功能域）、Module（模块）、Feature（功能）、Requirement（可验证需求）、Scenario（场景）。"
    "使用 parent_key 表达父子层级；同一概念在文档中的重复描述应尽量归到同一节点。"
    "不要把背景、版本记录、附件占位、纯数据枚举或 TODO 单独变成功能需求；除非它们明确承载业务行为。"
    "每个节点提供能在指定原文行中逐字找到的 evidence_quote 和 evidence_line。"
    "key 使用短唯一 ASCII 字符串。父节点必须在本次结果中存在，且层级不能成环。"
)
BEHAVIOR_INSTRUCTION = (
    "从当前章节原文中抽取可验证的原子业务行为。每个行为必须归属给给定功能节点之一。"
    "把触发、参与者、条件、动作、预期结果、默认值、例外和适用范围分别填入字段；"
    "字段没有原文依据时留空，不要推断。action 必须非空。"
    "每项必须引用当前章节中的实际行号和连续原文。不要复述整段，也不要把背景描述当规则。"
)
LINK_INSTRUCTION = (
    "只在给定功能节点之间抽取 PRD 明确支持的跨功能关系。"
    "关系类型只使用 schema 枚举；不要根据主题相似就推断依赖或同义。"
    "每条关系必须引用给定 PRD 行号中的连续原文；证据不足就省略。"
    "evidence_quote 只摘取能直接支持关系的一段短语（建议 10–60 字），不要复制整行表格，"
    "不要省略中间文字或拼接多处内容。端点须逐字使用 functional_nodes 给出的完整 key（含小节前缀）。"
)
BEHAVIOR_BATCH_LINES = 24
HIERARCHY_LINES = 72
HIERARCHY_CHARS = 6000
PART_INSTRUCTION = HIERARCHY_INSTRUCTION.replace('完整 PRD', '当前 PRD 片段') + (
    '结合 heading_paths 理解上下文，只引用本批 prd_lines 中的原文。无业务功能时返回空 nodes。'
)


def _chunks(sections):
    """Pack whole sections, splitting only oversized sections at line boundaries."""
    chunk, size = {}, 0
    for _, rows in sections:
        body = {i: text for i, text in rows.items() if text.strip()}
        if chunk and (len(chunk) + len(body) > HIERARCHY_LINES or
                      size + sum(map(len, body.values())) > HIERARCHY_CHARS):
            yield chunk
            chunk, size = {}, 0
        for i, text in body.items():
            if chunk and (len(chunk) >= HIERARCHY_LINES or size + len(text) > HIERARCHY_CHARS):
                yield chunk
                chunk, size = {}, 0
            chunk[i] = text
            size += len(text)
    if chunk:
        yield chunk


def _merge_tree(nodes, merged, identities, members, section_id, explicit_lines):
    """Resolve local keys through canonical parents; don't collapse distinct rules."""
    local = {item.key: item for item in nodes}
    resolved = {}

    def resolve(item):
        if item.key in resolved:
            return resolved[item.key]
        parent = resolve(local[item.parent_key]) if item.parent_key else None
        line = item.evidence_line
        index = section_id[line]
        anchor = line if item.kind in ('Requirement', 'Scenario') or line in explicit_lines else None
        identity = parent, item.kind, ' '.join(item.name.split()), anchor
        if identity not in identities:
            key = item.key
            if key in merged:
                suffix = len(merged)
                while (key := f'n{suffix}') in merged:
                    suffix += 1
            identities[identity] = key
            merged[key] = item.model_copy(update=dict(key=key, parent_key=parent))
        key = resolved[item.key] = identities[identity]
        members.setdefault(index, {})[key] = dict(key=key, kind=item.kind, name=item.name)
        return key

    for item in nodes:
        resolve(item)


def _has_body(rows):
    return any(text.strip() and not re.match(r'^\s*#{1,6}\s+', text) for text in rows.values())


def _sections(lines):
    headings, section = [], None
    for number, text in lines.items():
        match = re.match(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$", text)
        if match or section is None:
            if match:
                level = len(match[1])
                while headings and headings[-1][0] >= level:
                    headings.pop()
                headings.append((level, match[2].strip()))
            section = ([name for _, name in headings] or ['文档开头'], {})
            yield section
        section[1][number] = text


def _numbered(lines):
    return [dict(line=i, text=text) for i, text in lines.items() if text.strip()]


def _behavior_batches(lines):
    """Bound model output size for long sections while preserving source line ids."""
    numbered = _numbered(lines)
    return [dict((row['line'], row['text']) for row in numbered[start:start + BEHAVIOR_BATCH_LINES])
            for start in range(0, len(numbered), BEHAVIOR_BATCH_LINES)] or [{}]


def _verify_citations(items, lines, field):
    """Give the repair request bounded hints, without echoing model-generated text."""
    failed, hints = 0, []
    for index, item in enumerate(items):
        quote = item.evidence_quote
        source = lines.get(item.evidence_line, '')
        if quote in source or _visible_markdown(source, quote):
            continue
        failed += 1
        if len(hints) >= 8:
            continue
        matches = []
        for number, text in lines.items():
            if quote in text or _visible_markdown(text, quote):
                matches.append(number)
                if len(matches) == 2:
                    break
        location = f'{field}[{index}]'
        if len(matches) == 1:
            hints.append(f'{location} 的原引文仅匹配行 {matches[0]}，请核对并修正 evidence_line')
        elif matches:
            hints.append(f'{location} 的引文匹配多行，请指定支持本条内容的实际行号')
        else:
            hints.append(f'{location} 的引文不在本批原文中，请重选一行并逐字引用，无法举证则省略本条')
    if failed:
        raise ModelEvidenceError(f'{failed} 条引文未匹配指定原文行；' + '；'.join(hints), code='evidence_not_on_line')


def _visible_markdown(source, quote):
    """Match a citation against rendered Markdown text without crossing source lines."""
    def visible(text):
        text = unescape(text)
        text = re.sub(r'!\[([^\]]*)\]\([^)]*\)', r' \1 ', text)
        text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
        text = re.sub(r'<br\s*/?>', ' ', text, flags=re.I)
        text = re.sub(r'<[^>]*>', ' ', text)
        text = re.sub(r'(?<!\\)[*_~]{1,3}', '', text)
        text = text.replace('`', '').replace('|', ' ')
        return ' '.join(text.split())

    rendered = visible(quote)
    return bool(rendered) and rendered in visible(source)


def _hierarchy(result, lines):
    by_key = {node.key: node for node in result.nodes}
    if len(by_key) != len(result.nodes):
        raise ModelEvidenceError('功能节点 key 重复', code='duplicate_node_key')
    _verify_citations(result.nodes, lines, 'nodes')
    for node in result.nodes:
        if not re.fullmatch(r'[\w.-]+', node.key, re.ASCII):
            raise ModelEvidenceError('key 必须是短 ASCII 标识符', code='invalid_key')
        seen = set()
        key = node.key
        while key:
            if key not in by_key:
                raise ModelEvidenceError('父节点未定义', code='unknown_parent')
            if key in seen:
                raise ModelEvidenceError('功能树存在循环', code='hierarchy_cycle')
            seen.add(key)
            key = by_key[key].parent_key


def _behaviors(result, allowed, lines):
    for row in result.behaviors:
        if row.owner_key not in allowed:
            raise ModelEvidenceError('行为必须归属于本章节节点', code='unknown_behavior_owner')
    _verify_citations(result.behaviors, lines, 'behaviors')


def _links(result, ids, lines):
    for row in result.relations:
        if row.source_key not in ids or row.target_key not in ids or row.source_key == row.target_key:
            raise ModelEvidenceError('跨功能关系端点无效', code='invalid_cross_link_endpoint')
        source = lines.get(row.evidence_line, '')
        quote = row.evidence_quote
        if len(quote) >= 8 and quote not in source and not _visible_markdown(source, quote):
            exact = [i for i, text in lines.items() if quote in text]
            if len(exact) == 1:
                row.evidence_line = exact[0]
    _verify_citations(result.relations, lines, 'relations')


def extract_hierarchy(lines, path, explicit_ids, client, *, allow_partial=False, progress=None):
    """Assemble a graph only from validated semantic batches and explicit citations."""
    from .prd_graph import Graph, attach_explicit_references
    numbered = _numbered(lines)
    if not numbered:
        raise ValueError('PRD 没有可抽取的正文（空行和代码块不参与构图）。')
    sections = list(_sections(lines))
    section_id = {i: index for index, (_, rows) in enumerate(sections, 1) for i in rows}
    graph = Graph()
    graph.documents.append(path)
    failures = []
    stopped = False
    batches = 0
    stats = {stage: dict(nodes=0, relationships=0, filtered=0, retries=0, batches=0)
             for stage in ('prd_function_hierarchy', 'prd_section_recovery', 'prd_atomic_behaviors',
                           'prd_cross_function_links', 'explicit_references')}

    def ask(stage, instruction, data, schema, check, context, *, required=False):
        nonlocal stopped, batches
        if stopped:
            return None
        before = getattr(client, 'retry_count', 0)
        try:
            answer = client.ask(stage, instruction, dict(document=path, **data), schema, check,
                                log_context=context)
        except (ModelOutputError, ModelTimeout, ModelUnavailable) as exc:
            if required or not allow_partial:
                raise
            stopped = isinstance(exc, (ModelTimeout, ModelUnavailable))
            failures.append(f'{stage} {context}：{model_failure_reason(exc)}')
            return None
        finally:
            stats[stage]['retries'] += getattr(client, 'retry_count', 0) - before
        stats[stage]['batches'] += 1
        batches += 1
        return answer

    def finish(raw):
        meta = raw['metadata']
        meta.update(model=client.model, validated_model_batches=batches, stage_stats=stats,
                    hierarchy_chunks=len(chunks), recovery_sections=missing,
                    unassigned_sections=[i for i in missing if i not in members])
        if failures:
            meta['semantic_warning'] = 'PRD 语义抽取未完成，仅保留已通过校验的模型结果。' + '；'.join(failures[:4])
        if stopped:
            meta['semantic_stop_reason'] = 'provider_stopped'
        return raw

    def citation(item, origin):
        return dict(origin=origin, review_status='pending', path=path, start_line=item.evidence_line,
                    end_line=item.evidence_line, evidence=item.evidence_quote)

    if progress:
        progress('功能层级', 0, None)
    chunks = list(_chunks(sections))
    merged, identities, members = {}, {}, {}
    explicit_lines = {line for line, _ in explicit_ids.values()}

    def extract_part(rows, context, recovery=False):
        stage = 'prd_section_recovery' if recovery else 'prd_function_hierarchy'
        data = dict(prd_lines=_numbered(rows))
        instruction, schema = HIERARCHY_INSTRUCTION, Hierarchy
        if len(chunks) > 1 or recovery:
            data['heading_paths'] = [sections[i-1][0] for i in sorted({section_id[n] for n in rows})]
            instruction, schema = PART_INSTRUCTION, HierarchyPart
        if recovery:
            instruction += '当前章节尚无功能归属，请复核可验证的约束、接口字段和业务规则。'
        tree = ask(stage, instruction, data, schema, lambda r: _hierarchy(r, rows), context,
                   required=not recovery)
        if tree is None:
            return
        count = len(merged)
        _merge_tree(tree.nodes, merged, identities, members, section_id, explicit_lines)
        added = list(merged.values())[count:]
        stats[stage]['nodes'] += len(added)
        stats[stage]['relationships'] += sum(n.parent_key is not None for n in added)
        stats[stage]['filtered'] += len(tree.nodes) - len(added)

    for i, chunk in enumerate(chunks, 1):
        if progress and len(chunks) > 1:
            progress('功能层级分块', i - 1, len(chunks))
        extract_part(chunk, 'document' if len(chunks) == 1 else f'chunk={i}/{len(chunks)}')
    missing = [i for i, (_, body) in enumerate(sections, 1) if i not in members and _has_body(body)]
    for i in missing:
        if progress:
            progress(f'补充抽取（小节 {i}）', batches, None)
        for chunk in _chunks([sections[i-1]]):
            extract_part(chunk, f'section={i}', recovery=True)
        if i not in members:
            graph.warnings.append(f'{path}:{next(iter(sections[i-1][1]))}: 小节 {i} 补抽后仍未识别功能')
    if not merged:
        raise ModelOutputError('PRD 未抽取到有效功能节点')
    ids, catalog = {}, {}
    for item in merged.values():
        index = section_id[item.evidence_line]
        key = f's{index}:{item.key}'
        ids[item.key] = graph.node(item.kind, f'llm:function:{key}', name=item.name, source_key=key,
                                   parent_key=item.parent_key, source_text=lines[item.evidence_line],
                                   **citation(item, 'llm_hierarchy'))
        catalog[key] = ids[item.key]
    for item in merged.values():
        child, parent = ids[item.key], ids.get(item.parent_key)
        graph.nodes[child - 1]['properties']['parent_id'] = parent
        if parent is not None:
            graph.edge(parent, child, 'HAS_CHILD', **citation(item, 'llm_hierarchy'))

    seen = set()
    behavior_stats = stats['prd_atomic_behaviors']
    behavior_batches = {index: _behavior_batches(rows) for index, (_, rows) in
                        enumerate(sections, 1) if index in members}
    planned, processed = sum(map(len, behavior_batches.values())) + batches + len(chunks), batches
    for index, (headings, _) in enumerate(sections, 1):
        if index not in members or stopped:
            continue
        allowed = set(members[index])
        section_batches = behavior_batches[index]
        for batch_number, batch_lines in enumerate(section_batches, 1):
            if progress:
                label = f'原子行为（小节 {index}）'
                if len(section_batches) > 1:
                    label += f'（分批 {batch_number}/{len(section_batches)}）'
                progress(label, processed, planned)
            instruction = BEHAVIOR_INSTRUCTION + '对有约束的接口参数逐行提取，引用须包含字段名及相关约束。'
            batch = ask('prd_atomic_behaviors', instruction,
                        dict(heading_path=headings, functional_nodes=list(members[index].values()),
                             section_lines=_numbered(batch_lines)),
                        BehaviorBatch, lambda r, batch_lines=batch_lines: _behaviors(r, allowed, batch_lines),
                        f'section={index} batch={batch_number}/{len(section_batches)}')
            processed += 1
            if batch is None:
                continue
            for item in batch.behaviors:
                signature = tuple(item.model_dump().values())
                if signature in seen:
                    behavior_stats['filtered'] += 1
                    continue
                seen.add(signature)
                owner = ids[item.owner_key]
                props = item.model_dump(exclude={'owner_key', 'evidence_line', 'evidence_quote'})
                evidence = citation(item, 'llm_behavior')
                child = graph.node('Behavior', f'llm:behavior:{index}:{len(graph.nodes)+1}', name=item.action,
                                   owner_id=owner, source_text=lines[item.evidence_line], **props, **evidence)
                graph.edge(owner, child, 'HAS_BEHAVIOR', **evidence)

    behavior_stats.update(nodes=len(seen), relationships=len(seen))
    functions = [dict(key=key, kind=graph.nodes[i-1]['labels'][0], name=graph.nodes[i-1]['properties']['name'])
                 for key, i in catalog.items()]
    links = set()
    link_stats = stats['prd_cross_function_links']
    for i, chunk in enumerate(chunks, 1):
        if stopped:
            break
        if progress:
            progress('跨功能关系', processed, planned)
        result = ask('prd_cross_function_links', LINK_INSTRUCTION,
                     dict(functional_nodes=functions, prd_lines=_numbered(chunk)),
                     CrossLinks, lambda r, rows=chunk: _links(r, catalog, rows),
                     'document' if len(chunks) == 1 else f'chunk={i}/{len(chunks)}')
        processed += 1
        for item in result.relations if result else ():
            key = item.source_key, item.target_key, item.relation, item.evidence_line, item.evidence_quote
            if key in links:
                link_stats['filtered'] += 1
                continue
            links.add(key)
            graph.edge(catalog[item.source_key], catalog[item.target_key], item.relation,
                       **citation(item, 'llm_cross_link'))
    if progress and not stopped:
        progress('校验与组装', processed, planned)
    link_stats['relationships'] = len(links)
    before = len(graph.relationships)
    attach_explicit_references(graph, path, lines, explicit_ids)
    stats['explicit_references']['relationships'] = len(graph.relationships) - before
    raw = graph.snapshot()
    raw['metadata'].update(generation_method='llm_hierarchy_then_behaviors_then_cross_links',
                           functional_nodes=len(graph.nodes)-len(seen), behavior_nodes=len(seen),
                           cross_function_links=len(links), pending_semantic_relations=len(links),
                           review_status='pending')
    return finish(raw)
