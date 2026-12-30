"""Build a repository-local graph with Tree-sitter and conservative call resolution."""
from collections import Counter, defaultdict
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
import os
import re

from tree_sitter import Language, Parser
import tree_sitter_java as java
import tree_sitter_typescript as ts
import tree_sitter_javascript as js
import tree_sitter_python as py
import tree_sitter_go as go

from .graph import JS_SUFFIXES

PARSER_PACKAGES = ('tree-sitter', 'tree-sitter-java', 'tree-sitter-python',
                   'tree-sitter-typescript', 'tree-sitter-javascript', 'tree-sitter-go')
LANGUAGES = {
    '.go': go.language,
    '.java': java.language, '.py': py.language, '.ts': ts.language_typescript,
    '.tsx': ts.language_tsx, **{x: js.language for x in JS_SUFFIXES - {'.ts', '.tsx'}}
}
TYPES = {'class_declaration': 'Class', 'abstract_class_declaration': 'Class',
         'class_definition': 'Class', 'interface_declaration': 'Interface',
         'enum_declaration': 'Enum', 'type_alias_declaration': 'Type',
         'record_declaration': 'Class', 'annotation_type_declaration': 'Interface'}
FUNCS = {'method_declaration', 'constructor_declaration', 'method_definition',
         'function_declaration', 'function_definition', 'generator_function_declaration',
         'function_expression', 'generator_function', 'arrow_function', 'lambda_expression', 'lambda'}
SKIP = {'.git', 'node_modules', 'target', 'dist', '__pycache__'}


def field(n, key='name'):
    """Return the syntax node's child for the named field."""
    return n.child_by_field_name(key)


def text(n):
    """Decode the syntax node text, or return an empty string."""
    return n.text.decode() if n else ''


def binding(n):
    """Find a declaration's name and the syntax span that binds it."""
    # Include the actual assignment in a named component's source span.
    parent = n.parent
    if parent.type == 'arguments' and parent.parent.type == 'call_expression':
        if text(field(parent.parent, 'function')).split('.')[-1] in (
                'observer', 'memo', 'forwardRef', 'useMemo', 'useCallback', 'flow', 'action'):
            parent = parent.parent.parent
            if parent.type == 'member_expression' and text(field(parent,'property')) == 'bind':
                parent = parent.parent.parent
    if parent.type in ('variable_declarator', 'public_field_definition', 'field_definition', 'pair'):
        name = field(parent) or field(parent, 'key') or field(parent, 'property')
        if name and name.type in ('identifier', 'property_identifier'):
            return name, parent
    return field(n), n


def docstring(n):
    """Return the nearby leading comment for a syntax declaration."""
    while n.parent and n.parent.type in ('lexical_declaration', 'export_statement', 'variable_declaration'):
        n = n.parent
    prev = n.prev_named_sibling
    if prev and 'comment' in prev.type and n.start_point.row - prev.end_point.row <= 1:
        return text(prev)[:800]
    return ''


class Builder:
    """Build a repository graph from Tree-sitter syntax trees."""
    def __init__(self, root):
        self.root, self.repo, self.first = root, root.name, 1
        self.nodes, self.edges, self.seen = [], [], set()
        self.files = {}
        self.types, self.methods, self.imports = (defaultdict(list) for _ in range(3))
        self.symbols, self.refs, self.calls = {}, [], []
        self.issues, self.skipped, self.counts = [], Counter(), Counter()
        self.dirs = {Path('.'): self.node('Project', self.repo)}

    def node(self, label, name, path=None, span=None, **props):
        """Append a graph node and return its assigned ID.

        Args:
            label: Graph label for the node.
            name: Display name for the node.
            path: Optional source path relative to the repository.
            span: Optional syntax node supplying source coordinates.
            **props: Additional properties to store on the node.
        """
        i = self.first + len(self.nodes)
        props.update(name=name, source_project=self.repo)
        if path:
            props['path'] = str(path)
        if span:
            props.update(start_line=span.start_point.row + 1, end_line=span.end_point.row + 1,
                         start_col=span.start_point.column, end_col=span.end_point.column,
                         syntax=span.type)
        self.nodes.append(dict(node_id=i, labels=[label], properties=props))
        return i

    def edge(self, a, b, kind, **props):
        """Add a typed relationship unless the same edge already exists."""
        key = a, b, kind
        if key not in self.seen:
            self.seen.add(key)
            self.edges.append(dict(from_id=a, to_id=b, type=kind, properties=props))

    def directory(self, path):
        """Return or create a folder node and its ancestors."""
        if path not in self.dirs:
            parent = self.directory(path.parent)
            self.dirs[path] = self.node('Folder', path.name, path)
            self.edge(parent, self.dirs[path], 'CONTAINS_FOLDER')
        return self.dirs[path]

    def scan(self):
        """Index source files and return the assembled graph and metadata."""
        from .go_index import GoIndex

        go_index = GoIndex(self)
        root = self.root
        parsers = {ext: Parser(Language(fn())) for ext, fn in LANGUAGES.items()}
        for file in sorted(root.rglob('*')):
            rel = file.relative_to(root)
            if (SKIP.intersection(rel.parts) or (file.suffix == '.go' and 'vendor' in rel.parts)
                    or not file.is_file() or file.is_symlink()):
                continue
            if not file.resolve().is_relative_to(root):
                raise ValueError('源文件超出仓库范围')
            buf = file.read_bytes()
            f = self.files[rel] = self.node('File', rel.name, rel, sha256=sha256(buf).hexdigest())
            self.edge(self.directory(rel.parent), f, 'CONTAINS_FILE')
            if (file.suffix not in parsers or '.yarn' in rel.parts
                    or ('resources/static/' in str(rel) and file.suffix != '.go')):
                self.skipped[file.suffix or '(none)'] += 1
                continue
            tree = parsers[file.suffix].parse(buf)
            if tree.root_node.has_error:
                self.issues.append(str(rel))
            self.counts[file.suffix] += 1
            if file.suffix == '.go':
                go_index.visit(tree.root_node, rel, f)
            else:
                self.visit(tree.root_node, rel, f, None, {})
        go_index.resolve()
        self.resolve()
        self.meta = dict(total_nodes=len(self.nodes), total_relationships=len(self.edges),
                         project=self.repo,
                         parser='tree-sitter', versions={s:version(s) for s in PARSER_PACKAGES},
                         parsed=dict(self.counts), files_only=dict(self.skipped), parse_with_errors=self.issues,
                         labels=dict(Counter(n['labels'][0] for n in self.nodes)),
                         relations=dict(Counter(e['type'] for e in self.edges)))
        return dict(nodes=self.nodes, relationships=self.edges, metadata=self.meta)

    def visit(self, n, path, owner, caller, scope):
        """Traverse a syntax node and record its graph evidence.

        Args:
            n: Syntax node to visit.
            path: Source path relative to the repository.
            owner: Graph node ID for the enclosing declaration or file.
            caller: Enclosing callable node ID, if any.
            scope: Local bindings visible at this point in the traversal.
        """
        t = n.type
        if t == 'import_declaration':
            self.imports[path].append(text(n).replace('import ', '').strip(' ;'))
            return
        if t == 'import_statement':
            self.imports[path].append(text(field(n, 'source')).strip("'\""))
            return
        if t in TYPES and field(n):
            name = text(field(n))
            i = self.node(TYPES[t], name, path, n)
            self.edge(owner, i, 'DEFINES')
            self.types[name].append(i)
            owner, scope = i, {}
            for child in n.named_children:
                if child.type in ('superclass', 'super_interfaces', 'class_heritage', 'extends_interfaces'):
                    for part in (child.named_children if child.type=='class_heritage' else [child]):
                        for ref in re.findall(r'\b[A-Z]\w*', re.sub('<.*?>','',text(part))):
                            self.refs.append((i,ref,'IMPLEMENTS' if 'implements' in text(part) else 'INHERITS'))
        elif t in FUNCS:
            name_node, span = binding(n) if t in ('function_expression','arrow_function','generator_function','generator_function_declaration') else (field(n), n)
            name = text(name_node)
            scope = dict(scope)
            if name and re.fullmatch(r'[\w$]+', name):
                method = self.nodes[owner-self.first]['labels'][0] in TYPES.values()
                params = field(n, 'parameters')
                types = [text(field(p,'type')).lstrip(': ') or '?' for p in params.named_children
                         if p.type not in ('comment','block_comment','line_comment')] if params else []
                i = self.node('Method' if method else 'Function', name, path, span,
                              name_start_line=name_node.start_point.row+1, param_types=types,
                              docstring=docstring(span))
                self.edge(owner, i, 'DEFINES_METHOD' if method else 'DEFINES_FUNCTION')
                self.methods[owner,name].append(i)
                for param in types:
                    self.refs.append((i,param,'ACCEPTS'))
                self.refs.append((i,text(field(n,'type') or field(n,'return_type')).lstrip(': '),'RETURNS'))
                owner = caller = i
            else:
                i = self.node('Callback', f'{t}@{n.start_point.row+1}:{n.start_point.column}', path, n)
                self.edge(owner,i,'CONTAINS_CALLBACK')
                owner = i
        elif t in ('field_declaration','formal_parameter','local_variable_declaration','public_field_definition',
                   'property_signature','required_parameter','optional_parameter'):
            typ = text(field(n,'type')).lstrip(': ')
            names = [text(field(c)) for c in n.named_children if c.type=='variable_declarator']
            for name in names or [text(field(n) or field(n,'pattern'))]:
                if not name:
                    continue
                scope[name] = typ
                if t in ('field_declaration','public_field_definition','property_signature'):
                    i = self.node('Field',name,path,n,declared_type=typ)
                    self.edge(owner,i,'DEFINES_FIELD')
                    self.symbols[owner,name] = typ
        elif caller and t in ('method_invocation','call_expression','call'):
            fn = field(n,'function')
            receiver = text(field(n,'object') or (field(fn,'object') if fn else None))
            name = text(field(n) or ((field(fn,'property') or fn) if fn else None))
            if re.fullmatch(r'[\w$]+',name):
                recv = receiver.removeprefix('this.')
                self.calls.append((caller, name, recv, scope.get(recv), n.start_point.row+1))
        elif caller and t in ('object_creation_expression','new_expression'):
            self.refs.append((caller,text(field(n,'type') or field(n,'constructor')),'INSTANTIATES'))
        for c in n.named_children:
            if c.named_child_count:
                self.visit(c, path, owner, caller, scope)

    def resolve(self):
        """Resolve collected symbol and call references into graph edges."""
        parent = {e['to_id']: e['from_id'] for e in self.edges if e['type'].startswith('DEFINES')
                  or e['type']=='CONTAINS_CALLBACK'}
        def props(i):
            return self.nodes[i-self.first]['properties']

        def unique_type(s):
            base = re.split(r'[<\[\s|]',s or '')[0].split('.')[-1]
            ids = self.types.get(base, [])
            return ids[0] if len(ids)==1 else None

        imported = defaultdict(set)
        for path, sources in self.imports.items():
            for s in sources:
                if not s:
                    continue
                if path.suffix=='.java':
                    ref = unique_type(s)
                    if ref:
                        target = Path(props(ref)['path'])
                        if target.as_posix().endswith(s.replace('.','/')+'.java'):
                            self.edge(self.files[path],self.files[target],'IMPORTS')
                else:
                    base = path.parent/s if s.startswith('.') else Path('src')/s.lstrip('@')
                    base = Path(os.path.normpath(base))
                    candidates = [base]+[p.with_suffix(x) for p in (base,base/'index') if p.name
                                         for x in ('.ts','.tsx','.js','.jsx')]
                    dest = next((self.files[x] for x in candidates if x in self.files),None)
                    if dest:
                        self.edge(self.files[path],dest,'IMPORTS')
                        imported[self.files[path]].add(dest)
        for i,name,kind in self.refs:
            ref = unique_type(name)
            if ref and ref!=i:
                self.edge(i,ref,kind)
        by_owner = defaultdict(list)
        for (own,name),methods in self.methods.items():
            by_owner[own].extend(methods)
        for e in list(self.edges):
            if e['type'] not in ('INHERITS','IMPLEMENTS'):
                continue
            for m in by_owner[e['from_id']]:
                matches = [j for j in self.methods.get((e['to_id'],props(m)['name']),())
                           if props(j)['param_types']==props(m)['param_types']]
                if len(matches)==1:
                    self.edge(m,matches[0],'OVERRIDES')
        for i,name,receiver,typ,row in self.calls:
            owner = i
            chain = []
            while owner in parent:
                owner = parent[owner]
                chain.append(owner)
            if receiver and receiver not in ('this','self'):
                typ = typ or next((self.symbols[j,receiver] for j in chain if (j,receiver) in self.symbols),None)
                ref = unique_type(typ or (receiver if receiver[:1].isupper() else ''))
                matches = self.methods.get((ref,name),[])
                via = 'receiver_type'
            else:
                via = 'scope'
                matches = next((self.methods[j,name] for j in chain if (j,name) in self.methods),[])
                if not matches and not receiver:
                    matches = [k for j in imported[owner] for k in self.methods.get((j,name),())]
                    via = 'import'
            if len(matches)==1:
                self.edge(i,matches[0],'CALLS',line=row,resolution=via)
