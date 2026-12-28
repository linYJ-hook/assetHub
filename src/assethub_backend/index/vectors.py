"""Durable, opt-in indexing. No historical discovery."""
import base64, hashlib, http.client, json, os, subprocess, tempfile, time, logging
from contextlib import closing
from pathlib import Path
from assethub_backend.providers import bailian as sf
from assethub_backend.media import filmstrip
from assethub_backend.search import grouping
from assethub_backend.operations import ingest_events as ev
from assethub_backend.operations import billing
from assethub_backend.analysis import keyframes
from assethub_backend.media import media_contract as mc

from assethub_backend.catalog.native import catalog as read_catalog, MEDIA as STORE
BASE='/collections/'+sf.COLLECTION+'/points'
log=logging.getLogger('uvicorn.error')

from assethub_backend.storage.resources_local import local_request

def qdrant(route,body,method='POST'):
    res=local_request(6333,method,BASE+route,json.dumps(body).encode(),{'Content-Type':'application/json'})
    if res.status!=200:raise RuntimeError('Qdrant '+str(res.status))
    return json.loads(res.data)['result']

def catalog(ref,mode='index'):
    return read_catalog(ref,mode)

def media(path,extension):
    p=Path(path).resolve(strict=True)
    if not p.is_relative_to(STORE) or p.suffix.lower()!=extension:
        raise ValueError('invalid preview')
    return p

def init(db,recover=True):
    if getattr(db,'mysql',False):
        if recover:db.execute("UPDATE vectors SET status='queued' WHERE status='running'")
        return
    db.execute("""CREATE TABLE IF NOT EXISTS vectors(
        ref INTEGER PRIMARY KEY, status TEXT NOT NULL, attempts INTEGER DEFAULT 0,
        due REAL DEFAULT 0, detail TEXT DEFAULT '', updated REAL NOT NULL,
        revision TEXT DEFAULT '', points INTEGER DEFAULT 0)""")
    if 'metadata_hash' not in [r[1] for r in db.execute('PRAGMA table_info(vectors)')]:
        db.execute("ALTER TABLE vectors ADD COLUMN metadata_hash TEXT NOT NULL DEFAULT ''")
    if recover:db.execute("UPDATE vectors SET status='queued' WHERE status='running'")

def enqueue(db,ref):
    db.execute("INSERT OR IGNORE INTO vectors(ref,status,updated) VALUES (?,'queued',?)",(ref,time.time()))

def purge(ref):
    qdrant('/delete?wait=true',{'filter':{'must':[{'key':'asset_id','match':{'value':ref}}]}})

def records(root,a,*,v2=False):
    """Build points only. A future isolated rebuild can request the v2 profile."""
    ref=a['id']
    result=[]
    metadata=mc.frame_payloads(a)
    with tempfile.TemporaryDirectory() as td:
        frames=[]
        if a.get('video'):
            args=(media(a['video'],'.mp4'),Path(td))
            from assethub_backend.analysis.frame_stage import reuse
            frames=reuse(root,a)
            if not frames:
                version=max((s.get('sampling') or 1 for s in a['shots']),default=1)
                pinned=all(s.get('frame_side') for s in a['shots'])
                if version==4 or (version in (2,3) and pinned):
                    from assethub_backend.analysis import scenes
                    rate=scenes.RATE if version==4 else 2
                    ticks=[s['seconds']*rate for s in sorted(a['shots'],key=lambda s:s['n'])]
                    if any(t!=int(t) for t in ticks):raise ValueError('invalid scene timestamp')
                    digest=a['shots'][0].get('frame_source_digest')
                    original=scenes.local_original(args[0],STORE,ref,digest) if digest else None
                    def replay(source):
                        return scenes.render(*args,[int(t) for t in ticks],original=source,
                                             side=a['shots'][0].get('frame_side',512),rate=rate)
                    frames=replay(original)
                    # The first render may have fallen back to the proxy even with a valid original.
                    if original and any(hashlib.sha256(p.read_bytes()).hexdigest()!=s.get('frame_sha256')
                                        for p,s in zip(frames,sorted(a['shots'],key=lambda s:s['n']))):
                        frames=replay(None)
                elif version==3:
                    frames=keyframes.extract(*args,legacy=False,motion=True)
                    if [int(f.stem)/2 for f in frames]!=[s.get('seconds') for s in a['shots']]:
                        raise ValueError('video sampling mismatch')
                elif version==2:frames=keyframes.extract(*args,legacy=False)
                else:frames=keyframes.extract(*args)
        shots={s['n']:s for s in a['shots']}
        inputs=[]
        if any(s.get('frame_sha256') for s in shots.values()):
            if len(frames)!=len(shots):raise ValueError('missing video frames')
            for n,path in enumerate(frames,1):
                img=base64.b64decode(sf.preview(path,generated=True))
                if hashlib.sha256(img).hexdigest()!=shots[n].get('frame_sha256'):
                    raise ValueError('video frame digest mismatch')
                inputs.append(img)
        if frames and a.get('video') and filmstrip.sampled(a):
            try:
                filmstrip.save(a,frames)
                ev.event('keyframes','ready',count=len(frames))
            except Exception as exc:
                ev.event('keyframes','failed',error=type(exc).__name__)
                log.warning('review ref=%s error=%s',ref,type(exc).__name__)
        if not frames:
            frames=[media(a['preview'],'.jpg')]
        for n,path in enumerate(frames,1):
            shot=shots.get(n,{})
            img=inputs[n-1] if inputs else base64.b64decode(sf.preview(path))
            if v2:
                visual,_=sf.embed_v2(root,img,'image',ref,products=shot.get('products') or ())
            else:
                visual,_=sf.embed(root,img,'image',ref)
            payload=dict(asset_id=ref,frame=n,seconds=shot.get('seconds'),type=a['type'],model=sf.EMBED,
                         revision=a['revision'],trashed=False,**metadata.get(n,{}))
            if a.get('video'):
                from assethub_backend.analysis.scenes import seconds
                if (t:=seconds(path)) is not None:payload['seconds']=t
            result.append(dict(id=ref*1000+n,payload=payload,vector=dict(visual=visual)))
    return result

def index(root,ref,previous):
    rows=catalog(ref)
    if not rows or rows[0]['type'] not in ('image','video'):
        purge(ref)
        return 'removed',previous,0
    a=rows[0]
    if a['id']!=ref or (previous and previous!=a['revision']):
        purge(ref)
        return 'stale',previous,0
    if not a.get('preview'): raise FileNotFoundError()
    points=records(root,a)
    check=catalog(ref)
    if not check or check[0]['revision']!=a['revision']:
        purge(ref)
        return 'removed',a['revision'],0
    qdrant('?wait=true',{'points':points},'PUT')
    if len(points)<8:
        qdrant('/delete?wait=true',{'points':[ref*1000+i for i in range(len(points)+1,9)]})
    from assethub_backend.analysis.frame_stage import release
    release(root,a)
    return 'ready',a['revision'],len(points)

def once(connect,root,target=None):
    with closing(connect()) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT * FROM vectors WHERE status IN ('queued','retry') AND due<=? AND (? IS NULL OR ref=?) ORDER BY due,ref LIMIT 1",(time.time(),target,target)).fetchone()
            if not row:return False
            ref=row['ref']
            n=row['attempts']+1
            db.execute("UPDATE vectors SET status='running',updated=? WHERE ref=?",(time.time(),ref))
        due,detail,revision,count=0,'',row['revision'],0
        try:
            with ev.trace(root,ref,'index',attempt=n):
                status,revision,count=index(root,ref,revision)
                ev.event('qdrant',status,points=count)
        except billing.BudgetLimit:
            status,detail,due='retry','BudgetLimit',billing.next_day()
            n-=1
        except Exception as e:
            detail=type(e).__name__
            log.warning('vector ref=%s error=%s',ref,detail)
            status='failed'
            if n<=3 and not isinstance(e,(sf.InvalidResponse,sf.RejectedRequest,sf.ConfigurationError)):
                status,due='retry',time.time()+(5,20,60)[n-1]
        with db:
            with ev.trace(root,ref,'index_result'):
                ev.event('vector_job',status,attempt=n,error=detail,next_attempt=due)
            db.execute("UPDATE vectors SET metadata_hash='',status=?,attempts=?,due=?,detail=?,revision=?,points=?,updated=? WHERE ref=?",
                (status,n,due,detail,revision,count,time.time(),ref))
    return True

def reconcile(connect):
    assets=[]
    with closing(connect()) as db:
        rows=db.execute("SELECT ref,revision,status,points,metadata_hash FROM vectors WHERE status IN ('ready','removed') AND revision!=''").fetchall()
        if not rows:return
        for pos in range(0,len(rows),100):
            chunk=rows[pos:pos+100]
            live={a['id']:a for a in catalog(':'.join(str(r['ref']) for r in chunk),'batch')}
            assets.extend(live.values())
            for r in chunk:
                ref=r['ref']
                a=live.get(ref)
                unchanged=a and a['revision']==r['revision']
                if r['status']=='ready' and not unchanged:
                    purge(ref)
                    with db:db.execute("UPDATE vectors SET status='removed',points=0,updated=? WHERE ref=?",(time.time(),ref))
                elif r['status']=='removed' and unchanged:
                    with db:db.execute("UPDATE vectors SET status='queued',attempts=0,due=0,updated=? WHERE ref=?",(time.time(),ref))
                elif unchanged:
                    sync_payload(db,r,a)
    grouping.build(assets)

def sync_payload(db,row,a):
    frames=mc.frame_payloads(a)
    digest=mc.metadata_digest(frames)
    if digest==row['metadata_hash']:return
    for n in range(1,row['points']+1):
        data=frames.get(n,dict(tags=a['tags'],orientation=None,garments=[],people=[],products=[],observations=[],has_products=False,has_outfit=False,**{k:[] for k in mc.FRAME}))
        # Clear obsolete observations on an actual metadata change only. Avoid
        # invalidating every historical payload just to add an empty list.
        data=dict(data)
        data.setdefault('observations',[])
        pid=row['ref']*1000+n
        where=dict(must=[{'has_id':[pid]},mc.match_term('revision',row['revision']),
                         mc.match_term('model',sf.EMBED),mc.match_term('asset_id',row['ref']),mc.match_term('frame',n)])
        qdrant('/payload?wait=true',dict(filter=where,payload=dict(data,projection_hash=digest)))
    ids=[row['ref']*1000+n for n in range(1,row['points']+1)]
    if not ids:return
    current=qdrant('',dict(ids=ids,with_vector=False,with_payload=['revision','projection_hash']))
    if {hit['id'] for hit in current if hit['payload'].get('revision')==row['revision']
        and hit['payload'].get('projection_hash')==digest}!=set(ids):return
    with db:
        db.execute("UPDATE vectors SET metadata_hash=? WHERE ref=? AND revision=? AND status='ready' AND metadata_hash=?",
                   (digest,row['ref'],row['revision'],row['metadata_hash']))

def rank(root,request):
    filters=request['filter']
    usage=None
    if request['similar']:
        ref=request['similar']
        pid=ref*1000+request['frame']
        hits=qdrant('',dict(ids=[pid],with_vector=False,with_payload=True))
        if not hits or not valid(hits[0],{str(ref):request['revision']}):
            raise LookupError('Reference unavailable')
        vector=pid  # Query by point ID without shipping the embedding twice.
    else:
        kind='image' if request.get('image') else 'text'
        value=base64.b64decode(request['image'],validate=True) if kind=='image' else request['semantic'].encode()
        # A cold query without candidates must not incur a cloud charge.
        if not sf.embedding_file(root,value,kind).exists() and not qdrant('/count',dict(filter=filters,exact=True))['count']:
            return dict(points=[],cache_hit=None)
        vector,usage=sf.embed(root,value,kind,**({'cache_only':True} if request.get('cache_only') else {}))
    body=dict(query=vector,using='visual',limit=request['limit'],offset=request['offset'],
              with_payload=['asset_id','frame','revision','trashed','model'],filter=filters)
    points=[]
    raw=qdrant('/query',body)['points']
    for position,hit in enumerate(raw,request['offset']+1):
        p=hit.get('payload') or {}
        if type(p.get('asset_id')) is not int or type(p.get('frame')) is not int or not 1<=p['frame']<=8:
            continue
        if valid(hit,{str(p['asset_id']):p.get('revision')}):
            points.append(dict(rank=position,id=p['asset_id'],frame=p['frame'],revision=p['revision'],score=round(hit['score'],6)))
    return dict(points=points,cache_hit=usage is None,has_more=len(raw)==request["limit"])

def valid(hit,revisions):
    p=hit['payload']
    return (not p.get('trashed') and p.get('model')==sf.EMBED and p.get('revision')
            and p['revision']==revisions.get(str(p['asset_id'])) and hit['id']==p['asset_id']*1000+p['frame'])
