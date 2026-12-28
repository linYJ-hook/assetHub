import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from assethub_backend.analysis.aggregate import video_product
from assethub_backend.media import media_contract as mc
from assethub_backend.providers import bailian as b
from assethub_backend.taxonomy import normalize as norm, resolve, snapshot


def decode(**frame):
    content=json.dumps(dict(镜头=[dict(帧=1,镜头用途=['细节展示']) | frame]))
    return b.decode(json.dumps(dict(choices=[dict(message=dict(content=content))])))


class FrameContract(unittest.TestCase):
    def test_intents_publish_only_valid_purposes(self):
        for intent in norm.INTENTS:
            labels=decode(镜头用途=[intent],细节部位=['鞋底'])
            norm.validate_labels(labels)
            self.assertNotIn('细节部位',labels['shots'][0]['fields'])

    def test_frame_visibility_never_overrides_negative_evidence(self):
        def shoe(**extra):
            frame=dict(细节部位=['鞋底'],外底接地面可见=True,商品=[dict(单品='运动鞋',鞋底颜色='白色')])
            result=decode(**(frame | extra))
            norm.validate_labels(result)
            return result['shots'][0]['observations'][0]
        self.assertEqual(shoe()['outsole'],'白色')
        self.assertNotIn('outsole',shoe(不可见属性=['鞋底颜色']))
        self.assertNotIn('outsole',shoe(拍摄角度=['侧面']))
        self.assertNotIn('outsole',shoe(细节部位=[]))
        self.assertNotIn('outsole',shoe(商品=[dict(单品='运动鞋',鞋底颜色='白色',外底接地面可见=False)]))

    def test_unknown_keys_never_log_values(self):
        with patch.object(b.ev,'event') as log, self.assertRaises(b.InvalidResponse):
            decode(陌生键='secret',密码='foo')
        self.assertIn('陌生键',str(log.call_args))
        for value in ['secret','密码','foo']:
            self.assertNotIn(value,str(log.call_args))

    def test_deterministic_failure(self):
        labels=decode()
        for key,value in [('商品品牌','未知'),('素材用途','未发布')]:
            labels['shots'][0]['fields']={key:[value]}
            with self.assertRaisesRegex(norm.UnpublishedField,key+'.*'+value):
                norm.validate_labels(labels)

    def test_v2_separate_cache(self):
        response=json.dumps(dict(output=dict(embeddings=[dict(embedding=[1]*2560)])))
        with tempfile.TemporaryDirectory() as td, patch.multiple(b,ENGINE='bailian',KEY='test',
                REGION='cn-beijing',SPACE='',CONSENT=True), patch.object(b,'send',return_value=response) as send:
            root=Path(td)
            jpeg=bytes([255,216,1])
            for color in ('黑色','白色','白色'):
                b.embed_v2(root,jpeg,'image',products=[dict(item='衬衫',color=color,label_brand='客户')])
            self.assertEqual(send.call_count,2)
            body=send.call_args.args[0]
            self.assertEqual(body['parameters'],dict(dimension=2560,enable_fusion=True))
            self.assertEqual(body['input']['contents'][1]['text'],'上装 衬衫 白色')
            with self.assertRaises(PermissionError):
                b.embed(root,jpeg,'image',cache_only=True)
            b.embed_v2(root,b'query','text')
            self.assertTrue(send.call_args.args[0]['parameters']['instruct'])


class VideoProduct(unittest.TestCase):
    def setUp(self):
        if not resolve.summary()['available']:
            self.skipTest('Published dictionary required')

    def test_mapping(self):
        for item,code in zip('针织帽 墨镜 手袋 毛毯 手办 积木摩托车'.split(),
                             'aa-2-17-2 aa-2-27 aa-5-4 hg-15-1-4 tg-5-8-1 tg-5-7'.split()):
            self.assertEqual(norm.product(dict(item=item))['category_gid'],snapshot.CATEGORY+code)

    def test_votes_and_projection(self):
        p=norm.product(dict(item='运动鞋',color='黑色'))
        shots=[dict(n=i,fields={},observations=[p,p] if i<=2 else []) for i in range(1,6)]
        inferred=video_product(shots)
        self.assertEqual(inferred['supporting_frames'],[1,2])
        self.assertNotIn('color',inferred)
        raw=dict(id=42,shots=shots,links=[],tags=[],type='video',video_product=inferred)
        frames=mc.describe(raw,norm.TAX)['frames']
        self.assertEqual([bool(f['products']) for f in frames],[True,True,False,False,False])
        self.assertFalse(any(s.get('products') for s in shots))
        self.assertIsNone(video_product(shots+[dict(n=6,fields={})]))
        shots[-1]['products']=[p]
        self.assertIsNone(video_product(shots))
        shots[-1].pop('products')
        for s in shots[:2]:
            s['observations'].append(norm.product(dict(item='香水')))
        self.assertIsNone(video_product(shots))

    def test_on_foot_only_supports_shoes(self):
        shoes=norm.product(dict(item='帆布鞋'))
        jeans=norm.product(dict(item='牛仔裤'))
        shots=[dict(n=i,fields={'镜头用途':['上脚展示']},wearables=[jeans,shoes]) for i in (1,2)]
        self.assertEqual(video_product(shots)['item'],'帆布鞋')

    def test_no_single_frame_or_prop_promotion(self):
        for item in ('袜子','香水'):
            p=norm.product(dict(item=item))
            shots=[dict(n=i,fields={},wearables=[p,p]) for i in (1,2)]
            self.assertIsNone(video_product(shots))
            for s in shots:s['fields']['画面主体']=[item]
            self.assertEqual(bool(video_product(shots)),item=='香水')
            self.assertIsNone(video_product(shots[:1]))
