"""Compare repeated builds by content instead of temporary graph IDs."""
from collections import Counter

from buggraph.business_relations import SYMMETRIC
from buggraph.config import read_json
from .cli import publish


def signatures(graph):
    fields = ('path', 'start_line', 'name', 'actor', 'trigger', 'condition', 'action',
              'outcome', 'default', 'exception', 'applies_to', 'evidence')
    nodes = {}
    for node in graph['nodes']:
        props = node['properties']
        nodes[node['node_id']] = (tuple(node['labels']), *(str(props.get(k, '')) for k in fields))
    edges = Counter()
    for edge in graph['relationships']:
        a, b = nodes[edge['from_id']], nodes[edge['to_id']]
        kind = edge['type']
        if kind in SYMMETRIC and b < a:
            a, b = b, a
        edges[kind, a, b] += 1
    return Counter(nodes.values()), edges


def compare(reference, current):
    result = {}
    for name, a, b in zip(('nodes', 'relationships'), signatures(reference), signatures(current)):
        union = (a | b).total()
        result[name] = dict(before=a.total(), after=b.total(), added=(b-a).total(),
                            removed=(a-b).total(), jaccard=(a & b).total() / union if union else 1.0)
    return result


def compare_graphs(paths, out):
    paths = [p.resolve(strict=True) for p in paths]
    if len(paths) < 2 or len(set(paths)) != len(paths):
        raise ValueError('至少需要两份不同的构图结果')
    runs = []
    for path in paths:
        graph = read_json(path)
        meta = graph['metadata']
        # Combined skill graphs namespace each document by its Markdown digest.
        documents = sorted(meta['documents'])
        if not documents or any(not name.startswith('prd-') or '/' not in name for name in documents):
            raise ValueError('需要 build-prd 或 fuse-multi 生成的统一需求图')
        row = dict(path=str(path), fields=meta.get('table_field_coverage'), stages=meta.get('stage_stats'),
                   unassigned={key: value.get('unassigned_sections')
                               for key, value in meta['per_document'].items()})
        if not runs:
            reference, baseline = graph, documents
        elif documents != baseline:
            raise ValueError('原文摘要或文件名不一致')
        else:
            row['vs_baseline'] = compare(reference, graph)
        runs.append(row)
    publish(out, dict(documents=baseline, runs=runs))
    print(f'稳定性报告：{out}')
