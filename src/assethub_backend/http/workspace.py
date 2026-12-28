from pathlib import Path
import json,io,zipfile
from fastapi import Query,Request,HTTPException,UploadFile,Depends
from fastapi.responses import FileResponse,HTMLResponse,Response,RedirectResponse
from starlette.concurrency import run_in_threadpool
from assethub_backend.catalog import native
from assethub_backend.http import operations
from assethub_backend.ingest import ingress
from assethub_backend.media import media_contract
BASE=Path(__file__).resolve().parents[3]
STATIC=BASE/'web'
CLI=BASE/'cli'
SKILL=BASE/'skills'

def manage(request:Request):
    if request.headers.get('origin') != 'http://' + request.headers['host']:
        raise HTTPException(403,'请从本机素材库页面操作')

def validate(rows,a):
    tax=media_contract.dictionary()
    tags=set(a['tags'])
    if not isinstance(rows,list) or len(rows)>192:raise HTTPException(422)
    for row in rows:
        if not isinstance(row,list) or len(row) not in (4,5):raise HTTPException(422)
        kind,color,person,frame=row[:4]
        if not isinstance(kind,str) or not isinstance(color,str) or kind not in tags or (color and color not in tags) or kind==color or any(type(n)!=int or n<1 or n>999 for n in (person,frame)):raise HTTPException(422)
        if frame not in {s['n'] for s in a['shots']}|({1} if not a['shots'] else set()):raise HTTPException(422)
        group=next((g for g,names in tax['categories'].items() if media_contract.normalize(tax,'单品',kind) in names),None)
        tone=media_contract.normalize(tax,'颜色',color)
        if not group or tone and tone not in tax['colors'] and not any(tone in v for v in tax['colors'].values()):raise HTTPException(422)
        if len(row)==5:
            if not isinstance(row[4],dict):raise HTTPException(422)
            for k,v in row[4].items():
                values=tax['colors'].get(tone,[]) if k=='细分色' else tax['attributes'].get(k,[])
                if v not in values or (k in tax['applies'] and group not in tax['applies'][k]):raise HTTPException(422)

def mutate(action,form):
    with native.db() as c:
        if action=='relations':
            ref=int(form['id'])
            c.execute("SELECT doc FROM asset WHERE id=%s AND deleted IS NULL AND state='ready' FOR UPDATE",(ref,))
            found=c.fetchone()
            if not found:raise HTTPException(409)
            doc=json.loads(found['doc'])
            rows=json.loads(form['rows'])
            validate(rows,doc)
            doc.update(links=rows,source='人工校对')
            c.execute('UPDATE asset SET doc=%s WHERE id=%s',(native.dump(doc),ref))
            native.event(c,ref,'relations')
            return dict(rows=rows)
        if action not in ('confirm-trash','restore') or form.get('confirmation')!=('trash' if action=='confirm-trash' else 'restore'):raise HTTPException(400)
        ids=json.loads(form['trash_ids'])
        if not isinstance(ids,list) or not 1<=len(ids)<=100 or not all(type(i)==int and i>0 for i in ids):raise HTTPException(422)
        changed=[]
        for ref in sorted(set(ids)):
            if action=='restore':c.execute('UPDATE asset SET deleted=NULL WHERE id=%s AND deleted IS NOT NULL',(ref,))
            else:c.execute("UPDATE asset SET deleted=NOW(6) WHERE id=%s AND deleted IS NULL AND state NOT IN ('queued','processing')",(ref,))
            if c.rowcount:
                native.event(c,ref,action)
                changed.append(ref)
        return dict(deleted=changed,synced=False)

def package(name,setup,limit,output):
    choices={'cli':'CLI','skill':'Codex','workbuddy':'WorkBuddy'}
    if name not in choices or not 1<=limit<=100 or output not in ('.','downloads','assets'):raise HTTPException(400)
    if setup:
        full='AssetHub-'+choices[name]+'-Setup'
        suffix='-'+str(limit)+'-'+('current' if output=='.' else output) if name=='cli' else ''
        installer=CLI/'windows'/(full+'.exe')
        if not installer.is_file():
            raise HTTPException(503,'安装程序尚未构建，请下载 ZIP')
        return FileResponse(installer,filename=full+suffix+'.exe',media_type='application/octet-stream')
    if name=='cli':
        root=CLI
        files=['assethub.py','assethub.cmd','README.md','install.ps1']
    else:
        root=SKILL
        adapter='workbuddy/assethub/SKILL.md' if name=='workbuddy' else 'assethub/SKILL.md'
        files=[adapter,'install-skill.ps1','COMMON.md','loader.md']
        files.extend('references/'+p.name for p in sorted((SKILL/'references').glob('*.md')))
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:
        for f in files:z.write(root/f,f)
        if name=='cli':z.writestr('assethub.settings.json',native.dump(dict(limit=limit,output=output)))
    return Response(buf.getvalue(),media_type='application/zip',headers={'Content-Disposition':f'attachment; filename="AssetHub-{name}.zip"'})

from pydantic import BaseModel, Field
from typing import Literal
from assethub_backend.catalog import search_index


class Browse(BaseModel):
    query: str = Field(default='',max_length=400)
    media: Literal['','图片','视频','其他']=''
    filters: dict[str,list[str]]=Field(default_factory=dict,max_length=80)
    clauses: list[dict[str,str]]=Field(default_factory=list,max_length=4)
    order: int=Field(default=0,ge=0,le=2)
    offset: int=Field(default=0,ge=0)


def decorate(data):
    for a in data:
        i=a['id']
        ready=a['state']=='ready'
        for shot in a['shots']:
            for product in media_contract.searchable_products(shot.get('products') or []):
                product['style_family']=search_index.style_family(product)
        a.update(thumb=f'/catalog?image={i}&edge=384',detail=f'/catalog?image={i}&edge=768',
            ext=a['ext'].upper(),edit=True,deletable=a['state'] not in ('queued','processing'),
            clip=f'/catalog?clip={i}' if a['type']=='video' and native.files(dict(id=i,ext='mov'))['video'].is_file() else '')
        if not ready:a['source']={'processing':'处理中','queued':'待处理','failed':'处理失败'}.get(a['state'],'未完成')


def web_items(ids):
    if not ids:
        return []
    data=native.catalog(':'.join(map(str,ids)),'web')
    decorate(data)
    lookup={x['id']:x for x in data}
    return [lookup[i] for i in ids if i in lookup]


def register(api,history):
    from assethub_backend.taxonomy import resolve

    @api.get('/api/v1/tags/summary')
    def summary():
        from assethub_backend.taxonomy.normalize import stamp
        return dict(taxonomy=resolve.summary(),schema=stamp(),filters=media_contract.CLOTH|media_contract.PRODUCT|media_contract.FRAME,
                    scopes=['any','product','outfit'],modes=['auto','exact','registered'])

    def page(fn,*args):
        try:return fn(*args)
        except ValueError as e:raise HTTPException(422,str(e)) from None

    @api.get('/api/v1/taxonomy/categories')
    def categories(q:str=Query('',max_length=100),parent_gid:str|None=None,limit:int=8,cursor:int=0,version:str|None=None):
        return page(resolve.lookup,q,parent_gid,limit,cursor,version)

    @api.get('/api/v1/taxonomy/attributes')
    def attributes(category_gid:str,limit:int=8,cursor:int=0,version:str|None=None):
        return page(resolve.attributes,category_gid,limit,cursor,version)

    @api.get('/api/v1/tags/observed')
    def observed(label:str='',limit:int=Query(8,ge=1,le=50),cursor:int=Query(0,ge=0)):
        sql='''SELECT DISTINCT t.scope,t.label,t.val FROM asset_tag t JOIN asset a ON a.id=t.asset_id
               WHERE t.scope IN ('observed','product') AND a.deleted IS NULL AND a.state='ready' '''
        with native.read_db() as c:
            c.execute(sql+(' AND t.label=%s' if label else '')+' ORDER BY t.scope,t.label,t.val LIMIT %s OFFSET %s',
                      ([label] if label else [])+[limit+1,cursor])
            rows=c.fetchall()
        return dict(items=rows[:limit],truncated=len(rows)>limit,next_cursor=cursor+limit if len(rows)>limit else None)

    @api.get('/settings')
    @api.get('/directories')
    def preferences():
        return FileResponse(STATIC/'settings.html')

    @api.post('/browse',dependencies=[Depends(manage)])
    def browse_page(request:Browse):
        if sum(map(len,request.filters.values()))>500 or any(len(row)>15 for row in request.clauses):
            raise HTTPException(422)
        with native.db() as c:
            page=search_index.web_page(c,request)
        page['items']=web_items(page.pop('ids'))
        return page

    @api.get('/related/{ref}')
    def related_items(ref:int,after:int=0):
        from assethub_backend.search.grouping import strict_match,STYLE_SOURCES,vector_scores
        seeds=web_items([ref])
        if not seeds:return []
        seed=seeds[0]
        keys={k for k,v in seed.get('clues',{}).items() if v in STYLE_SOURCES}
        with native.db() as c:
            c.execute("""SELECT DISTINCT b.asset_id FROM asset_tag a JOIN asset_tag b
                ON a.scope=b.scope AND a.label=b.label AND a.val=b.val
                WHERE a.scope='clue' AND a.asset_id=%s AND b.asset_id<>%s
                AND b.asset_id>%s ORDER BY b.asset_id LIMIT 100""",(ref,ref,after))
            ids=[r['asset_id'] for r in c.fetchall()]
        items=web_items(ids)
        scores=vector_scores(seed,items)
        for item in items:
            item['strict_matches']={}
            if not keys.intersection(item.get('clues',{})):continue
            products=[p for f in item['shots'] for p in f.get('products') or []]
            for frame in seed['shots']:
                for i,p in enumerate(frame.get('products') or []):
                    hits=[j for j,q in enumerate(products) if strict_match(seed,p,item,q,scores.get(item['id']))]
                    if hits:item['strict_matches'][f"{frame['n']}/{i}"]=hits
        return items

    @api.get('/connect')
    def connect(request:Request,package_name:str='',limit:int=10,output:str='.'):
        q=request.query_params
        if 'check' in q:return dict(ok=True,dictionary=media_contract.dictionary()['version'])
        if 'package' in q:return package(q['package'],'setup' in q,limit,output)
        page=(STATIC/'connect.html').read_text(encoding='utf8')
        return HTMLResponse(page.replace('{{VECTOR_COLLECTION}}',operations.bailian.COLLECTION))
    @api.get('/ui/{file}')
    def ui(file:str):
        if file not in ('library.js','library.css','connect.js','connect.css','tools.js','settings.js','settings.css'):raise HTTPException(404)
        media_type='text/javascript' if file.endswith('.js') else 'text/css'
        return FileResponse(STATIC/file,media_type=media_type)
    @api.get('/imports')
    def imports():
        return FileResponse(STATIC/'imports.html')
    @api.post('/imports',dependencies=[Depends(manage)])
    def batch(payload:dict):
        return operations.batch_request(payload)
    @api.get('/library')
    def library():
        page=(STATIC/'library.html').read_text(encoding='utf8')
        return HTMLResponse(page.replace('@@DICT@@',native.dump(media_contract.dictionary()).replace('<',r'\u003c')))
    @api.get('/catalog')
    def browse(offset:int=0,events:int=0,image:int=0,clip:int=0,edge:int=384,frame:int|None=None):
        if events:
            return history(events)
        if image or clip:
            ref=image or clip
            if ref<1:raise HTTPException(404)
            rows=native.catalog(ref,'index')
            if not rows:raise HTTPException(404)
            if frame is not None:return RedirectResponse(f'/api/v1/assets/{ref}/preview?frame={frame}')
            path=native.files(rows[0])['video' if clip else 'thumb' if edge==384 else 'preview']
            if not path.is_file():raise HTTPException(404)
            return FileResponse(path)
        if offset<0:raise HTTPException(400)
        with native.db() as c:
            c.execute('SELECT id FROM asset WHERE deleted IS NULL ORDER BY id DESC LIMIT 101 OFFSET %s',(offset,))
            ids=[str(r['id']) for r in c.fetchall()]
        data=native.catalog(':'.join(ids[:100]),'web') if ids else []
        decorate(data)
        return dict(items=data,next=offset+100 if len(ids)>100 else None)
    @api.post('/catalog',dependencies=[Depends(manage)])
    async def edit_catalog(request:Request):
        async with request.form(max_fields=10,max_files=0) as form:
            try:return await run_in_threadpool(mutate,request.headers.get('x-assethub'),form)
            except (KeyError,ValueError,TypeError):raise HTTPException(422)
    @api.get('/trash')
    def trash():
        with native.db() as c:
            c.execute('SELECT id,doc FROM asset WHERE deleted IS NOT NULL ORDER BY deleted DESC LIMIT 100')
            return [dict(id=r['id'],title=json.loads(r['doc'])['title']) for r in c.fetchall()]
    @api.post('/upload',dependencies=[Depends(manage)])
    def upload(file:UploadFile):
        return ingress.upload(file,operations.admit_image)
    @api.post('/retry/{ref}',dependencies=[Depends(manage)])
    def retry(ref:int):
        if ref<1 or not native.catalog(ref):raise HTTPException(404)
        return operations.retry_job(ref)
