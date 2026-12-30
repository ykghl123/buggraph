"""Test PRD graph extraction, evidence checks and stability comparisons."""

import unittest
import importlib.util
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from buggraph.business_relations import enrich
from buggraph.prd_graph import markdown_source, parse_document, table_coverage
from buggraph.provider import Client
from buggraph.stability import compare, compare_graphs


def feature(line, text, key='x', **extra):
    """Build a feature backed by a quoted line of the test document."""
    return dict(kind='Feature', key=key, name=text, evidence_line=line, evidence_quote=text, **extra)


class PrdQuality(TestCase):
    """Check graph quality with controlled model responses."""

    def test_cross_link_only_repairs_unique_literal_evidence(self):
        """Correct a citation only when its exact quote occurs once."""
        from buggraph.prd_semantics import CrossLinks, _links
        from buggraph.provider import ModelEvidenceError
        text = '提交审核必须先完成配置'
        links = CrossLinks.model_validate(dict(relations=[dict(
            source_key='a', target_key='b', relation='DEPENDS_ON', evidence_line=3, evidence_quote=text)]))
        ids = {'a', 'b'}
        with self.assertRaises(ModelEvidenceError):
            _links(links, ids, {1: text, 2: text})
        with self.assertRaises(ModelEvidenceError):
            _links(links, ids, {1: '提交审核'})
        _links(links, ids, {2: text})
        self.assertEqual(links.relations[0].evidence_line, 2)

    def setUp(self):
        self.client = Client(model='mock', cache=Path(self.enterContext(TemporaryDirectory())), offline=False)

    def build(self, text, answers):
        """Parse the document using the supplied model responses."""
        with patch.object(self.client, '_request', side_effect=answers):
            return parse_document(text, client=self.client, business_relations=False)

    def test_merges_parents_not_distinct_children_and_remaps_local_keys(self):
        """Merge equivalent parents while preserving distinct children and their links."""
        text = '# 查询\n按名称\n# 查询\n按时间'
        trees = [dict(nodes=[feature(i, '查询'), feature(i+1, name, key='c', parent_key='x')])
                 for i, name in [(1, '按名称'), (3, '按时间')]]
        with patch('buggraph.prd_semantics.HIERARCHY_LINES', 2):
            raw = self.build(text, trees + [dict(behaviors=[])]*2 + [dict(relations=[])]*2)
        self.assertEqual(len(raw['nodes']), 3)
        self.assertEqual({(e['from_id'], e['to_id']) for e in raw['relationships']}, {(1, 2), (1, 3)})
        self.assertEqual(raw['metadata']['stage_stats']['prd_function_hierarchy']['filtered'], 1)
        self.assertEqual(len({n['properties']['stable_key'] for n in raw['nodes']}), 3)

    def test_recovery_populates_new_section_and_records_empty_result(self):
        """Check section recovery and tracking of empty responses."""
        text = '# 创建\n提交\n# 编辑\n更新\n# 备注\n暂无'
        raw = self.build(text, [dict(nodes=[feature(2, '提交')]), dict(nodes=[feature(4, '更新', 'y')]),
                                dict(nodes=[]), dict(behaviors=[]), dict(behaviors=[dict(
                                    owner_key='y', action='保存', evidence_line=4, evidence_quote='更新')]),
                                dict(relations=[])])
        meta = raw['metadata']
        self.assertEqual(meta['recovery_sections'], [2, 3])
        self.assertEqual(meta['unassigned_sections'], [3])
        self.assertEqual(raw['nodes'][-1]['properties']['owner_id'], 2)
        self.assertEqual(sum(s['nodes'] for s in meta['stage_stats'].values()), 3)

    def test_condition_result_and_actual_retries(self):
        """Check rule conditions, outcomes and actual retry counts."""
        row = dict(owner_key='x', action='返回', evidence_line=1, evidence_quote='返回',
                   condition='已提交', outcome='成功')
        raw = self.build('提交后返回', [dict(nodes=[feature(1, '提交')]), dict(behaviors=[dict(row, owner_key='z')]),
            dict(behaviors=[row, row, dict(row, condition='已取消'), dict(row, outcome='失败')]), dict(relations=[])])
        self.assertEqual(raw['metadata']['stage_stats']['prd_atomic_behaviors'],
                         dict(nodes=3, relationships=3, filtered=1, retries=1, batches=1))

    def test_field_occurrences_need_same_line_and_whole_name(self):
        """Require the entire field name on the cited line."""
        text = '入参如下\n|**参数名称**|说明|\n|---|---|\n|+id|必填|\n|id|可选|\n\n```\n' + \
               '|字段|说明|\n|---|---|\n|fake|忽略|\n```'
        fields = []
        markdown_source(text, 'doc.md', fields=fields)
        nodes = [dict(properties=dict(start_line=4, evidence='id')),
                 dict(properties=dict(start_line=5, evidence='user_id', source_text='id'))]
        self.assertEqual(table_coverage(fields, nodes), dict(total=2, covered=1, rate=.5,
                                                           missing=[dict(line=5, field='id')]))
        self.assertIsNone(table_coverage([], [])['rate'])

    def test_continued_description_is_not_a_new_field(self):
        """Keep wrapped descriptions attached to their original field."""
        text = '|参数|说明|\n|---|---|\n|+subType|详见下文：\n当 type=31 时 subType 取值如下|\n|`type`<br/>> 备注|必填|'
        fields = []
        markdown_source(text, 'doc.md', fields=fields)
        self.assertEqual([row['field'] for row in fields], ['subType', 'type'])
        coverage = table_coverage(fields, [dict(properties=dict(start_line=4, evidence='subType 取值'))])
        self.assertEqual(coverage['covered'], 1)
        self.assertEqual(coverage['missing'], [dict(line=5, field='type')])

    def test_batches_all_28_pairs_and_handles_tail(self):
        """Cover all 28 pairs including the final partial batch."""
        raw = dict(nodes=[dict(node_id=i, labels=['Feature'], properties=dict(
            path='d.md', start_line=i, source_text=f'account search preferences export select profile {i}'))
                          for i in range(1, 9)], relationships=[])
        with patch.object(self.client, '_request', return_value=dict(relations=[])) as ask:
            _, stats = enrich(raw, client=self.client, model_pairs=-1, batch_size=6)
        self.assertEqual(stats['judged_pairs'], 28)
        self.assertEqual([len(json.loads(c.args[0].split('\n', 1)[1])['data']) for c in ask.call_args_list],
                         [6, 6, 6, 6, 4])
        with self.assertRaises(ValueError):
            enrich(raw, batch_size=0)

    def test_stability_ignores_id_changes_but_detects_rule_changes(self):
        """Distinguish rule edits from node renumbering."""
        graph = self.build('保存', [dict(nodes=[feature(1, '保存')]), dict(behaviors=[dict(
            owner_key='x', action='保存', evidence_line=1, evidence_quote='保存')]), dict(relations=[])])
        other = copy.deepcopy(graph)
        other['nodes'][0]['node_id'] = other['relationships'][0]['from_id'] = 100
        self.assertEqual(compare(graph, other)['relationships']['jaccard'], 1)
        other['nodes'][1]['properties']['condition'] = '仅首次'
        diff = compare(graph, other)
        self.assertEqual(diff['nodes']['removed'], 1)
        self.assertEqual(diff['relationships']['added'], 1)


class SkillPrd(TestCase):
    """Exercise PRD graph workflows through the skill entry point."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location('skill', Path(__file__).with_name('skill.py'))
        self.skill = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.skill)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.md = self.root / 'doc.md'
        self.md.write_text('保存\n预览', encoding='utf-8')

    def test_reused_graph_dual_evidence_checked_without_model(self):
        """Check both evidence sources when reusing a graph without a model."""
        from buggraph.prd_graph import Graph
        graph = Graph()
        graph.documents = ['doc.md']
        cites = []
        for i, name in enumerate(('保存', '预览'), 1):
            graph.node('Feature', name, path='doc.md', source_text=name, evidence=name, start_line=i, end_line=i)
            cites.append(dict(side='source' if i == 1 else 'target', document_id='doc.md', line=i,
                              text=name, stable_key=name))
        graph.edge(1, 2, 'SIMILAR_TO', evidence=cites)
        source = self.root / 'graph.json'
        exported = graph.snapshot()
        exported['metadata']['stage_stats'] = dict(prd_feature_relations=dict(relationships=1))
        source.write_text(json.dumps(exported))
        with patch('buggraph.cli.prd_client', side_effect=AssertionError):
            merged = self.skill.combine_prds([(self.md, source)], [], model_pairs=-1)
        stages = merged['metadata']['stage_stats']
        self.assertEqual(stages['reused_prd_feature_relations']['relationships'], 1)
        self.assertEqual(stages['prd_feature_relations']['relationships'], 0)
        edge = merged['relationships'][0]
        for cite, node in zip(edge['properties']['evidence'], merged['nodes']):
            self.assertEqual(cite['document_id'], node['properties']['path'])
            self.assertEqual(cite['stable_key'], node['properties']['stable_key'])
        cites[0]['line'] = 2
        source.write_text(json.dumps(graph.snapshot()))
        with self.assertRaises(ValueError):
            self.skill.checked_prd(self.md, source)

    def test_prd_only_and_compare(self):
        """Check PRD-only generation and graph comparison."""
        import sys
        from contextlib import nullcontext
        client = Client(model='mock', cache=self.root/'cache', offline=False)
        answers = [dict(nodes=[feature(1, '保存')]), dict(behaviors=[]), dict(relations=[])]
        outputs = []
        for run in ('first', 'second'):
            out = self.root / run
            args = ['skill.py', 'build-prd', '--prd', str(self.md), '--out', str(out), '--authorize-prd-model']
            with patch.object(sys, 'argv', args), patch.object(self.skill, 'repo_runtime', return_value={}), \
                    patch.object(self.skill, 'doctor'), patch('buggraph.cli.prd_client', return_value=nullcontext(client)), \
                    patch.object(client, '_request', side_effect=answers):
                self.assertEqual(self.skill.main(), 0)
            outputs.append(out / 'prd_graph.json')
            self.assertTrue((out / 'prd-001' / 'prd_graph.json').is_file())
            meta = json.loads(outputs[-1].read_text())['metadata']
            self.assertEqual(meta['validated_model_batches'], 3)
            self.assertEqual(meta['feature_relation_build']['batch_size'], 6)
        report = self.root / 'stability.json'
        compare_graphs(outputs, report)
        diff = json.loads(report.read_text())['runs'][1]['vs_baseline']
        self.assertEqual(diff['nodes']['jaccard'], 1)
        bad = json.loads(outputs[1].read_text())
        bad['metadata']['documents'] = ['prd-other/doc.md']
        outputs[1].write_text(json.dumps(bad))
        with self.assertRaises(ValueError):
            compare_graphs(outputs, self.root / 'different.json')


if __name__ == '__main__':
    unittest.main()
