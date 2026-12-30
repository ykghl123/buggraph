"""Independently verify CGR Java call sites without altering the Tree-sitter graph."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
import re
from shutil import copytree
from tempfile import TemporaryDirectory

from tree_sitter import Language, Parser
from tree_sitter_java import language

from .config import digest
from .tree_builder import SKIP, field, text


TYPES = {'class_declaration', 'interface_declaration', 'record_declaration',
         'enum_declaration', 'annotation_type_declaration'}
DECLARATIONS = {'method_declaration', 'constructor_declaration'}
SCOPE_BOUNDARIES = TYPES | DECLARATIONS | {'lambda_expression', 'class_body'}
BASES = {'superclass', 'super_interfaces', 'extends_interfaces', 'type_parameters'}
QUALIFIED = re.compile(r'[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*')
PRIMITIVES = {'boolean', 'byte', 'short', 'char', 'int', 'long', 'float', 'double'}


def _walk(node, stop=()):
    children = list(reversed(node.named_children))
    while children:
        child = children.pop()
        yield child
        if child.type not in stop:
            children.extend(reversed(child.named_children))


def _norm(value):
    return re.sub(r'\s+', '', value)


def _points(node):
    return (node.start_point.row + 1, node.start_point.column,
            node.end_point.row + 1, node.end_point.column)


def _modifiers(node):
    mods = next((child for child in node.named_children if child.type == 'modifiers'), None)
    return {child.type for child in mods.children} if mods else set()


def _parameters(method):
    params = field(method, 'parameters')
    return [p for p in params.named_children if 'comment' not in p.type] if params else []


def _parameter_types(method):
    return tuple(_norm(text(field(p, 'type'))) for p in _parameters(method))


@dataclass
class Source:
    """Hold the parsed Java source and its per-file symbol indexes."""
    ast: object
    package: str
    imports: dict
    wildcard: bool
    declarations: dict


class JavaSource:
    """Index Java source and resolve graph endpoints and call sites."""
    def __init__(self, root, paths):
        root = root.resolve(strict=True)
        self.files, self.types = {}, defaultdict(list)
        self.sites, self.bindings = {}, {}
        parser = Parser(Language(language()))
        for path in paths:
            rel = PurePosixPath(path)
            if rel.is_absolute() or '..' in rel.parts:
                continue
            resolved = (root / path).resolve()
            if not resolved.is_relative_to(root) or not resolved.is_file():
                continue
            ast = parser.parse(resolved.read_bytes()).root_node
            if ast.has_error:
                continue
            package, wildcard, imports = '', False, defaultdict(set)
            for node in ast.named_children:
                if node.type == 'package_declaration':
                    package = next((text(n) for n in node.named_children
                                    if n.type in ('identifier', 'scoped_identifier')), '')
                elif node.type == 'import_declaration':
                    value = re.fullmatch(r'import\s+(static\s+)?([\w$.]+)(\.\*)?\s*;', text(node))
                    if not value or value[3]:
                        wildcard = True
                    else:
                        imports[value[2].rsplit('.', 1)[-1]].add(value[2])
            source = self.files[path] = Source(ast, package, imports, wildcard, defaultdict(list))
            for node in _walk(ast):
                if node.type in TYPES and node.parent == ast:
                    fqn = '.'.join(filter(None, (package, text(field(node)))))
                    self.types[fqn].append((path, node))
                if node.type in DECLARATIONS and node.parent.parent.type in TYPES:
                    key = (text(field(node)), *_points(node)[:3])
                    source.declarations[key].append(node)

    def endpoint(self, path, props, owner, *, cgr):
        """Match a graph endpoint to a method declaration.

        Args:
            path: Source path relative to the repository.
            props: Properties of the graph endpoint.
            owner: Properties of the declaring type.
            cgr: Whether the endpoint uses CGR metadata conventions.
        """
        source = self.files.get(path)
        if not source:
            return None
        key = tuple(props.get(k) for k in ('name', 'start_line', 'start_col', 'end_line'))
        methods = source.declarations.get(key, ())
        sig = props.get('param_types')
        if not isinstance(sig, list) or not all(isinstance(p, str) for p in sig):
            return None
        methods = [m for m in methods if _parameter_types(m) == tuple(map(_norm, sig))]
        matches = []
        for method in methods:
            cls, name = method.parent.parent, field(method)
            if (owner.get('path') == path and owner.get('name') == text(field(cls))
                    and owner.get('start_line') == _points(cls)[0]
                    and owner.get('start_col') == _points(cls)[1]
                    and props.get('name_start_line') == _points(name)[0]
                    and (not cgr or props.get('name_start_col') == _points(name)[1])):
                matches.append(method)
        return matches[0] if len(matches) == 1 else None

    def call(self, path, method, position):
        """Find the invocation at a recorded position within a Java method.

        Args:
            path: Source path relative to the repository.
            method: Parsed method declaration.
            position: Recorded source position of the invocation.
        """
        key = path, method.start_byte
        if key not in self.sites:
            by_position = defaultdict(list)
            body = field(method, 'body')
            if body:
                for node in _walk(body, SCOPE_BOUNDARIES):
                    if node.type == 'method_invocation':
                        by_position[_points(node)].append(node)
            self.sites[key] = by_position
        matches = self.sites[key].get(position, ())
        return matches[0] if len(matches) == 1 else None

    def _type(self, source, name):
        if not QUALIFIED.fullmatch(name):
            return None
        if '.' in name:
            first = name.split('.')[0]
            local_type = '.'.join(filter(None, (source.package, first)))
            if source.wildcard or source.imports.get(first) or self.types.get(local_type):
                return None
            keys = {name}
        else:
            explicit = source.imports.get(name)
            if not explicit and source.wildcard:
                return None
            keys = explicit or {'.'.join(filter(None, (source.package, name)))}
        if len(keys) != 1:
            return None
        matches = self.types.get(next(iter(keys)), ())
        return matches[0] if len(matches) == 1 else None

    def _bindings(self, path, method):
        key = path, method.start_byte
        if key not in self.bindings:
            owner = method.parent.parent
            fields = {text(field(var)) for child in field(owner, 'body').named_children
                      if child.type in ('field_declaration', 'constant_declaration')
                      for var in child.named_children if var.type == 'variable_declarator'}
            params = {text(field(p)): text(field(p, 'type'))
                      if p.type == 'formal_parameter' and not field(p, 'dimensions') else ''
                      for p in _parameters(method)}
            local = set()
            for node in _walk(method):
                if node.type in {'variable_declarator', 'catch_formal_parameter',
                                 'enhanced_for_statement', 'resource', 'type_pattern',
                                 'record_pattern_component'}:
                    local.add(text(field(node)) or next(
                        (text(c) for c in reversed(node.named_children) if c.type == 'identifier'), ''))
                elif node.type == 'instanceof_expression':
                    local.add(text(field(node)))
            names = {text(field(n)) for n in _walk(owner) if n.type in TYPES | {'type_parameter'}}
            self.bindings[key] = fields, params, local, names
        return self.bindings[key]

    def resolve(self, path, caller, call):
        """Resolve a Java invocation using the declaration and type indexes.

        Args:
            path: Source path relative to the repository.
            caller: Parsed declaration containing the invocation.
            call: Parsed invocation to resolve.
        """
        source, caller_owner = self.files[path], caller.parent.parent
        if caller_owner.parent != source.ast:
            return None, 'unsupported_receiver'
        plain_caller = not any(n.type in BASES for n in caller_owner.named_children)
        if not plain_caller:
            return None, 'unsupported_owner_hierarchy'
        if field(caller, 'type_parameters') or field(call, 'type_arguments'):
            return None, 'unsupported_signature'
        fields, params, local, nested_types = self._bindings(path, caller)
        obj = field(call, 'object')
        receiver = text(obj)
        if obj is None or obj.type == 'this':
            owner_ref, mode = (path, caller_owner), 'lexical_owner'
        elif obj.type == 'object_creation_expression':
            if any(n.type == 'class_body' for n in obj.named_children):
                return None, 'unsupported_receiver'
            type_name = text(field(obj, 'type'))
            if type_name.split('.')[0] in nested_types:
                return None, 'unsupported_receiver'
            owner_ref, mode = self._type(source, type_name), 'direct_new'
        elif obj.type == 'identifier' and receiver in params and receiver not in local:
            type_name = params[receiver]
            if type_name.split('.')[0] in nested_types:
                return None, 'unsupported_receiver'
            owner_ref, mode = self._type(source, type_name), 'parameter_type'
        elif obj.type in ('identifier', 'field_access') and QUALIFIED.fullmatch(receiver):
            first = receiver.split('.')[0]
            if first in fields | params.keys() | local | nested_types:
                return None, 'unsupported_receiver'
            owner_ref, mode = self._type(source, receiver), 'type_qualified'
        else:
            return None, 'unsupported_receiver'
        if not owner_ref:
            return None, 'unresolved_receiver_type'
        target_path, owner = owner_ref
        if owner.type not in {'class_declaration', 'interface_declaration'} or any(
                n.type in BASES for n in owner.named_children):
            return None, 'unsupported_owner_hierarchy'
        same_package = source.package == self.files[target_path].package
        if not same_package and 'public' not in _modifiers(owner):
            return None, 'target_not_accessible'
        name = text(field(call))
        # Even without an explicit superclass, Object methods may enter Java overload resolution.
        if name in {'equals', 'getClass', 'hashCode', 'toString', 'clone', 'finalize',
                    'notify', 'notifyAll', 'wait'}:
            return None, 'unsupported_owner_hierarchy'
        methods = [m for m in field(owner, 'body').named_children
                   if m.type == 'method_declaration' and text(field(m)) == name]
        if not methods:
            return None, 'no_direct_target'
        if any(field(m, 'type_parameters') or any(p.type != 'formal_parameter' or field(p, 'dimensions')
               for p in _parameters(m)) for m in methods):
            return None, 'unsupported_signature'
        args = field(call, 'arguments')
        arg_types = tuple(self._argument_type(a, source, params, local, nested_types)
                          for a in args.named_children if 'comment' not in a.type)
        if any(t is None for t in arg_types):
            return None, 'unresolved_arguments'
        member_types = {text(field(n)) for n in field(owner, 'body').named_children if n.type in TYPES}
        resolutions = [
            (m, tuple(None if t.split('.')[0] in member_types else
                      self._signature_type(t, self.files[target_path]) for t in _parameter_types(m)))
            for m in methods if len(_parameters(m)) == len(arg_types)
        ]
        # Do not discard an unknown same-arity signature and then pretend it cannot compete.
        if any(None in sig for _, sig in resolutions):
            return None, 'unsupported_signature'
        matches = [m for m, sig in resolutions if sig == arg_types]
        if len(matches) != 1:
            return None, 'unresolved_overload' if len(resolutions) > 1 else 'argument_type_mismatch'
        method = matches[0]
        modifiers = _modifiers(method)
        if ('private' in modifiers and owner_ref != (path, caller_owner)) or (
                not same_package and 'public' not in modifiers and owner.type != 'interface_declaration'):
            return None, 'target_not_accessible'
        if mode == 'type_qualified' and 'static' not in modifiers:
            return None, 'receiver_kind_mismatch'
        if mode in ('parameter_type', 'direct_new') and 'static' in modifiers:
            return None, 'receiver_kind_mismatch'
        if mode == 'lexical_owner' and 'static' in _modifiers(caller) and (
                obj is not None or 'static' not in modifiers):
            return None, 'receiver_kind_mismatch'
        if 'static' not in modifiers and mode != 'direct_new':
            if owner.type == 'interface_declaration':
                # The evidence is the declared interface symbol, never an inferred implementation.
                if mode != 'parameter_type':
                    return None, 'unsupported_dispatch'
            elif not (modifiers & {'private', 'final'} or 'final' in _modifiers(owner)):
                return None, 'unsupported_dispatch'
        return (target_path, method), 'java_ast_' + mode

    def _signature_type(self, typ, source):
        if typ in PRIMITIVES:
            return typ
        ref = self._type(source, typ)
        if ref:
            return ref[0], ref[1].start_byte
        if typ in ('String', 'java.lang.String') and (
                typ == 'java.lang.String' or not source.wildcard and not source.imports.get('String')
                and not self.types.get('.'.join(filter(None, (source.package, 'String'))))):
            return 'java.lang.String'
        return None

    def _argument_type(self, node, source, params, local, nested_types):
        kinds = {'string_literal': 'java.lang.String', 'character_literal': 'char',
                 'true': 'boolean', 'false': 'boolean'}
        if node.type in kinds:
            return kinds[node.type]
        if node.type == 'decimal_integer_literal':
            literal = text(node).replace('_', '').lower()
            if literal.endswith('l'):
                return 'long'
            if literal.isdecimal() and len(literal) <= 10 and int(literal) <= 2**31 - 1:
                return 'int'
        if node.type in ('decimal_floating_point_literal', 'hex_floating_point_literal'):
            return 'float' if text(node).lower().endswith('f') else 'double'
        if node.type == 'identifier' and text(node) not in local:
            typ = params.get(text(node))
            if typ and typ not in nested_types:
                return self._signature_type(typ, source)
        return None


def _graph_index(raw):
    nodes = {n['node_id']: n for n in raw['nodes']}
    owners = defaultdict(list)
    for edge in raw['relationships']:
        if edge['type'] in ('DEFINES_METHOD', 'DEFINES_FUNCTION'):
            owners[edge['to_id']].append(edge['from_id'])
    return nodes, owners


def _path(node):
    path = node.get('properties', {}).get('path')
    return path if isinstance(path, str) else ''


def supplement(root, main, candidates):
    """Append only verified missing method pairs; leave existing nodes/edges intact."""
    tree, tree_owners = _graph_index(main)
    cgr, cgr_owners = _graph_index(candidates)
    java = JavaSource(root, sorted({_path(n) for n in tree.values()
                                   if 'File' in n['labels'] and _path(n).endswith('.java')}))

    def symbol(nodes, owners, i, *, candidate=False):
        node = nodes.get(i, {})
        enclosing = owners.get(i, ())
        if 'Method' not in node.get('labels', ()) or len(enclosing) != 1:
            return None
        path = _path(node)
        method = java.endpoint(path, node['properties'], nodes[enclosing[0]]['properties'], cgr=candidate)
        return (path, method) if method else None

    main_ids = defaultdict(list)
    for i in tree:
        identity = symbol(tree, tree_owners, i)
        if identity:
            main_ids[identity].append(i)
    existing = {(e['from_id'], e['to_id']) for e in main['relationships'] if e['type'] == 'CALLS'}
    java_existing = sum(_path(tree[a]).endswith('.java') and _path(tree[b]).endswith('.java')
                        for a, b in existing)
    mapped, verified = {}, defaultdict(dict)
    counts, rejected = Counter(), Counter()
    for edge in candidates['relationships']:
        if edge['type'] != 'CALLS':
            continue
        a, b = edge['from_id'], edge['to_id']
        if not all(_path(cgr.get(i, {})).endswith('.java') for i in (a, b)):
            counts['excluded_non_java_or_external'] += 1
            continue
        counts['java_candidates'] += 1
        for i in (a, b):
            if i not in mapped:
                identity = symbol(cgr, cgr_owners, i, candidate=True)
                matches = main_ids.get(identity, ())
                mapped[i] = (matches[0], identity) if len(matches) == 1 else None
        if not mapped[a] or not mapped[b]:
            rejected['endpoint_not_unique_or_unverified'] += 1
            continue
        start, (path, caller) = mapped[a]
        end, target = mapped[b]
        props = edge.get('properties') or {}
        site = tuple(props.get(k) for k in ('line', 'col', 'end_line', 'end_col'))
        if not all(type(p) is int for p in site) or site[0] < 1 or min(site[1], site[3]) < 0:
            rejected['missing_call_site'] += 1
            continue
        call = java.call(path, caller, site)
        if call is None:
            rejected['call_site_not_in_mapped_method'] += 1
            continue
        resolved, how = java.resolve(path, caller, call)
        if resolved != target:
            rejected[how if resolved is None else 'source_target_mismatch'] += 1
            continue
        counts['verified_candidates'] += 1
        evidence = dict(zip(('line', 'col', 'end_line', 'end_col'), site))
        evidence.update(path=path, source='cgr', resolution=how)
        verified[start, end][site] = evidence

    seen_sites = sum(map(len, verified.values()))
    new, old_evidence = [], []
    for (a, b), by_site in sorted(verified.items()):
        sites = [by_site[key] for key in sorted(by_site)]
        if (a, b) in existing:
            old_evidence.append(dict(from_id=a, to_id=b, call_sites=sites))
        else:
            first = sites[0]
            new.append(dict(from_id=a, to_id=b, type='CALLS',
                            properties={**first, 'call_sites': sites}))
    main['relationships'].extend(new)
    return dict(original_java_calls=java_existing, java_candidates=counts['java_candidates'],
                excluded_non_java_or_external=counts['excluded_non_java_or_external'],
                verified_candidates=counts['verified_candidates'], verified_unique_sites=seen_sites,
                duplicate_verified_candidates=counts['verified_candidates'] - seen_sites,
                existing_pairs=len(old_evidence), added_pairs=len(new),
                added_sites=sum(len(e['properties']['call_sites']) for e in new),
                rejected=dict(sorted(rejected.items())), existing_pair_evidence=old_evidence)


def _ignore(folder, names):
    return {name for name in names if name in SKIP or (Path(folder) / name).is_symlink()}


def _fingerprint(root):
    checksum = sha256()
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root)
        if SKIP.intersection(relative.parts) or path.is_symlink():
            continue
        if path.is_file():
            checksum.update(relative.as_posix().encode() + b'\0')
            checksum.update(bytes.fromhex(digest(path)))
    return checksum.hexdigest()


def build_hybrid(root, work, *, cgr, timeout, cgr_max_bytes, progress, cgr_log):
    """Build a hybrid graph using CGR and source-derived evidence.

    Args:
        root: Source repository root.
        work: Directory for intermediate graph artifacts.
        cgr: Path to the CGR executable.
        timeout: Time limit for the CGR build.
        cgr_max_bytes: Maximum size of the CGR graph output.
        progress: Optional build progress callback.
        cgr_log: Optional callback for CGR output.
    """
    from .codebuild import build

    with TemporaryDirectory(dir=work, prefix='hybrid-') as tmp:
        scratch = Path(tmp)
        frozen = scratch / 'source' / root.name
        copytree(root, frozen, ignore=_ignore)
        fingerprint = _fingerprint(frozen)

        def confirm_snapshot():
            if _fingerprint(frozen) != fingerprint:
                raise ValueError('混合构图期间源码快照发生变化')

        main = build(frozen, 'tree-sitter', scratch)
        confirm_snapshot()
        candidates = build(frozen, 'cgr', scratch, cgr=cgr, timeout=timeout,
                           cgr_max_bytes=cgr_max_bytes, progress=progress, cgr_log=cgr_log)
        confirm_snapshot()
        stats = supplement(frozen, main, candidates)
        confirm_snapshot()
        if _fingerprint(root) != fingerprint:
            raise ValueError('原始源码与混合构图快照不一致，请使用稳定的源码目录复跑')
        meta = main['metadata']
        relations = Counter(e['type'] for e in main['relationships'])
        meta.update(parser='hybrid', base_parser='tree-sitter', source_sha256=fingerprint,
                    versions={**meta['versions'], **candidates['metadata']['versions']},
                    total_relationships=len(main['relationships']), relations=dict(relations),
                    hybrid=stats)
        return main
