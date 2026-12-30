"""Local source evidence. Only method edges are eligible for retrieval."""
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import re

from .config import digest
from .graph import _code, tokens

ARTIFACT_SUFFIXES = {'.sql', '.xml'}
SUPPORT = {'SOURCE_EVIDENCE', 'CONFIG_CONTEXT', 'SHARES_FIELD'}
IDENTIFIER = re.compile(r'[A-Za-z][A-Za-z0-9_]*')
COMMON = {'true', 'false', 'null', 'none', 'default', 'return', 'value', 'name', 'data', 'this',
          'from', 'select', 'where', 'function', 'class', 'public', 'private', 'type', 'string',
          'int', 'void', 'def', 'self', 'get', 'set', 'and', 'not', 'for', 'the', 'with', 'new'}
OPS = {
    'history': r'迁移|历史|migration|alter\s+table|add\s+column',
    'batch': r'批量|导入|excel|importrow|batch|parse|解析|转换',
    'filter': r'筛选|过滤|查询|filter|query|criteria|where|equalto|search',
    'default': r'默认|初始|重置|default|initial|reset|\?\?|==\s*null',
    'save': r'提交|保存|修改|新增|更新|save|update|insert|submit|create|payload',
    'runtime': r'命中|生效|返回结果|evaluate|resolve|compute|matchresult',
    'display': r'展示|显示|display|render|show',
}
TEST_PATH = re.compile(r'(^|/)(__tests__|tests?|specs?)/|(?:\.test|\.spec|Test)\.\w+$|_test\.go$')


def _role(text):
    return next((op for op, pattern in OPS.items() if re.search(pattern, text, re.I)), 'reference')


def _symbols(text):
    for symbol in IDENTIFIER.findall(text):
        key = symbol.replace('_', '').lower()
        if len(key) >= 3 and key not in COMMON:
            yield key


def _fields(text):
    text = re.sub(r'https?://[^\s)]+', '', text)
    # Inline response examples may start mid-sentence, after a line break.
    text = re.split(r'"\w+"\s*:\s*[^|]*?"\w+"\s*:', text, maxsplit=1)[0]
    fields = set(_symbols(text))
    for word, names in [('状态', ('state', 'status')), ('金额', ('amount',)), ('价格', ('price',)),
                        ('数量', ('quantity',)), ('折扣', ('discount',)), ('主题', ('theme',))]:
        if word in text:
            fields.update(names)
    return fields




@dataclass(frozen=True)
class Anchor:
    """Identify a source line and its role in a requirement match."""
    node: int
    line: int
    code: str
    role: str
    domain: str = ''
    scope: str = ''
    previous: str = ''


def artifact_path(root, path, suffixes):
    """Only graph-declared, supported files inside the selected source root."""
    relative = Path(path)
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError('非法文件证据路径')
    if relative.suffix.lower() not in set(suffixes) | ARTIFACT_SUFFIXES:
        return None
    source = (root / relative).resolve()
    if not source.is_relative_to(root) or source.suffix != relative.suffix:
        raise ValueError('文件证据超出源码范围')
    return source if source.is_file() else None


def _sources(g, code_ids):
    # Resolve nested callbacks to the smallest usable enclosing method first.
    seen = set()
    for i in sorted(g.usable, key=lambda i: (len(g.methods[i]['lines']), i)):
        path = g.methods[i]['path']
        if TEST_PATH.search(path):
            continue
        rows = g.methods[i]['lines']
        masked = _code('\n'.join(rows.values()), Path(path).suffix).split('\n')
        start = min(rows)
        for line, text in g.source_lines(i).items():
            if (path, line) not in seen:
                seen.add((path, line))
                yield i, path, line, text, '', masked[line - start]
    for i in sorted(code_ids):
        node = g.nodes[i]
        p = node['properties']
        path = p.get('path')
        if 'File' not in node['labels'] or not path or TEST_PATH.search(path):
            continue
        source = artifact_path(g.source_root, path, g.suffixes)
        if not source:
            continue
        if p.get('sha256') and digest(source) != p['sha256']:
            raise ValueError(f'文件证据与代码图摘要不一致：{path}')
        previous = ''
        with source.open(encoding='utf-8-sig') as stream:
            for line, text in enumerate(stream, 1):
                text = text.strip()
                if text and not text.startswith(('//', '#', '*', '/*', '--', '<!--')):
                    yield i, path, line, text, previous, text
                previous = text


def _edge(g, edition, doc, anchor, kind, reason, score=.94, path=None, field=None):
    i, j = anchor.node, anchor.line
    p = g.nodes[doc]['properties']
    file = g.nodes[i]['properties']['path']
    ev = dict(path=file, line=j, code=anchor.code, reason=reason, quote=g.docs[doc],
              text=g.docs[doc], prd_line=p.get('start_line'))
    props = dict(prd_node_id=doc, code_node_id=i, prd_source_edition=edition, evidence=ev,
                 role=anchor.role, domain=anchor.domain, scope=anchor.scope, field=field)
    if anchor.previous and anchor.role in ('migration', 'excel'):
        ev['table_declaration' if anchor.role == 'migration' else 'annotation'] = anchor.previous
    if kind == 'CONFIG_CONTEXT':
        props.update(review_status='pending', depends_on_unreviewed_edge=True)
    elif kind == 'IMPLEMENTED_BY':
        m = g.methods[i]
        g.check(i, file, [j])
        ev.update(signature=m['signature'], shared_terms=sorted(tokens(g.docs[doc]) &
                  tokens(m['signature'] + ' ' + m['doc'] + ' ' + anchor.code)))
        if anchor.role == 'save_default' and j+1 in m['lines']:
            ev['continuation'] = m['lines'][j+1]
        props.update(confidence=round(score, 4), depends_on_unreviewed_edge=False,
                     match_strategy='VERIFIED_CALL_PATH' if path else 'FIELD_OPERATION')
        if path:
            props['call_path'] = path
        if {'AcceptanceCase', 'Case', 'Scenario'}.intersection(g.nodes[doc]['labels']):
            kind = 'EXERCISES'
    return dict(from_id=doc, to_id=i, type=kind, properties=props)


def _generic(g, edition, doc, role, scope, fields, index):
    """Match whole normalized identifiers and a compatible operation, never a top-k word overlap."""
    best = {}
    for field in sorted(fields):
        for a in index.get(field, ()):
            if scope and a.scope and a.scope != scope:
                continue
            method = g.methods.get(a.node)
            if not method:
                if role == a.role or role == 'reference':
                    best[a.node, a.line] = _edge(g, edition, doc, a, 'SOURCE_EVIDENCE',
                                                 '字段声明或文件映射', field=field)
                continue
            named = field in _symbols(method['name'])
            if role != 'reference' and a.role != role:
                if role == 'runtime' and a.role in {'default', 'save'}:
                    best.setdefault(a.node, _edge(g, edition, doc, a, 'CONFIG_CONTEXT',
                                                  '配置不证明运行时结果', field=field))
                continue
            if not named and (role == 'reference' or a.line == method['declaration']):
                continue
            key = a.node
            if key not in best or best[key]['type'] == 'CONFIG_CONTEXT':
                best[key] = _edge(g, edition, doc, a, 'IMPLEMENTED_BY',
                                  '原文指名的方法' if named else '字段和操作一致', .88, field=field)
    # A legacy plain-language rule may explicitly name the entire documented operation.
    if not best:
        text = g.docs[doc].strip('。 .')
        if len(text) >= 4:
            for i in sorted(g.usable):
                m = g.methods[i]
                line = m['declaration']
                if (text == m['doc'].strip('。 .') and line in m['evidence_lines']
                        and not TEST_PATH.search(m['path'])):
                    a = Anchor(i, line, m['lines'][line], role)
                    best[i] = _edge(g, edition, doc, a, 'IMPLEMENTED_BY', '完整操作说明与方法文档一致', .75)
    yield from best.values()


def collect(g, code_ids, edition):
    """Collect evidence links and coverage for the document nodes.

    Args:
        g: Graph providing requirement text and code evidence.
        code_ids: Code nodes eligible for evidence collection.
        edition: Graph edition associated with the resulting links.
    """
    intents = {doc: ('', _role(text), '') for doc, text in g.docs.items()}
    fields = {doc: _fields(text) for doc, text in g.docs.items()}
    wanted = set().union(*fields.values()) if fields else set()
    index = defaultdict(list)
    if wanted:
        for i, path, j, code, previous, clean in _sources(g, code_ids):
            method = g.methods.get(i)
            # Quoted dictionary keys/JSX names are fields too, not arbitrary string literals.
            keys = re.findall(r'''(?:\[|name\s*=\s*)["'](\w+)["']|["'](\w+)["']\s*:''', code)
            symbols = set(_symbols(clean))
            for first, second in keys:
                symbols.update(_symbols(first or second))
            for field in sorted(wanted & symbols):
                if not method and not (path.endswith(('.xml', '.sql')) or
                                       re.search(r'\b(?:private|public|protected|const|let|var)\b', clean)):
                    continue
                name = method['name'] if method else ''
                op = _role(clean + ' ' + name)
                if method and op == 'reference':
                    op = _role(method['doc'])
                index[field].append(Anchor(i, j, code, op))
    edges, coverage = [], {}
    for doc, (domain, role, scope) in intents.items():
        coverage[doc] = dict(domain=domain, role=role, scope=scope, links={})
        edges.extend(_generic(g, edition, doc, role, scope, fields[doc], index))
    return edges, coverage
