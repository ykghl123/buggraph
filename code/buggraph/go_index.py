"""Go declarations and conservative calls, scoped by directory and package."""
from collections import defaultdict

from .tree_builder import docstring, field, text


def _base(node):
    """Only local named types can be resolved without module information."""
    while node and node.type in ('pointer_type', 'generic_type', 'parenthesized_type'):
        node = field(node, 'type') or node.named_child(0)
    return text(node) if node and node.type == 'type_identifier' else ''


def _params(group):
    if group is None:
        return
    for param in group.named_children:
        if param.type in ('parameter_declaration', 'variadic_parameter_declaration'):
            for name in param.children_by_field_name('name') or [None]:
                yield text(name), field(param, 'type')


class GoIndex:
    def __init__(self, builder):
        self.graph = builder
        self.types = defaultdict(list)
        self.functions = defaultdict(list)
        self.receivers = []
        self.calls = []

    def visit(self, root, path, file_id):
        clause = next((n for n in root.named_children if n.type == 'package_clause'), None)
        name = text(clause.named_child(0)) if clause else ''
        package = (path.parent, name or path)
        self.graph.nodes[file_id - self.graph.first]['properties']['package'] = name
        for node in root.named_children:
            if node.type == 'type_declaration':
                for spec in node.named_children:
                    if spec.type in ('type_spec', 'type_alias') and field(spec):
                        self._type(spec, package, path, file_id)
            elif node.type in ('method_declaration', 'function_declaration'):
                self._function(node, package, path, file_id)

    def _type(self, spec, package, path, file_id):
        name, typ = text(field(spec)), field(spec, 'type')
        if not typ:
            return
        label = {'struct_type': 'Struct', 'interface_type': 'Interface'}.get(typ.type, 'Type')
        owner = self.graph.node(label, name, path, spec)
        self.graph.edge(file_id, owner, 'DEFINES')
        self.types[package, name].append(owner)
        for child in typ.named_children:
            if child.type == 'method_elem':
                self._function(child, package, path, owner)
            elif child.type == 'field_declaration_list':
                for item in child.named_children:
                    for ident in item.children_by_field_name('name'):
                        prop = self.graph.node('Field', text(ident), path, item,
                                               declared_type=text(field(item, 'type')))
                        self.graph.edge(owner, prop, 'DEFINES_FIELD')

    def _function(self, node, package, path, owner):
        ident, body = field(node), field(node, 'body')
        if not ident or ident.is_missing:
            return
        name = text(ident)
        params = list(_params(field(node, 'parameters')))
        receiver = list(_params(field(node, 'receiver')))
        recv = _base(receiver[0][1]) if receiver else ''
        method = node.type != 'function_declaration'
        func = self.graph.node('Method' if method else 'Function', name, path, node,
                               name_start_line=ident.start_point.row + 1, docstring=docstring(node),
                               param_types=[text(t) for _, t in params], receiver=recv,
                               has_body=body is not None)
        if node.type == 'method_declaration':
            self.receivers.append((package, recv, func, owner))
        else:
            self.graph.edge(owner, func, 'DEFINES_METHOD' if method else 'DEFINES_FUNCTION')
        if not body:
            return
        if not method or recv:
            self.functions[package, recv, name].append(func)
        bindings = receiver + params + list(_params(field(node, 'result')))
        scope = {key: _base(t) for key, t in bindings if key}
        self._walk(body, package, func, scope)

    def _walk(self, node, package, caller, scope):
        kind = node.type
        if kind in ('block', 'if_statement', 'for_statement', 'expression_switch_statement',
                    'type_switch_statement', 'expression_case', 'type_case', 'communication_case'):
            scope = scope.copy()
        if kind == 'func_literal':
            scope = scope.copy()
            scope.update((key, _base(t)) for key, t in _params(field(node, 'parameters')) if key)
        if kind == 'call_expression':
            target = field(node, 'function')
            if target and target.type == 'index_expression':  # F[T](...)
                target = field(target, 'operand')
            if target and target.type == 'identifier' and text(target) not in scope:
                self.calls.append((caller, package, '', text(target), node.start_point.row + 1))
            elif target and target.type == 'selector_expression':
                operand = field(target, 'operand')
                recv = scope.get(text(operand)) if operand and operand.type == 'identifier' else None
                if recv:
                    self.calls.append((caller, package, recv, text(field(target, 'field')),
                                       node.start_point.row + 1))

        for child in node.named_children:
            if child.named_child_count:
                self._walk(child, package, caller, scope)

        # A short declaration does not shadow the names on its right-hand side.
        if kind in ('short_var_declaration', 'var_spec', 'const_spec', 'range_clause'):
            left = field(node, 'left')
            names = left.named_children if left else node.children_by_field_name('name')
            values = field(node, 'right') or field(node, 'value')
            for i, name in enumerate(names):
                typ = field(node, 'type')
                if not typ and kind != 'range_clause' and values and len(names) == values.named_child_count:
                    value = values.named_child(i)
                    if value.type == 'unary_expression':
                        value = field(value, 'operand')
                    if value and value.type == 'composite_literal':
                        typ = field(value, 'type')
                scope[text(name)] = _base(typ)

    def resolve(self):
        for package, recv, func, file_id in self.receivers:
            owners = self.types[package, recv]
            # A single-file export may not include the receiver's declaration.
            self.graph.edge(owners[0] if len(owners) == 1 else file_id, func, 'DEFINES_METHOD')
        for caller, package, recv, name, line in self.calls:
            matches = self.functions[package, recv, name]
            if len(matches) == 1 and (not recv or len(self.types[package, recv]) <= 1):
                self.graph.edge(caller, matches[0], 'CALLS', line=line,
                                resolution='receiver_type' if recv else 'go_package')
