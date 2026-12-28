import json, os, tempfile, http.client
from functools import lru_cache
from PIL import Image, ImageFilter
from assethub_backend.storage import runtime_paths
from assethub_backend.media.filmstrip import ROOT
from assethub_backend.media.media_contract import dictionary,describe
INDEX=ROOT/'groups.json'
TAX=dictionary()

DESIGN=dictionary()['design']
STYLE_FIELDS=tuple(DESIGN['printed'])
STYLE_OPTIONAL=tuple(DESIGN['optional'])
STYLE_SOURCES=set(DESIGN['sources'])


def style_fields(product):
    plain=product.get('print_type')=='无印花'
    required=DESIGN['plain'].get(product.get('item')) if plain else STYLE_FIELDS
    if not required or (plain and (product.get('print_text') or product.get('pattern') not in (None,'纯色'))):
        return None
    if plain and product.get('neckline') in ('一字领','圆领','方领','高领','露肩领'):
        required=[k for k in required if k!='depth']
    fields={}
    for key in required:
        val=product.get(key)
        if not isinstance(val,str) or not val.strip() or val.strip().lower() in (
                '其他','未知','不详','无','none','unknown','n/a','-'):
            return None
        if key in DESIGN['fields'] and val not in DESIGN['options'][DESIGN['fields'][key]]:
            return None
        fields[key]=val.strip()
    if not plain:fields['print_text']=' '.join(fields['print_text'].split()).upper()
    return fields


def same_design(seed,product):
    key=style_fields(seed)
    return bool(key and key==style_fields(product) and all(
        not seed.get(k) or not product.get(k) or seed[k]==product[k]
        for k in STYLE_OPTIONAL))



def visual_fields(p):
    # Never infer plain clothing from a missing print label alone.
    if (not p.get('category') or not p.get('item') or p.get('print_text')
        or p.get('pattern') not in (None,'纯色')
        or p.get('print_type') not in (None,'无印花')
        or not (p.get('print_type')=='无印花' or p.get('palette')=='纯色')):
        return None
    if p['category'] not in ('上装','裤装','裙装','外套'):return None
    return dict(category=p['category'],item=p['item'])


@lru_cache(maxsize=1024)
def silhouette(ref,revision):
    with Image.open(runtime_paths.MEDIA/str(ref)/'thumb.jpg') as image:
        grey=image.convert('L').resize((192,192))
    # Dark garments allow a stronger cutoff to remove shadows and watermarks.
    # Keep pale edges for white and pastel fabrics.
    threshold=180 if sum(grey.histogram()[:140])>1500 else 246
    mask=grey.point(lambda x:255 if x<threshold else 0).filter(ImageFilter.MedianFilter(3))
    box=mask.getbbox()
    if not box or 0 in box or 192 in box or mask.histogram()[255]<1000:return None
    crop=mask.crop(box)
    pixels=crop.resize((64,64)).point(lambda x:255 if x>127 else 0)
    bits=int.from_bytes(pixels.convert('1').tobytes(),'big')
    if not 550<bits.bit_count()<3950:return None
    return bits,crop.width/crop.height


def shape_score(left,right):
    if not left or not right:return 0
    a,w=left
    b,h=right
    # Normalize margins and scale, penalize aspect changes after alignment.
    ratio=min(w,h)/max(w,h)
    if ratio<.80:return 0
    return (a&b).bit_count()/(a|b).bit_count()*ratio**.25


def flat_lay(asset):
    shots=asset.get('shots',[])
    if len(shots)!=1 or len(shots[0].get('products') or [])!=1:return False
    fields=shots[0].get('fields') or {}
    return all(value in fields.get(key,[]) for key,value in (
        ('展示方式','平铺'),('背景类型','白底'),('商品完整度','完整'),('人物出现','无人物')))


def single_image(asset):
    shots=asset.get('shots') or []
    if asset.get('type')!='image' or len(shots)!=1:return False
    fields=shots[0].get('fields') or {}
    return (len(shots[0].get('products') or [])==1
            and not set(fields.get('素材用途',[])).intersection(('穿搭展示','上脚展示','尺码表'))
            and not set(fields.get('展示方式',[])).intersection(('上身','上脚')))


def vector_scores(seed,rows):
    """Read existing cosine scores only. Never embed a missing or stale preview."""
    if not single_image(seed) or not seed.get('revision'):return {}
    candidates=[a for a in rows if a['id']!=seed['id'] and single_image(a) and a.get('revision')]
    scores={}
    from assethub_backend.storage.resources_local import local_request
    from assethub_backend.providers.bailian import COLLECTION
    base='/collections/'+COLLECTION+'/points/'
    try:
        for start in range(0,len(candidates),100):
            revisions={a['id']:a['revision'] for a in [seed,*candidates[start:start+100]]}
            body=dict(query=seed['id']*1000+1,using='visual',limit=len(revisions),
                      filter={'must':[{'has_id':[i*1000+1 for i in revisions]}]},
                      with_payload=['asset_id','model','frame','trashed','revision'])
            # A query by point ID omits the reference from its own results.
            if not start:
                response=local_request(6333,'GET',base+str(body['query']),timeout=2)
                if response.status!=200:return {}
                source=json.loads(response.data)['result']['payload']
                if (source.get('revision')!=seed['revision'] or source.get('trashed')
                    or source.get('model')!='qwen3-vl-embedding' or source.get('asset_id')!=seed['id']):return {}
            response=local_request(6333,'POST',base+'query',
                         json.dumps(body),{'Content-Type':'application/json'},timeout=2)
            if response.status!=200:break
            for hit in json.loads(response.data)['result']['points']:
                payload=hit['payload']
                ref=payload['asset_id']
                if (ref in revisions and payload.get('revision')==revisions[ref] and
                    payload.get('model')==source['model'] and payload.get('frame')==1 and not payload.get('trashed')):
                    scores[ref]=hit['score']
    except (OSError,http.client.HTTPException,ValueError,KeyError,TypeError):
        return {}
    return scores


def vector_match(a,p,b,q,score):
    if not (single_image(a) and single_image(b) and p.get('item') and p.get('category')):return False
    if any(p.get(k)!=q.get(k) for k in ('category','item')):return False
    if any(p.get(k) and q.get(k) and p[k]!=q[k] for k in (
            'label_brand','sleeve','tails','length','print_type','placement','pattern','shoe_type')):return False
    if p.get('print_text') or q.get('print_text'):
        return False  # Lettering must pass the exact design check.
    if any(x.get('print_type') not in (None,'无印花') for x in (p,q)):
        if not p.get('print_type') or p.get('print_type')!=q.get('print_type'):return False
    if score>=.90:return True
    if score<.75 or not (flat_lay(a) and flat_lay(b)):return False
    try:
        shape=shape_score(silhouette(a['id'],a.get('revision')),silhouette(b['id'],b.get('revision')))
    except (OSError,ValueError):
        shape=0
    support=sum(bool(p.get(k)) and p[k]==q.get(k) for k in
                ('strap','closure','neckline','shaping','waistband','fastening','material'))
    return (score>=.80 and (shape>=.55 or support>=2)) or shape>=.72


def strict_match(a,p,b,q,score=None):
    # Callers restrict pairs to a shared, verified source first.
    if same_design(p,q):return True
    if score is not None:
        if vector_match(a,p,b,q,score):return True
        if score<.65:return False
    key=visual_fields(p)
    if not key or key!=visual_fields(q) or not flat_lay(a) or not flat_lay(b):return False
    if any(p.get(k) and q.get(k) and p[k]!=q[k] for k in ('label_brand','strap','sleeve','tails','lacing','material','length','waist','neckline','fit')):
        return False
    try:
        left=silhouette(a['id'],a.get('revision'))
        right=silhouette(b['id'],b.get('revision'))
    except (OSError,ValueError):
        return False
    score=shape_score(left,right)
    # Single-image estimates of V depth, waist shaping and closure vary with color.
    # Require stronger outline agreement when these labels disagree.
    uncertain=any(p.get(k) and q.get(k) and p[k]!=q[k] for k in ('depth','shaping','closure'))
    if score>=(.90 if uncertain else .88):return True
    # Allow two pixels of boundary variation only if both silhouettes fit
    # each other, including negative space at the neckline and armholes.
    if score<.86 or p.get('strap')!=q.get('strap') or not p.get('strap'):return False
    return inside_outline(left[0],right[0]) and inside_outline(right[0],left[0])


def inside_outline(bits,other):
    mask=Image.frombytes('1',(64,64),other.to_bytes(512,'big')).convert('L')
    dilated=mask.filter(ImageFilter.MaxFilter(5)).convert('1')
    outside=bits & ~int.from_bytes(dilated.tobytes(),'big')
    return outside.bit_count()<=bits.bit_count()*.003


def roles(f):
    uses=set(f['fields'].get('素材用途',[])+f['fields'].get('镜头用途',[]))
    labels=[label for label,terms in [('开箱',{'开箱','开盒','拆封','取出商品'}),('细节',{'细节展示','局部特写','细节特写'}),('全景',{'商品展示','全景展示','完整展示'}),('穿搭',{'穿搭展示','上脚展示'})] if uses & terms]
    return labels or ['其他']

def entry(a):
    frames=describe(a,TAX)['frames']
    return dict(rev=a['revision'],roles={str(f['n']):roles(f) for f in frames},
                designs=[style_fields(p) for f in frames for p in f['products']])

def build(rows):
    data=dict(buckets={},assets={})
    for a in rows:
        if not a.get('clues'):continue
        data['assets'][str(a['id'])]=entry(a)
        for key in a['clues']:data['buckets'].setdefault(key,[]).append(a['id'])
    ROOT.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w',dir=ROOT,delete=False) as tmp:
        json.dump(data,tmp,ensure_ascii=False)
    os.replace(tmp.name,INDEX)

def related(seed,catalog,compact):
    try:data=json.loads(INDEX.read_bytes())
    except FileNotFoundError:data={'buckets':{},'assets':{}}
    clues=seed.get('clues') or {}
    ids=sorted(set(i for key in clues for i in data['buckets'].get(key,[]))-{seed['id']})
    out=dict(reference=seed['id'],indexed=data['assets'].get(str(seed['id']))==entry(seed),strict={},candidates={})
    products=[p for f in seed['shots'] for p in f.get('products',[])]
    for pos in range(0,len(ids),100):
        batch=catalog(':'.join(map(str,ids[pos:pos+100])),'batch')
        scores=vector_scores(seed,batch)
        for row in batch:
            shared=set(clues).intersection(row.get('clues') or {})
            cached=data['assets'].get(str(row['id']))
            if not shared or cached!=entry(row):continue
            asset=describe(row,TAX)
            strict=(len(products)==1 and any(clues[k] in STYLE_SOURCES for k in shared))
            for f in asset['frames']:
                kind='strict' if strict and len(f['products'])==1 and strict_match(seed,products[0],row,f['products'][0],scores.get(row['id'])) else 'candidates'
                for role in cached['roles'][str(f['n'])]:
                    out[kind].setdefault(role,[]).append(compact(dict(asset,frames=[f])))
    return out


def registered_keys(product):
    """Only object-bound, namespaced IDs can prove a relationship."""
    namespace = product.get('source_namespace')
    if not namespace or product.get('trusted') is not True:
        return set()
    return {(namespace, field, product[field]) for field in ('style_id', 'product_id', 'variant_id')
            if product.get(field)}


def relationship(seed, product, shared, visual):
    keys = registered_keys(seed) & registered_keys(product)
    if keys:
        return 'confirmed', sorted(field for _,field,_ in keys)
    if not visual:
        return None, []
    reasons = []
    design = ('item', 'category', 'cut', 'print_type', 'print_text', 'placement',
              'neckline', 'sleeve', 'pattern', 'length', 'closure', 'strap', 'shoe_type')
    conflict = any(seed.get(k) and product.get(k) and seed[k] != product[k] for k in design)
    model=seed.get('model_number')
    if model and product.get('model_number') and model!=product['model_number']:
        conflict=True
    if seed.get('label_brand') and product.get('label_brand') and seed['label_brand']!=product['label_brand']:
        conflict=True
    if not conflict:
        if model and model==product.get('model_number') and (
                seed.get('label_brand') and seed['label_brand']==product.get('label_brand') or
                seed.get('item') and seed['item']==product.get('item')):
            reasons.append('visible_model')
        if shared:
            reasons.append('source_hint')
        if same_design(seed, product):
            reasons.append('structure')
        elif seed.get('print_text') and seed['print_text'] == product.get('print_text'):
            reasons.append('lettering')
    return ('suspected' if reasons else 'similar'), reasons
