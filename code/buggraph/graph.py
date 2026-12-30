"""Validated source and relationship indexes for a caller-supplied graph."""

from collections import defaultdict
import ast
from pathlib import Path
import re


CROSS = {'IMPLEMENTED_BY', 'EXERCISES'}
HIERARCHY = {'HAS_CHILD', 'PARENT_OF', 'HAS_BEHAVIOR'}
DEFINES = {'DEFINES_METHOD', 'DEFINES_FUNCTION'}
CALLABLE = {'Method', 'Function'}
ACCESSOR = re.compile(r'(?:get|set|is)[A-Z]')
_TRIVIAL = re.compile(
    r'\{\s*(?:return\s+(?:this\.)?\w+|(?:this\.)?\w+\s*=\s*\w+)\s*;\s*\}\s*$'
)
_STRINGS = r'''""".*?"""|'{3}.*?'{3}|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*' '''.strip()
_JAVA = re.compile(_STRINGS + r'|//[^\n]*|/\*.*?\*/', re.S)
_GO = re.compile(_STRINGS + r'|`[^`]*`|//[^\n]*|/\*.*?\*/', re.S)
_PYTHON = re.compile(_STRINGS + r'|#[^\n]*', re.S)
JS_SUFFIXES = {'.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs'}
_JS = re.compile(_STRINGS + r'|`(?:\\.|[^`\\])*`|//[^\n]*|/\*.*?\*/', re.S)
_FEATURE = re.compile(
    r'\b\w+(?:\.\w+)+(?=\s*\()|==|!=|>=|<=|&&|\|\||//=?|\*\*=?|[+*/%\-]=?|[<>]'
)
NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
_JAVA_CONSTANT = re.compile(
    rf'\s*(?:(?:private|public|protected)\s+)?static\s+final\s+\w+\s+(\w+)\s*=\s*({NUMBER})[fFdDlL]?;'
)
_PY_CONSTANT = re.compile(rf'([A-Z][A-Z_0-9]*)\s*(?::\s*\w+\s*)?=\s*({NUMBER})\s*(?:#.*)?$')


def tokens(text):
    """Extract normalized search terms from text and code identifiers."""
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text).lower()
    result = set(re.findall(r'[a-z]{2,}|\d+(?:\.\d+)?', text))
    for group in re.findall('[一-龥]+', text):
        result.update(group[j:j + 2] for j in range(len(group) - 1))
    return result


def _code(body, suffix):
    # Preserve offsets and line numbers for evidence checks while hiding literals.
    pattern = _JS if suffix in JS_SUFFIXES else {'.py': _PYTHON, '.go': _GO}.get(suffix, _JAVA)
    return pattern.sub(lambda m: re.sub(r'[^\n]', ' ', m[0]), body)


def _constants(src, start, words, python):
    constants, values, contracts = {}, {}, {}
    pattern = _PY_CONSTANT if python else _JAVA_CONSTANT
    for j, line in enumerate(src[:start - 1], 1):
        match = pattern.match(line)
        if not match or match[1] not in words:
            continue
        constants[j] = line.strip()
        values[j] = match[2]
        if not python and j >= 2 and src[j - 2].strip().endswith('*/'):
            for row in range(j - 1, max(0, j - 12), -1):
                if '/*' in src[row - 1]:
                    contracts[j] = '\n'.join(src[row - 1:j - 1]).strip()
                    break
    return constants, values, contracts


def _properties(item, where):
    if not isinstance(item, dict) or not isinstance(item.get('properties', {}), dict):
        raise ValueError(f'{where}: expected an object with optional properties')
    return item.get('properties', {})


class Graph:
    """Index graph nodes, relationships, and their source evidence."""
    def __init__(self, raw: dict, source_root: Path, *, exclude: bool = True,
                 suffixes: tuple[str, ...] = ('.java', '.py', '.go'), pairs=()):
        self.source_root = Path(source_root).resolve()
        if not self.source_root.is_dir():
            raise ValueError(f'Invalid source root: {source_root}')
        self.exclude = exclude
        self.suffixes = tuple(suffixes)
        self.pairs = tuple(tuple(pair) for pair in pairs)
        if any(len(pair) != 2 or not all(isinstance(t, str) and t for t in pair)
               for pair in self.pairs):
            raise ValueError('Expected pairs of two action tokens')

        self.nodes, self.docs, self.edges = {}, {}, {}
        self.out, self.inc = defaultdict(list), defaultdict(list)
        self.cross, self.rules = defaultdict(list), defaultdict(set)
        self.owner, self.methods = {}, {}
        self.pending, self.usable = set(), set()
        self._evidence = {}
        self._python_signatures = {}
        if not isinstance(raw, dict) or not isinstance(raw.get('nodes'), list):
            raise ValueError('Expected a nodes list')
        for no, node in enumerate(raw['nodes']):
            props = _properties(node, f'node {no}')
            i = node.get('node_id', node.get('id'))
            if type(i) is not int or i in self.nodes:
                raise ValueError(f'Invalid or duplicate node id: {i!r}')
            labels = node.get('labels', [])
            if not isinstance(labels, list) or not all(isinstance(t, str) for t in labels):
                raise ValueError(f'Node {i}: invalid labels')
            self.nodes[i] = dict(node, labels=labels, properties=props)
            if isinstance(props.get('source_text'), str) and {
                    'Requirement', 'AcceptanceCase', 'Rule', 'Case', 'Behavior', 'Scenario'}.intersection(labels):
                self.docs[i] = props['source_text']

        self._index_edges(raw.get('relationships', []))
        files = {}
        for i, node in self.nodes.items():
            if CALLABLE.intersection(node['labels']):
                self._index_method(i, node['properties'], files)

    def _index_edges(self, edges):
        if not isinstance(edges, list):
            raise ValueError('Expected a relationships list')
        seen = set()
        for no, edge in enumerate(edges):
            props = _properties(edge, f'edge {no}')
            a, b, kind = edge.get('from_id'), edge.get('to_id'), edge.get('type')
            if any(type(i) is not int or i not in self.nodes for i in (a, b)):
                raise ValueError(f'Dangling edge {no}: {a!r} -> {b!r}')
            if not isinstance(kind, str) or not kind:
                raise ValueError(f'Edge {no}: missing type')
            if 'id' in edge or 'relationship_id' in edge:
                eid = edge.get('relationship_id', edge.get('id'))
                if type(eid) not in (int, str) or eid in seen:
                    raise ValueError(f'Invalid or duplicate relationship id: {eid!r}')
                seen.add(eid)
            # Validate topology before filtering. Retained edges keep their input offsets.
            if props.get('depends_on_unreviewed_edge') or props.get('review_status') in ('pending', 'unreviewed'):
                if self.exclude:
                    continue
                self.pending.add(no)
            self.edges[no] = dict(edge, properties=props)
            self.out[a].append((b, kind, no))
            self.inc[b].append((a, kind, no))
            if kind in CROSS:
                if a not in self.docs or CALLABLE.isdisjoint(self.nodes[b]['labels']):
                    raise ValueError(f'Edge {no}: expected document -> method or function')
                confidence = props.get('confidence', 1.0)
                if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
                    raise ValueError(f'Edge {no}: invalid confidence')
                self.cross[a].append((b, no, confidence))
                self.rules[b].add(a)
            if kind in DEFINES:
                self.owner[b] = a

    def _source(self, i, path, files):
        if not isinstance(path, str) or not path or Path(path).is_absolute():
            raise ValueError(f'Node {i}: expected a relative source path')
        try:
            resolved = (self.source_root / path).resolve(strict=True)
            if (not resolved.is_relative_to(self.source_root) or not resolved.is_file()
                    or Path(path).suffix not in self.suffixes or resolved.suffix not in self.suffixes):
                raise ValueError(f'Node {i}: source path not allowed: {path}')
            if resolved not in files:
                files[resolved] = resolved.read_text(encoding='utf-8').splitlines()
        except (OSError, RuntimeError, UnicodeError) as exc:
            raise ValueError(f'Node {i}: cannot read source: {path}') from exc
        return files[resolved]

    def _index_method(self, i, props, files):
        path, name = props.get('path'), props.get('name')
        src = self._source(i, path, files)
        start, end = props.get('start_line'), props.get('end_line')
        if (not isinstance(name, str) or not name.strip() or type(start) is not int
                or type(end) is not int or not 1 <= start <= end <= len(src)):
            raise ValueError(f'Node {i}: invalid name or source range in {path}')
        lines = {j: src[j - 1].strip() for j in range(start, end + 1)}
        suffix = Path(path).suffix
        python = suffix == '.py'
        code = _code('\n'.join(lines.values()), suffix)
        rows = dict(enumerate(code.split('\n'), start))
        # Some producers omit name_start_line (e.g. decorated functions).
        row = props.get('name_start_line')
        if row is not None and (type(row) is not int or row not in rows):
            raise ValueError(f'Node {i}: invalid name_start_line in {path}')
        if not re.search(r'(?<![\w$])' + re.escape(name) + r'(?![\w$])',
                         code if row is None else rows[row]):
            raise ValueError(f'Node {i}: name does not match source in {path}')
        owner = self.nodes[self.owner[i]]['properties'].get('name') if i in self.owner else ''
        owner = owner or ''
        if not isinstance(owner, str):
            raise ValueError(f'Node {i}: invalid owner name')
        params = props.get('param_types') or []
        if not isinstance(params, (list, tuple)) or not all(isinstance(p, str) for p in params):
            raise ValueError(f'Node {i}: invalid param_types')
        signature = f"{owner + '.' if owner else ''}{name}({','.join(params)})"
        words = set(re.findall(r'\b\w+\b', code))
        constants, values, contracts = (_constants(src, start, words, python)
                                        if suffix in ('.java', '.py') else ({}, {}, {}))
        self.methods[i] = dict(
            id=i, name=name, owner=owner, signature=signature, path=path,
            package=str(Path(path).parent), doc=props.get('docstring') or '', lines=lines,
            constants=constants, constant_values=values, contracts=contracts, param_types=params,
            declaration=row or start, end_line=end,
            features=words | set(_FEATURE.findall(code)),
        )
        self._evidence[i] = {j for j, s in rows.items() if s.strip(' \t{};')}
        self.methods[i]['evidence_lines'] = sorted(self._evidence[i])
        if python:
            if name not in ('__init__', '__new__'):
                self.usable.add(i)
        elif suffix == '.go':
            if props.get('has_body', '{' in code):
                self.usable.add(i)
        elif suffix in JS_SUFFIXES:
            if owner != name and ('{' in code or '=>' in code):
                self.usable.add(i)
        elif owner != name and '{' in code and not (ACCESSOR.match(name) and _TRIVIAL.search(code)):
            self.usable.add(i)

    def neighbors(self, i, types, direction='both'):
        """Return adjacent node IDs and edge indexes in sorted order.

        Args:
            i: Node ID to look up.
            types: Relationship types to include.
            direction: Include incoming edges, outgoing edges, or both.
        """
        edges = []
        if direction != 'in':
            edges.extend(self.out.get(i, ()))
        if direction != 'out':
            edges.extend(self.inc.get(i, ()))
        return sorted((j, k) for j, kind, k in edges if kind in types)

    def walk(self, start, types, depth, direction='both'):
        """Yield acyclic paths up to the requested depth.

        Args:
            start: Starting node ID.
            types: Relationship types to traverse.
            depth: Maximum number of edges per path.
            direction: Traverse incoming edges, outgoing edges, or both.
        """
        def visit(ids, refs):
            if len(refs) >= depth:
                return
            seen = set()
            for j, k in self.neighbors(ids[-1], types, direction):
                pair = (j, self.edges[k]['type'])
                if j in ids or pair in seen:
                    continue
                seen.add(pair)
                yield ids + [j], refs + [k]
                yield from visit(ids + [j], refs + [k])

        yield from visit([start], [])

    def path(self, ids, refs, inferred=None):
        """Validate the path and annotate its relationship steps.

        Args:
            ids: Ordered node IDs along the path.
            refs: Edge indexes between consecutive nodes.
            inferred: Optional description for a step without an edge index.
        """
        if len(ids) != len(refs) + 1 or any(type(i) is not int or i not in self.nodes for i in ids):
            raise ValueError('Invalid path length or unknown node')
        steps = []
        for a, b, k in zip(ids, ids[1:], refs):
            if k is None and inferred:
                steps.append({'inferred': inferred})
                continue
            edge = self.edges.get(k) if type(k) is int else None
            if not edge or {a, b} != {edge['from_id'], edge['to_id']}:
                raise ValueError(f'Disconnected path step: {a} -> {b} via {k}')
            steps.append(dict(edge_index=k, type=edge['type'], reverse=edge['from_id'] != a))
        return dict(nodes=ids, steps=steps, hops=len(refs), unreviewed=bool(self.pending.intersection(refs)))

    def context(self, i, source=True):
        """Return method metadata, call neighbors, and optional source evidence.

        Args:
            i: Method node ID.
            source: Whether to include source lines and extracted evidence.
        """
        method = self.methods[i]
        result = {key: method[key] for key in ('id', 'signature', 'path', 'doc')}
        for key, direction in [('callers', 'in'), ('callees', 'out')]:
            result[key] = {j: self.methods[j]['signature']
                           for j, _ in self.neighbors(i, {'CALLS'}, direction) if j in self.methods}
        if source:
            result.update(lines=method['lines'], constants=method['constants'], contracts=method['contracts'],
                          evidence_lines=sorted(self._evidence[i]),
                          citeable_source=self.source_lines(i))
        return result

    def source_lines(self, i):
        """Actual non-trivial source lines that this method can cite."""
        return {j: line for j, line in self.methods[i]['lines'].items() if j in self._evidence[i]}

    def requires_inputs(self, i):
        """Detect required inputs without importing or running the source module."""
        m = self.methods[i]
        path = m['path']
        if not path.endswith('.py'):
            return bool(m['param_types'])
        if path not in self._python_signatures:
            signatures = defaultdict(list)
            try:
                tree = ast.parse('\n'.join(self._source(i, path, {})))
            except (SyntaxError, RecursionError):
                pass
            else:
                for fn in ast.walk(tree):
                    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    args = fn.args
                    positional = args.posonlyargs + args.args
                    required = len(positional) - len(args.defaults)
                    static = any(getattr(d, 'id', '') == 'staticmethod' or getattr(d, 'attr', '') == 'staticmethod'
                                 for d in fn.decorator_list)
                    receiver = bool(required and not static and positional[0].arg in ('self', 'cls'))
                    signatures[fn.name].append((fn.lineno, required, receiver, any(d is None for d in args.kw_defaults)))
            self._python_signatures[path] = signatures
        matches = [row for row in self._python_signatures[path].get(m['name'], ())
                   if m['declaration'] <= row[0] <= m['end_line']]
        if not matches:
            return bool(m['param_types'])
        _, required, receiver, keyword_only = min(matches)
        owner = self.nodes.get(self.owner.get(i), {}).get('labels', [])
        return bool(required - (receiver and 'Class' in owner) or keyword_only)

    def check(self, i, path, lines):
        """Validate that a citation references evidence for the stated method.

        Args:
            i: Method node ID.
            path: Cited source path.
            lines: Cited line numbers.
        """
        if type(i) is not int or i not in self.methods or path != self.methods[i]['path']:
            raise ValueError('Invalid method or source path')
        try:
            evidence = list(lines)
        except TypeError as exc:
            raise ValueError('Expected evidence line numbers') from exc
        if not evidence or any(type(j) is not int or j not in self._evidence[i] for j in evidence):
            raise ValueError(f'Node {i}: invalid evidence lines')
