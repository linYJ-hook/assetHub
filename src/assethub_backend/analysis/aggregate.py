"""Conservative video-level inference. Never mutate frame observations."""
from collections import defaultdict

from assethub_backend.taxonomy import normalize as norm

DISTRACTORS = {'袜子','美甲','道具','包装盒','包装袋','配饰','套装'}


def video_product(shots):
    if any(s.get('products') for s in shots):
        return None
    frames = {s['n'] for s in shots}
    votes = defaultdict(set)
    evidence = defaultdict(list)
    for shot in shots:
        fields = shot['fields']
        if (shot.get('composition') in ('多个独立商品','非商品主体')
                or set(fields.get('素材用途',())) & {'尺码表','图文说明','空镜'}):
            continue
        objects = list(shot.get('observations',()))
        for p in shot.get('wearables',()):
            on_foot = ('上脚展示' in fields.get('镜头用途',()) and p.get('category')=='鞋履')
            if on_foot or p.get('item') in fields.get('画面主体',()):
                objects.append(p)
        for p in objects:
            item = p.get('item')
            if not item or item in DISTRACTORS or p.get('quantity') in ('多件','多双'):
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
    if len(support)<2 or len(support)*5<len(frames)*2:
        return None
    if len(ranked)>1 and len(ranked[1][0])*5>=len(support)*4:
        return None
    item = max(items,key=lambda i:len(votes[i]))
    product = norm.product({'item':item})
    if not product or not product.get('category_gid'):
        return None
    return dict(product,evidence_source='video_aggregated',supporting_frames=sorted(support))
