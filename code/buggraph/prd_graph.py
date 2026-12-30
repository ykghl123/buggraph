"""Build PRD graphs through validated, staged LLM extraction.

The local Markdown pass is deliberately limited to preserving explicit FR/AC
identifiers, their explicit references, and code-block boundaries. It does not
infer functional nodes or turn prose into behavior nodes.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from markdown_it import MarkdownIt
from markdown_it.token import Token

CODE = re.compile(r"(?:FR|AC)-[0-9]+", re.IGNORECASE | re.ASCII)
REF = re.compile(
    r"(?<![A-Z0-9_-])(?P<first>FR-[0-9]+)(?![A-Z0-9_])"
    r"(?:\s*(?:至|到|~|～|—|–|-)\s*(?P<last>(?:FR-)?[0-9]+))?(?![A-Z0-9_-])",
    re.IGNORECASE | re.ASCII,
)
CASE_REF = re.compile(r"(?<![A-Z0-9_-])AC-[0-9]+(?![A-Z0-9_-])", re.IGNORECASE | re.ASCII)
ID_HEADERS = {"编号", "需求编号", "用例编号", "id", "requirementid", "caseid"}
REFERENCE_HEADERS = {"对应需求", "关联需求", "验证需求", "requirements"}
INPUT_HEADERS = {"场景与输入", "场景", "输入", "scenario", "input"}
FIELD_HEADERS = {'字段', '字段名', '字段名称', '配置字段', '参数', '参数名', '参数名称', '属性名',
                 'field', 'fieldname', 'parameter', 'parametername', 'param', 'key'}


class Graph:
    def __init__(self) -> None:
        self.nodes: list[dict] = []
        self.relationships: list[dict] = []
        self.warnings: list[str] = []
        self.documents: list[str] = []

    def node(self, label: str, key: str, **properties: object) -> int:
        node_id = len(self.nodes) + 1
        self.nodes.append({
            "node_id": node_id,
            "labels": [label],
            "properties": {"stable_key": key, **properties},
        })
        return node_id

    def edge(self, source: int, target: int, kind: str, **properties: object) -> None:
        self.relationships.append({
            "from_id": source, "to_id": target, "type": kind, "properties": properties,
        })

    def snapshot(self) -> dict:
        return {
            "nodes": self.nodes,
            "relationships": self.relationships,
            "metadata": {
                "total_nodes": len(self.nodes),
                "total_relationships": len(self.relationships),
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "schema": "bugseed/prd-hierarchy/v2",
                "documents": self.documents,
                "warnings": self.warnings,
            },
        }


def header_key(text: str) -> str:
    return "".join(text.casefold().split())


def inline_text(token: Token) -> str:
    return "".join(
        " " if child.type in {"softbreak", "hardbreak"} else child.content
        for child in (token.children or [])
        if child.type in {"text", "code_inline", "image", "softbreak", "hardbreak"}
    ).strip()


def table_rows(tokens: list[Token]) -> Iterator[tuple[bool, list[str], list[int] | None]]:
    """Yield table rows and their original Markdown line spans."""
    is_header = False
    stream = iter(tokens)
    for token in stream:
        if token.type == "thead_open":
            is_header = True
        elif token.type == "thead_close":
            is_header = False
        elif token.type == "tr_open":
            cells = []
            for cell in stream:
                if cell.type == "tr_close":
                    break
                if cell.type == "inline":
                    cells.append(inline_text(cell))
            yield is_header, cells, token.map


def requirement_refs(text: str, known: dict[str, int]) -> tuple[list[str], list[str]]:
    """Resolve explicit FR references and ranges without inferring partial ranges."""
    selected: dict[str, None] = {}
    missing: dict[str, None] = {}
    for match in REF.finditer(text.upper()):
        first, last = match.group("first", "last")
        if last is None:
            (selected if first in known else missing)[first] = None
            continue
        last = last if last.startswith("FR-") else f"FR-{last}"
        left, right = int(first[3:]), int(last[3:])
        if left > right or first not in known or last not in known:
            missing[f"{first}–{last}"] = None
            continue
        members = sorted(
            (key for key in known if key.startswith("FR-") and left <= int(key[3:]) <= right),
            key=lambda key: (int(key[3:]), key),
        )
        if len({int(key[3:]) for key in members}) != len(members) or len(members) != right - left + 1:
            missing[f"{first}–{last}"] = None
            continue
        selected.update(dict.fromkeys(members))
    return list(selected), list(missing)


def markdown_source(text: str, path: str, *, fields=None) -> tuple[dict[int, str], dict]:
    """Collect source lines and explicit IDs, never graph nodes."""
    lines = text.split("\n")
    parser = MarkdownIt('commonmark').enable('table')
    tokens = parser.parse(text)
    # Some exports omit the blank line before a table. Reparse just those
    # paragraph tails and map the table rows back to the original document.
    extra = []
    for token in tokens:
        if token.type != 'paragraph_open' or not token.map:
            continue
        start, end = token.map
        for offset in range(start + 1, end - 1):
            if '|' not in lines[offset] or not re.match(r'^\s*\|?\s*:?-+', lines[offset + 1]):
                continue
            fragment = parser.parse('\n'.join(lines[offset:end]))
            if fragment and fragment[0].type == 'table_open':
                for item in fragment:
                    if item.map:
                        item.map = [n + offset for n in item.map]
                extra.extend(fragment)
                break
    tokens.extend(extra)
    known = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type == "table_open":
            end = next(i for i in range(index + 1, len(tokens)) if tokens[i].type == "table_close")
            headers: list[str] = []
            last_fields = []
            for is_header, cells, span in table_rows(tokens[index + 1:end]):
                if is_header:
                    headers = cells
                    continue
                if not span:
                    continue
                line = span[0] + 1
                # Exported multiline descriptions sometimes close the row on the next line.
                if (last_fields and len(headers) > 1 and not lines[line-2].rstrip().endswith('|')
                        and '|' not in lines[line-1].rstrip().removesuffix('|')):
                    for field in last_fields:
                        field['end_line'] = line
                    continue
                last_fields = []
                columns = {header_key(h): value for h, value in zip(headers, cells)}
                if fields is not None:
                    for header, value in columns.items():
                        name = re.split(r'>\s+', value, maxsplit=1)[0].lstrip('+ ').strip()
                        if header in FIELD_HEADERS and name:
                            last_fields.append(dict(line=line, field=name))
                    fields.extend(last_fields)
                identifier = next((columns.get(header_key(h), "") for h in headers
                                   if header_key(h) in ID_HEADERS), "")
                if not CODE.fullmatch(identifier):
                    continue
                identifier = identifier.upper()
                if identifier in known:
                    raise ValueError(f"{path}:{line}: 重复的编号 {identifier}")
                known[identifier] = (line, columns)
            index = end
        elif token.type in {"fence", "code_block"} and token.map:
            start, stop = token.map
            lines[start:stop] = [''] * (stop - start)
        index += 1
    return dict(enumerate(lines, 1)), known


def attach_explicit_references(graph: Graph, path: str, lines: dict[int, str], known: dict) -> None:
    """Attach author-supplied references only when their LLM nodes are unambiguous."""
    by_source = {}
    for node in graph.nodes:
        by_source.setdefault((node['labels'][0], node['properties']['start_line']), []).append(node)
    matched_nodes = {}
    for identifier, (line, _) in known.items():
        requirement = identifier.startswith('FR-')
        candidates = by_source.get(('Requirement' if requirement else 'Scenario', line), [])
        if len(candidates) != 1:
            graph.warnings.append(f'{path}:{line}: {identifier} 未唯一对应到模型节点')
            continue
        node, = candidates
        node['properties']['requirement_id' if requirement else 'case_id'] = identifier
        if not requirement:
            node['labels'].append('AcceptanceCase')
        matched_nodes[identifier] = node['node_id']

    for case, (line, columns) in known.items():
        if not case.startswith('AC-'):
            continue
        references = '，'.join(v for k, v in columns.items() if k in REFERENCE_HEADERS)
        scenario = '，'.join(v for k, v in columns.items() if k in INPUT_HEADERS)
        evidence = dict(origin='explicit', path=path, start_line=line, end_line=line, source_text=lines[line])
        matched, missing = requirement_refs(references, known)
        for identifier in matched:
            if case in matched_nodes and identifier in matched_nodes:
                graph.edge(matched_nodes[case], matched_nodes[identifier], 'VERIFIES', **evidence)
        if references and not (matched or missing) and references not in {"-", "—", "无"}:
            graph.warnings.append(f"{path}:{line}: 无法解析对应需求 {references}")
        for identifier in dict.fromkeys(CASE_REF.findall(scenario.upper())):
            if identifier not in known:
                missing.append(identifier)
            elif identifier != case and case in matched_nodes and identifier in matched_nodes:
                graph.edge(matched_nodes[case], matched_nodes[identifier], 'REFERENCES_CASE', **evidence)
        for identifier in missing:
            graph.warnings.append(f"{path}:{line}: 未找到或范围不完整的引用 {identifier}")


def table_coverage(fields, nodes):
    """Measure cited field occurrences, not incidental matches in copied source rows."""
    citations = {}
    for node in nodes:
        props = node['properties']
        citations.setdefault(props['start_line'], []).append(props['evidence'])
    missing = []
    for row in fields:
        name = re.escape(row['field'])
        pattern = rf'(?<![a-zA-Z0-9_]){name}(?![a-zA-Z0-9_])'
        span = range(row['line'], row.get('end_line', row['line']) + 1)
        if not any(re.search(pattern, quote) for line in span for quote in citations.get(line, ())):
            missing.append(row)
    covered = len(fields) - len(missing)
    return dict(total=len(fields), covered=covered, missing=missing,
                rate=round(covered / len(fields), 4) if fields else None)


def parse_document(text: str, path: str = "PRD.md", *, client=None, allow_partial=False, progress=None,
                   business_relations=True) -> dict:
    """Parse a PRD with staged LLM semantics; never fall back to heuristic rules."""
    if client is None:
        raise ValueError("PRD 分阶段语义构图需要配置 LLM；本地规则构图已停用。")
    normalized = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    from .prd_semantics import extract_hierarchy
    fields = []
    lines, known = markdown_source(normalized, path, fields=fields)
    raw = extract_hierarchy(lines, path, known, client, allow_partial=allow_partial, progress=progress)
    raw['metadata']['table_field_coverage'] = table_coverage(fields, raw['nodes'])
    if business_relations:
        from .business_relations import augment
        augment(raw)
    return raw
