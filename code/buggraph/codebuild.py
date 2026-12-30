"""Static repository exporters shared by CLI and Web. Never substitute an engine."""
from collections import Counter
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Timer

from .config import read_json, write
from .graph import CALLABLE, Graph, JS_SUFFIXES

ENGINES = ('cgr', 'tree-sitter')
SUFFIXES = ('.java', '.py', '.go', *sorted(JS_SUFFIXES))
DEFAULT_CGR_MAX_BYTES = 80 * 1024**2
CGR_EXCLUDES = ('.yarn/**',)


def find_cgr():
    """Locate the CGR executable beside Python or on the command path."""
    local = Path(sys.executable).with_name('cgr')
    return str(local) if local.is_file() and os.access(local, os.X_OK) else shutil.which('cgr')


def available_engines(cgr):
    """List graph engines supported by the installed tools."""
    engines = ['cgr'] if cgr else []
    try:
        from .tree_builder import Builder
    except (ImportError, OSError):
        return engines
    engines.append('tree-sitter')
    return engines


def _cgr(root, work, executable, timeout, max_bytes, *, progress=None, log_path=None):
    if not executable:
        raise ValueError('未找到 cgr，请安装 CGR 或将其加入 PATH')
    dest = work / 'export.json'
    env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL', 'SYSTEMROOT') if k in os.environ}
    env.update(CGR_HOME=str(work / 'store'), PYTHONSAFEPATH='1', PYTHONUTF8='1', NO_COLOR='1')
    options = dict(cwd=work, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        info = subprocess.run([executable, '--version'], **options, timeout=30,
                              stdout=subprocess.PIPE, text=True)
        if info.returncode or not info.stdout.strip():
            raise ValueError('cgr --version 执行失败，请检查 CGR 环境')
        command = [executable, 'start', '--repo-path', str(root), '--update-graph',
                   '--no-embeddings', '--no-instructions']
        for pattern in CGR_EXCLUDES:
            command.extend(['--exclude', pattern])
        command.extend(['--output', str(dest)])

        timed_out = Event()
        log = log_path.open('w', encoding='utf-8') if log_path else None
        try:
            with subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding='utf-8', errors='replace', bufsize=1) as process:
                def terminate():
                    timed_out.set()
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass

                timer = Timer(timeout, terminate)
                timer.daemon = True
                timer.start()
                try:
                    for line in process.stdout:
                        if log:
                            log.write(line)
                            log.flush()
                        if progress:
                            progress(line.rstrip())
                    returncode = process.wait()
                finally:
                    timer.cancel()
        finally:
            if log:
                log.close()
    except subprocess.TimeoutExpired as exc:
        raise ValueError('CGR 版本探测超时，请检查 CGR 环境') from exc
    if timed_out.is_set():
        suffix = f'，详细日志：{log_path}' if log_path else ''
        raise ValueError(f'CGR 构图超过 {timeout} 秒超时{suffix}')
    if returncode or not dest.is_file():
        suffix = f'，详细日志：{log_path}' if log_path else ''
        raise ValueError(f'CGR 静态导出失败（退出码 {returncode}），请检查 CGR 日志{suffix}')
    if dest.stat().st_size > max_bytes:
        raise ValueError(f'CGR 单库导出超过 {max_bytes // 1024**2} MiB，请缩小仓库范围')
    raw = read_json(dest)
    raw.setdefault('metadata', {}).update(parser='cgr', versions={'cgr': info.stdout.splitlines()[0]})
    return raw


def build(root, engine, work, *, cgr=None, timeout=240, cgr_max_bytes=DEFAULT_CGR_MAX_BYTES,
          progress=None, cgr_log=None):
    """Build a source graph with the selected engine.

    Args:
        root: Source repository root.
        engine: Name of the graph-building engine.
        work: Directory for intermediate graph artifacts.
        cgr: Optional path to the CGR executable.
        timeout: Time limit for the CGR build.
        cgr_max_bytes: Maximum size of the CGR graph output.
        progress: Optional build progress callback.
        cgr_log: Optional callback for CGR output.
    """
    root = root.resolve(strict=True)
    if not root.is_dir() or work.resolve().is_relative_to(root):
        raise ValueError('需要独立的源码目录和构图工作目录')
    if engine == 'hybrid':
        from .hybrid import build_hybrid
        return build_hybrid(root, work, cgr=cgr, timeout=timeout, cgr_max_bytes=cgr_max_bytes,
                            progress=progress, cgr_log=cgr_log)
    if engine == 'tree-sitter':
        try:
            from .tree_builder import Builder
        except ImportError as exc:
            raise ValueError("Tree-sitter 依赖不完整，请安装 .[tree]") from exc
        raw = Builder(root).scan()
    elif engine == 'cgr':
        with TemporaryDirectory(dir=work, prefix='cgr-') as tmp:
            raw = _cgr(root, Path(tmp), cgr or find_cgr(), timeout, cgr_max_bytes,
                       progress=progress, log_path=cgr_log)
    else:
        raise ValueError('未知代码构图方式')

    # Apply the same source checks to both exports. Invalid names/spans stay
    # visible as symbols but cannot become implementation evidence.
    projection = Graph({'nodes': []}, root, suffixes=SUFFIXES)
    files, rejected = {}, []
    for node in raw['nodes']:
        if CALLABLE.isdisjoint(node['labels']):
            continue
        i = node.get('node_id', node.get('id'))
        props = node['properties']
        try:
            projection._index_method(i, props, files)
        except ValueError as exc:
            rejected.append((i, str(exc)))
            props.update(original_labels=node['labels'], evidence_index_exclusion=str(exc))
            node['labels'] = ['UnverifiedSymbol']
    if not projection.methods:
        raise ValueError(f'{engine} 没有可核对的函数或方法，请检查仓库和语言解析依赖')
    raw['metadata'].update(indexed=len(projection.methods), exclusions=rejected,
                           labels=dict(Counter(n['labels'][0] for n in raw['nodes'])),
                           relations=dict(Counter(e['type'] for e in raw['relationships'])))
    return raw


def export(root, engine, out, *, cgr=None):
    """Build and export a source graph as JSON.

    Args:
        root: Source repository root.
        engine: Name of the graph-building engine.
        out: Destination file for the graph.
        cgr: Optional path to the CGR executable.
    """
    root, out = root.resolve(strict=True), out.absolute()
    if out.resolve().is_relative_to(root) or out.exists() or out.suffix != '.json':
        raise ValueError('请指定源码目录外尚不存在的 JSON 输出文件')
    out.parent.mkdir(parents=True, exist_ok=True)
    raw = build(root, engine, out.parent, timeout=1200, cgr=cgr)
    Graph(raw, root, suffixes=SUFFIXES, exclude=False)
    write(out, raw)
    return out
