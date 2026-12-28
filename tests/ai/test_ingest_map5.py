import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from assethub_backend.analysis.aggregate import video_product
from assethub_backend.providers import bailian as b
from assethub_backend.queue import batches
from assethub_backend.taxonomy import normalize as norm, resolve


class Ingest(unittest.TestCase):
    def test_video_request(self):
        with tempfile.TemporaryDirectory() as td, patch.object(b,'engine',return_value='bailian'), \
                patch.object(b,'preview',return_value='jpeg'),patch.object(b.billing,'reserve'), \
                patch.object(b.billing,'record'),patch.object(b,'send',return_value=json.dumps(
                    dict(choices=[dict(finish_reason='length')]))) as send:
            with self.assertRaises(b.InvalidResponse):
                b.analyse(None,Path(td)/'test.tags',frames=['frame']*8)
            body=send.call_args.args[0]
            self.assertEqual(body['max_tokens'],5760)
            prompt=body['messages'][0]['content'][-1]['text']
            self.assertIn('空数组字段直接省略',prompt)
            self.assertNotIn('每帧必填包装品牌',prompt)

    def test_aggregation(self):
        if not resolve.summary()['available']:self.skipTest('Published dictionary required')
        p=norm.product(dict(item='袜子'))
        valid=[dict(n=i,fields={'素材用途':['开箱'],'商品构成':['非商品主体']},observations=[p]) for i in (1,2)]
        other=[dict(n=i,fields={'素材用途':[v]}) for i,v in enumerate(
            ['尺码表','空镜','包装展示','开箱','图文说明','装箱'],3)]
        self.assertEqual(video_product(valid+other)['item'],'袜子')
        self.assertFalse(video_product(valid[:1]+other))
        for s in valid:
            s['wearables']=s.pop('observations')
            s['fields']={'画面主体':['袜子']}
        self.assertFalse(video_product(valid))

    def test_caption(self):
        if not resolve.summary()['available']:self.skipTest('Published dictionary required')
        response=json.dumps(dict(output=dict(embeddings=[dict(embedding=[1]*2560)])))
        with tempfile.TemporaryDirectory() as td, patch.multiple(b,ENGINE='bailian',KEY='test',
                REGION='cn-beijing',SPACE='',CONSENT=True),patch.object(b,'send',return_value=response) as send:
            for i,item in enumerate(['香水','手机壳','手办','积木机器人','积木熊摆件']):
                p=norm.product(dict(item=item))
                if item.startswith('积木'):self.assertTrue(p['category_gid'].endswith('/tg-5-7'))
                if not i:p.pop('item')
                b.embed_v2(Path(td),bytes([255,216,i]),'image',products=[p])
                body=send.call_args.args[0]
                self.assertTrue(body['parameters']['enable_fusion'])
                self.assertTrue(body['input']['contents'][1]['text'])
            b.embed_v2(Path(td),bytes([255,216,9]),'image',products=[dict(p,evidence_source='video_aggregated')])
            self.assertFalse(send.call_args.args[0]['parameters']['enable_fusion'])

    def test_import_slots(self):
        c=sqlite3.connect(':memory:')
        self.addCleanup(c.close)
        c.row_factory=sqlite3.Row
        c.execute('CREATE TABLE items(id INTEGER PRIMARY KEY,run INTEGER,state TEXT,path TEXT,due INTEGER)')
        c.executemany("INSERT INTO items VALUES(?,1,'pending',?,0)",
                      [(i,'file.MP4' if i<=20 else 'file.jpg') for i in range(1,101)])
        def pick():
            with patch.object(batches,'capacity',return_value=4):
                return [r['id'] for r in batches.import_slots(c,dict(id=1),1)]
        self.assertEqual(pick(),[1,21,22,23])
        c.execute("UPDATE items SET state='analysis' WHERE id=1")
        self.assertEqual(pick(),[21,22,23,24])
        c.execute("UPDATE items SET state='index' WHERE id=1")
        self.assertEqual(pick(),[2,21,22,23])
        c.execute("UPDATE items SET state='index' WHERE id=2")
        self.assertEqual(pick(),[21,22,23,24])
        c.execute("UPDATE items SET state='pending' WHERE id=2")
        c.execute("UPDATE items SET state='ready' WHERE id>20")
        self.assertEqual(pick(),[2,3,4,5])
        c.execute("UPDATE items SET state='reading' WHERE id=5")
        self.assertEqual(pick(),[5,2,3,4])
