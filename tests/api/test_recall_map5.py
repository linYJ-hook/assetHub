import unittest
from assethub_backend.http.app import Search
from assethub_backend.search import discovery, terms, evidence
from assethub_backend.taxonomy import normalize as norm


class Recall(unittest.TestCase):
    def test_multiword(self):
        for word in ('黑色 鞋','白色 上衣','积木 玩具','男款 球衣'):
            q,rows=terms.bind(Search(mode='auto',query=word),[])
            self.assertEqual(discovery.phrase(q,rows,norm.dictionary_version()),word)
        for word in ('客户 小王 鞋','密 码 玩具','admin 鞋','路径 玩具','D:/data 鞋'):
            q,rows=terms.bind(Search(mode='auto',query=word),[])
            self.assertFalse(q.semantic)
            self.assertNotIn(word.split()[0],discovery.phrase(q,rows,norm.dictionary_version()))
        self.assertFalse(terms.safe_words('甲 乙 丙 丁'))

    def test_branch(self):
        q,rows=terms.bind(Search(mode='auto',query='玩具'),[])
        self.assertTrue(q.descendants)
        self.assertTrue(q.category_gid.endswith('/tg-5'))
        self.assertFalse(rows)
        p=dict(raw_item='积木机器人',classification_status='pending')
        self.assertEqual(evidence.product_match(p,{},q),[])
        self.assertEqual(evidence.product_match(dict(p,raw_item='摆件'),{},q),['category_gid'])
        self.assertIsNone(evidence.product_match(dict(p,category_gid='other'),{},q))

    def test_branch_sql_uses_bound_values(self):
        from assethub_backend.catalog.search_index import api_filter
        q,rows=terms.bind(Search(mode='auto',query='玩具'),[])
        sql,args=api_filter(q,rows)
        self.assertIn('asset_object o0',sql)
        self.assertNotIn('积木机器人',sql)
        self.assertIn('积木机器人',args)

    def test_single_frame(self):
        score=discovery.semantic_scores
        best={1:dict(score=.5)}
        self.assertEqual(score(best),.5)
        self.assertEqual(score({},multi_frame=True),-1)
        self.assertLess(score(best,multi_frame=True),score({**best,2:dict(score=.11)},multi_frame=True))
        self.assertAlmostEqual(score(best,multi_frame=True),.3)
