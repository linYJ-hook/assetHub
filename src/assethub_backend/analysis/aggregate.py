"""Conservative video-level inference. Never mutate frame observations."""
from collections import defaultdict

from assethub_backend.taxonomy import normalize as norm

OBSERVATION_EXCLUDED = {'道具','包装盒','包装袋','套装'}
WEARABLE_DISTRACTORS = OBSERVATION_EXCLUDED | {'袜子','美甲','配饰'}
PACKAGING = {'包装盒','包装袋','纸箱','鞋盒','包装纸','手','人物'}


def video_product(shots):
    if any(s.get('products') for s in shots):
        return None
    valid_frames = set()
    votes = defaultdict(set)
    evidence = defaultdict(list)
    for shot in shots:
        fields = shot['fields']
        uses = set(fields.get('素材用途',())) | set(fields.get('镜头用途',()))
        objects = list(shot.get('observations',()))
        if (shot.get('composition') in ('多个独立商品','非商品主体')
                or uses & {'尺码表','图文说明','空镜'}):
            continue
        subjects = set(fields.get('画面主体',()))
        if not objects and subjects <= PACKAGING and (
                uses & {'包装展示','装箱','开箱','开盒','拆封'} or
                subjects & (PACKAGING - {'手','人物'}) or '非商品主体' in fields.get('商品构成',())):
            continue
        valid_frames.add(shot['n'])
        for p in shot.get('wearables',()):
            on_foot = ('上脚展示' in fields.get('镜头用途',()) and p.get('category')=='鞋履')
            if p.get('item') not in WEARABLE_DISTRACTORS and (on_foot or p.get('item') in subjects):
                objects.append(p)
        for p in objects:
            item = p.get('item')
            if not item or item in OBSERVATION_EXCLUDED or p.get('quantity') in ('多件','多双'):
                continue
            votes[item].add(shot['n'])
            evidence[item].append(p)
    if not votes:
        return None
    # Merge different names only if each consistently resolves to the same leaf.
    groups = defaultdict(list)
    for item,rows in evidence.items():
        leaves = {p.get('category_gid') if p.get('classification_status')=='classified' else None
                  for p in rows}
        key = next(iter(leaves)) if len(leaves)==1 else None
        groups[key or item].append(item)
    ranked = sorted(((set.union(*(votes[i] for i in items)),items) for items in groups.values()),
                    key=lambda pair:len(pair[0]), reverse=True)
    support,items = ranked[0]
    if len(support)<2 or len(support)*5<len(valid_frames)*2:
        return None
    if len(ranked)>1 and len(ranked[1][0])*5>=len(support)*4:
        return None
    item = max(items,key=lambda i:len(votes[i]))
    product = norm.product({'item':item})
    if not product or not product.get('category_gid'):
        return None
    return dict(product,evidence_source='video_aggregated',supporting_frames=sorted(support))
