"""Three-stage build. Only Markdown enters the model client; fusion is local."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from .runtime import CheckError, check_runtime, clean_env, model_config


OUTPUTS = {'code': 'code_graph.json', 'prd': 'prd_graph.json', 'fusion': 'merged_graph.json'}
MAX_BYTES = 1 << 20


def snapshot(path, suffixes):
    """Read a bounded UTF-8 input and return its path, bytes, and text.

    Args:
        path: Input file path.
        suffixes: Accepted filename extensions.
    """
    path = path.expanduser().absolute()
    if path.suffix not in suffixes or not path.is_file():
        raise CheckError(f'需要有效文件（扩展名：{", ".join(suffixes)}）：{path}')
    with path.open('rb') as stream:
        data = stream.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise CheckError(f'输入必须非空且不超过 {MAX_BYTES} 字节：{path}')
    try:
        text = data.decode('utf-8')
    except UnicodeError:
        raise CheckError(f'输入必须为 UTF-8：{path}') from None
    return path, data, text


def publish(path, value, *, replace=False):
    """Write a JSON artifact atomically.

    Args:
        path: Output file path.
        value: JSON-serializable content.
        replace: Whether to overwrite an existing artifact.
    """
    with TemporaryDirectory(dir=path.parent, prefix='.writing-') as tmp:
        staged = Path(tmp) / path.name
        staged.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        if replace:
            staged.replace(path)
        else:
            os.link(staged, path)


def code_graph(source_root, staged, runtime, work):
    """Build and validate a graph for the staged source file.

    Args:
        source_root: Directory containing the staged source.
        staged: Sole source file expected in the resulting graph.
        runtime: Validated executable path and parser versions.
        work: Directory for intermediate output and the build log.
    """
    from buggraph.graph import Graph

    with TemporaryDirectory(dir=work, prefix='.code-') as tmp:
        path = Path(tmp) / OUTPUTS['code']
        command = [sys.executable, '-I', '-m', 'buggraph', 'build-code', '--engine', 'hybrid',
                   '--cgr', runtime['cgr'], '--source-root', str(source_root), '--out', str(path)]
        with (work / 'code.log').open('x', encoding='utf-8') as log:
            print(shlex.join(command), file=log, flush=True)
            result = subprocess.run(command, cwd=tmp,
                                    env=clean_env(Path(tmp)), stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            raise CheckError(f'hybrid 失败（退出码 {result.returncode}），详见 code.log。')
        graph = json.loads(path.read_text(encoding='utf-8'))
    meta = graph['metadata']
    if (meta.get('parser') != 'hybrid' or not isinstance(meta.get('hybrid'), dict)
            or meta.get('versions') != runtime['engine_versions']):
        raise CheckError('hybrid 元数据与预检结果不一致。')
    names = {n['properties'].get('path') for n in graph['nodes'] if 'File' in n['labels']}
    if names != {staged.name}:
        raise CheckError('代码图未严格限定为指定的单个源码文件。')
    Graph(graph, source_root, suffixes=(staged.suffix,), exclude=False)
    return graph


def relation_options(parser):
    def budget(value):
        if int(value) < -1:
            raise argparse.ArgumentTypeError('功能对预算应为 -1、0 或正整数')
        return int(value)

    parser.add_argument('--feature-relation-model-pairs', type=budget, default=-1,
                        help='全新抽取时，-1 全量判定，0 仅规则，正数限制总对数')
    parser.add_argument('--feature-relation-batch-size', type=int, choices=range(1, 17), default=6)


@contextmanager
def prd_client(config, work):
    from buggraph.provider import Client

    config_path, name = model_config(config)
    with TemporaryDirectory(dir=work, prefix='.model-cache-') as tmp:
        yield Client(model=name, config_path=config_path, cache=Path(tmp), offline=False,
                     max_chars=100_000, request_timeout=300, retry_rate_limits=True, request_interval=2)


def enrich_prd(graph, client, model_pairs, batch_size):
    from buggraph.business_relations import augment

    stats = augment(graph, client=client, model_pairs=model_pairs, batch_size=batch_size)
    if stats['model_warnings']:
        raise CheckError('功能关系判定未完成，不发布部分需求图。')
    return graph


def prd_graph(path, text, config, work, *, model_pairs=-1, batch_size=6, base_only=False):
    from buggraph.prd_graph import parse_document

    with prd_client(config, work) as client:
        graph = parse_document(text, path.name, client=client, business_relations=False)
        if not base_only:
            enrich_prd(graph, client, model_pairs, batch_size)
        return graph


def check_dual_citation(edge, name, rows):
    from buggraph.business_relations import KINDS
    from buggraph.prd_semantics import _visible_markdown

    evidence = edge['properties']['evidence']
    if edge['type'] not in KINDS or len(evidence) != 2:
        raise CheckError('功能关系缺少双端证据。')
    for side, item in zip(('source', 'target'), evidence):
        if not isinstance(item, dict) or item.get('side') != side or item.get('document_id') != name:
            raise CheckError('功能关系证据来源无效。')
        number, text = item.get('line'), item.get('text')
        if type(number) is not int or not 1 <= number <= len(rows) or not isinstance(text, str) or not text.strip():
            raise CheckError('功能关系证据位置无效。')
        if text not in rows[number-1] and not _visible_markdown(rows[number-1], text):
            raise CheckError('功能关系引文无法回查。')
    if all(evidence[0][key] == evidence[1][key] for key in ('line', 'text')):
        raise CheckError('功能关系两端不能复用同一引文。')


def validate_evidence(graph, source, source_text, prd, prd_text):
    """Verify graph evidence against the original source and PRD.

    Args:
        graph: Graph containing source references.
        source: Source file path.
        source_text: Source file contents.
        prd: Optional requirements file path.
        prd_text: Requirements text used to verify references.
    """
    from buggraph.prd_semantics import _visible_markdown

    src_lines = source_text.replace('\r\n', '\n').split('\n')
    prd_name = prd.name if prd is not None else None
    prd_lines = prd_text.removeprefix(chr(0xFEFF)).replace('\r\n', '\n').replace('\r', '\n').split('\n')
    ids = {n['node_id']: n for n in graph['nodes']}
    if len(ids) != len(graph['nodes']):
        raise CheckError('节点 ID 重复。')

    def line(rows, number):
        if type(number) is not int or not 1 <= number <= len(rows):
            raise CheckError('证据行号超出输入范围。')
        return rows[number - 1]

    def quote(number, text):
        row = line(prd_lines, number)
        if not text or (text not in row and not _visible_markdown(row, text)):
            raise CheckError('PRD 引文无法回查。')

    def span(p):
        name = p.get('path')
        if name is not None and name == prd_name:
            quote(p['start_line'], p.get('evidence') or p.get('source_text'))
        elif name is not None:
            if name != source.name:
                raise CheckError('源码证据路径超出单文件范围。')
            if 'start_line' in p:
                line(src_lines, p['start_line'])
                line(src_lines, p['end_line'])
                if p['start_line'] > p['end_line']:
                    raise CheckError('源码证据范围无效。')

    def call_site(site):
        span(site)
        first = line(src_lines, site['line']).encode('utf-8')
        last = line(src_lines, site['end_line']).encode('utf-8')
        if not (0 <= site['col'] < len(first) and 0 <= site['end_col'] <= len(last)
                and (site['line'], site['col']) < (site['end_line'], site['end_col'])):
            raise CheckError('调用位置无法回查。')

    for node in ids.values():
        span(node['properties'])
    for edge in graph['relationships']:
        if any(edge[k] not in ids for k in ('from_id', 'to_id')):
            raise CheckError('图谱存在悬空边。')
        p = edge['properties']
        if prd_name is not None and p.get('path') == prd_name:
            span(p)
        for site in p.get('call_sites', []):
            call_site(site)
        if edge['type'] == 'CALLS' and 'line' in p:
            line(src_lines, p['line'])
        ev = p.get('evidence')
        if isinstance(ev, list):
            check_dual_citation(edge, prd_name, prd_lines)
        if isinstance(ev, dict):
            span(ev)
            if (ev['path'] != source.name or ev['code'] != line(src_lines, ev['line']).strip()):
                raise CheckError('融合边的源码证据无法回查。')
            quote(ev['prd_line'], ev['quote'])
    for row in graph['metadata'].get('hybrid', {}).get('existing_pair_evidence', []):
        for site in row['call_sites']:
            call_site(site)


def build(args):
    """Run the graph-building stages selected by the CLI arguments."""
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=False)
    stages: dict[str, dict[str, str | int]] = {name: {'status': 'skipped'} for name in OUTPUTS}
    manifest = {'schema': 'buggraph/run/v1', 'engine': 'hybrid', 'fusion_mode': 'local',
                'stages': stages, 'inputs': {}, 'runtime': None}
    manifest_path = out / 'manifest.json'
    publish(manifest_path, manifest)

    def record():
        publish(manifest_path, manifest, replace=True)

    def complete(stage, graph, prd=None, prd_text=''):
        validate_evidence(graph, source, source_text, prd, prd_text)
        dest = out / OUTPUTS[stage]
        publish(dest, graph)
        stages[stage].update(status='passed', path=str(dest), nodes=len(graph['nodes']),
                             edges=len(graph['relationships']))
        record()

    stage = 'code'
    try:
        manifest['runtime'] = runtime = check_runtime()
        from buggraph.linking import join_local
        from buggraph.provider import ModelOutputError, ModelTimeout, ModelUnavailable, model_failure_reason

        source, src_bytes, source_text = snapshot(args.source, ('.java', '.py', '.go'))
        manifest['inputs']['source'] = {'path': str(source), 'bytes': len(src_bytes),
                                        'sha256': hashlib.sha256(src_bytes).hexdigest()}
        source_root = out / 'input-src'
        source_root.mkdir()
        staged = source_root / source.name
        staged.write_bytes(src_bytes)
        manifest['inputs']['source']['snapshot'] = str(staged)
        complete(stage, code := code_graph(source_root, staged, runtime, out))

        stage = 'prd'
        prd, prd_bytes, prd_text = snapshot(args.prd, ('.md', '.markdown'))
        manifest['inputs']['prd'] = {'path': str(prd), 'bytes': len(prd_bytes),
                                     'sha256': hashlib.sha256(prd_bytes).hexdigest()}
        try:
            doc = prd_graph(prd, prd_text, args.model_config, out,
                            model_pairs=args.feature_relation_model_pairs,
                            batch_size=args.feature_relation_batch_size)
        except (ModelOutputError, ModelTimeout, ModelUnavailable) as exc:
            raise CheckError(model_failure_reason(exc)) from None
        complete(stage, doc, prd, prd_text)

        stage = 'fusion'
        project = SimpleNamespace(source_root=source_root, suffixes=(source.suffix,),
                                  exclude_unreviewed=True, mode='dual_semantic')
        merged = join_local(code, doc, project)
        manifest['unmatched'] = len(merged['metadata']['unmatched'])
        complete(stage, merged, prd, prd_text)
    except (Exception, KeyboardInterrupt) as exc:
        reason = str(exc) if isinstance(exc, CheckError) else f'{type(exc).__name__}（{stage} 阶段）'
        stages[stage].update(status='failed', error=reason)
        record()
        print(f'buggraph: {stage} 失败：{reason}；清单：{manifest_path}', file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 2
    print(manifest_path)
    return 0


def main(argv=None):
    """Parse and dispatch a Buggraph command."""
    from .commands import register, dispatch

    parser = argparse.ArgumentParser(prog='buggraph')
    commands = parser.add_subparsers(dest='command', required=True)
    build_cmd = commands.add_parser('build', help='从单个 Java/Python/Go 文件和 Markdown PRD 生成三图')
    relation_options(build_cmd)
    build_cmd.add_argument('--source', required=True, type=Path, help='单个源码文件（.java、.py 或 .go）')
    for flag in ('prd', 'out'):
        build_cmd.add_argument(f'--{flag}', required=True, type=Path)
    doctor = commands.add_parser('doctor', help='仅做本地运行环境和模型配置检查')
    for cmd in (build_cmd, doctor):
        cmd.add_argument('--model-config', type=Path)
    register(commands)
    args = parser.parse_args(argv)
    if args.command not in ('build', 'doctor'):
        return dispatch(args)
    try:
        if args.command == 'build':
            return build(args)
        info = check_runtime()
        path, _ = model_config(args.model_config)
        print(json.dumps(info | {'model_config': str(path), 'network_checked': False}, ensure_ascii=False, indent=2))
        return 0
    except FileExistsError:
        print('buggraph: 输出目录已存在；请指定新的 --out。', file=sys.stderr)
    except CheckError as exc:
        print(f'buggraph: {exc}', file=sys.stderr)
    except (OSError, ValueError, ImportError) as exc:
        print(f'buggraph: 预检失败（{type(exc).__name__}）。', file=sys.stderr)
    return 2
