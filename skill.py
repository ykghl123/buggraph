"""Install once, then run the packaged single-file or repository exporter."""
import argparse
import atexit
from collections import Counter
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from types import SimpleNamespace
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
CARD = None
CR = None
VENV = Path.home().resolve() / '.local/share/buggraph/skill-0.2.0-go'
BIN = VENV / 'bin'
WHEEL = 'buggraph-0.2.0-py3-none-any.whl'
WHEEL_SHA256 = '44ba570f41cb58e505eecb728ccb381a73fe7a07a739e7a6443db18550b61f75'
RECEIPT = VENV / 'buggraph.sha256'
_MISSING = object()


def _field(mapping, key):
    """Read a required field without conflating a missing key with a null value."""
    if not isinstance(mapping, dict):
        raise TypeError(f'字段 {key} 的父级不是对象')
    value = mapping.get(key, _MISSING)
    if value is _MISSING:
        raise KeyError(key)
    return value


def _decode(data, source, encoding='utf-8'):
    """Decode strictly and identify the source of malformed input."""
    try:
        return data.decode(encoding, errors='strict')
    except UnicodeDecodeError as exc:
        exc.add_note(f'读取失败：{source}')
        raise


def install():
    """Verify the bundled wheel and install it in a new virtual environment."""
    if sys.platform != 'darwin' or platform.machine() != 'arm64' or sys.version_info[:2] != (3, 12):
        raise SystemExit('此候选包仅适用于 macOS arm64、Python 3.12。')
    wheel = ROOT / 'wheels' / WHEEL
    if (wheel.is_symlink() or not wheel.is_file()
            or hashlib.sha256(wheel.read_bytes()).hexdigest() != WHEEL_SHA256):
        raise SystemExit(f'{WHEEL} 缺失或 SHA-256 不符，停止安装。')
    print(f'{WHEEL}: {WHEEL_SHA256}', flush=True)
    if os.path.lexists(VENV):
        raise SystemExit(f'拒绝覆盖已有环境：{VENV}。请先自检，或人工核对后移走旧环境。')
    VENV.mkdir(parents=True, mode=0o700)
    subprocess.run([sys.executable, '-I', '-m', 'venv', VENV], check=True)
    pip = [BIN / 'python', '-I', '-m', 'pip', '--require-virtualenv', '--disable-pip-version-check',
           '--no-input', '--no-cache-dir']
    subprocess.run([*pip, 'install', '-q', '--only-binary=:all:', '--require-hashes',
                    '-r', ROOT / 'requirements.lock'], check=True)
    # Installing the file by path records its digest in direct_url.json.
    subprocess.run([*pip, 'install', '--no-index', '--no-deps', wheel], check=True)
    subprocess.run([*pip, 'check'], check=True)
    RECEIPT.write_text(WHEEL_SHA256 + '\n', encoding='ascii')
    print(f'安装完成：{VENV}。请配置后运行 doctor。')


def check_install():
    """Require an installation receipt matching the bundled wheel digest."""
    if (RECEIPT.is_symlink() or not RECEIPT.is_file()
            or RECEIPT.read_text(encoding='ascii').strip() != WHEEL_SHA256):
        raise SystemExit('专用环境与当前 BugGraph wheel 不匹配，请按 README.md 重新安装。')


def cli(*args):
    """Run the packaged CLI and return the result with captured output."""
    if not (BIN / 'buggraph').is_file():
        raise SystemExit('缺少 Skill 专用环境，请按 README.md 手动首次安装。')
    check_install()
    current = os.environ.copy()
    env = {k: current[k] for k in current if not k.startswith('PYTHON') and k != 'OPENAI_LOG'}
    env.update(PYTHONNOUSERSITE='1', PYTHONSAFEPATH='1', VIRTUAL_ENV=str(VENV))
    return subprocess.run([BIN / 'buggraph', *args], env=env, capture_output=True, encoding='utf-8')


def doctor():
    """Check the dedicated environment and print diagnostics without model config."""
    result = cli('doctor')
    if result.returncode:
        lines = result.stderr.splitlines()
        if not lines:
            raise SystemExit('doctor 未通过，停止。')
        if any(line.startswith('buggraph: 模型配置无效：') for line in lines):
            # Mirror the fixed CLI's path selection, but do not echo its diagnostic or config values.
            base = os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config'
            path = (Path(base) / 'buggraph' / 'lm.local.toml').expanduser().absolute()
            raise SystemExit(
                'Buggraph 模型配置未就绪，已停止；未调用模型。\n'
                f'本地配置路径：{path}\n'
                '请在本地创建或修正此文件，填写自己的 model 和 url（获批的模型名和接口基址），'
                '并设置 api_key_env = "BUGGRAPH_API_KEY"。\n'
                '请通过本地密钥管理方式为运行 Comate Agent 的进程设置 BUGGRAPH_API_KEY；'
                '必要时从已注入变量的环境重启该进程。不要在聊天中粘贴密钥。\n'
                '配置好后重新运行 doctor 或重试建图。'
            )
        for line in lines:
            if line.startswith('buggraph: '):
                print(line, file=sys.stderr)
        raise SystemExit('doctor 未通过，停止。')
    info = json.loads(result.stdout)
    if Path(_field(info, 'cgr')) != BIN / 'cgr' or Path(_field(info, 'executable')).parent != BIN:
        raise SystemExit('doctor 未使用 Skill 专用环境。')
    info.pop('model_config', None)
    print(json.dumps(info, ensure_ascii=False))


def output_path(args):
    """Resolve a fresh output directory from --out or --workspace."""
    if args.out is None:
        if not args.workspace or not args.workspace.is_dir():
            raise SystemExit('未指定 --out 时须给出当前工作区根目录 --workspace。')
        out = args.workspace.resolve() / ('buggraph-run-' + uuid4().hex)
    else:
        out = args.out.expanduser().absolute()
    if os.path.lexists(out):
        raise SystemExit('输出目录已存在，未运行；不会读取历史清单。')
    return out


def build(args):
    """Build graphs in a fresh directory and verify the reported outputs."""
    out = output_path(args)
    result = cli('build', '--source', args.source, '--prd', args.prd, '--out', out,
                 '--feature-relation-model-pairs', str(args.feature_relation_model_pairs),
                 '--feature-relation-batch-size', str(args.feature_relation_batch_size))
    manifest = out.resolve() / 'manifest.json'
    # Never accept a prior run's manifest, including if another build won mkdir.
    if not manifest.is_file() or str(manifest) not in (result.stdout + result.stderr):
        raise SystemExit('build 未返回本次清单，无法确认产物。')
    stages = _field(json.loads(manifest.read_text(encoding='utf-8')), 'stages')
    print(f'manifest: {manifest}')
    ok = result.returncode == 0
    for name in ('code', 'prd', 'fusion'):
        stage = _field(stages, name)
        status = _field(stage, 'status')
        if status == 'passed':
            path = Path(_field(stage, 'path'))
            if path.parent == manifest.parent and path.is_file():
                print(f'{name}: passed {path}')
                continue
            print(f'{name}: 清单与实际文件不符')
        else:
            print(f"{name}: {status} {stage.get('error', '')}".rstrip())
        ok = False
    return 0 if ok else 2


def repo_runtime():
    """Check the dedicated isolated runtime for repository builds and fusion."""
    if Path(sys.prefix).resolve() != VENV.resolve() or not sys.flags.isolated:
        raise SystemExit('请使用 Skill 专用环境的 python -I 运行。')
    check_install()
    from buggraph.runtime import check_runtime

    # The repository exporter never uses model_config or the PRD client.
    runtime = check_runtime()
    if Path(_field(runtime, 'cgr')) != BIN / 'cgr':
        raise SystemExit('CGR 不在 Skill 专用环境中。')
    return runtime


BACKEND = ('.java', '.py', '.go')
WEB = ('.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx')


def snapshot_repo(root, dest, *, include_web=False):
    """Copy supported UTF-8 source files into a temporary snapshot and return their hashes.

    Args:
        root: Repository root to walk.
        dest: Directory for the source snapshot.
        include_web: Whether to include JavaScript and TypeScript sources.
    """
    skip = {'.git', '.venv', 'venv', '.yarn', 'node_modules', '__pycache__', 'target', 'dist'}
    suffixes = BACKEND + WEB if include_web else BACKEND
    if include_web:
        skip.update({'.next', '.nuxt', '.cache', 'coverage'})
    files = {}

    def fail(error):
        """Propagate directory-walk errors."""
        raise error

    folders = root.walk(on_error=fail)
    for folder, dirs, names in folders:
        dirs[:] = [d for d in dirs if d not in skip]
        for name in names:
            source = folder / name
            if source.suffix not in suffixes or source.is_symlink() or not source.is_file():
                continue
            rel = source.relative_to(root)
            if source.suffix == '.go' and 'vendor' in rel.parts:
                continue
            if source.suffix in WEB and (name.endswith(('.min.js', '.d.ts'))
                                         or 'resources/static/' in rel.as_posix()):
                continue
            if not source.resolve(strict=True).is_relative_to(root):
                raise ValueError('源码路径超出仓库')
            data = source.read_bytes()
            _decode(data, source)
            copy = dest / rel
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(data)
            files[rel.as_posix()] = hashlib.sha256(data).hexdigest()
    if not files:
        raise ValueError('没有可用的源码')
    return files


def verify_repo(graph, files, runtime):
    """Validate code graph metadata, hashes, node ids and edges against the snapshot.

    Args:
        graph: Exported code graph to verify.
        files: Snapshot hashes keyed by relative path.
        runtime: Preflight results with expected engine versions.
    """
    meta = _field(graph, 'metadata')
    expected = _field(runtime, 'engine_versions')
    versions = _field(meta, 'versions')
    # Pre-Go graphs are reusable only for snapshots with no Go source.
    if not any(p.endswith('.go') for p in files) and isinstance(versions, dict) and 'tree-sitter-go' not in versions:
        expected = {k: v for k, v in expected.items() if k != 'tree-sitter-go'}
    if _field(meta, 'parser') != 'hybrid' or versions != expected:
        raise ValueError('图谱引擎与预检结果不符')
    paths, found = {}, {}
    nodes = _field(graph, 'nodes')
    if nodes is None:
        raise TypeError('节点列表为空值')
    for node in nodes:
        props = _field(node, 'properties')
        if not isinstance(props, dict):
            raise ValueError('源码节点属性必须是对象')
        path = props.get('path')
        key = _field(node, 'node_id')
        if type(key) is not int or key in paths:
            raise ValueError('节点 ID 重复')
        paths[key] = path
        if 'File' in _field(node, 'labels'):
            if path in found:
                raise ValueError('文件节点重复')
            found[path] = _field(props, 'sha256')
    parsed = _field(meta, 'parsed')
    if not isinstance(parsed, dict) or found != files or sum(parsed.values()) != len(files):
        raise ValueError('文件覆盖、解析数量或源码哈希不符')
    calls = cross = 0
    edges = _field(graph, 'relationships')
    if edges is None:
        raise TypeError('关系列表为空值')
    for edge in edges:
        a, b = paths[_field(edge, 'from_id')], paths[_field(edge, 'to_id')]
        if _field(edge, 'type') == 'CALLS':
            calls += 1
            if a and b and a != b:
                cross += 1
    return dict(files=len(found), parsed=parsed, parse_with_errors=_field(meta, 'parse_with_errors'),
                nodes=len(paths), edges=len(edges), calls=calls,
                cross_file_calls=cross, source_sha256=_field(meta, 'source_sha256'))


def export_snapshot(src, work, log_path, runtime):
    """Run the bundled hybrid exporter on a snapshot and return the generated graph path.

    Args:
        src: Source snapshot root.
        work: Working directory for the exporter and its graph.
        log_path: New file for exporter logs.
        runtime: Preflight results with the CGR executable path.
    """
    from buggraph.runtime import clean_env

    graph = work / 'code_graph.json'
    command = [sys.executable, '-I', '-m', 'buggraph', 'build-code', '--engine', 'hybrid',
               '--cgr', _field(runtime, 'cgr'), '--source-root', str(src), '--out', str(graph)]
    with log_path.open('x', encoding='utf-8') as log:
        subprocess.run(command, cwd=work, env=clean_env(work), stdin=subprocess.DEVNULL,
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    return graph


def _cr_module():
    """Load the sibling code review adapter explicitly because `python -I` omits the script dir."""
    global CR
    if CR is None:
        path = ROOT / 'cr_source.py'
        spec = importlib.util.spec_from_file_location('buggraph_cr', path)
        if spec is None or spec.loader is None:
            raise SystemExit('缺少 CR 适配模块 cr_source.py。')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        CR = module
    return CR


def resolve_source(value, *, materialize=True, extra_repos=()):
    """Resolve a local source path or a code review link.

    Returns ``(root, cr_metadata, display_source)``; for a preview of a CR link
    ``root`` is the canonical URL and no repository tree is downloaded.

    Args:
        value: Local source path or code review link.
        materialize: Whether to download the review source tree.
        extra_repos: Additional repositories to include in the review scope.
    """
    if isinstance(value, str) and _cr_module().is_reference(value):
        module = _cr_module()
        try:
            repo, review, url = module.parse_reference(value)
            if materialize:
                root, meta = module.materialize(repo, review, extra_repos=extra_repos)
                return root, meta, url
            meta = dict(module.fetch_review(repo, review))
            if hasattr(module, 'resolve_scope'):
                specs = module.resolve_scope(meta, extra_repos=extra_repos)
                if specs is None:
                    raise ValueError('无法确定 CR 涉及的仓库')
                meta['original_project'] = _field(meta, 'project')
                meta['code_sources'] = [
                    {key: spec[key] for key in ('project', 'resolution', 'kind', 'ref', 'branch')}
                    for spec in specs]
        except ValueError as exc:
            raise SystemExit(f'CR 链接处理失败：{exc}') from None
        return url, meta, url
    root = Path(value).expanduser().resolve(strict=True)
    return root, None, str(root)


def build_repo(args, runtime):
    """Build a single-repository code graph and write its manifest.

    Args:
        args: Parsed source and output options.
        runtime: Preflight results for graph export and verification.
    """
    resolved = resolve_source(args.source, extra_repos=getattr(args, 'cr_repo', []))
    if len(resolved) != 3:
        raise ValueError('源码解析结果不完整')
    root, cr_meta, source_label = resolved
    out = output_path(args).resolve()
    if not root.is_dir() or not root.name or out.is_relative_to(root):
        raise SystemExit('需要源码目录，且新输出目录必须在源码目录外。')
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    stage = {'status': 'failed'}
    manifest = {'schema': 'buggraph/repo/v1', 'source': source_label, 'runtime': runtime,
                'engine': 'hybrid', 'stages': {'code': stage, 'prd': {'status': 'skipped'},
                                              'fusion': {'status': 'skipped'}}}
    if cr_meta is not None:
        manifest['cr'] = cr_meta
    try:
        with TemporaryDirectory(dir=out) as tmp:
            work = Path(tmp)
            src = work / 'input' / root.name
            files = snapshot_repo(root, src, include_web=args.include_web)
            graph = export_snapshot(src, work, out / 'code.log', runtime)
            stats = verify_repo(json.loads(graph.read_text(encoding='utf-8')), files, runtime)
            dest = out / graph.name
            os.link(graph, dest)
            stage.update(status='passed', path=str(dest), **stats)
    except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
        stage['error'] = str(exc) if type(exc) is ValueError else type(exc).__name__
    path = out / 'manifest.json'
    with path.open('x', encoding='utf-8') as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
    print(f'manifest: {path}')
    print('code:', stage['status'], stage.get('path') or stage.get('error'))
    return 0 if stage['status'] == 'passed' else 2


MARKDOWN = ('.md', '.markdown')


def read_markdown(markdown):
    """Validate a Markdown file and return its raw bytes and decoded UTF-8 text.

    Args:
        markdown: Path to the PRD Markdown file.
    """
    if markdown.suffix.lower() not in MARKDOWN or markdown.is_symlink() or not markdown.is_file():
        raise ValueError(f'需求 Markdown 不存在、为符号链接或扩展名无效：{markdown}')
    with markdown.open('rb') as stream:
        raw = stream.read(1024**2 + 1)
    if not raw or len(raw) > 1024**2:
        raise ValueError(f'Markdown 为空或超过 1 MiB：{markdown}')
    return raw, _decode(raw, markdown, 'utf-8-sig')


def checked_prd(markdown, graph_path):
    """Validate a PRD graph JSON against its Markdown source and return graph plus statistics.

    Args:
        markdown: Path to the source Markdown file.
        graph_path: Path to the corresponding PRD graph JSON.
    """
    from buggraph.prd_semantics import _visible_markdown

    if graph_path.suffix != '.json':
        raise ValueError('需要对应的需求图 JSON')
    snapshot = read_markdown(markdown)
    if len(snapshot) != 2:
        raise ValueError('Markdown 快照不完整')
    raw, text = snapshot
    rows = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    payload = graph_path.read_bytes()
    graph = json.loads(_decode(payload, graph_path))
    meta = _field(graph, 'metadata')
    nodes, edges = _field(graph, 'nodes'), _field(graph, 'relationships')
    if (_field(meta, 'schema') != 'bugseed/prd-hierarchy/v2' or _field(meta, 'documents') != [markdown.name]
            or not isinstance(nodes, list) or not nodes or not isinstance(edges, list)
            or _field(meta, 'total_nodes') != len(nodes) or _field(meta, 'total_relationships') != len(edges)):
        raise ValueError('需求图格式、文档名或计数不符')
    ids = {_field(node, 'node_id') for node in nodes}
    if len(ids) != len(nodes) or any(type(i) is not int for i in ids):
        raise ValueError('需求节点 ID 无效')
    allowed = {'FunctionalArea', 'Module', 'Feature', 'Requirement', 'Behavior', 'Scenario', 'AcceptanceCase'}
    for node in nodes:
        labels = _field(node, 'labels')
        if not labels or not set(labels) <= allowed:
            raise ValueError('需求节点类型无效')
        properties = _field(node, 'properties')
        if not isinstance(properties, dict):
            raise ValueError('需求节点属性必须是对象')
        for key in ('parent_id', 'owner_id'):
            ref = properties.get(key)
            if ref is not None and (type(ref) is not int or ref not in ids):
                raise ValueError('需求节点引用无效')
    for edge in edges:
        if any(type(i) is not int or i not in ids for i in (_field(edge, 'from_id'), _field(edge, 'to_id'))):
            raise ValueError('需求图存在悬空边')
    for item in nodes + edges:
        p = _field(item, 'properties')
        if not isinstance(p, dict):
            raise ValueError('需求证据属性必须是对象')
        if 'from_id' in item and isinstance(p.get('evidence'), list):
            from buggraph.cli import check_dual_citation
            check_dual_citation(item, markdown.name, rows)
            continue
        line, end = _field(p, 'start_line'), _field(p, 'end_line')
        if 'from_id' in item and p.get('origin') == 'explicit' and _field(item, 'type') in ('VERIFIES', 'REFERENCES_CASE'):
            quote = _field(p, 'source_text')
        else:
            quote = _field(p, 'evidence')
        if (_field(p, 'path') != markdown.name or type(line) is not int or type(end) is not int
                or not 1 <= line <= end <= len(rows) or not isinstance(quote, str) or not quote.strip()):
            raise ValueError('需求证据位置无效')
        row = rows[line - 1]
        if (quote not in row and not _visible_markdown(row, quote)) or (
                'node_id' in item and _field(p, 'source_text') != row):
            raise ValueError('需求图引文与 Markdown 不符')
    return graph, dict(markdown_sha256=hashlib.sha256(raw).hexdigest(),
                       graph_sha256=hashlib.sha256(payload).hexdigest(),
                       nodes=len(nodes), edges=len(edges), citations=len(nodes) + len(edges))


def prepare_prd(markdown, graph_path, work, *, snapshot=None, **options):
    """Validate an existing PRD graph or extract and validate a missing one.

    Args:
        markdown: Path to the source Markdown file.
        graph_path: Existing graph JSON path, or None to extract a graph.
        work: Parent directory for temporary extraction files.
        snapshot: Optional pair of raw Markdown bytes and decoded text.
        **options: Extraction options forwarded to prd_graph.
    """
    if graph_path is not None:
        return checked_prd(markdown, graph_path)
    from buggraph.cli import prd_graph
    from buggraph.provider import ModelOutputError, ModelTimeout, ModelUnavailable

    snapshot = snapshot or read_markdown(markdown)
    if len(snapshot) != 2:
        raise ValueError('Markdown 快照不完整')
    raw, text = snapshot
    with TemporaryDirectory(dir=work) as tmp:
        tmp = Path(tmp)
        try:
            graph = prd_graph(markdown, text, None, tmp, **options)
        except (ModelOutputError, ModelTimeout, ModelUnavailable) as exc:
            raise ValueError('需求抽取失败，请检查模型服务或输入') from exc
        target = tmp / 'prd.json'
        target.write_text(json.dumps(graph, ensure_ascii=False), encoding='utf-8')
        # Validate against the immutable input snapshot, not a subsequently changed file.
        source = tmp / markdown.name
        source.write_bytes(raw)
        return checked_prd(source, target)


def scan_prds(directory):
    """Discover only regular Markdown files within an explicitly selected directory."""
    directory = directory.expanduser()
    if directory.is_symlink() or not directory.is_dir():
        raise SystemExit(f'需要非符号链接的 PRD 目录：{directory}')
    root = directory.resolve(strict=True)
    skip = {'node_modules', 'vendor', 'venv', '__pycache__', 'dist', 'build', 'target', 'coverage'}

    def fail(error):
        """Propagate directory-walk errors during PRD discovery.

        Args:
            error: The directory-walk exception to raise.
        """
        raise error

    found = []
    folders = root.walk(on_error=fail)
    for folder, dirs, files in folders:
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in skip]
        for name in files:
            md = folder / name
            if name.startswith('.') or md.suffix.lower() not in MARKDOWN or md.is_symlink():
                continue
            if md.is_file() and md.resolve(strict=True).is_relative_to(root):
                found.append(md)
    if not found:
        raise SystemExit(f'PRD 目录中没有可用的 Markdown：{root}')
    return sorted(found)


def _card_module():
    """Load the sibling card adapter explicitly because `python -I` omits the script dir."""
    global CARD
    if CARD is None:
        path = ROOT / 'card_source.py'
        spec = importlib.util.spec_from_file_location('buggraph_card', path)
        if spec is None or spec.loader is None:
            raise SystemExit('缺少卡片适配模块 card_source.py。')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        CARD = module
    return CARD


def _card_meta(args):
    """Return the per-run card metadata registry attached to parsed arguments."""
    meta = getattr(args, 'card_meta', None)
    if not isinstance(meta, dict):
        meta = {}
        setattr(args, 'card_meta', meta)
    return meta


def persist_cards(out, pairs, args):
    """Copy converted card Markdown into the output directory and rewrite paths.

    Args:
        out: Run output directory.
        pairs: Markdown paths paired with optional PRD graph paths.
        args: Parsed arguments holding the card metadata registry.
    """
    meta_map = getattr(args, 'card_meta', None) or {}
    if not meta_map:
        return pairs
    folder = out / 'cards'
    folder.mkdir(mode=0o700, exist_ok=True)
    updated, persisted = [], {}
    for md, graph in pairs:
        meta = meta_map.get(str(md.resolve()))
        if not meta:
            updated.append((md, graph))
            continue
        dest = folder / _field(meta, 'markdown_name')
        with dest.open('xb') as stream:
            stream.write(md.read_bytes())
        persisted[str(dest.resolve())] = dict(meta, converted_markdown=str(dest))
        updated.append((dest, graph))
    setattr(args, 'card_meta', persisted)
    return updated


def prd_pairs(args):
    """Prefer explicit graphs over directory discovery, independent of argument order."""
    inputs = {}
    for item in args.prd:
        if not item:
            raise SystemExit('--prd 需要 Markdown 文件路径。')
        md = item[0].expanduser()
        if md.suffix.lower() not in MARKDOWN or md.is_symlink() or not md.is_file():
            raise SystemExit(f'需求 Markdown 不存在、为符号链接或扩展名无效：{md}')
        key = md.resolve(strict=True)
        graph = item[1].expanduser().resolve(strict=True) if len(item) == 2 else None
        if graph and (not graph.is_file() or graph.suffix != '.json'):
            raise SystemExit(f'无效的需求图 JSON：{graph}')
        previous = inputs.get(key)
        if graph and previous and previous[1] not in (None, graph):
            raise SystemExit(f'同一 Markdown 指定了不同的需求图：{md}')
        if not previous or graph:
            inputs[key] = (md, graph)
    cards, seen_cards = [], set()
    for text in getattr(args, 'card', None) or ():
        try:
            space, sequence, _ = _card_module().parse_reference(text)
        except ValueError as exc:
            raise SystemExit(f'卡片输入无效：{exc}') from None
        if (space, sequence) not in seen_cards:
            seen_cards.add((space, sequence))
            cards.append((space, sequence))
    discovered = []
    for directory in getattr(args, 'prd_dir', None) or ():
        discovered.extend(scan_prds(directory))
    missing = any(graph is None for _, graph in inputs.values()) or bool(cards) or any(
        md not in inputs for md in discovered)
    if not inputs and not cards and not discovered:
        raise SystemExit('请提供 --prd、--prd-dir 或 --card。')
    if not getattr(args, 'preview', False) and missing:
        if not getattr(args, 'authorize_prd_model', False):
            reason = '缺少需求图 JSON 或使用卡片' if cards else '缺少需求图 JSON'
            raise SystemExit(f'{reason}；需明确授权将 PRD 发往配置的模型端点：--authorize-prd-model。')
        doctor()
    if cards:
        module = _card_module()
        meta_map = _card_meta(args)
        work = mkdtemp(prefix='buggraph-card-')
        atexit.register(shutil.rmtree, work, ignore_errors=True)
        fetched_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        for space, sequence in cards:
            try:
                card = module.fetch_card(space, sequence)
                text, meta = module.to_markdown(card)
            except ValueError as exc:
                raise SystemExit(f'卡片 {space}-{sequence} 处理失败：{exc}') from None
            md = Path(work) / module.markdown_filename(space, sequence)
            md.write_text(text, encoding='utf-8', errors='strict', newline='')
            key = md.resolve()
            meta = dict(meta, fetched_at=fetched_at, converted_markdown=str(key))
            meta_map[str(key)] = meta
            inputs.setdefault(key, (md, None))
    for md in discovered:
        inputs.setdefault(md, (md, None))
    return list(inputs.values())


def preview_inputs(args):
    """Print a JSON summary of repository and PRD inputs and model requirements.

    Args:
        args: Parsed action and input options to preview.
    """
    inputs = multi_inputs(args, None) if args.action == 'fuse-multi' else ({}, {})
    if len(inputs) != 2:
        raise ValueError('仓库预览输入不完整')
    roots, reuse = inputs
    pairs = prd_pairs(args)
    if not pairs:
        raise SystemExit('没有可预览的需求文档。')
    meta_map = getattr(args, 'card_meta', None) or {}
    documents = []
    for md, graph in pairs:
        try:
            raw, _ = read_markdown(md)
        except ValueError as exc:
            raise SystemExit(f'Markdown 须为非空 UTF-8 且不超过 1 MiB：{md}') from exc
        meta = meta_map.get(str(md.resolve()))
        if meta:
            documents.append(dict(markdown=_field(meta, 'markdown_name'), bytes=len(raw), input_graph=None,
                                  card=dict(space=_field(meta, 'space'), sequence=_field(meta, 'sequence'),
                                             url=_field(meta, 'url'), title=_field(meta, 'title'),
                                             type=_field(meta, 'type'), status=_field(meta, 'status'),
                                             images=len(meta.get('images', ())))))
        else:
            documents.append(dict(markdown=str(md), bytes=len(raw), input_graph=str(graph) if graph else None))
    payload = dict(repositories=roots, reuse=reuse, documents=documents,
                   model_required=any(d['input_graph'] is None for d in documents))
    cr_meta = getattr(args, 'cr_meta', None)
    if cr_meta:
        payload['cr'] = cr_meta
    print(json.dumps(payload, default=str, ensure_ascii=False, indent=2))
    return 0


def merge_document(code, document, src):
    """Fuse one validated PRD graph with the code graph using local evidence only.

    Args:
        code: Code graph to link.
        document: Validated PRD graph.
        src: Source root for local evidence.
    """
    from buggraph.graph import Graph
    from buggraph.linking import join_local

    project = SimpleNamespace(source_root=src, suffixes=BACKEND + WEB,
                              exclude_unreviewed=True, mode='dual_semantic')
    merged = join_local(code, document, project)
    meta = _field(merged, 'metadata')
    if not isinstance(meta, dict):
        raise ValueError('融合图元数据必须是对象')
    relationships = _field(merged, 'relationships')
    merged_nodes = _field(merged, 'nodes')
    base = len(_field(code, 'relationships')) + len(_field(document, 'relationships'))
    Graph(merged, src, suffixes=project.suffixes, exclude=False)
    if merged_nodes is None:
        raise TypeError('缺少融合节点列表')
    nodes = {_field(n, 'node_id'): _field(n, 'properties') for n in merged_nodes}
    rows = {}
    for edge in relationships[base:]:
        props = _field(edge, 'properties')
        ev = _field(props, 'evidence')
        path = _field(ev, 'path')
        if path != _field(nodes[_field(edge, 'to_id')], 'path') or not (src / path).resolve().is_relative_to(src):
            raise ValueError('源码证据路径不符')
        if path not in rows:
            rows[path] = (src / path).read_text(encoding='utf-8-sig').split('\n')
        line = _field(ev, 'line')
        if not 1 <= line <= len(rows[path]) or rows[path][line-1].strip() != _field(ev, 'code'):
            raise ValueError('源码证据行不符')
        if 'prd_node_id' in props:
            origin = nodes[_field(edge, 'from_id')]
            if (_field(ev, 'quote') != _field(origin, 'evidence')
                    or _field(ev, 'prd_line') != _field(origin, 'start_line')):
                raise ValueError('融合边需求引文不符')
    return merged


def fuse_repo(args, runtime):
    """Fuse one repository with one or more PRDs and write per-document artifacts.

    Args:
        args: Parsed repository, PRD and fusion options.
        runtime: Preflight results for graph export and verification.
    """
    from buggraph.cli import publish

    pairs = prd_pairs(args)
    resolved = resolve_source(args.source, extra_repos=getattr(args, 'cr_repo', []))
    if len(resolved) != 3:
        raise ValueError('源码解析结果不完整')
    root, cr_meta, source_label = resolved
    out = output_path(args).resolve()
    if not root.is_dir() or not root.name or out.is_relative_to(root):
        raise SystemExit('需要源码目录，且新输出目录必须在源码目录外。')
    if args.code_graph is not None:
        args.code_graph = args.code_graph.expanduser().resolve(strict=True)
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    stages = {key: {'status': 'skipped'} for key in ('code', 'prd', 'fusion')}
    docs = []
    report = dict(schema='buggraph/repo-fusion/v1', source=source_label, runtime=runtime,
                  fusion_mode='local', stages=stages, documents=docs)
    if cr_meta is not None:
        report['cr'] = cr_meta
    path = out / 'manifest.json'
    publish(path, report)
    print(f'manifest: {path}', flush=True)
    errors = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError)
    with TemporaryDirectory(dir=out) as tmp:
        src = Path(tmp) / root.name
        try:
            files = snapshot_repo(root, src, include_web=args.include_web)
            graph_path = args.code_graph
            if graph_path is None:
                graph_path = export_snapshot(src, Path(tmp), out / 'code.log', runtime)
            payload = graph_path.read_bytes()
            code = json.loads(payload.decode('utf-8'))
            stats = verify_repo(code, files, runtime)
            dest = out / 'code_graph.json'
            with dest.open('xb') as stream:
                stream.write(payload)
            stages['code'].update(status='passed', path=str(dest),
                                  sha256=hashlib.sha256(payload).hexdigest(), **stats)
            if args.code_graph is not None:
                stages['code']['reused_from'] = str(args.code_graph)
            del payload
        except errors as exc:
            stages['code'].update(status='failed', error=type(exc).__name__)
            publish(path, report, replace=True)
            print('code: failed，检查代码图版本及源码一致性')
            return 2
        try:
            pairs = persist_cards(out, pairs, args)
        except errors as exc:
            stages['prd'].update(status='failed', error=type(exc).__name__)
            publish(path, report, replace=True)
            print('prd: failed，无法写入卡片转换文档')
            return 2

        if pairs is None:
            raise ValueError('缺少需求文档列表')
        documents = enumerate(pairs, 1)
        for number, (md, prd) in documents:
            folder = out / f'prd-{number:03}'
            record = dict(markdown=str(md.absolute()), input_graph=str(prd.absolute()) if prd else None,
                          graph_origin='reused' if prd else 'model',
                          prd={'status': 'skipped'}, fusion={'status': 'skipped'})
            card_meta = (getattr(args, 'card_meta', None) or {}).get(str(md.resolve()))
            if card_meta:
                record['card'] = card_meta
            docs.append(record)
            step = record['prd']
            try:
                doc, stats = prepare_prd(md, prd, Path(tmp),
                                         model_pairs=getattr(args, 'feature_relation_model_pairs', -1),
                                         batch_size=getattr(args, 'feature_relation_batch_size', 6))
                folder.mkdir()
                target = folder / 'prd_graph.json'
                publish(target, doc)
                step.update(status='passed', path=str(target), **stats)
                step = record['fusion']
                graph = merge_document(code, doc, src)
                meta = graph['metadata']
                meta.update(markdown_sha256=stats['markdown_sha256'],
                            code_graph_sha256=stages['code']['sha256'])
                target = folder / 'merged_graph.json'
                publish(target, graph)
                step.update(status='passed', path=str(target), nodes=len(graph['nodes']),
                            edges=len(graph['relationships']), added_relations=meta['added_relations'],
                            eligible=len(meta['coverage']), unmatched=meta['unmatched'])
            except errors as exc:
                step.update(status='failed', error=type(exc).__name__)
            print(folder.name, 'prd:', record['prd']['status'], 'fusion:', record['fusion']['status'])
            publish(path, report, replace=True)
    for key in ('prd', 'fusion'):
        results = [doc[key] for doc in docs]
        if len(results) == 1:
            stages[key] = results[0]
        else:
            passed = sum(r['status'] == 'passed' for r in results)
            status = 'passed' if passed == len(results) else 'partial' if passed else (
                'failed' if any(r['status'] == 'failed' for r in results) else 'skipped')
            stages[key].update(status=status, passed=passed, total=len(results))
    publish(path, report, replace=True)
    return 0 if all(s['status'] == 'passed' for s in stages.values()) else 2


def append_graph(target, part, namespace, *, document=False):
    """Namespace paths and references before joining independent exports.

    Args:
        target: Combined graph to extend in place.
        part: Exported graph to append.
        namespace: Prefix for paths and references in the export.
        document: Whether the export is a PRD graph.
    """
    def scoped(path):
        """Prefix a validated relative path with the graph namespace."""
        if not path or Path(path).is_absolute() or '..' in Path(path).parts:
            raise ValueError('非法相对路径')
        return (Path(namespace) / path).as_posix()

    target_nodes = _field(target, 'nodes')
    source_nodes = _field(part, 'nodes')
    start = len(target_nodes) + 1
    numbered = enumerate(source_nodes)
    ids = {_field(n, 'node_id'): start + i for i, n in numbered}
    if len(ids) != len(source_nodes) or any(type(k) is not int for k in ids):
        raise ValueError('节点编号无效')
    origin = 'document_id' if document else 'source_project'
    for node in source_nodes:
        old = _field(node, 'node_id')
        props = dict(_field(node, 'properties'), original_node_id=old)
        props[origin] = namespace
        if props.get('path'):
            props['path'] = scoped(props.get('path'))
        for ref in ('parent_id', 'owner_id'):
            if props.get(ref) is not None:
                props[ref] = ids[props[ref]]
        if document:
            props['stable_key'] = f"{namespace}:{props.get('stable_key') or old}"
        elif 'Project' in _field(node, 'labels'):
            props['name'] = namespace
        target_nodes.append(dict(node_id=ids[old], labels=_field(node, 'labels'), properties=props))

    def endpoints(edge):
        """Remap both edge endpoints into the combined graph id space."""
        a, b = _field(edge, 'from_id'), _field(edge, 'to_id')
        if type(a) is not int or type(b) is not int:
            raise ValueError('边端点无效')
        return dict(from_id=ids[a], to_id=ids[b])

    def sites(items):
        """Namespace call-site paths for merged call evidence."""
        return [dict(site, path=scoped(_field(site, 'path'))) for site in items]

    relationships = _field(part, 'relationships')
    target_edges = _field(target, 'relationships')
    if not isinstance(relationships, list) or not isinstance(target_edges, list):
        raise TypeError('合图的关系必须是列表')
    for edge in relationships:
        props = dict(edge.get('properties', {}))
        if props.get('path'):
            props['path'] = scoped(props.get('path'))
        if 'call_sites' in props:
            props['call_sites'] = sites(props['call_sites'])
        if document:
            props[origin] = namespace
            evidence = props.get('evidence')
            if isinstance(evidence, list):
                props['evidence'] = [dict(cite, document_id=scoped(_field(cite, 'document_id')),
                                          stable_key=f"{namespace}:{cite.get('stable_key')}")
                                     if cite.get('stable_key') else dict(cite, document_id=scoped(_field(cite, 'document_id')))
                                     for cite in evidence]
        row = dict(**endpoints(edge), type=_field(edge, 'type'), properties=props)
        if 'relationship_id' in edge or 'id' in edge:
            prefix = 'prd' if document else 'repo'
            row['relationship_id'] = f"{prefix}:{namespace}:{edge.get('relationship_id', edge.get('id'))}"
        target_edges.append(row)
    if not document:
        hybrid = _field(_field(target, 'metadata'), 'hybrid')
        extra = _field(hybrid, 'existing_pair_evidence')
        if not isinstance(extra, list):
            raise ValueError('合图的已有关系证据必须是列表')
        part_meta = _field(part, 'metadata')
        if not isinstance(part_meta, dict):
            raise ValueError('源码图元数据必须是对象')
        part_hybrid = part_meta.get('hybrid', {})
        if not isinstance(part_hybrid, dict):
            raise ValueError('混合解析元数据必须是对象')
        evidence_rows = part_hybrid.get('existing_pair_evidence', [])
        if not isinstance(evidence_rows, list):
            raise ValueError('源码图的已有关系证据必须是列表')
        for item in evidence_rows:
            extra.append(dict(**endpoints(item), call_sites=sites(_field(item, 'call_sites'))))


def combine_prds(pairs, records, work=None, *, model_pairs=0, batch_size=6, save_parts=False,
                 card_meta=None):
    """Validate, deduplicate and namespace multiple PRD graphs into one document graph.

    Args:
        pairs: Markdown paths paired with optional PRD graph paths.
        records: List to receive per-document results.
        work: Working directory for extraction and saved graphs.
        model_pairs: Maximum number of feature pairs for model review.
        batch_size: Number of feature pairs per model batch.
        save_parts: Whether to save each unique PRD graph.
        card_meta: Optional card metadata keyed by resolved Markdown path.
    """
    if save_parts and work is None:
        raise ValueError('保存分图需要指定工作目录')
    from buggraph.cli import enrich_prd, prd_client, publish
    from buggraph.provider import ModelTimeout, ModelUnavailable

    meta = dict(schema='bugseed/prd-hierarchy/v2', documents=[], per_document={},
                pending_semantic_relations=0)
    result = dict(nodes=[], relationships=[], metadata=meta)
    seen = {}
    for md, graph_path in pairs:
        record = dict(markdown=str(md.absolute()),
                      input_graph=str(graph_path.absolute()) if graph_path else None,
                      graph_origin='reused' if graph_path else 'model', status='failed')
        card = (card_meta or {}).get(str(md.resolve()))
        if card:
            record['card'] = card
        records.append(record)
        snapshot = None
        if graph_path is None:
            snapshot = read_markdown(md)
            if not snapshot:
                raise ValueError('Markdown 快照为空')
            digest = hashlib.sha256(snapshot[0]).hexdigest()
            if digest in seen:
                record.update(status='duplicate', markdown_sha256=digest, document_id='prd-' + digest,
                              graph_origin='duplicate')
                continue
        prepared = prepare_prd(md, graph_path, work, snapshot=snapshot, base_only=True)
        if len(prepared) != 2:
            raise ValueError('需求图或统计信息缺失')
        doc, stats = prepared
        digest = _field(stats, 'markdown_sha256')
        # Explicit graphs still need validation and a conflict check even for identical text.
        body = {k: doc[k] for k in ('nodes', 'relationships')}
        serialized = json.dumps(body, sort_keys=True, ensure_ascii=True)
        fingerprint = hashlib.sha256(serialized.encode('utf-8', errors='strict')).hexdigest()
        name = 'prd-' + digest
        record.update(stats, document_id=name)
        if digest in seen:
            if seen[digest] != fingerprint:
                raise ValueError('同一 Markdown 对应不同需求图')
            record.update(status='duplicate')
            continue
        seen[digest] = fingerprint
        append_graph(result, doc, name, document=True)
        if save_parts:
            dest = work / f'prd-{len(records):03}'
            dest.mkdir()
            publish(dest / 'prd_graph.json', doc)
            record.update(path=str(dest / 'prd_graph.json'),
                          graph_sha256=hashlib.sha256((dest / 'prd_graph.json').read_bytes()).hexdigest())
        key = f'{name}/{md.name}'
        meta['documents'].append(key)
        details = _field(doc, 'metadata')
        if not isinstance(details, dict):
            raise ValueError('需求图元数据必须是对象')
        meta['per_document'][key] = details
        meta['pending_semantic_relations'] += details.get('pending_semantic_relations', 0)
        record.update(status='passed')
    meta.update(total_nodes=len(result['nodes']), total_relationships=len(result['relationships']))
    stages = meta['stage_stats'] = {}
    total = covered = 0
    meta['validated_model_batches'] = 0
    for document_key in meta['per_document']:
        part = meta['per_document'][document_key]
        meta['validated_model_batches'] += part.get('validated_model_batches', 0)
        stage_stats = part.get('stage_stats', {})
        if not isinstance(stage_stats, dict):
            raise ValueError('需求图阶段统计格式无效')
        for stage in stage_stats:
            counts = stage_stats[stage]
            if stage == 'prd_feature_relations':
                stage = 'reused_prd_feature_relations'
            aggregate = stages.setdefault(stage, {})
            if not isinstance(counts, dict):
                raise ValueError('需求图阶段计数格式无效')
            for key in counts:
                aggregate[key] = aggregate.get(key, 0) + counts[key]
        fields = part.get('table_field_coverage', {})
        if not isinstance(fields, dict):
            raise ValueError('表格字段覆盖统计必须是对象')
        total += fields.get('total', 0)
        covered += fields.get('covered', 0)
    meta['table_field_coverage'] = dict(total=total, covered=covered,
                                        rate=round(covered / total, 4) if total else None)
    # Authorization for missing graphs does not include evidence from reused ones.
    if not model_pairs or any(graph is not None for _, graph in pairs):
        return enrich_prd(result, None, 0, batch_size)
    try:
        with prd_client(None, work) as client:
            return enrich_prd(result, client, model_pairs, batch_size)
    except (ModelTimeout, ModelUnavailable) as exc:
        raise ValueError('功能关系判定失败') from exc


def multi_inputs(args, out):
    """Validate repository aliases, paths and reuse graphs for multi-repo fusion.

    Args:
        args: Parsed repository and graph reuse options.
        out: Output directory, or None to preview without downloading sources.
    """
    roots, reuse, cr_meta = {}, {}, {}
    names = set()
    preview = out is None
    for name, path in args.repo:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name) or name.lower() in names:
            raise SystemExit('仓库别名无效或重复。')
        resolved = resolve_source(path, materialize=not preview, extra_repos=getattr(args, 'cr_repo', []))
        if len(resolved) != 3:
            raise ValueError('源码解析结果不完整')
        root, meta, source = resolved
        if meta is not None:
            cr_meta[name] = meta
        if not preview:
            if not root.is_dir() or not root.name or out.is_relative_to(root):
                raise SystemExit('需要源码目录，且新输出目录必须位于所有仓库外。')
            if any(root.is_relative_to(other) or other.is_relative_to(root) for other in roots.values()):
                raise SystemExit('仓库目录不能重复或相互嵌套。')
            roots[name] = root
        else:
            roots[name] = source if meta is not None else root
        names.add(name.lower())
    for name, graph in args.reuse:
        if name not in roots or name in reuse:
            raise SystemExit('--reuse 必须对应唯一且已声明的仓库别名。')
        reuse[name] = Path(graph).expanduser().resolve(strict=True)
    if cr_meta:
        setattr(args, 'cr_meta', cr_meta)
    return roots, reuse


def combine_repos(roots, reuse, src, out, runtime, records, cr=None):
    """Build or validate each repository graph and merge them into one code graph.

    Args:
        roots: Repository roots keyed by alias.
        reuse: Existing graph paths keyed by alias.
        src: Parent directory for repository snapshots.
        out: Run output directory.
        runtime: Preflight results for graph export and verification.
        records: Mapping to receive per-repository results.
        cr: Optional review metadata keyed by alias.
    """
    projects = sorted(roots)
    meta = dict(parser='multi-hybrid', projects=projects, versions=_field(runtime, 'engine_versions'),
                hybrid={'existing_pair_evidence': []})
    code = dict(nodes=[], relationships=[], metadata=meta)
    for name in projects:
        root = roots[name]
        record = records[name] = dict(source=str(root), status='failed')
        if cr and name in cr:
            record.update(source=cr[name].get('url', str(root)), cr=cr[name])
        folder = out / 'repos' / name
        folder.mkdir(parents=True)
        files = snapshot_repo(root, src / name, include_web=True)
        with TemporaryDirectory(dir=folder) as work:
            if name in reuse:
                graph = reuse[name]
                record['reused_from'] = str(graph)
            else:
                graph = export_snapshot(src / name, Path(work), folder / 'code.log', runtime)
            payload = graph.read_bytes()
            part = json.loads(_decode(payload, graph))
            stats = verify_repo(part, files, runtime)
            append_graph(code, part, name)
            dest = folder / 'code_graph.json'
            with dest.open('xb') as stream:
                stream.write(payload)
            record.update(status='passed', path=str(dest), sha256=hashlib.sha256(payload).hexdigest(),
                          **stats)
            del payload, part
        print(f'{name}: {len(files)} files', flush=True)
    meta.update(total_nodes=len(code['nodes']), total_relationships=len(code['relationships']))
    return code


def multi_summary(graph):
    """Annotate fusion edges with document and repository provenance and summarize matches."""
    from buggraph.graph import CROSS

    meta = _field(graph, 'metadata')
    node_list = _field(graph, 'nodes')
    edges = _field(graph, 'relationships')
    if node_list is None or edges is None:
        raise TypeError('融合图缺少节点或边')
    nodes = {_field(node, 'node_id'): _field(node, 'properties') for node in node_list}
    hits = {}
    for edge in edges:
        props = _field(edge, 'properties')
        if 'prd_node_id' not in props:
            continue
        a, b = _field(edge, 'from_id'), _field(edge, 'to_id')
        if (a, b) != (props.get('prd_node_id'), _field(props, 'code_node_id')):
            raise ValueError('融合边引用不一致')
        props['document_id'] = _field(nodes[a], 'document_id')
        project = _field(nodes[b], 'source_project')
        props['source_project'] = project
        _field(props, 'evidence')['prd_path'] = _field(nodes[a], 'path')
        if _field(edge, 'type') in CROSS:
            hits.setdefault(a, set()).add(project)
    meta['matched_repositories'] = {k: sorted(hits[k]) for k in hits}
    return dict(eligible=len(_field(meta, 'coverage')), matched=len(hits), unmatched=_field(meta, 'unmatched'),
                multi_repo_matches=sum(len(v) > 1 for v in hits.values()),
                added_relations=_field(meta, 'added_relations'))


def quality_report(manifest, document, merged=None):
    """Report unique document coverage and direct matches in the merged node id space.

    Args:
        manifest: Run manifest with stage and document results.
        document: Combined PRD graph.
        merged: Optional fused graph for direct match statistics.
    """
    prd = _field(document, 'metadata')
    stages = _field(manifest, 'stages')
    records = _field(manifest, 'documents')
    if stages is None or records is None:
        raise TypeError('清单缺少阶段或文档信息')
    graphs = {name: {k: stages[name][k] for k in ('path', 'nodes', 'edges')}
              for name in stages if _field(stages[name], 'status') == 'passed'}
    docs = {}
    for record in records:
        if _field(record, 'status') != 'passed':
            continue
        doc_id = _field(record, 'document_id')
        markdown = _field(record, 'markdown')
        part = _field(prd, 'per_document')[f"{doc_id}/{Path(markdown).name}"]
        docs[doc_id] = dict(markdown=markdown, graph_origin=_field(record, 'graph_origin'),
                            nodes=_field(record, 'nodes'), edges=_field(record, 'edges'),
                            table_field_coverage=part.get('table_field_coverage'),
                            unassigned_sections=part.get('unassigned_sections'))
        if 'card' in record:
            docs[doc_id]['card'] = record['card']
    result = dict(schema='buggraph/quality/v1', graphs=graphs, documents=docs,
                  table_field_coverage=_field(prd, 'table_field_coverage'), stage_stats=_field(prd, 'stage_stats'))
    if merged is None:
        return result

    def counts(eligible, matched):
        """Return match counts with a rate of None when no nodes are eligible.

        Args:
            eligible: Number of nodes eligible for matching.
            matched: Number of eligible nodes with a direct match.
        """
        return dict(eligible=eligible, matched=matched, unmatched=eligible - matched,
                    match_rate=round(matched / eligible, 4) if eligible else None)

    meta = _field(merged, 'metadata')
    eligible, hits = Counter(), Counter()
    unmatched = []
    nodes = _field(merged, 'nodes')
    if nodes is None:
        raise TypeError('缺少融合节点列表')
    for node in nodes:
        key = _field(node, 'node_id')
        if key not in _field(meta, 'coverage'):
            continue
        props = _field(node, 'properties')
        doc_id = _field(props, 'document_id')
        eligible[doc_id] += 1
        if key in _field(meta, 'matched_repositories'):
            hits[doc_id] += 1
        else:
            unmatched.append(dict(node_id=key, original_node_id=_field(props, 'original_node_id'),
                                  labels=_field(node, 'labels'), document_id=doc_id,
                                  markdown=_field(docs[doc_id], 'markdown'),
                                  start_line=_field(props, 'start_line'), end_line=_field(props, 'end_line')))
    for doc_id in docs:
        docs[doc_id]['matching'] = counts(eligible[doc_id], hits[doc_id])
    matching = counts(eligible.total(), hits.total())
    matching['multi_repo_matches'] = _field(_field(stages, 'fusion'), 'multi_repo_matches')
    result['matching'] = matching
    result['unmatched'] = unmatched
    return result


def fuse_multi(args, runtime, *, prd_only=False):
    """Fuse multiple repositories with one or more PRDs into a unified graph.

    Args:
        args: Parsed repository, PRD and fusion options.
        runtime: Preflight results for repository graph export and verification.
        prd_only: Whether to skip repository processing and fusion.
    """
    from buggraph.cli import publish

    pairs = prd_pairs(args)
    out = output_path(args).resolve()
    if not prd_only:
        inputs = multi_inputs(args, out)
        if len(inputs) != 2:
            raise ValueError('仓库融合输入不完整')
        roots, reuse = inputs
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    path = out / 'manifest.json'
    stages = {k: dict(status='skipped') for k in ('code', 'prd', 'fusion')}
    report = dict(schema='buggraph/prd/v1' if prd_only else 'buggraph/multi-fusion/v1',
                  runtime=runtime, stages=stages, repositories={}, documents=[],
                  quality_report=dict(status='skipped'),
                  fusion_mode=None if prd_only else 'local')
    publish(path, report)
    print(f'manifest: {path}', flush=True)

    def save(key, filename, graph, **stats):
        """Publish a unified artifact and record its stage result in the manifest."""
        nodes = _field(graph, 'nodes')
        edges = _field(graph, 'relationships')
        if not isinstance(nodes, list) or not isinstance(edges, list):
            raise ValueError('待发布图谱的节点和关系必须是列表')
        dest = out / filename
        publish(dest, graph)
        stages[key].update(status='passed', path=str(dest), nodes=len(nodes), edges=len(edges), **stats)
        publish(path, report, replace=True)

    step = 'prd'
    try:
        pairs = persist_cards(out, pairs, args)
        document = combine_prds(pairs, report['documents'], out,
                                model_pairs=args.feature_relation_model_pairs,
                                batch_size=args.feature_relation_batch_size, save_parts=True,
                                card_meta=getattr(args, 'card_meta', None))
        save(step, 'prd_graph.json', document, unique=len(document['metadata']['documents']))
        graph = None
        if not prd_only:
            with TemporaryDirectory(dir=out) as tmp:
                src = Path(tmp)
                step = 'code'
                code = combine_repos(roots, reuse, src, out, runtime, report['repositories'],
                                     cr=getattr(args, 'cr_meta', None))
                save(step, 'code_graph.json', code)
                step = 'fusion'
                graph = merge_document(code, document, src)
                summary = multi_summary(graph)
            save(step, 'merged_graph.json', graph, **summary)
        step = 'quality_report'
        quality_path = out / 'quality_report.json'
        publish(quality_path, quality_report(report, document, graph))
        report[step].update(status='passed', path=str(quality_path))
        publish(path, report, replace=True)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            RecursionError, subprocess.CalledProcessError) as exc:
        failed = report[step] if step == 'quality_report' else stages[step]
        failed.update(status='failed', error=type(exc).__name__)
        publish(path, report, replace=True)
        print(f'{step}: failed ({type(exc).__name__})，请检查清单中对应的输入及日志。')
        return 2
    last = 'prd' if prd_only else 'fusion'
    print(f'{last}: passed', stages[last]['path'])
    print('quality_report:', quality_path)
    return 0


def main():
    """Parse arguments and dispatch the requested skill command."""
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('install')
    commands.add_parser('doctor').add_argument('--repo', action='store_true')
    repo = commands.add_parser('build-repo', help='本地 Java/Python/Go 整库代码图，不调用模型')
    repo.add_argument('--source', type=str, required=True, help='本地源码目录或代码评审（CR）链接')
    repo.add_argument('--cr-repo', action='append', default=[], metavar='REPO[@BRANCH]',
                      help='CR 自动解析源码的显式补充/覆盖仓库，可重复')
    repo.add_argument('--include-web', action='store_true', help='同时解析 JS/TS/JSX/TSX')
    output = repo.add_mutually_exclusive_group(required=True)
    output.add_argument('--workspace', type=Path)
    output.add_argument('--out', type=Path)
    fuse = commands.add_parser('fuse-repo', help='核验 Markdown/卡片和已有需求图，逐份本地融合')
    fuse.add_argument('--source', type=str, required=True, help='本地源码目录或代码评审（CR）链接')
    fuse.add_argument('--cr-repo', action='append', default=[], metavar='REPO[@BRANCH]',
                      help='CR 自动解析源码的显式补充/覆盖仓库，可重复')
    fuse.add_argument('--include-web', action='store_true', help='同时校验 JS/TS/JSX/TSX')
    fuse.add_argument('--code-graph', type=Path)
    multi = commands.add_parser('fuse-multi', help='统一融合一个或多个源码目录和 Markdown/卡片需求')
    multi.add_argument('--repo', nargs=2, action='append', required=True, metavar=('NAME', 'ROOT'),
                       help='仓库别名与本地源码目录或代码评审（CR）链接，可重复')
    multi.add_argument('--cr-repo', action='append', default=[], metavar='REPO[@BRANCH]',
                       help='CR 自动解析源码的显式补充/覆盖仓库，可重复')
    multi.add_argument('--reuse', nargs=2, action='append', default=[], metavar=('NAME', 'CODE_GRAPH'))
    prd = commands.add_parser('build-prd', help='仅从 Markdown 或卡片抽取统一需求图')
    for cmd in (multi, prd):
        cmd.add_argument('--prd-dir', action='append', type=Path, default=[], metavar='DIR',
                         help='递归扫描 Markdown 目录，可重复')
        cmd.add_argument('--preview', action='store_true', help='离线预览输入，不建图或创建输出目录')
    for cmd in (fuse, multi, prd):
        cmd.add_argument('--prd', nargs='+', action='append', type=Path, required=False, default=[],
                         metavar='PATH', help='Markdown 原文，可重复' if cmd is prd else 'Markdown 后可选需求图 JSON；可重复')
        cmd.add_argument('--card', action='append', default=[], metavar='TEXT',
                         help='卡片（标题 + 链接），可重复')
        cmd.add_argument('--authorize-prd-model', action='store_true',
                         help='明确授权将未提供 JSON 的 PRD 或转换后的卡片发送至已配置的模型端点')
        output = cmd.add_mutually_exclusive_group(required=cmd is fuse)
        output.add_argument('--workspace', type=Path)
        output.add_argument('--out', type=Path)
    run = commands.add_parser('build')
    run.add_argument('--source', type=Path, required=True)
    run.add_argument('--prd', type=Path, required=True)
    run.add_argument('--workspace', type=Path)
    run.add_argument('--out', type=Path)
    for cmd in (run, fuse, multi, prd):
        cmd.add_argument('--feature-relation-model-pairs', type=int, default=-1,
                         help='全新抽取时 -1 全量分批，0 只用本地规则，正数限制总对数')
        cmd.add_argument('--feature-relation-batch-size', type=int, choices=range(1, 17), default=6)
    compare = commands.add_parser('compare-prd', help='离线比较同一批原文的重复构图结果')
    compare.add_argument('graphs', type=Path, nargs='+')
    compare.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if getattr(args, 'feature_relation_model_pairs', 0) < -1:
        parser.error('功能对预算不得小于 -1')
    if args.action == 'build-prd' and any(len(item) != 1 for item in args.prd):
        parser.error('build-prd 每组 --prd 只接受一份 Markdown 原文')
    if args.action in ('fuse-repo', 'fuse-multi') and any(len(item) not in (1, 2) for item in args.prd):
        parser.error('每组 --prd 需要一个 Markdown 和可选的一个 JSON')
    if args.action == 'fuse-repo' and not args.prd and not args.card:
        parser.error('请提供 --prd 或 --card')
    if args.action in ('fuse-multi', 'build-prd'):
        if not args.prd and not args.prd_dir and not args.card:
            parser.error('请提供 --prd、--prd-dir 或 --card')
        if args.preview:
            return preview_inputs(args)
        if args.out is None and args.workspace is None:
            parser.error('建图须指定 --out 或 --workspace')
    if args.action == 'install':
        return install()
    if args.action == 'build-repo':
        return build_repo(args, repo_runtime())
    if args.action == 'fuse-repo':
        return fuse_repo(args, repo_runtime())
    if args.action == 'fuse-multi':
        return fuse_multi(args, repo_runtime())
    if args.action == 'build-prd':
        return fuse_multi(args, repo_runtime(), prd_only=True)
    if args.action == 'compare-prd':
        repo_runtime()
        from buggraph.stability import compare_graphs
        compare_graphs(args.graphs, args.out)
        return 0
    if args.action == 'doctor' and args.repo:
        print(json.dumps(repo_runtime() | {'network_checked': False}, ensure_ascii=False))
        return 0
    doctor()
    if args.action == 'build':
        return build(args)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ImportError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(f'操作未完成（{type(exc).__name__}），请核对安装、目录权限及本次清单。')
