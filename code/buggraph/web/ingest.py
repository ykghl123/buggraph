"""Turn explicit uploads into the two inputs accepted by BugSeed."""
import io
from pathlib import Path, PurePosixPath
import stat
from zipfile import BadZipFile, ZipFile

from ..config import write
from ..codebuild import SUFFIXES, available_engines, build, find_cgr
from ..evidence import ARTIFACT_SUFFIXES

MB = 1024 * 1024
SKIP = {'__MACOSX', '__pycache__', 'node_modules', 'target', 'build', 'dist', 'venv'}
SOURCES = set(SUFFIXES)


class InputError(ValueError):
    """A message safe to show to the local user."""


def source_files(name, data):
    """Yield allowed source and supporting files from an upload.

    Args:
        name: Uploaded filename, including its extension.
        data: Uploaded source or ZIP bytes.
    """
    if not name.lower().endswith('.zip'):
        if Path(name).suffix not in SOURCES or '/' in name or '\\' in name:
            raise InputError('请上传 ZIP 代码库或单个 Java / Python / Go / JS / TS 源码文件。')
        yield name, data
        return
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            if len(archive.filelist) > 12000:
                raise InputError('压缩包条目过多，请只打包业务源码。')
            total = count = 0
            for info in archive.infolist():
                path = PurePosixPath(info.filename)
                if (path.is_absolute() or '..' in path.parts or '\\' in info.filename
                        or ':' in info.filename or stat.S_ISLNK(info.external_attr >> 16)):
                    raise InputError('压缩包包含不支持的路径或符号链接。')
                if info.is_dir() or path.suffix not in SOURCES | ARTIFACT_SUFFIXES:
                    continue
                if any(p.startswith('.') or p in SKIP for p in path.parts):
                    continue
                total += info.file_size
                count += 1
                if count > 2000 or total > 40 * MB or info.file_size > 2 * MB:
                    raise InputError('请将源码控制在 2000 个文件、共 40 MB 以内，单文件不超过 2 MB。')
                yield path, archive.read(info)
    except (BadZipFile, RuntimeError, NotImplementedError, EOFError) as exc:
        raise InputError('无法读取 ZIP，请检查文件是否损坏、加密或使用了不支持的压缩格式。') from exc


def extract(root, name, data):
    """Write the validated upload into a new source directory.

    Args:
        root: Destination directory for the extracted files.
        name: Uploaded filename.
        data: Uploaded source or ZIP bytes.
    """
    root.mkdir()
    count = 0
    for rel, content in source_files(name, data):
        path = root / rel
        if (len(content) > 2 * MB or b'\0' in content or not path.resolve().is_relative_to(root)
                or path.name.startswith('.')):
            raise InputError('源码文件过大、不是文本或文件名无效。')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('x', encoding='utf-8') as f:
                f.write(content.decode('utf-8-sig'))
        except UnicodeError as exc:
            raise InputError('请将源码转为 UTF-8 后重试。') from exc
        except OSError as exc:
            raise InputError('源码文件名重复或路径无效。') from exc
        count += 1
    if not count:
        raise InputError('压缩包中没有可索引的源文件。')
    return count


def tools(md_graph=None, *, require_builder=True):
    """Locate local graph tools and validate the requested mode.

    Args:
        md_graph: Deprecated document graph option that must be unset.
        require_builder: Whether at least one graph engine is required.
    """
    if md_graph is not None:
        raise InputError('--md-graph 已停用；请配置模型从 PRD 建图，或使用 --graph 读取预建融合图。')
    cgr = find_cgr()
    if require_builder and not available_engines(cgr):
        raise InputError('上传建图需要安装 CGR 或 Tree-sitter。')
    return cgr, None


def code_graph(cgr, folder, engine='cgr'):
    """Build the uploaded source graph and save it in the job directory.

    Args:
        cgr: Optional CGR executable path.
        folder: Job directory containing the extracted repository.
        engine: Graph-building engine to use.
    """
    dest = folder / 'code.json'
    raw = build(folder / 'repo', engine, folder, cgr=cgr)
    write(dest, raw)
    if dest.stat().st_size > 80 * MB:
        raise InputError('图谱过大，请只上传相关业务模块。')
    return raw


def document_graph(text, *, client=None):
    """Build a bounded requirements graph from uploaded PRD text.

    Args:
        text: Markdown requirements content.
        client: Optional client for semantic extraction.
    """
    if not text.strip():
        raise InputError('PRD 不能为空。')
    from ..prd_graph import parse_document
    from ..provider import ModelOutputError, ModelTimeout, ModelUnavailable, model_failure_reason

    try:
        raw = parse_document(text, client=client, allow_partial=True)
    except ModelOutputError:
        raise
    except (ModelTimeout, ModelUnavailable) as exc:
        raise InputError(f'PRD 功能层级未生成（{model_failure_reason(exc)}），请重试或使用预建融合图。') from exc
    except ValueError as exc:
        raise InputError(f'PRD 构图失败：{exc}') from exc
    if len(raw['nodes']) > 3000:
        raise InputError('需求图过大，请保留本次迭代的 PRD 内容。')
    return raw
