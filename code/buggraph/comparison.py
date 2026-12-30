"""Compare code exporters with a frozen PRD and the production model-aligned join."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from .analysis import retrieve
from .codebuild import ENGINES, SUFFIXES, available_engines, export, find_cgr
from .config import Project, Seed, digest, read_json, write
from .graph import CROSS, Graph
from .linking import join
from .pipeline import _repositories, summary


def _ignore(folder, names):
    return {name for name in names if name in {'.git', '.yarn', 'node_modules', 'target', 'dist', '__pycache__'}
            or (Path(folder).name == 'resources' and name == 'static')
            or (Path(folder) / name).is_symlink()}


def _fingerprint(folder):
    checksum = sha256()
    for file in sorted(folder.rglob('*')):
        if file.is_symlink():
            raise ValueError('源码快照出现符号链接')
        if file.is_file():
            checksum.update(file.relative_to(folder).as_posix().encode() + b'\0')
            checksum.update(bytes.fromhex(digest(file)))
    return checksum.hexdigest()


def _cases(path):
    rows = read_json(path) if path else []
    if not isinstance(rows, list):
        raise ValueError('样例应为 JSON 数组')
    result = []
    for row in rows:
        seed = Seed.model_validate(row['seed'])
        expected = row.get('expected_methods', [])
        if not isinstance(expected, list) or not all(
                isinstance(m, dict) and m.keys() == {'path', 'name', 'line'} and
                isinstance(m['path'], str) and isinstance(m['name'], str) and
                type(m['line']) is int and m['line'] > 0 for m in expected):
            raise ValueError('expected_methods 必须提供相对路径 path、方法名 name 和方法名行号 line')
        result.append((seed, expected))
    return result


def _method(g, i):
    m = g.methods[i]
    return dict(path=m['path'], name=m['name'], line=m['declaration'])


def _evaluate(g, cases):
    results, ranks = [], []
    for seed, expected in cases:
        hits = retrieve(g, seed, 5, [])['candidates'] if any(g.cross.values()) else []
        top = [_method(g, hit['code_node_id']) for hit in hits]
        row = dict(bug_id=seed.bug_id, candidates=top)
        if expected:
            rank = next((i for i, item in enumerate(top, 1) if item in expected), None)
            row.update(expected_methods=expected, first_hit=rank)
            ranks.append(rank)
        results.append(row)
    return dict(queries=results, labeled=len(ranks), hit_rate={
        f'top_{k}': sum(r is not None and r <= k for r in ranks) / len(ranks)
        for k in (1, 3, 5) if ranks})


def _evidence_keys(path):
    raw = read_json(path)
    original = {merged: int(doc) for doc, merged in raw['metadata']['document_id_map'].items()}
    keys = set()
    for edge in raw['relationships']:
        if edge['type'] in CROSS:
            ev = edge['properties']['evidence']
            keys.add((original[edge['from_id']], edge['type'], ev['path'], ev['line']))
    return keys


def evidence_diff(out):
    """Match source citations even if one engine attaches a line to a nested function."""
    cgr, tree = (_evidence_keys(out / engine / 'merged_graph.json') for engine in ENGINES)
    groups = {'shared': cgr & tree, 'cgr_only': cgr - tree, 'tree_sitter_only': tree - cgr}
    return {key: [dict(document_id=i, relation=kind, path=path, line=line)
                  for i, kind, path, line in sorted(rows)] for key, rows in groups.items()}


def _run(engine, project, document, cases, dest, client):
    for name, path in project.repositories.items():
        export(project.source_root / name, engine, path)
    code = _repositories(project, {})
    fused = join(code, document, project, client=client)
    fused['metadata']['code_engine'] = engine
    graph = Graph(fused, project.source_root, suffixes=SUFFIXES)
    write(dest / 'merged_graph.json', fused)
    meta = fused['metadata']
    details = {}
    for name, path in project.repositories.items():
        info = read_json(path)['metadata']
        details[name] = dict(versions=info['versions'], indexed=info['indexed'],
                             excluded=len(info['exclusions']), calls=info['relations'].get('CALLS', 0),
                             parse_errors=info.get('parse_with_errors'))
    return dict(repositories=details, graph=summary(graph), strategy=meta['strategy'],
                added_relations=meta['added_relations'], strategies=meta['cross_strategies'],
                linked_methods=len(graph.rules), linked_documents=len(graph.cross),
                evaluation=_evaluate(graph, cases))


def compare_builders(root, repos, document, out, cases=None, *, client):
    """Compare graph engines on the same source snapshot and requirements graph.

    Args:
        root: Directory containing the source repositories.
        repos: Names of repository subdirectories to compare.
        document: Shared prebuilt requirements graph in JSON.
        out: Directory in which to write the comparison artifacts.
        cases: Optional evaluation case file.
        client: Model client used for graph alignment.
    """
    if client is None:
        raise ValueError('构图对照需要 LLM 对齐，请指定 --model-config。')
    root, out = root.resolve(strict=True), out.resolve()
    if not repos or len(set(repos)) != len(repos) or out.is_relative_to(root):
        raise ValueError('仓库名不可为空或重复，输出目录必须在源码根目录之外')
    if document.suffix.lower() != '.json':
        raise ValueError('对照实验须使用同一份预建 PRD JSON')
    # Validate repository keys before constructing paths or copying sources.
    project = Project(project='compare', mode='dual_semantic', source_root=root,
                      repositories={name: Path(name + '.json') for name in repos},
                      runs=out, seed=out / 'unused.json', suffixes=SUFFIXES)
    for name in repos:
        repo = root / name
        if repo.is_symlink() or not repo.is_dir():
            raise ValueError(f'无效的仓库子目录：{name}')
    missing = set(ENGINES) - set(available_engines(find_cgr()))
    if missing:
        raise ValueError('缺少对照引擎：' + ', '.join(sorted(missing)))
    payload = document.read_bytes()
    doc = json.loads(payload)
    checks = _cases(cases)
    report = dict(prd_sha256=sha256(payload).hexdigest(), models=True, model=client.model, engines={},
                  excluded=['.git', '.yarn', 'node_modules', 'target', 'dist', '__pycache__',
                            'resources/static', 'symlinks'])
    out.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(dir=out, prefix='source-') as tmp:
        project.source_root = Path(tmp)
        for name in repos:
            shutil.copytree(root / name, project.source_root / name, ignore=_ignore)
        report['source_sha256'] = _fingerprint(project.source_root)
        for engine in ENGINES:
            dest = out / engine
            project.repositories = {name: dest / 'code' / (name + '.json') for name in repos}
            report['engines'][engine] = _run(engine, project, doc, checks, dest, client)
            if _fingerprint(project.source_root) != report['source_sha256']:
                raise ValueError(f'{engine} 构图期间源码快照发生改变，实验无效')
    report['source_root'] = str(root)
    write(out / 'evidence_diff.json', evidence_diff(out))
    write(out / 'comparison.json', report)
    return out / 'comparison.json'
