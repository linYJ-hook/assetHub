"""Independent structured and visual retrieval. Only the local catalog supplies facts."""
from collections import OrderedDict, defaultdict
from hashlib import sha256
import json
import re
import secrets
from threading import Lock
from time import monotonic

from fastapi import HTTPException

from assethub_backend.media.media_contract import CLOTH, PRODUCT, FRAME, describe, match_term, BRANDS
from assethub_backend.search.evidence import frame_hits
from assethub_backend.search.terms import bind, safe_words, PRIVATE
from assethub_backend.providers import bailian
from assethub_backend.search.selection import parse_ids, distinct_discovery
from assethub_backend.taxonomy.resolve import category_name, dictionary_version
from assethub_backend.taxonomy.snapshot import reader

PAGE = 100
MAX_PAGES = 3
TTL = 300
_sessions = OrderedDict()
_lock = Lock()
GROUP = {'exact':0,'confirmed':0,'suspected':1,'reference':2,'similar':2}


def snapshot(fingerprint, state):
    token = secrets.token_urlsafe(24)
    with _lock:
        while len(_sessions) >= 96:
            _sessions.popitem(last=False)
        _sessions[token] = (monotonic()+TTL, fingerprint, state)
    return token


def resume(token, fingerprint):
    with _lock:
        expiry, key, state = _sessions.get(token, (0,None,None))
    if key != fingerprint or monotonic() >= expiry:
        raise HTTPException(409,'Search expired or changed. Start a new search.')
    return state


def scope_filter(q, excluded):
    must = [match_term('type',q.type)] if q.type else []
    must_not = [match_term('trashed',True)]
    if excluded:
        must_not.append(dict(key='asset_id',match=dict(any=sorted(excluded))))
    return dict(must=must,must_not=must_not)


def phrase(q, rows, version):
    # Explicit semantic input is a search phrase, never a path or arbitrary document.
    from assethub_backend.taxonomy.normalize import standard, OPTIONS
    fields = CLOTH | PRODUCT
    tokens = [standard(fields[k],v) for row in rows for k,v in row.items() if k in fields]
    for brand in [*(row.get('label_brand') for row in rows),q.brand,q.product_brand,q.packaging_brand,q.clip_brand]:
        if brand:
            known=BRANDS.get(''.join(brand.split()).upper(),brand)
            if known in BRANDS.values():tokens.append(known)
    allowed = {v for values in OPTIONS.values() for v in values}
    # Reject the entire unknown fragment when any of its tokens is sensitive.
    safe=safe_words(q.query)
    tokens.extend(word for word in q.query.split() if word in allowed or word in safe)
    for pair in q.prefer:
        k,v = pair.split('=',1)
        tokens.append(standard((fields | FRAME)[k],v))
    if q.category_gid:
        tokens.append(category_name(q.category_gid,version))
    if q.attributes:
        with reader(version) as db:
            if db:
                for pair in q.attributes:
                    option = db.execute('SELECT name FROM option WHERE attribute=? AND gid=?',
                                        pair.split('=',1)).fetchone()
                    if option:
                        tokens.append(option[0])
    tokens.extend(standard(label,getattr(q,k)) for k,label in FRAME.items() if getattr(q,k))
    if q.orientation in ('横屏','竖屏','方形'):
        tokens.append(q.orientation)
    text = q.semantic or ' '.join(dict.fromkeys(filter(None,tokens)))
    # Punctuation and digits are allowed only inside published brand aliases.
    checked = text if q.semantic else ' '.join('品牌' if v in BRANDS.values() else v for v in filter(None,tokens))
    if not text or not re.fullmatch(r'[a-zA-Z\u3400-\u9fff\s，、]{1,80}', checked) or len(text)>80:
        return ''
    if PRIVATE.search(''.join(text.split())):
        return ''
    return ' '.join(text.split())


def vectors(q, image, text, seed, excluded, rank, out):
    request = dict(filter=scope_filter(q,excluded),similar=None,semantic=text,
                   frame=q.frame,limit=PAGE,cache_only=not q.allow_external or bool(q.offset))
    if seed:
        request.update(similar=seed['id'],revision=seed['revision'],semantic='')
    elif image:
        request.update(image=image,semantic='')
    elif not text:
        out['degraded'].append('no_safe_target')
        return []
    points = []
    start = monotonic()
    for offset in range(0,MAX_PAGES*PAGE,PAGE):
        if offset and monotonic()-start > 8:
            out['truncated'] = True
            break
        try:
            response = rank(dict(request,offset=offset))
        except PermissionError:
            out['degraded'].append('cache_miss')
            break
        except HTTPException as exc:
            if exc.status_code not in (409,429,503,504):
                raise
            out['degraded'].append({409:'unindexed',429:'budget'}.get(exc.status_code,'vector_unavailable'))
            break
        except OSError:
            out['degraded'].append('vector_unavailable')
            break
        if not offset:
            out['cache_hit'] = response.get('cache_hit')
        request['cache_only'] = True
        page = response['points']
        # Qdrant returns descending cosine scores. Once the floor is crossed,
        # further ordinary visual hits cannot add references. Keep relationship
        # candidates for ID-based evidence even when their visual score is low.
        threshold = None if seed and (q.related or q.same_style) else q_minimum(q)
        # Retain weaker second frames for corroboration only, never as standalone hits.
        if not seed and not image and q.min_score is None:
            threshold = min(q_minimum(q),SEMANTIC_LIMITS[bailian.DIM][2])
        for i,p in enumerate(page[:PAGE]):
            if threshold is not None and p['score'] < threshold:
                continue
            if p['id'] not in excluded:
                points.append(dict(p,rank=p.get('rank',offset+i+1)))
        if threshold is not None and page and page[-1]['score']<threshold:
            break
        if not response.get('has_more',len(page)==PAGE):
            break
    else:
        out['truncated'] = True
    if not seed and not image and q.min_score is None:
        # Auxiliary frames can lower a video's score, but never trigger a catalog read.
        eligible = {(p['id'],p['revision']) for p in points if p['score']>=q_minimum(q)}
        points = [p for p in points if (p['id'],p['revision']) in eligible]
    return points


# Absolute minimum, relative margin and auxiliary frame cutoff by index dimension.
SEMANTIC_LIMITS = {1024:(.15,.20,.10), 2560:(.12,.15,.10)}


def semantic_scores(matches, *, multi_frame=False, floor_fill=.10):
    """Cap the strongest frame at the top-two mean, preserving weaker frame scores."""
    top = sorted((p['score'] for p in matches.values()),reverse=True)[:2]
    if multi_frame and len(top)==1:
        top.append(floor_fill)
    return sum(top)/len(top) if top else -1


def visible(catalog, ids):
    ids = sorted(set(ids))
    for pos in range(0,len(ids),PAGE):
        batch = ids[pos:pos+PAGE]
        for row in catalog(':'.join(map(str,batch)), 'visible_batch'):
            if row['id'] in batch and not row.get('deleted') and row.get('state','ready') == 'ready':
                row.pop('filename',None)
                yield row


def candidate(raw, sql, points, q, tax, rows, seed_product, clues, target, preferences, require_visual=False):
    asset = describe(raw,tax)
    ref = raw['id']
    shared = clues.intersection(raw.get('clues') or {})
    hits = []
    for frame in asset['frames']:
        point = points.get(frame['n'])
        if not point and not sql:
            continue
        visual = bool(point and point['score'] >= q_minimum(q))
        if require_visual and not visual:
            continue
        for group,missing,evidence,hit,preference in frame_hits(
                asset,frame,q,rows,tax,seed_product,shared,visual,target,preferences):
            ranks = {}
            if sql:
                ranks['mysql'] = sql
            if point:
                ranks['vector'] = point['rank']
                hit['score'] = point['score']
            inferred = any(p.get('evidence_source')=='video_aggregated'
                           for p in hit.get('matched_products',()))
            key = (GROUP[group],len(missing),-preference,-hit.get('score',-2)+.02*inferred,
                   0 if point else sql,ref,frame['n'])
            hits.append((key,group,missing,evidence,ranks,hit))
    if not hits:
        return
    hits.sort(key=lambda r:r[0])
    key,group,missing,evidence,ranks,top = hits[0]
    frames = {}
    for _,label,absent,_,_,hit in hits:
        if label == group and absent == missing:
            frames.setdefault(hit['n'],hit)
    asset.update(group=group,missing=missing,ranks=ranks,sources=list(ranks),frames=list(frames.values()))
    if evidence:
        asset['relation_evidence'] = evidence
    if 'score' in top:
        asset['score'] = top['score']
    return key,asset


def q_minimum(q):
    if q.min_score is not None:
        return q.min_score
    return .60 if q.same_style or q.related or q.similar else SEMANTIC_LIMITS[bailian.DIM][0]


def validate(q,image):
    relation = q.same_style or q.related
    if sum(map(bool,(q.same_style,q.related,q.similar,image,q.semantic))) > 1:
        raise HTTPException(422,'Use one reference or semantic target')
    if q.frame != 1 and not (relation or q.similar):
        raise HTTPException(422,'Frame requires a library reference')
    if (q.product_index and not relation) or (q.mode=='registered' and not relation):
        raise HTTPException(422,'A relationship reference is required')
    if (q.wear and (q.category_gid or q.attributes)) or ((q.scope=='outfit' or q.wear) and (q.sku or relation)):
        raise HTTPException(422,'Product conditions cannot be combined with outfit constraints')
    if q.descendants and not q.category_gid:
        raise HTTPException(422,'descendants requires category_gid')
    if (q.asset_id or q.sku or q.mode=='exact') and (q.similar or image or q.semantic):
        raise HTTPException(422,'Direct or exact lookup cannot take a visual target')
    if q.asset_id and relation:
        raise HTTPException(422,'Choose asset_id or a relationship reference')
    if q.live_pair or q.live_photo:
        raise HTTPException(422,'Use legacy mode for live pairs')
    for expr in q.attributes + q.prefer:
        if not re.fullmatch(r'[^=\s]+=[^=]+',expr):
            raise HTTPException(422,'Expected field=value')
    prefs = [v.split('=',1) for v in q.prefer]
    if any(k not in (CLOTH | PRODUCT | FRAME) for k,_ in prefs):
        raise HTTPException(422,'Unknown preference')
    return prefs


def discover(q,image,tax,rows,catalog,rank):
    preferences = validate(q,image)
    out = dict(status='ok',items=[],suspected=[],references=[],limit=q.limit,offset=q.offset,
               total=0,sql_total=0,verified_count=0,shortfall=q.limit,next_cursor=None,
               truncated=False,degraded=[],projection_difference=False)
    relation = q.same_style or q.related
    ref = relation or q.similar
    q,rows = bind(q,rows)
    if rows is None:
        return dict(out,status='conflicting_conditions')
    excluded = set(parse_ids(q.exclude) if q.exclude else [])
    history = list(visible(catalog,excluded)) if q.distinct in ('product','style') else []
    seed = seed_product = None
    clues = set()
    if ref:
        seed = next(visible(catalog,[ref]),None)
        if not seed:
            raise HTTPException(404,'Reference not available')
        excluded.add(ref)
        frame = next((f for f in describe(seed,tax)['frames'] if f['n']==q.frame),None)
        if not frame:
            raise HTTPException(422,'Reference frame not available')
        if relation:
            clues = set(seed.get('clues') or {})
            products = frame['products'] + frame.get('observations',[]) + frame['outfit']
            out['relation'] = dict(reference=ref,status='ok')
            if q.product_index and q.product_index>len(products):
                raise HTTPException(422,'Invalid reference product index')
            if len(products)>1 and not q.product_index:
                out['relation'].update(status='select_product',choices=[
                    dict(index=i,product=p) for i,p in enumerate(products,1)])
                return dict(out,status='select_product')
            seed_product = products[(q.product_index or 1)-1] if products else {}
    if not catalog(mode=('visible',q,sorted(excluded))):
        return dict(out,status='empty_scope')
    target = bool(q.query or rows or q.category_gid or q.attributes or q.orientation
                  or q.asset_id or q.sku or any(getattr(q,k) for k in FRAME))
    visual = q.mode=='auto' and not (q.sku or q.asset_id) and (target or ref or image or q.semantic or q.prefer)
    structural = bool(target or relation or not visual)
    version = dictionary_version()
    out['dictionary_version'] = version
    if image and q.min_score is None:
        q = q.model_copy(update={'min_score':.60})
    fingerprint = sha256(json.dumps([q.model_dump(exclude={'cursor'}),rows,tax,version,
                         seed and seed['revision'],sha256((image or '').encode()).hexdigest()],
                         sort_keys=True).encode()).digest()
    if q.cursor:
        state = resume(q.cursor,fingerprint)
        points,sql,position,delivered,meta,before = state
        out.update(meta)
        out['degraded']=list(out['degraded'])
        sql = sql.copy()
    else:
        points = vectors(q,image,phrase(q,rows,version),seed,excluded,rank,out) if visual else []
        position, delivered, sql, before = q.offset, {}, {}, None
    # The cursor holds ranks and revisions only. Re-read documents on every page.
    if q.asset_id:
        if q.asset_id not in excluded:
            sql[q.asset_id] = (1,None)
    elif structural and (not q.cursor or (len(sql)<q.limit and position<out['sql_total'])):
        page = q.model_copy(update={'limit':PAGE,'offset':position,'_before_id':before})
        mode = ('relations',page,rows,seed_product,clues,sorted(excluded)) if relation else (page,rows,sorted(excluded))
        structured = catalog(mode=mode)
        out['sql_total'] = structured['total']
        for i,row in enumerate(structured['items']):
            if row['id'] not in excluded and row['id'] not in delivered:
                sql[row['id']] = (position+i+1,row['revision'])
        if structured['items']:
            before = structured['items'][-1]['id']
        position += PAGE
        if len(structured['items'])<PAGE:
            position = max(position,out['sql_total'])
    by_id = defaultdict(list)
    for p in points:
        by_id[p['id']].append(p)
    ranked = []
    ids = (sql.keys() | by_id.keys()) - excluded - delivered.keys()
    semantic = visual and not (image or ref) and q.min_score is None
    _,margin,auxiliary = SEMANTIC_LIMITS[bailian.DIM]
    candidates = []
    for row in visible(catalog,ids):
        i = row['id']
        revision = row.get('revision')
        matches = {}
        for p in by_id[i]:
            if revision and p['revision']==revision:
                matches.setdefault(p['frame'],p)
        order,version = sql.get(i,(None,None))
        if version and revision!=version:
            order = None
        multi = row.get('type')=='video' and len(row.get('shots') or ())>=2
        score = semantic_scores(matches,multi_frame=multi,floor_fill=auxiliary) if semantic else -1
        candidates.append((row,order,matches,score))
    # Compute the relative floor only after visibility and revision checks.
    floor = max((c[3] for c in candidates), default=-1) - margin
    for row,order,matches,score in candidates:
        if semantic:
            matches = {n:dict(p,score=min(score,p['score'])) for n,p in matches.items()
                       if min(score,p['score']) >= max(q_minimum(q),floor)}
        if order or matches:
            hit = candidate(row,order,matches,q,tax,rows,seed_product,clues,
                            target or not visual,preferences,bool(q.similar or image))
            if hit:
                ranked.append(hit)
    ranked.sort(key=lambda r:r[0])
    if delivered and q.distinct in ('product','style'):
        history.extend(visible(catalog,delivered))
    kept = list(distinct_discovery((row for _,row in ranked),q.distinct,history))
    sections = ('items','suspected','references')
    counts = [0,0,0]
    delivered = delivered.copy()
    for item in kept:
        group = GROUP[item['group']]
        counts[group] += 1
        if counts[group]<=q.limit:
            out[sections[group]].append(item)
            delivered[item['id']] = group
    verified = counts[0]+sum(v==0 for v in delivered.values())-len(out['items'])
    more_sql = position < out['sql_total']
    if q.asset_id:
        out['sql_total'] = verified
    out.update(verified_count=verified,shortfall=q.limit-len(out['items']),
               total=verified if relation or q.distinct in ('product','style') else max(verified,out['sql_total']),
               projection_difference=not more_sql and any('mysql' not in i['sources']
                                                       for i in kept if GROUP[i['group']]==0))
    if q.sku and not verified:
        out['degraded'].append('no_verified_sku')
    if out['degraded']:
        out['status'] = 'degraded' if structural or points else 'unavailable'
    if more_sql or max(counts)>q.limit:
        remaining = {i['id'] for i in kept if i['id'] not in delivered}
        meta = {k:out[k] for k in ('sql_total','truncated','degraded','cache_hit') if k in out}
        out['next_cursor'] = snapshot(fingerprint,(
            [p for p in points if p['id'] in remaining],{i:sql[i] for i in remaining if i in sql},
            position,delivered,meta,before))
    return out
