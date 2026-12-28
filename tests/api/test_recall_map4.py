import unittest

from assethub_backend.http.app import Search
from assethub_backend.search.discovery import phrase, semantic_scores
from assethub_backend.search.terms import bind


class Recall(unittest.TestCase):
    def test_category_and_branch(self):
        for word,category in [('上衣','上装'),('裙子','裙装'),('鞋','鞋履'),('包','箱包')]:
            q,rows=bind(Search(query=word),[])
            self.assertEqual(rows,[dict(category=category)])
            self.assertEqual(q.semantic,word)
        q,rows=bind(Search(query='黑色帽子'),[])
        self.assertTrue(q.descendants)
        self.assertTrue(q.category_gid.endswith('/aa-2-17'))
        self.assertEqual(rows,[dict(color='黑色')])

    def test_unknown_safe_target(self):
        for word in ['球衣','棒球用品']:
            self.assertEqual(phrase(Search(query=word),[],None),word)
        for word in ['客户小王','D:/秘密','token','订单123','a@b.com']:
            self.assertFalse(phrase(Search(query=word),[],None))

    def test_top_two_distinct_frames(self):
        self.assertEqual(semantic_scores({1:dict(score=.8)}),.8)
        self.assertAlmostEqual(semantic_scores({1:dict(score=.8),2:dict(score=.3),3:dict(score=.2)}),.55)
