"""Loopback-only, single-user workspace. Jobs and results live in memory."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
from time import monotonic
from uuid import uuid4

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

from .. import tasklog
from ..config import Seed, read_json
from ..execution import load_specs, run_suite
from ..provider import ModelOutputError, ModelTimeout, configured_model
from .ingest import InputError, MB, tools
from .cards import read_card
from .questions import answer
from .workflow import analyze, graph_view

STATIC = Path(__file__).parent / 'static'
DEFAULT_MODEL_CONFIG = Path('model.local.toml')
DEFAULT_LLM_CONFIG = Path('llm.local.toml')
BUNDLED_PROJECT = Path(__file__).resolve().parents[3] / 'data' / 'project'


@dataclass
class Job:
    """Track progress and the outcome of a web analysis job."""
    stage: str = 'queued'
    result: dict | None = None
    error: str = ''
    finished: float = 0
    stage_started: float | None = None

    def progress(self, stage):
        """Complete the previous stage and begin tracking the next stage."""
        now = monotonic()
        self.end_stage(now, 'done')
        self.stage = stage
        self.stage_started = now
        tasklog.info('阶段开始 stage=%s', stage)

    def end_stage(self, ended, status):
        """Log the current stage outcome and clear its start time."""
        if self.stage_started is not None:
            tasklog.info('阶段结束 stage=%s status=%s elapsed=%.3fs', self.stage, status, ended - self.stage_started)
            self.stage_started = None


def error(text, status=400):
    """Return a JSON error response with the given HTTP status."""
    return JSONResponse({'error': text}, status_code=status)


async def uploads(request, engines):
    """Validate uploaded source, requirements, and seed inputs.

    Args:
        request: Request containing a multipart upload.
        engines: Available graph engines, with the default listed first.
    """
    async with request.form(max_files=1, max_fields=4, max_part_size=MB) as form:
        engine = form.get('engine', engines[0])
        if engine not in engines:
            raise InputError('所选代码构图引擎不可用。')
        code = form.get('code')
        if not isinstance(code, UploadFile) or not code.filename:
            raise InputError('请选择一个源码文件或 ZIP。')
        prd, seed = form.get('prd'), form.get('seed')
        if not isinstance(prd, str) or not prd.strip() or not isinstance(seed, str):
            raise InputError('请补全 PRD 和 Bug 信息。')
        if len(seed) > 64000 or len(prd.encode()) > MB or (code.size or 0) > 20 * MB:
            raise InputError('代码包上限 20 MB，PRD 1 MB，Bug 64000 个字符。')
        return dict(name=code.filename, code=await code.read(), prd=prd, engine=engine,
                    seed=Seed.model_validate_json(seed).model_dump(), online=form.get('online') == 'true')


def create_app(graph_tools, model=None, *, graph_path=None, source_root=None, engines=None,
               upload_available=True,
               allowed_hosts=('127.0.0.1', 'localhost')):
    """Create the web application for graph and regression analysis.

    Args:
        graph_tools: Tools available to build graphs from uploaded sources.
        model: Optional model selection and configuration.
        graph_path: Optional prebuilt graph file.
        source_root: Source directory for the prebuilt graph.
        engines: Optional list of enabled graph engines.
        upload_available: Whether the application accepts source uploads.
        allowed_hosts: Hostnames accepted by the application.
    """
    from ..codebuild import available_engines
    if not upload_available:
        engines = ()
    elif engines is None:
        engines = available_engines(graph_tools[0])
    jobs = {}
    workers = set()
    graph_path = graph_path.expanduser().resolve(strict=True) if graph_path else None
    source_root = source_root.expanduser().resolve(strict=True) if source_root else None
    if bool(graph_path) != bool(source_root):
        raise InputError('--graph 和 --source-root 必须同时提供。')
    if graph_path and (not graph_path.is_file() or not source_root.is_dir()
                       or graph_path.suffix.lower() != '.json'):
        raise InputError('预建图谱或源码目录无效。')
    preset = {'name': '示例项目 · Demo' if graph_path == BUNDLED_PROJECT / 'graphs' / 'fused.json'
              else f'{graph_path.parent.parent.name} · {graph_path.name}'} if graph_path else None
    preset_view = None

    def prune():
        for key, job in list(jobs.items()):
            if job.finished and monotonic() - job.finished > 3600:
                del jobs[key]

    @asynccontextmanager
    async def lifespan(app):
        async def expire():
            while True:
                await asyncio.sleep(45)
                prune()
        task = asyncio.create_task(expire())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, *workers, return_exceptions=True)
            jobs.clear()

    async def work(job, data):
        started = monotonic()
        failure = 'cancelled'
        tasklog.info('任务开始 mode=%s', 'online' if data['online'] else 'local')
        try:
            if data.get('graph_path'):
                job.progress('card')
                data['seed'] = (await asyncio.to_thread(read_card, data.pop('card'))).model_dump()
            job.result = await asyncio.to_thread(analyze, data, graph_tools,
                                                 model if data['online'] else None, job.progress)
        except (InputError, ModelOutputError, ModelTimeout) as exc:
            failure = ('model_timeout' if isinstance(exc, ModelTimeout) else
                       'model_output' if isinstance(exc, ModelOutputError) else 'invalid_input')
            job.error = str(exc)
        except (ValueError, RuntimeError, OSError, KeyError) as exc:
            failure = 'workflow_error'
            if job.stage == 'graph':
                job.error = '无法复用预建图谱。请检查融合图是否完整、是否包含有效跨图边，以及源码是否为建图时的版本。'
            elif job.stage == 'merge':
                job.error = '图与源码不匹配或没有可分析的方法。请检查代码是否完整，是否只有构造器或简单读写方法。'
            elif data['online'] and job.stage in ('prd_semantics', 'graph_alignment', 'locate', 'profile', 'review'):
                label = {'prd_semantics': 'PRD 语义建图', 'graph_alignment': '双图语义对齐'}.get(job.stage, '缺陷分析')
                job.error = f'{label}的模型请求或证据校验失败，请检查服务配置、缩小输入，或使用预建融合图。'
            else:
                job.error = f'处理失败（{type(exc).__name__}）。请检查输入格式和本地建图工具。'
        except Exception as exc:
            failure = 'unexpected_error'
            job.error = f'分析异常（{type(exc).__name__}），未生成完整报告。'
        else:
            failure = None
        finally:
            job.finished = monotonic()
            elapsed = job.finished - started
            job.end_stage(job.finished, 'failed' if failure else 'done')
            if failure:
                # Never put exception text or tracebacks (which can embed input) in task logs.
                tasklog.warning('任务结束 status=failed stage=%s reason=%s elapsed=%.3fs', job.stage, failure, elapsed)
            else:
                job.stage = 'done'
                tasklog.info('任务结束 status=%s elapsed=%.3fs', 'partial' if job.result['partial'] else 'done', elapsed)

    async def submit(request):
        prune()
        if workers:
            return error('本机正在分析另一个任务，请稍后重试。', 409)
        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() == 'application/json':
            if not graph_path:
                raise InputError('工作台还未配置预建图谱。')
            body = await request.json()
            if not isinstance(body, dict) or body.keys() - {'card', 'online'}:
                raise InputError('预建图谱任务只接受卡片和模型开关。')
            card = body.get('card')
            if not isinstance(card, str) or not card.strip() or len(card) > 64000:
                raise InputError('请提供卡片链接或卡片正文。')
            data = dict(card=card, graph_path=graph_path,
                        source_root=source_root, online=body.get('online') is True)
        else:
            if not engines:
                raise InputError('未找到代码构图引擎，请使用预建图谱。')
            data = await uploads(request, engines)
            if not data['online'] or not model:
                raise InputError('上传 PRD 构图需要启用并配置 LLM；无模型时请使用预建融合图。')
        if data['online'] and not model:
            return error('启动服务时未提供模型配置。')
        if workers:
            return error('本机正在分析另一个任务，请稍后重试。', 409)
        if len(jobs) >= 4:
            del jobs[next(iter(jobs))]
        key = uuid4().hex
        jobs[key] = job = Job()
        # Both the new task and its asyncio.to_thread worker inherit this context.
        with tasklog.scope(key):
            task = asyncio.create_task(work(job, data))
        workers.add(task)
        task.add_done_callback(workers.discard)
        return JSONResponse({'id': key}, status_code=202)

    async def session(request):
        prune()
        job = jobs.get(request.path_params['key'])
        if not job:
            return error('任务已过期或不存在，请重新分析。', 404)
        result = job.result
        if request.method == 'GET':
            summary = None if not result else {k: v for k, v in result.items() if k not in ('graph', 'report', 'specs')}
            if summary is not None:
                summary['specCount'] = len(result['specs']['specs'])
            return JSONResponse(dict(stage=job.stage, error=job.error, result=summary))
        if not result:
            return error('请先完成分析。', 409)
        body = await request.json()
        if not isinstance(body, dict):
            return error('需要 JSON 对象。')
        action = request.path_params['action']
        if action == 'graph':
            return JSONResponse(result['graph'])
        if action == 'report':
            return PlainTextResponse(result['report'])
        if action == 'specs':
            return JSONResponse(result['specs'])
        if action == 'compare':
            try:
                return JSONResponse(run_suite(load_specs(result['specs']), observations=body))
            except ValueError:
                return error('实测文件必须是以本次每一个 spec_id 为键的 JSON 对象。')
        if action != 'ask':
            return error('不存在的操作。', 404)
        question, selected = body.get('question'), body.get('selected')
        if (not isinstance(question, str) or not question.strip() or len(question) > 1200
                or (selected is not None and type(selected) is not int)):
            return error('请输入 1 至 1200 个字符的问题或选择节点。')
        try:
            # A local-only job can never opt into a model via a follow-up. An
            # online job can turn off further requests without discarding its report.
            chat_model = model if result['online'] and body.get('online') is True else None
            return JSONResponse(await asyncio.to_thread(answer, result, question, selected, chat_model))
        except ModelTimeout as exc:
            return error(str(exc), 504)
        except ModelOutputError as exc:
            return error(str(exc), 502)
        except (ValueError, OSError, RuntimeError):
            return error('问答请求失败。请检查模型服务，或使用快捷提问查看本地结果。', 502)

    async def preset_graph(request):
        nonlocal preset_view
        if not graph_path:
            return error('工作台还未配置预建图谱。', 404)
        if preset_view is None:
            try:
                raw = await asyncio.to_thread(read_json, graph_path)
                preset_view = graph_view(raw, {'anchors': []}, [], prebuilt=True)
            except (OSError, ValueError, KeyError, TypeError):
                return error('无法读取预建图谱，请检查融合图文件。', 500)
        return JSONResponse(preset_view)

    async def assets(request):
        name = request.path_params.get('name', 'index.html')
        if name == 'config':
            data = {'model': model[0] if model else None, 'engines': list(engines)}
            if preset:
                data.update(prebuiltGraph=preset, uploadAvailable=bool(engines and model))
            return JSONResponse(data)
        if name not in {'index.html', 'app.js', 'graph.js', 'style.css'}:
            return error('页面不存在。', 404)
        return FileResponse(STATIC / name)

    async def local(request, call_next):
        host = request.headers.get('host', '')
        if host.split(':')[0] not in allowed_hosts:
            return error('仅允许本机访问。', 403)
        if request.method == 'POST':
            if (request.headers.get('origin', f'http://{host}') != f'http://{host}'
                    or request.headers.get('x-bugseed') != 'local'):
                return error('请从本机工作台发起操作。', 403)
            limit = 22 * MB if request.url.path == '/api/jobs' else MB
            length = request.headers.get('content-length', '')
            if (not length.isdecimal() or len(length) > 9 or int(length) > limit
                    or 'transfer-encoding' in request.headers):
                return error('请求过大或缺少文件长度。', 413)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Content-Security-Policy'] = "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    async def invalid(request, exc):
        return error(str(exc))

    async def invalid_seed(request, exc):
        return error('Bug 格式不正确。请检查编号、标题、预期、实际结果和可选字段。')

    async def invalid_json(request, exc):
        return error('JSON 格式无效。')

    return Starlette(lifespan=lifespan, middleware=[Middleware(BaseHTTPMiddleware, dispatch=local)],
                     exception_handlers={InputError: invalid, ValidationError: invalid_seed,
                                         json.JSONDecodeError: invalid_json}, routes=[
        Route('/api/jobs', submit, methods=['POST']), Route('/api/graph/preset', preset_graph),
        Route('/api/jobs/{key}', session),
        Route('/api/jobs/{key}/{action}', session, methods=['POST']),
        Route('/', assets), Route('/{name}', assets)])


def resolve_model(config=None, *, local_only=False):
    """Resolve the model for web analysis when model use is enabled.

    Args:
        config: Optional model configuration path.
        local_only: Whether to disable model access.
    """
    if local_only:
        return None
    if config is None:
        # Prefer the repository's existing llm.local.toml name, while keeping
        # model.local.toml as the documented/default-compatible alternative.
        config = next((path for path in (DEFAULT_LLM_CONFIG, DEFAULT_MODEL_CONFIG)
                       if path.is_file()), None)
        if config is None:
            return None
    path = config.expanduser().resolve()
    return configured_model(path), path


def serve(host, port, md_graph, config, *, local_only=False, graph=None, source_root=None):
    """Configure and start the web analysis server.

    Args:
        host: Address to bind the server to.
        port: Port to listen on.
        md_graph: Legacy document graph option passed to tool setup.
        config: Optional model configuration path.
        local_only: Whether to disable model access.
        graph: Optional prebuilt graph file.
        source_root: Source directory for the prebuilt graph.
    """
    import uvicorn
    if graph is None and source_root is not None:
        raise InputError('--source-root 须与 --graph 一起指定。')
    bundled_graph = BUNDLED_PROJECT / 'graphs' / 'fused.json'
    if graph is None and bundled_graph.is_file() and (BUNDLED_PROJECT / 'code').is_dir():
        graph = bundled_graph
    if graph is not None:
        graph = graph.expanduser().resolve(strict=True)
        if graph.is_dir():
            graph = graph / 'fused.json'
        if source_root is None:
            conventional = graph.parent.parent / 'code'
            if not conventional.is_dir():
                raise InputError('预建图旁没有 code 源码目录，请通过 --source-root 指定源码根目录。')
            source_root = conventional
    graph_tools = tools(md_graph, require_builder=graph is None)
    model = resolve_model(config, local_only=local_only)
    logs = deepcopy(uvicorn.config.LOGGING_CONFIG)
    logs['formatters']['task'] = {'format': '%(asctime)s %(levelname)s %(message)s', 'datefmt': '%H:%M:%S'}
    logs['handlers']['task'] = {'class': 'logging.StreamHandler', 'formatter': 'task', 'stream': 'ext://sys.stderr'}
    logs['loggers'][tasklog.LOGGER_NAME] = {'handlers': ['task'], 'level': 'INFO', 'propagate': False}
    # Accept requests whose Host header matches the bind address (or loopback),
    # so a LAN-bound instance answers to its own IP while blocking others.
    allowed_hosts = ('127.0.0.1', 'localhost', host)
    uvicorn.run(create_app(graph_tools, model, graph_path=graph, source_root=source_root,
                           allowed_hosts=allowed_hosts),
                host=host, port=port,
                access_log=False, proxy_headers=False, log_config=logs)
