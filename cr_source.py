"""Resolve a code review link into a temporary full source tree snapshot.

Only standard library modules are used so the module can run inside the
dedicated isolated environment without changing the pinned wheels.
"""
from __future__ import annotations

import atexit
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
from tempfile import mkdtemp
from urllib.parse import urlsplit

MAX_REFERENCE_CHARS = 4096
MAX_CLI_OUTPUT_BYTES = 2 * 1024 * 1024
CLI_TIMEOUT = 45
GIT_TIMEOUT = 300
REVIEW_BASE_URL = 'https://reviews.example.com'
REVIEW_CLI = 'review-cli'
GIT_SSH_HOST = 'git.example.com'
REPO_PATH = re.compile(r'^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$')
REF_PATH = re.compile(r'^refs/changes/(?P<last2>[0-9]{2})/(?P<review>[1-9][0-9]*)/'
                      r'(?P<patchset>[1-9][0-9]*)$')
COMMIT_ID = re.compile(r'^[0-9a-fA-F]{40}$')
SOURCE_SUFFIXES = {'.java', '.py', '.go', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx'}
SKIP_DIRS = {'.git', '.venv', 'venv', '.yarn', 'node_modules', '__pycache__', 'target', 'dist',
             '.next', '.nuxt', '.cache', 'coverage'}
URL_TOKEN = re.compile(r'https?://[^\s<>"\']+')
URL_TRAILING = '.,;:!?，。；：！？、）)]】'


def _base() -> str:
    """Return the configured review base URL without a trailing slash."""
    return os.environ.get('BUGGRAPH_REVIEW_BASE_URL', REVIEW_BASE_URL).rstrip('/')


def _base_parts():
    base = _base()
    parts = urlsplit(base)
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or parts.port is not None):
        raise ValueError('BUGGRAPH_REVIEW_BASE_URL 必须是不含凭证的 HTTPS 基址')
    return parts


def _review_url(repo: str, review: str) -> str:
    _base_parts()
    return f'{_base()}/repos/{repo}/reviews/{review}'


def _cr_path():
    prefix = _base_parts().path.rstrip('/')
    return re.compile(
        rf'^{re.escape(prefix)}/repos/'
        r'(?P<repo>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)'
        r'/reviews/(?P<review>[1-9][0-9]{0,9})(?:/.*)?$')


def _git_host() -> str:
    return os.environ.get('BUGGRAPH_GIT_SSH_HOST', GIT_SSH_HOST)


def _ssh_pattern():
    return re.compile(
        rf'^ssh://(?P<user>[A-Za-z0-9_.-]+)@{re.escape(_git_host())}:(?P<port>[0-9]{{2,5}})/'
        r'(?P<repo>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)$')


def is_reference(value: object) -> bool:
    """Return whether the value looks like a code review link."""
    if not isinstance(value, str):
        return False
    try:
        base = _base_parts()
        pattern = _cr_path()
    except ValueError:
        return False
    for match in URL_TOKEN.finditer(value):
        raw = match.group(0).rstrip(URL_TRAILING)
        try:
            parts = urlsplit(raw)
        except ValueError:
            continue
        if parts.hostname == base.hostname and pattern.fullmatch(parts.path):
            return True
    return False


def parse_reference(text: str) -> tuple[str, str, str]:
    """Parse one code review link and return (repo, review, canonical_url).

    Args:
        text: A link to a review or one of its changed files.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError('CR 链接不能为空')
    if len(text) > MAX_REFERENCE_CHARS or '\x00' in text or any(
            ord(ch) < 32 and ch not in '\t\n\r' for ch in text):
        raise ValueError('CR 链接过长或包含非法控制字符')
    base = _base_parts()
    reviews = {}
    seen_review = False
    for match in URL_TOKEN.finditer(text):
        raw = match.group(0).rstrip(URL_TRAILING)
        try:
            parts = urlsplit(raw)
            port = parts.port
        except ValueError:
            continue
        if parts.hostname != base.hostname:
            continue
        seen_review = True
        if parts.scheme != 'https' or parts.username is not None or port is not None:
            raise ValueError('CR 链接必须是不含凭证的 HTTPS 链接')
        found = _cr_path().fullmatch(parts.path)
        if not found:
            raise ValueError('CR 链接格式无效，需形如 '
                             f'{_base()}/repos/{{project}}/reviews/{{review}}')
        repo, review = found.group('repo'), found.group('review')
        if any(part in ('', '.', '..') for part in repo.split('/')) or not REPO_PATH.fullmatch(repo):
            raise ValueError('CR 链接中的项目路径无效')
        reviews[(repo, review)] = _review_url(repo, review)
    if not reviews and not seen_review:
        raise ValueError('需要 CR 链接，格式为 '
                         f'{_base()}/repos/{{project}}/reviews/{{review}}')
    if len(reviews) != 1:
        raise ValueError('每次源码输入只能提供一条 CR 链接')
    (repo, review), url = next(iter(reviews.items()))
    return repo, review, url


def _executable() -> str:
    """Locate the local review CLI binary."""
    configured = os.environ.get('BUGGRAPH_REVIEW_CLI', REVIEW_CLI)
    candidate = shutil.which(configured) or configured
    if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
        return candidate
    raise ValueError('未找到可执行的评审 CLI（review-cli），请安装并登录或通过 BUGGRAPH_REVIEW_CLI 指定路径')


def _api_data(arguments: list[str], *, runner=subprocess.run):
    command = [_executable(), 'api', *arguments, '-o', 'json']
    try:
        result = runner(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, shell=False, timeout=CLI_TIMEOUT,
                        text=True, encoding='utf-8')
    except subprocess.TimeoutExpired:
        raise ValueError(f'评审查询超时（{CLI_TIMEOUT} 秒）') from None
    except (FileNotFoundError, PermissionError):
        raise ValueError('评审 CLI 不可用，请检查安装与执行权限') from None
    except UnicodeError:
        raise ValueError('评审查询返回文本编码无效') from None
    if result.returncode:
        raise ValueError('评审查询失败，请检查评审 CLI 登录状态与仓库访问权限')
    if len(result.stdout.encode('utf-8')) > MAX_CLI_OUTPUT_BYTES:
        raise ValueError('评审系统返回内容超过 2 MiB，无法处理')
    try:
        payload = json.loads(result.stdout)
    except (ValueError, RecursionError):
        raise ValueError('评审系统未返回有效 JSON') from None
    if (not isinstance(payload, dict) or payload.get('status') != 'OK'
            or 'data' not in payload):
        raise ValueError('评审系统未返回有效结果')
    return payload['data']


def _api(arguments: list[str], *, runner=subprocess.run) -> dict:
    data = _api_data(arguments, runner=runner)
    if not isinstance(data, dict):
        raise ValueError('评审系统未返回有效结果')
    return data

def fetch_review(repo: str, review: str, *, runner=subprocess.run) -> dict:
    """Query review metadata and its fetch ref without downloading sources.

    Args:
        repo: Repository path such as ``example-org/example-project``.
        review: Numeric review id.
        runner: Subprocess runner (injectable for tests).
    """
    if not isinstance(repo, str) or not REPO_PATH.fullmatch(repo) or any(
            part in ('', '.', '..') for part in repo.split('/')):
        raise ValueError('CR 项目路径无效')
    if not isinstance(review, str) or not re.fullmatch(r'[1-9][0-9]{0,9}', review):
        raise ValueError('CR 编号无效')
    info = _api(['get_review_info', '-n', review], runner=runner)
    if info.get('project') != repo:
        raise ValueError('CR 所属项目与链接不一致')
    revision = info.get('revisionId')
    if not isinstance(revision, str) or not COMMIT_ID.fullmatch(revision):
        revision = ((info.get('revisionTip') or {}).get('revision')
                    if isinstance(info.get('revisionTip'), dict) else None)
    if not isinstance(revision, str) or not COMMIT_ID.fullmatch(revision):
        raise ValueError('CR 缺少有效的 revision 提交 ID')
    first = info.get('revisionFirst') if isinstance(info.get('revisionFirst'), dict) else {}
    commit = first.get('commitDetail') if isinstance(first.get('commitDetail'), dict) else {}
    committer = commit.get('committer') if isinstance(commit.get('committer'), dict) else {}
    parents = commit.get('parents') if isinstance(commit.get('parents'), list) else []
    base = parents[0] if parents and isinstance(parents[0], str) and COMMIT_ID.fullmatch(parents[0]) else ''

    fetch = _api(['build_fetch_command', '-n', review], runner=runner)
    if fetch.get('project') != repo:
        raise ValueError('CR 项目与获取命令不一致')
    if 'change_number' in fetch and str(fetch.get('change_number')) != review:
        raise ValueError('CR 编号与获取命令不一致')
    ref_path = fetch.get('ref_path')
    if not isinstance(ref_path, str):
        raise ValueError('CR 缺少有效的 fetch ref')
    ref = REF_PATH.fullmatch(ref_path)
    if (not ref or ref.group('review') != review
            or ref.group('last2') != f'{int(review) % 100:02d}'):
        raise ValueError('CR fetch ref 格式无效或与编号不一致')
    command = fetch.get('fetch_command')
    if not isinstance(command, str):
        raise ValueError('CR 缺少获取命令')
    try:
        tokens = shlex.split(command)
    except ValueError:
        raise ValueError('CR 获取命令格式无效') from None
    if (len(tokens) < 4 or tokens[0] != 'git' or tokens[1] != 'fetch'
            or (len(tokens) > 4 and tokens[4:] != ['&&', 'git', 'checkout', 'FETCH_HEAD'])):
        raise ValueError('CR 获取命令格式不受支持')
    ssh_url = tokens[2]
    parsed = _ssh_pattern().fullmatch(ssh_url)
    if not parsed or parsed.group('repo') != repo:
        raise ValueError('CR 获取地址无效或与项目不一致')
    if tokens[3] != ref_path:
        raise ValueError('CR 获取命令与 ref 不一致')

    return {
        'provider': 'cr',
        'url': _review_url(repo, review),
        'project': repo,
        'review': review,
        'revision': revision,
        'base_commit': base,
        'branch': str(info.get('branch') or ''),
        'status': str(info.get('status') or info.get('changeStatus') or ''),
        'subject': str(info.get('subject') or ''),
        'created': str(info.get('created') or first.get('createdOn') or ''),
        'updated': str(info.get('updated') or ''),
        'commit_time': str(committer.get('time') or ''),
        'change_id': str(info.get('changeId') or ''),
        'ssh_url': ssh_url,
        'ref_path': ref_path,
    }


def _diff_files(repo: str, revision: str, base: str, *, runner=subprocess.run) -> dict:
    """Return changed paths of a review between base and revision."""
    if not base or not COMMIT_ID.fullmatch(base):
        return {}
    try:
        data = _api(['get_diff_file', '--repo', repo, '--commit', revision, '--base', base],
                    runner=runner)
    except ValueError:
        return {}
    return {path: info for path, info in data.items() if isinstance(path, str)}


def _branches(repo: str, *, runner=subprocess.run) -> list[str]:
    """Return branch names of a repository, validating access."""
    data = _api_data(['get_repo_branch', '--repo', repo], runner=runner)
    if not isinstance(data, list):
        raise ValueError('评审系统未返回有效分支列表')
    branches = []
    for row in data:
        if isinstance(row, dict) and isinstance(row.get('name'), str) and row['name']:
            branches.append(row['name'])
    if not branches:
        raise ValueError('评审仓库没有可用分支')
    return branches


def _accessible_repos(*, runner=subprocess.run) -> list[str]:
    """Return repository full names accessible to the current user."""
    try:
        data = _api_data(['get_person_repo'], runner=runner)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [row['fullName'] for row in data
            if isinstance(row, dict) and isinstance(row.get('fullName'), str) and row['fullName']]


def _products(changed: dict) -> list[str]:
    products = []
    for path in changed:
        match = re.match(r'^src/([^/]+)/[^/]+\.json$', path)
        if match and match.group(1) not in products:
            products.append(match.group(1))
    return products


def _is_version_repo(project: str, changed: dict) -> bool:
    name = project.rsplit('/', 1)[-1]
    return name.endswith('-versions') and bool(_products(changed))


def _ticket(subject: str) -> str:
    match = re.match(r'^\s*([A-Za-z][A-Za-z0-9_-]*-\d+)\b', subject or '')
    return match.group(1) if match else ''


def _choose_branch(branches: list[str], ticket: str) -> str:
    if ticket and ticket in branches:
        return ticket
    for name in ('master', 'main'):
        if name in branches:
            return name
    if branches:
        return branches[0]
    raise ValueError('候选仓库没有可用分支')


def _ssh_for_repo(template_ssh: str, target_repo: str) -> str:
    parsed = _ssh_pattern().fullmatch(template_ssh or '')
    if not parsed or not REPO_PATH.fullmatch(target_repo):
        raise ValueError('无法构造目标仓库 SSH 地址')
    return f'ssh://{parsed.group("user")}@{_git_host()}:{parsed.group("port")}/{target_repo}'


def _parse_extra_repos(extra_repos) -> list[tuple[str, str]]:
    result = []
    for item in extra_repos or ():
        if not isinstance(item, str) or not item.strip():
            raise ValueError('--cr-repo 需要 REPO 或 REPO@BRANCH')
        repo, sep, branch = item.strip().partition('@')
        if any(part in ('', '.', '..') for part in repo.split('/')) or not REPO_PATH.fullmatch(repo):
            raise ValueError(f'--cr-repo 仓库路径无效：{item}')
        if sep and (not branch or any(ch.isspace() for ch in branch)):
            raise ValueError(f'--cr-repo 分支无效：{item}')
        result.append((repo, branch if sep else ''))
    return result


def _branch_spec(project: str, branch: str, resolution: str) -> dict:
    return {'project': project, 'resolution': resolution, 'kind': 'branch',
            'ref': f'refs/heads/{branch}', 'branch': branch, 'expected_commit': ''}


def resolve_scope(meta: dict, *, extra_repos=(), runner=subprocess.run) -> list[dict]:
    """Resolve the source repositories that correspond to a CR.

    Normal source repositories use the CR revision tree. Version-only
    repositories (for example ``app-versions``) first map changed
    ``src/<product>/*.json`` paths to sibling ``console-<product>`` repositories,
    then scan accessible repositories in the same group, and finally fall back
    to the CR project itself. Extra explicit repositories can supplement or
    override the selected branches.
    """
    project = meta['project']
    revision = meta['revision']
    name = project.rsplit('/', 1)[-1]
    version_candidate = name.endswith('-versions')
    changed = _diff_files(project, revision, meta.get('base_commit', ''), runner=runner) if version_candidate else {}
    specs = []
    if version_candidate and _is_version_repo(project, changed):
        group = project.rsplit('/', 1)[0] if '/' in project else ''
        ticket = _ticket(meta.get('subject', ''))
        seen = set()
        for product in _products(changed):
            candidate = f'{group}/console-{product}' if group else ''
            if not candidate or candidate in seen:
                continue
            try:
                branches = _branches(candidate, runner=runner)
            except ValueError:
                continue
            specs.append(_branch_spec(candidate, _choose_branch(branches, ticket), 'product_map'))
            seen.add(candidate)
        if not specs:
            for candidate in _accessible_repos(runner=runner):
                if not group or not candidate.startswith(group + '/') or candidate == project:
                    continue
                if candidate.rsplit('/', 1)[-1].endswith('-versions') or candidate in seen:
                    continue
                try:
                    branches = _branches(candidate, runner=runner)
                except ValueError:
                    continue
                specs.append(_branch_spec(candidate, _choose_branch(branches, ticket), 'group_scan'))
                seen.add(candidate)
        if not specs:
            specs.append({'project': project, 'resolution': 'cr_project', 'kind': 'change',
                          'ref': meta['ref_path'], 'branch': meta.get('branch', ''),
                          'expected_commit': revision})
    else:
        specs.append({'project': project, 'resolution': 'cr_project', 'kind': 'change',
                      'ref': meta['ref_path'], 'branch': meta.get('branch', ''),
                      'expected_commit': revision})
    ticket = _ticket(meta.get('subject', ''))
    for repo, branch in _parse_extra_repos(extra_repos):
        existing = next((item for item in specs if item['project'] == repo), None)
        if not branch:
            branch = _choose_branch(_branches(repo, runner=runner), ticket)
        if existing is not None:
            existing.update(_branch_spec(repo, branch, existing['resolution'] + '+explicit'))
        else:
            specs.append(_branch_spec(repo, branch, 'explicit'))
    return specs


def _normalize_sources(root: Path) -> list[dict]:
    """Rewrite non-UTF-8 source files inside a temporary snapshot as UTF-8.

    Only files that fail UTF-8 decoding but decode cleanly as GB18030 are
    rewritten; the original and converted hashes are returned for manifest
    provenance. Unsupported encodings fail explicitly.
    """
    converted = []
    for path in sorted(root.rglob('*')):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.is_symlink() or not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
            continue
        data = path.read_bytes()
        try:
            data.decode('utf-8')
            continue
        except UnicodeDecodeError:
            pass
        try:
            text = data.decode('gb18030')
        except UnicodeDecodeError:
            raise ValueError(f'源码文件不是 UTF-8 且无法按 GB18030 转码：{rel.as_posix()}') from None
        payload = text.encode('utf-8')
        path.write_bytes(payload)
        converted.append({
            'path': rel.as_posix(),
            'source_encoding': 'gb18030',
            'original_sha256': hashlib.sha256(data).hexdigest(),
            'converted_sha256': hashlib.sha256(payload).hexdigest(),
        })
    return converted


def _git(arguments: list[str], cwd: Path, *, runner=subprocess.run) -> str:
    env = dict(os.environ)
    env.update(GIT_SSH_COMMAND='ssh -o BatchMode=yes -o ConnectTimeout=15',
               GIT_TERMINAL_PROMPT='0')
    try:
        result = runner(['git', *arguments], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                        timeout=GIT_TIMEOUT, text=True, encoding='utf-8', errors='replace')
    except subprocess.TimeoutExpired:
        raise ValueError(f'拉取 CR 源码超过 {GIT_TIMEOUT} 秒，请稍后重试') from None
    except (FileNotFoundError, PermissionError):
        raise ValueError('git 不可用，请检查本机 Git 安装') from None
    if result.returncode:
        raise ValueError('拉取 CR 源码失败，请检查 SSH 密钥、账号权限与网络')
    return result.stdout or ''


def _checkout(root: Path, ssh_url: str, ref: str, *, runner, expected_commit: str = '') -> tuple[str, int]:
    root.mkdir(parents=True, exist_ok=True)
    _git(['init', '-q', '.'], root, runner=runner)
    _git(['remote', 'add', 'origin', ssh_url], root, runner=runner)
    _git(['fetch', '--depth', '1', '-q', 'origin', ref], root, runner=runner)
    _git(['checkout', '-q', 'FETCH_HEAD'], root, runner=runner)
    head = _git(['rev-parse', 'HEAD'], root, runner=runner).strip()
    if expected_commit and head.lower() != expected_commit.lower():
        raise ValueError('检出的源码版本与 CR revision 不一致')
    tracked = _git(['ls-files'], root, runner=runner)
    count = sum(1 for line in tracked.splitlines() if line.strip())
    if not count:
        raise ValueError('CR 对应的源码树为空')
    return head, count


def materialize(repo: str, review: str, *, runner=subprocess.run, git_runner=None,
                extra_repos=()) -> tuple[Path, dict]:
    """Fetch the full source tree(s) corresponding to a review into a snapshot.

    Args:
        repo: Repository path of the CR.
        review: Numeric review id.
        runner: Subprocess runner for review CLI queries.
        git_runner: Optional subprocess runner for git commands.
        extra_repos: Explicit ``REPO`` or ``REPO@BRANCH`` supplements.

    Returns:
        ``(snapshot_root, metadata)``; metadata records resolved ``code_sources``
        and the original review fields.
    """
    meta = fetch_review(repo, review, runner=runner)
    specs = resolve_scope(meta, extra_repos=extra_repos, runner=runner)
    git = git_runner or runner
    work = Path(mkdtemp(prefix='buggraph-cr-')).resolve()
    try:
        sources, all_transcoded = [], []
        if len(specs) == 1:
            spec = specs[0]
            root = work / spec['project'].rsplit('/', 1)[-1]
            ssh = (meta['ssh_url'] if spec['project'] == meta['project'] and spec['kind'] == 'change'
                   else _ssh_for_repo(meta['ssh_url'], spec['project']))
            head, count = _checkout(root, ssh, spec['ref'], runner=git,
                                    expected_commit=spec.get('expected_commit', ''))
            transcoded = _normalize_sources(root)
            info = {k: spec[k] for k in ('project', 'resolution', 'kind', 'ref', 'branch')}
            info.update(commit=head, files=count)
            if transcoded:
                info['transcoded'] = transcoded
                all_transcoded.extend(transcoded)
            sources.append(info)
            snapshot_root = root
        else:
            snapshot_root = work / 'sources'
            snapshot_root.mkdir()
            for spec in specs:
                root = snapshot_root / spec['project'].rsplit('/', 1)[-1]
                if root.exists():
                    raise ValueError(f'多个仓库目录重名：{spec["project"]}')
                ssh = _ssh_for_repo(meta['ssh_url'], spec['project'])
                head, count = _checkout(root, ssh, spec['ref'], runner=git,
                                        expected_commit=spec.get('expected_commit', ''))
                transcoded = _normalize_sources(root)
                info = {k: spec[k] for k in ('project', 'resolution', 'kind', 'ref', 'branch')}
                info.update(commit=head, files=count)
                if transcoded:
                    info['transcoded'] = transcoded
                    all_transcoded.extend(dict(item, project=spec['project']) for item in transcoded)
                sources.append(info)
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise
    atexit.register(shutil.rmtree, work, ignore_errors=True)
    meta = dict(meta, fetched_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                snapshot=str(snapshot_root), original_project=meta['project'],
                code_sources=sources)
    if all_transcoded:
        meta['transcoded'] = all_transcoded
    return snapshot_root, meta
