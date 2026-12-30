"""Graph export, regression analysis, and test commands."""

import argparse
import json
import sys
from pathlib import Path

from .config import Project, read_json, write
from .codebuild import ENGINES, export


def register(commands):
    build = commands.add_parser('build-code', help='从一个源码目录导出独立代码图')
    build.add_argument('--source-root', type=Path, required=True)
    build.add_argument('--engine', choices=(*ENGINES, 'hybrid'), required=True)
    build.add_argument('--cgr', type=Path, help='指定 cgr/hybrid 使用的 CGR 可执行文件')
    build.add_argument('--out', type=Path, required=True)
    compare = commands.add_parser('compare-builders', help='使用相同源码、PRD JSON 和 LLM 对齐流程对照两套引擎')
    compare.add_argument('--source-root', type=Path, required=True)
    compare.add_argument('--repo', action='append', required=True, help='仓库子目录名，可重复')
    compare.add_argument('--document', type=Path, required=True)
    compare.add_argument('--model-config', type=Path, required=True)
    compare.add_argument('--cases', type=Path, help='可选：带真实方法标注的样例 JSON')
    compare.add_argument('--out', type=Path, required=True, help='新的对照结果目录')
    web = commands.add_parser('web', help='启动本机 BugGraph 问答与双图工作台')
    web.add_argument('--host', default='127.0.0.1', help='监听地址，默认 127.0.0.1；可指定本机 IP 供局域网访问')
    web.add_argument('--port', type=int, default=8765)
    web.add_argument('--md-graph', type=Path, help=argparse.SUPPRESS)
    web.add_argument('--graph', type=Path, help='可选：复用已构建的融合 CGR 图')
    web.add_argument('--source-root', type=Path, help='--graph 中源码路径对应的源码根目录')
    models = web.add_mutually_exclusive_group()
    models.add_argument('--model-config', type=Path, help='模型配置路径，默认优先查找当前目录的 llm.local.toml，再查 model.local.toml')
    models.add_argument('--local-only', action='store_true', help='不加载模型配置，禁用在线推理')
    for name in ('check','run'):
        cmd = commands.add_parser(name)
        cmd.add_argument('--project',type=Path,required=True)
        cmd.add_argument('--mode',choices=['code_only','dual_structural','dual_semantic'])
        if name=='run':
            cmd.add_argument('--inference',choices=['none','offline','online'],default='none')
    commands.add_parser('schema')
    convert = commands.add_parser('convert',help='导出规范化规格；历史自由文本保持人工审核状态')
    convert.add_argument('--spec',type=Path,required=True)
    convert.add_argument('--out',type=Path,required=True)
    specs = commands.add_parser('test')
    specs.add_argument('--spec',type=Path,required=True)
    specs.add_argument('--actual',type=Path)
    specs.add_argument('--out',type=Path)


def dispatch(args):
    try:
        if args.command == 'build-code':
            if args.cgr and args.engine == 'tree-sitter':
                raise ValueError('--cgr 只适用于 cgr 或 hybrid')
            cgr = str(args.cgr.resolve(strict=True)) if args.cgr else None
            print(export(args.source_root, args.engine, args.out, cgr=cgr))
            return 0
        if args.command == 'compare-builders':
            from .comparison import compare_builders
            from .provider import Client, configured_model
            config = args.model_config.resolve(strict=True)
            client = Client(model=configured_model(config), config_path=config,
                            cache=args.out.resolve() / 'model-cache', offline=False)
            print(compare_builders(args.source_root, args.repo, args.document, args.out, args.cases, client=client))
            return 0
        if args.command=='web':
            from .web.server import serve
            serve(args.host, args.port, args.md_graph, args.model_config, local_only=args.local_only,
                  graph=args.graph, source_root=args.source_root)
            return 0
        if args.command=='schema':
            from .specs import TestSpec
            print(json.dumps(TestSpec.model_json_schema(),ensure_ascii=False,indent=2))
            return 0
        if args.command in ('test','convert'):
            from .execution import load_specs, run_suite
            suite = load_specs(read_json(args.spec))
            if not suite:
                raise ValueError('没有测试规格')
            if args.command=='convert':
                write(args.out,dict(version=1,specs=[s.model_dump() for s in suite]))
                return 0
            actual = read_json(args.actual) if args.actual else None
            if args.actual and not isinstance(actual,dict):
                raise ValueError('需要按 spec_id 索引的实测 JSON 对象')
            result = run_suite(suite,observations=actual)
            if args.out:
                write(args.out,result)
            print(json.dumps(result,ensure_ascii=False,indent=2))
            statuses = {r['status'] for r in result['results']}
            if 'ERROR' in statuses:
                return 2
            if 'FAILED' in statuses:
                return 1
            return 3 if args.actual and 'PLANNED' in statuses else 0
        from .pipeline import inputs, run, summary
        p = Project.read(args.project,args.mode)
        if args.command=='check':
            print(json.dumps(summary(inputs(p)[0]),ensure_ascii=False))
        else:
            print(run(p,inference=args.inference))
        return 0
    except (ValueError,OSError,KeyError,RuntimeError,ImportError) as exc:
        print(f'buggraph: {exc}',file=sys.stderr)
        return 2
