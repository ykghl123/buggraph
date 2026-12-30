"""Explicitly bind trusted test fixtures, never run a command embedded in a spec."""
from collections.abc import Callable, Mapping

from .specs import TestSpec, evaluate, execute, from_legacy


class Registry:
    """Dispatch test specifications to handlers registered by business entry."""
    def __init__(self, handlers: Mapping[str, Callable]):
        self.handlers = dict(handlers)

    def run(self, spec: TestSpec):
        """Run a specification using its registered entry handler."""
        if spec.entry not in self.handlers:
            raise LookupError('未注册此业务入口')
        return self.handlers[spec.entry](spec.setup, spec.inputs)


def load_specs(data):
    """Validate test specifications from a suite or a findings report."""
    if isinstance(data,dict) and 'findings' in data:
        data = [row['test_spec'] for row in data['findings'] if row.get('test_spec') is not None]
    elif isinstance(data,dict) and 'specs' in data:
        if data.get('version',1)!=1:
            raise ValueError('不支持的测试规格版本')
        data = data['specs']
    elif isinstance(data,dict):
        data = [data]
    if not isinstance(data,list) or not all(isinstance(row,dict) for row in data):
        raise ValueError('需要规格、规格列表或 findings')
    result = [from_legacy(row) if 'entry_class' in row else TestSpec.model_validate(row) for row in data]
    if len({spec.spec_id for spec in result})!=len(result):
        raise ValueError('重复的 spec_id，无法唯一关联实际结果')
    return result


def run_suite(specs, *, observations=None, adapter=None):
    """Evaluate a suite or prepare its execution plan.

    Args:
        specs: Nonempty collection of specifications with unique IDs.
        observations: Recorded results keyed by specification ID.
        adapter: Optional runner for obtaining observations.
    """
    if not specs or len({s.spec_id for s in specs})!=len(specs):
        raise ValueError('测试集不能为空且 spec_id 必须唯一')
    if observations is not None:
        if adapter is not None or not isinstance(observations,dict):
            raise ValueError('实测 JSON 与执行适配器不能混用')
        if set(observations)!={s.spec_id for s in specs}:
            raise ValueError('实测 spec_id 必须与规格逐一对应')
    results = []
    for spec in specs:
        if observations is not None:
            row = evaluate(spec,observations[spec.spec_id])
        else:
            row = execute(spec,adapter)
        results.append(row)
    return dict(version=1,source='external' if observations is not None else 'adapter' if adapter else 'plan',
                results=results)
