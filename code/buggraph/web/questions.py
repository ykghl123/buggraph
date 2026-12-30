"""Answer questions from one run, with clickable references to the same graph."""
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import Field

from ..config import Strict, Text
from ..graph import tokens
from ..provider import Client


class Answer(Strict):
    """Hold an answer and the IDs of its supporting graph nodes."""
    answer: Text
    ids: list[int] = Field(max_length=8)


def answer(result, question, selected=None, model=None):
    """Answer a question from one analysis result and cite relevant nodes.

    Args:
        result: Analysis result containing the graph, candidates, and specs.
        question: User question about this result.
        selected: Optional node selected in the graph view.
        model: Optional model configuration for answering.
    """
    graph = result['graph']
    nodes = {n['id']: n for n in graph['nodes']}
    loc = result['locations']
    items = result['candidates']
    specs = result['specs']['specs']
    q = question.strip().lower()

    def reply(text, ids=()):
        return dict(answer=text, ids=list(dict.fromkeys(ids))[:8])

    def asks(*words):
        return any(w in q for w in words)

    def label(key):
        n = nodes[key]
        return n['name'] + (f"（{n['path']}:{n['line']}）" if n['path'] and n['line'] else '')

    if asks('测试', '用例', '实测', '断言', '怎么验', '怎么测'):
        if specs:
            return reply(f'有 {len(specs)} 条待执行规格。下载规格后，按 spec_id 提交实测 JSON 进行断言比对。\n' +
                         '\n'.join(f"{s['spec_id']} · {s['entry']}" for s in specs[:8]))
        return reply('本次没有生成可执行测试规格，也没有运行被测代码。' +
                     ('模型未给出满足要求的断言。' if result['online'] else '本地检索只给出回归范围，生成断言需启用模型复核。') +
                     ('\n建议先按原 Bug 的复现步骤检查这些入口，记录预期与实际差异：' if items else ''),
                     [c['id'] for c in items])
    if asks('定位', '根因', '原因', '哪里', '线索') and selected is None:
        if result['roots']:
            return reply('模型给出的定位假设，尚未实测：\n' + '\n'.join(
                f"{r['path']}:{r['evidence_lines'][0]} · {r['root_cause_explanation']}" for r in result['roots']),
                [r['code_node_id'] for r in result['roots']])
        if not loc:
            return reply('没有定位依据。' + ' '.join(result['warnings']))
        first = loc[0]
        path = first['trace_path']['nodes']
        constants = [f"{c['path']}:{c['line']} · {c['declaration']}" for c in first.get('constant_matches', [])[:5]]
        return reply('首条检索路径：' + ' → '.join(map(label, path)) +
                     '。\n这是与 Bug 描述相关的定位线索，不能当作已确认的根因。' +
                     ('\n命中的数值常量：\n' + '\n'.join(constants) if constants else ''), path)
    if asks('裂变', '候选', '影响', '回归范围', '风险') and selected is None:
        return reply(f'保留了 {len(items)} 个回归候选，尚未实测。' + ''.join(
            f"\n{i}. {label(c['id'])} · {'、'.join(c['channels'])} · {c['verdict']}" for i, c in enumerate(items[:8], 1)),
            [c['id'] for c in items])
    if asks('概览', '总结', '结果', '进度') and selected is None:
        return reply(f"「{result['title']}」扫描 {result['methods']} 个方法，命中 {result['rules']} 条需求线索，"
                     f"保留 {len(items)} 个回归候选。尚未执行被测代码。\n" + '\n'.join(result['warnings']),
                     result['profile']['anchors'])
    if selected in nodes:
        n = nodes[selected]
        edges = [e for e in graph['edges'] if selected in (e['a'], e['b'])]
        edges.sort(key=lambda e: (e.get('pending', False), not e.get('cross'), e['kind'] != 'CALLS'))
        rows = [label(selected), n['text'][:320]]
        for c in items:
            if c['id'] == selected:
                rows.extend(['召回依据：' + '、'.join(c['channels']) + ' · ' + c['verdict'], c['reason'], c['disproof']])
        ids = []
        for e in edges[:6]:
            forward = e['a'] == selected
            other = e['b'] if forward else e['a']
            ids.append(other)
            detail = [e.get('strategy'), e.get('reason'), e.get('quote')]
            if e.get('terms'):
                detail.append('共同词：' + '、'.join(e['terms'][:6]))
            if e.get('line'):
                detail.append(f"{e['path']}:{e['line']}")
            if e.get('pending'):
                detail.append('待审，不用于定位')
            rows.append(' · '.join(filter(None, [('→ ' if forward else '← ') + e['kind'], label(other), *detail])))
        return reply('\n'.join(filter(None, rows)), ids)
    if asks('未关联', '未匹配', '没匹配', '没关联', '未覆盖'):
        linked = {e['a'] for e in graph['edges'] if e.get('cross') and not e.get('pending')}
        missing = [k for k, n in nodes.items() if n['searchable'] and k not in linked]
        return reply(f'有 {len(missing)} 条需求或段落没有可用于定位的跨图边。未关联不等于没有实现。', missing)
    if asks('融合', '图谱', '多少条关联', '需求如何关联', '双图'):
        links = [e for e in graph['edges'] if e.get('cross') and not e.get('pending')]
        text = (f"本次有 {len(links)} 条可用于定位的方法关联。文件证据仅供核对，"
                f"{result['pendingLinks']} 条待审关联不参与定位。")
        if links:
            first = links[0]
            text += f"\n例如 {label(first['a'])} → {label(first['b'])} · {first['strategy']}。"
        return reply(text, [k for e in links[:4] for k in (e['a'], e['b'])])

    terms = tokens(q)
    scored = [(len(terms & tokens(n['name'] + ' ' + n['text'])), k) for k, n in nodes.items()]
    hits = [k for score, k in sorted(scored, reverse=True)[:6] if score]
    if model and result['online']:
        ids = list(dict.fromkeys(hits + result['profile']['anchors'] + [c['id'] for c in items[:6]]))
        data = dict(question=q, bug=result['title'], profile=result['profile'],
                    nodes=[nodes[k] for k in ids], candidates=items[:6], executed=False)
        with TemporaryDirectory(prefix='bugseed-chat-') as tmp:
            client = Client(model=model[0], config_path=model[1], cache=Path(tmp), offline=False)
            response = client.ask('chat', '基于这次回归分析用中文简答。候选不等于确认缺陷；未实测。'
                                  '仅引用 nodes 中相关节点的整数 id。没有依据请直接说明。', data, Answer)
            return reply(response.answer, [k for k in response.ids if k in ids])
    if hits:
        return reply('按关键词找到了这些节点，点击可查看原文和相邻关系：\n' + '\n'.join(map(label, hits)), hits)
    return reply('当前结果没有匹配的依据。可以问“定位线索”“裂变候选”“未关联需求”“测试用例”，也可以搜索具体方法名。')
