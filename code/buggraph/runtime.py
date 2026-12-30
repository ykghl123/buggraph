"""Local preflight shared by doctor and build; never resolve CGR via PATH."""
import importlib.metadata as metadata
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory


class CheckError(ValueError):
    """Indicate an invalid input or an unmet local runtime requirement."""


def clean_env(home):
    """Construct the isolated environment for a graph-building subprocess."""
    return {'PATH': os.defpath, 'HOME': str(home), 'CGR_HOME': str(home / 'cgr-store'),
            'PYTHONUTF8': '1', 'PYTHONSAFEPATH': '1', 'NO_COLOR': '1'}


def check_runtime():
    """Verify the local runtime and return its executable and package versions."""
    if sys.version_info < (3, 12) or sys.prefix == sys.base_prefix:
        raise CheckError('需要独立的 Python 3.12+ 虚拟环境。')
    scripts = Path(sysconfig.get_path('scripts')).resolve()
    if not scripts.is_relative_to(Path(sys.prefix).resolve()):
        raise CheckError('无法确定当前虚拟环境的可执行文件目录。')
    cgr = scripts / ('cgr.exe' if os.name == 'nt' else 'cgr')
    if not cgr.is_file() or cgr.is_symlink() or not os.access(cgr, os.X_OK):
        raise CheckError(f'当前虚拟环境缺少可执行的 CGR：{cgr}（不会查找 PATH）。')

    try:
        dist = metadata.distribution('buggraph')
        provenance = json.loads(dist.read_text('direct_url.json') or '{}')
        digest = provenance.get('archive_info', {}).get('hashes', {}).get('sha256')
        # The wheel cannot contain its own SHA-256. The installer pins it in the venv.
        receipt = Path(sys.prefix) / 'buggraph.sha256'
        spec = importlib.util.find_spec('buggraph')
        package = Path(str(dist.locate_file('buggraph'))).resolve()
        if (not digest or len(digest) != 64 or not receipt.is_file() or receipt.is_symlink()
                or digest != receipt.read_text(encoding='ascii').strip() or not spec or not spec.origin
                or Path(spec.origin).resolve().parent != package
                or not package.is_relative_to(Path(sys.prefix).resolve())):
            raise CheckError('当前 BugGraph 不来自已验收的固定 wheel；请核对完整 SHA-256。')
        from buggraph import linking
        if not callable(getattr(linking, 'join_local', None)):
            raise CheckError('已安装的 BugGraph 缺少本地融合入口。')
        from buggraph.tree_builder import LANGUAGES, PARSER_PACKAGES
        from tree_sitter import Language, Parser
        for suffix in ('.java', '.py', '.go'):
            Parser(Language(LANGUAGES[suffix]()))
        cgr_version = metadata.version('code-graph-rag')
    except (ImportError, OSError, TypeError, KeyError) as exc:
        raise CheckError('BugGraph、Tree-sitter 或 CGR 依赖不完整。') from exc

    try:
        with TemporaryDirectory(prefix='buggraph-doctor-') as tmp:
            probe = subprocess.run([str(cgr), '--version'], cwd=tmp, env=clean_env(Path(tmp)),
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                                   encoding='utf-8', errors='replace', check=True)
        reported = probe.stdout.splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError, IndexError) as exc:
        raise CheckError(f'当前虚拟环境的 CGR 无法执行版本检查：{cgr}') from exc
    if reported != f'code-graph-rag version {cgr_version}':
        raise CheckError('CGR 启动器与当前环境安装的 CGR 版本不一致。')

    return {'python': sys.version.split()[0], 'executable': sys.executable,
            'buggraph': {'version': dist.version, 'wheel_sha256': digest},
            # Legacy manifest readers use this key for the graph engine's provenance.
            'bugseed': {'version': dist.version, 'wheel_sha256': digest},
            'engine_versions': {name: metadata.version(name) for name in PARSER_PACKAGES}
                               | {'cgr': reported}, 'cgr': str(cgr)}


def model_config(path):
    """Resolve and validate the model configuration and return its selected model."""
    from buggraph.provider import configured_model

    if path is None:
        base = os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config'
        path = Path(base) / 'buggraph' / 'lm.local.toml'
    path = path.expanduser().absolute()
    try:
        name = configured_model(path)
    except ValueError as exc:
        raise CheckError(f'模型配置无效：{path}：{exc}') from exc
    try:
        metadata.distribution('llama-index-llms-openai-like')
    except metadata.PackageNotFoundError as exc:
        raise CheckError('缺少模型客户端依赖。') from exc
    return path, name
