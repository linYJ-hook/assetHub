"""Transactional search projection. The asset document remains the source of truth."""
from collections import defaultdict
import json
import re
from assethub_backend.media import media_contract as mc

TAX = mc.dictionary()
OBJECT = mc.CLOTH | mc.PRODUCT
FIELDS = set(OBJECT.values())
MEDIA = {'image':'图片','video':'视频','other':'其他'}
VOCAB = {
    '场景':'室内 室外 户外 街头 商场 影棚 自然 家居 办公室 海边 街景',
    '主体':'人物 男性 女性 多人 单人 腿部 手部 脚部 面部 模特 静物 商品',
    '动作':'站立 坐姿 行走 奔跑 蹲姿 转身 平铺',
    '方向':'方形 横向 纵向 竖向 横版 竖版 横图 竖图 正方形 横屏 竖屏',
}
LABELS = {v:k for k,words in VOCAB.items() for v in words.split()}
CATEGORIES = {v:k for k,values in TAX['categories'].items() for v in values}
SHADES = {v:k for k,values in TAX['colors'].items() for v in values}
for key, values in (TAX['facets'] | {'细分色':list(SHADES)} | TAX['attributes'] |
                    {'单品':list(CATEGORIES),'颜色':list(TAX['colors'])}).items():
    for value in list(values)+list(TAX['aliases'].get(key,{})):
        LABELS[value]=key


def style_family(product):
    # Facets describe broad construction, never an identity or a free-form caption.
    cut=product.get('cut') or ''
    strap=product.get('strap')
    if product.get('category')!='上装':return cut
    if '不对称' in cut or '斜肩' in cut or strap=='单肩':return '斜肩'
    if '抹胸' in cut or strap=='无肩带':return '抹胸'
    if '工字' in cut:return '工字'
    if '挂脖' in cut or strap=='挂脖':return '挂脖'
    if '一字肩' in cut or product.get('neckline')=='一字领':return '一字肩'
    return product.get('neckline') or product.get('sleeve') or product.get('fit') or ''


def update(c, ref):
    c.execute('DELETE FROM asset_search WHERE asset_id=%s',(ref,))
    c.execute('SELECT * FROM asset WHERE id=%s AND deleted IS NULL',(ref,))
    row=c.fetchone()
    if not row:
        return
    doc=json.loads(row['doc'])
    asset=mc.describe(dict(doc,id=ref,type=row['kind']),TAX)
    original={shot['n']:shot for shot in doc['shots']}
    live=next((shot['live_key'] for shot in doc['shots'] if shot.get('live_key')),None)
    scoped={v for shot in doc['shots'] for values in shot['fields'].values() for v in values}
    for item,color,_,_,*extra in doc['links']:
        scoped.update([item,color])
        if extra:
            scoped.update(extra[0].values())
    words=[str(ref),'#'+str(ref),doc['title'],*doc['tags']]
    web=[*words,doc.get('filename',''),MEDIA[row['kind']],row['ext'].upper()]
    web.extend(color+kind for kind,color,*_ in doc['links'])
    tags=set()
    shots=[]
    objects=[]
    for key in doc.get('clues',{}):
        tags.add((ref,0,'clue','key',key))
    for f in asset['frames']:
        n=f['n']
        shots.append((ref,n,f['seconds'],len(f['products'])))
        def add(label,value,scope='web'):
            if value:
                tags.add((ref,n,scope,label,value))
        add('格式',row['ext'].upper())
        for v in doc['tags']:
            if v in scoped or v in (MEDIA[row['kind']],row['ext'].upper()):
                continue
            label=LABELS.get(v,'其他')
            value=TAX['aliases'].get(label,{}).get(v,v)
            if label=='单品':
                add('品类',CATEGORIES.get(value))
            if value in SHADES:
                add('颜色',SHADES[value])
                add('细分色',value)
            else:
                add('画面色调' if v.endswith('色调') else label,value)
        for k,values in f['fields'].items():
            for v in values:
                add(k,v,'frame')
        fields=original.get(n,{}).get('fields',{})
        if not fields.get('商品构成'):
            add('商品构成','未确认')
        for k,values in fields.items():
            for v in values:
                add(k,v,'observed')
            label={'画面主体':'主体','服装':'单品','配饰':'单品','服装颜色':'颜色'}.get(k,k)
            for v in values:
                add(label,TAX['aliases'].get(k,{}).get(v,v))
        main=f['outfit']+mc.searchable_products(f['products'])
        for ordinal,it in enumerate(main+f.get('observations',[])):
            words.extend(v for v in it.values() if isinstance(v,str))
            attrs={OBJECT[k]:v for k,v in it.items() if k in OBJECT and v}
            if ordinal>=len(f['outfit']):
                family=style_family(it)
                if family:
                    attrs['款式组']=family
                    add('款式',family)
                if it.get('cut'):web.append(it['cut'])
            extra={k:it[k] for k in ('category_gid','ancestor_gids','attributes','classification_status',
                   'dictionary_version','source_namespace','trusted','style_id','product_id','variant_id','sku') if it.get(k)}
            # Person 0 represents a non-worn partial observation, never an outfit or standalone item.
            person=0 if ordinal>=len(main) else it.get('person')
            objects.append((ref,n,ordinal,person,json.dumps(attrs|extra)))
            for k,v in attrs.items():
                if k=='款式组':continue
                if k!='款式':add(k,v)
                if len(f['outfit'])<=ordinal<len(main):
                    add(k,v,'product')
    web.extend(v for _,_,scope,_,v in tags if scope=='web')
    c.execute('INSERT INTO asset_search VALUES(%s,%s,%s,%s,%s,%s,%s)',
              (ref,row['kind'],row['duration'],asset['orientation'],' '.join(words).lower(),' '.join(web).lower(),live))
    c.executemany('INSERT INTO asset_shot VALUES(%s,%s,%s,%s)',shots)
    if objects:
        c.executemany('INSERT INTO asset_object VALUES(%s,%s,%s,%s,%s)',objects)
    if tags:
        c.executemany('INSERT INTO asset_tag VALUES(%s,%s,%s,%s,%s)',list(tags))


def backfill():
    from assethub_backend.catalog import native
    while True:
        with native.db() as c:
            c.execute("""SELECT a.id FROM asset a LEFT JOIN asset_search s ON a.id=s.asset_id
                         WHERE a.deleted IS NULL AND s.asset_id IS NULL LIMIT 100 FOR UPDATE""")
            rows=c.fetchall()
            if not rows:
                return
            for row in rows:
                update(c,row['id'])


def object_match(rows, product, params, partial=False, allow_aliases=False):
    # Each alias selects a different garment of one person in this frame.
    aliases=[]
    tests=[]
    for i,attrs in enumerate(rows or [{}]):
        name=f'o{i}'
        aliases.append('asset_object '+name)
        tests.extend([f'{name}.asset_id=f.asset_id',f'{name}.frame_no=f.frame_no'])
        if product:
            tests.append(f'({name}.person IS NULL OR {name}.person=0)' if partial else f'{name}.person IS NULL')
        elif not i:
            tests.append('o0.person>0')
        else:
            tests.append(f'{name}.person=o0.person')
            tests.extend(f'{name}.ordinal<>o{j}.ordinal' for j in range(i))
        for label,values in attrs.items():
            choices=[f'JSON_CONTAINS({name}.attrs,%s)' for _ in values]
            params.extend(json.dumps({label:v}) for v in values)
            if allow_aliases and label=='ancestor_gids':
                # Older projections store the raw name only in keywords. The
                # evidence pass verifies the exact alias on this same subject.
                from assethub_backend.taxonomy.resolve import branch_aliases
                names=branch_aliases(values[0][0])
                if names:
                    words=' OR '.join('LOCATE(%s,s.keywords)>0' for _ in names)
                    choices.append(f"(JSON_CONTAINS({name}.attrs,%s) AND ({words}))")
                    params.append(json.dumps({'classification_status':'pending'}))
                    params.extend(alias.lower() for alias in names)
            tests.append('('+' OR '.join(choices)+')')
    return 'EXISTS (SELECT 1 FROM '+','.join(aliases)+' WHERE '+' AND '.join(tests)+')'


def conditions(filters, rows, query, params, web=True, scope='any', facet=False, partial=False):
    clauses=[]
    exact=re.fullmatch(r'(?:!list|#)(\d+)',query,re.I) if web else None
    if exact:
        clauses.append('s.asset_id=%s')
        params.append(int(exact[1]))
    else:
        column='web_keywords' if web else 'keywords'
        for word in query.lower().split():
            clauses.append(f'LOCATE(%s,s.{column})>0')
            params.append(word)
    tests=[]
    for label,values in filters.items():
        tests.append("""EXISTS (SELECT 1 FROM asset_tag t WHERE t.asset_id=f.asset_id
            AND t.frame_no=f.frame_no AND t.scope=%s AND t.label=%s AND t.val IN %s)""")
        params.extend(['web' if web else 'frame',label,tuple(values)])
    product={k:v for k,v in filters.items() if k in FIELDS} if web else {}
    if rows or product or scope!='any':
        choices=[]
        if scope!='outfit' and len(rows)<=1:
            attrs=dict(product)
            if web and '款式' in attrs:
                attrs['款式组']=attrs.pop('款式')
            if rows:
                for k,values in rows[0].items():
                    attrs[k]=[v for v in values if k not in product or v in product[k]]
            if all(attrs.values()):
                choices.append(object_match([attrs],True,params,partial=partial and scope=='any',allow_aliases=partial))
        if scope!='product':
            outfit=object_match(rows,False,params,allow_aliases=partial) if rows or not web else '1'
            choices.append('(f.products=0 AND '+outfit+')' if web else outfit)
        tests.append('('+' OR '.join(choices or ['0'])+')')
    if tests:
        if facet:
            tests.append('f.frame_no=g.frame_no')
        clauses.append('EXISTS (SELECT 1 FROM asset_shot f WHERE f.asset_id=s.asset_id AND '+' AND '.join(tests)+')')
    return ' AND '.join(clauses) or '1'


def web_page(c, request):
    filters={k:v for k,v in request.filters.items() if v}
    rows=[{k:[v] for k,v in row.items() if v} for row in request.clauses if any(row.values())]
    params=[]
    where=conditions(filters,rows,request.query,params)
    c.execute('SELECT kind,COUNT(*) AS n FROM asset_search s WHERE '+where+' GROUP BY kind',params)
    counts={MEDIA[r['kind']]:r['n'] for r in c.fetchall()}
    counts['']=sum(counts.values())
    def restrict(sql,args):
        if request.media:
            args.append(next(k for k,v in MEDIA.items() if v==request.media))
            sql+=' AND s.kind=%s'
        return sql
    where=restrict(where,params)
    order=['s.asset_id DESC','s.asset_id ASC','s.duration DESC,s.asset_id DESC'][request.order]
    c.execute('SELECT asset_id FROM asset_search s WHERE '+where+' ORDER BY '+order+' LIMIT 24 OFFSET %s',
              [*params,request.offset])
    ids=[r['asset_id'] for r in c.fetchall()]
    facets=defaultdict(dict)
    if not request.offset:
        for omit in [None,*filters]:
            args=[]
            remaining={k:v for k,v in filters.items() if k!=omit}
            sql=restrict(conditions(remaining,rows,request.query,args,facet=True),args)
            if omit:
                sql+=' AND g.label=%s'
                args.append(omit)
            elif filters:
                sql+=' AND g.label NOT IN %s'
                args.append(tuple(filters))
            c.execute("""SELECT g.label,g.val,COUNT(DISTINCT g.asset_id) AS n FROM asset_tag g
                         JOIN asset_search s ON s.asset_id=g.asset_id WHERE g.scope='web' AND """
                      +sql+' GROUP BY g.label,g.val',args)
            for r in c.fetchall():
                facets[r['label']][r['val']]=r['n']
    return dict(ids=ids,counts=counts,facets=facets)


def api_filter(q,rows):
    args=[]
    filters={label:[mc.normalize(TAX,label,getattr(q,k))] for k,label in mc.FRAME.items() if getattr(q,k)}
    attrs=[{OBJECT[k]:[v] for k,v in row.items()} for row in rows]
    required={}
    if getattr(q,'category_gid',''):
        if q.descendants:required['ancestor_gids']=[[q.category_gid]]
        else:required['category_gid']=[q.category_gid]
    if getattr(q,'sku',''):
        required.update(trusted=[True],sku=[q.sku])
    if getattr(q,'attributes',None):
        required['attributes']=[[dict(attribute_gid=k,value_gid=v) for k,v in
                                 (pair.split('=',1) for pair in q.attributes)]]
    if required:
        if not attrs:attrs.append({})
        attrs[0].update(required)
    scope='product' if getattr(q,'sku','') else ('outfit' if q.wear else q.scope)
    where=conditions(filters,attrs,q.query,args,False,scope,partial=getattr(q,'mode','legacy')!='legacy')
    if getattr(q,'mode','legacy')!='legacy':
        where+=" AND EXISTS (SELECT 1 FROM asset a WHERE a.id=s.asset_id AND a.deleted IS NULL AND a.state='ready')"
    if getattr(q,'asset_id',None):
        where+=' AND s.asset_id=%s'
        args.append(q.asset_id)
    for field in ('type','orientation'):
        value=getattr(q,field)
        if value:
            where+=' AND s.'+('kind' if field=='type' else field)+'=%s'
            args.append(value)
    return where,args


def filtered_documents(c,q,rows,keys):
    where,args=api_filter(q,rows)
    if keys:
        where+=""" AND EXISTS (SELECT 1 FROM asset_tag t WHERE t.asset_id=s.asset_id
                    AND t.scope='clue' AND t.label='key' AND t.val IN %s)"""
        args.append(tuple(keys))
    # Limit buffered driver rows while retaining one read snapshot.
    before=None
    while True:
        boundary=' AND s.asset_id<%s' if before is not None else ''
        c.execute("""SELECT a.id,a.revision,a.kind,a.ext,a.doc FROM asset_search s
                     JOIN asset a ON a.id=s.asset_id WHERE a.deleted IS NULL AND """
                  +where+boundary+' ORDER BY s.asset_id DESC LIMIT 256',
                  args if before is None else [*args,before])
        batch=c.fetchall()
        yield from batch
        if len(batch)<256:return
        before=batch[-1]['id']


def api_page(c,q,rows,excluded=(),seed=None,keys=()):
    where,args=api_filter(q,rows)
    if seed is not None:
        matches=[]
        if keys:
            matches.append("EXISTS (SELECT 1 FROM asset_tag t WHERE t.asset_id=s.asset_id AND t.scope='clue' AND t.label='key' AND t.val IN %s)")
            args.append(tuple(keys))
        if seed.get('trusted') is True and seed.get('source_namespace'):
            for k in ('style_id','product_id','variant_id'):
                if seed.get(k):
                    matches.append("EXISTS (SELECT 1 FROM asset_object o WHERE o.asset_id=s.asset_id AND JSON_CONTAINS(o.attrs,%s))")
                    args.append(json.dumps({j:seed[j] for j in ('trusted','source_namespace',k)}))
        where+=' AND ('+' OR '.join(matches or ['0'])+')'
    filtered=0
    if excluded:
        c.execute('SELECT COUNT(*) AS n FROM asset_search s WHERE '+where+' AND s.asset_id IN %s',
                  [*args,tuple(excluded)])
        filtered=c.fetchone()['n']
        where+=' AND s.asset_id NOT IN %s'
        args.append(tuple(excluded))
    c.execute('SELECT COUNT(*) AS n FROM asset_search s WHERE '+where,args)
    total=c.fetchone()['n']
    before=getattr(q,'_before_id',None)
    if before is not None:
        where+=' AND s.asset_id<%s'
        args.append(before)
    c.execute('SELECT asset_id FROM asset_search s WHERE '+where+' ORDER BY asset_id DESC LIMIT %s OFFSET %s',
              [*args,q.limit,0 if before is not None else q.offset])
    ids=[r['asset_id'] for r in c.fetchall()]
    pairs={}
    if ids and getattr(q,'mode','legacy')=='legacy':
        c.execute("""SELECT live_key,MIN(asset_id) AS low,MAX(asset_id) AS high
            FROM asset_search WHERE live_key IN
                (SELECT live_key FROM asset_search WHERE asset_id IN %s AND live_key IS NOT NULL)
            AND kind IN ('image','video') GROUP BY live_key
            HAVING COUNT(*)=2 AND COUNT(DISTINCT kind)=2""",(tuple(ids),))
        for row in c.fetchall():
            pairs[row['low']]=row['high']
            pairs[row['high']]=row['low']
    return (total,ids,pairs,filtered) if excluded else (total,ids,pairs)
