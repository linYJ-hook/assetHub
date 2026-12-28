"""Resumable directory scans. The broker carries only durable item IDs."""
import errno,json,os,time,stat
from datetime import datetime
from assethub_backend.catalog import native
from assethub_backend.storage import task_store
from contextlib import closing,contextmanager
from types import SimpleNamespace
from pathlib import Path
from fastapi import HTTPException
from assethub_backend.queue import job_service as s
from assethub_backend.queue import directories
from assethub_backend.operations import preferences
from assethub_backend.operations import throughput
from contextlib import ExitStack
from assethub_backend.ingest import ingress
from assethub_backend.ingest import shared_original as share
from assethub_backend.ingest import provenance
ROOT=share.ROOT
FORMATS=ingress.IMAGES|ingress.VIDEO

@contextmanager
def db():
    with closing(s.connect()) as c,c:
        yield c

def init():
    with db() as c:
        if getattr(c,'mysql',False):
            c.execute('SELECT id FROM runs LIMIT 1')
            return
        c.executescript("""
        CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY,folder TEXT,cap INTEGER,workers INTEGER,status TEXT,started REAL,ended REAL,skips INTEGER DEFAULT 0,error TEXT DEFAULT '',cut INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS dirs(id INTEGER PRIMARY KEY,run INTEGER,path TEXT,UNIQUE(run,path));
        CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY,run INTEGER,path TEXT,size INTEGER,mtime INTEGER,key TEXT,state TEXT,tries INTEGER DEFAULT 0,due REAL DEFAULT 0,ref INTEGER,error TEXT DEFAULT '',updated REAL,UNIQUE(run,path));
        CREATE INDEX IF NOT EXISTS item_state ON items(run,state,due);
        CREATE INDEX IF NOT EXISTS fingerprint ON items(path,size,mtime,state);
        CREATE INDEX IF NOT EXISTS last_path ON items(path,id);
        CREATE TABLE IF NOT EXISTS import_log(id INTEGER PRIMARY KEY,item INTEGER,at REAL,state TEXT,detail TEXT);
        CREATE INDEX IF NOT EXISTS item_log ON import_log(item);
        CREATE INDEX IF NOT EXISTS recent_items ON items(updated,state);
        CREATE INDEX IF NOT EXISTS recent_imports ON import_log(at,state);
        CREATE INDEX IF NOT EXISTS recent_jobs ON jobs(status,updated);
        CREATE INDEX IF NOT EXISTS recent_vectors ON vectors(status,updated);
        CREATE INDEX IF NOT EXISTS active_items ON items(state,run);

        """)
        directories.initialize(c)

def folder(path, storage=1):
    root=directories.root(storage)
    share.check_mount(root)
    if not isinstance(path,str) or len(path)>1024:raise ValueError('目录无效')
    p=root
    if not path:return p
    for name in path.split('/'):
        if name in ('','.','..') or any(ch in name for ch in (chr(92),':',chr(0))) or name.endswith((' ','.')):raise ValueError('请填写素材根目录下的相对路径')
        p=p/name
        if not stat.S_ISDIR(p.lstat().st_mode) or p.is_junction():raise ValueError('不可读取链接或文件')
    return p

def create(path,cap,workers,manifest=None,storage=1,preview=False,quick=False):
    if type(cap)!=int or not 1<=cap<=10000 or type(workers)!=int or not 0<=workers<=8:raise ValueError('批量或并发数超出限制')
    if manifest is None:folder(path,storage)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if c.execute("SELECT 1 FROM runs WHERE status NOT IN ('done','cancelled')").fetchone():raise ValueError('已有任务，请先完成或结束该任务')
        if c.execute('SELECT 1 FROM schedules WHERE storage=? AND enabled=0',(storage,)).fetchone():
            raise ValueError('该目录已停用')
        rid=c.execute("INSERT INTO runs(folder,cap,workers,status,started,storage,preview) VALUES(?,?,?,'running',?,?,?)",
                      (path,cap,workers,time.time(),storage,int(preview))).lastrowid
        if quick and not preview and manifest is None:
            c.execute("UPDATE runs SET quick=1,checkpoint=1 WHERE id=?",(rid,))
        if manifest is None:c.execute('INSERT INTO dirs(run,path) VALUES(?,?)',(rid,path))
        else:
            assert len(manifest)==cap
            c.executemany("INSERT INTO items(run,path,size,mtime,key,state,updated) VALUES(?,?,?,?,?,'pending',?)",[(rid,*r,time.time()) for r in manifest])
        return rid

def directory_entries(current,path):
    files,dirs=[],[]
    with os.scandir(current) as stream:
        for entry in sorted(stream,key=lambda e:e.name):
            if entry.name.startswith('.') or entry.is_symlink() or entry.is_junction():continue
            rel=(path+'/' if path else '')+entry.name
            if entry.is_dir(follow_symlinks=False):dirs.append(rel)
            elif Path(rel).suffix[1:].lower() in FORMATS and entry.is_file(follow_symlinks=False):
                st=entry.stat(follow_symlinks=False)
                files.append((rel,st.st_size,st.st_mtime_ns,os.path.normcase(str(current/entry.name))))
    return files,dirs


def scan_incremental(run):
    rid=run['id']
    scope=run['folder']
    storage=run['storage']
    source=(storage,scope)
    with db() as c:
        # The root is refreshed once per run to discover new direct children.
        checked=c.execute("SELECT path FROM dirs WHERE run=?",(rid,)).fetchone()
        if not checked:return
        path=scope if checked['path']==scope else None
        if path is None:
            next_dir=c.execute("""SELECT path FROM scan_frontier
                WHERE storage=? AND scope=? AND visited=0 ORDER BY id DESC LIMIT 1""",source).fetchone()
            path=next_dir['path'] if next_dir else None
        pending=c.execute("""SELECT 1 FROM scan_files
            WHERE storage=? AND scope=? AND item IS NULL LIMIT 1""",source).fetchone()
    if pending and checked['path']!=scope:path=None
    if path is not None:
        files,children=directory_entries(folder(path,storage),path)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if not c.execute("SELECT 1 FROM runs WHERE id=? AND status='running'",(rid,)).fetchone():return
        if path is not None:
            if path==scope:
                skipped=0
                for child in reversed(children):
                    inserted=c.execute("""INSERT OR IGNORE INTO scan_frontier(storage,scope,path)
                        VALUES(?,?,?)""",(*source,child)).rowcount
                    if not inserted:
                        visited=c.execute("""SELECT visited FROM scan_frontier
                            WHERE storage=? AND scope=? AND path=?""",(*source,child)).fetchone()
                        skipped+=visited[0]
                c.execute("UPDATE runs SET cached_dirs=? WHERE id=?",(skipped,rid))
                # An empty marker would coincide with the root scope.
                c.execute("UPDATE dirs SET path=? WHERE run=?",(':checkpoint',rid))
            else:
                c.executemany("INSERT OR IGNORE INTO scan_frontier(storage,scope,path) VALUES(?,?,?)",
                              ((*source,child) for child in reversed(children)))
                c.execute("UPDATE scan_frontier SET visited=1 WHERE storage=? AND scope=? AND path=?",
                          (*source,path))
            if getattr(c,'mysql',False):
                conflict="""ON DUPLICATE KEY UPDATE
                    item=IF(size<>VALUES(size) OR mtime<>VALUES(mtime),NULL,item),
                    size=VALUES(size),mtime=VALUES(mtime)"""
            else:
                conflict="""ON CONFLICT(storage,scope,path) DO UPDATE SET
                    size=excluded.size,mtime=excluded.mtime,item=NULL
                    WHERE scan_files.size<>excluded.size OR scan_files.mtime<>excluded.mtime"""
            c.executemany("""INSERT INTO scan_files(storage,scope,path,size,mtime,source_path)
                VALUES(?,?,?,?,?,?) """+conflict,((*source,*entry) for entry in files))
        c.execute("""UPDATE scan_files SET item=NULL WHERE storage=? AND scope=? AND item IN
                     (SELECT id FROM items WHERE state='cancelled')""",source)
        left=run['cap']-c.execute("SELECT count(*) FROM items WHERE run=?",(rid,)).fetchone()[0]
        rows=c.execute("""SELECT * FROM scan_files WHERE storage=? AND scope=? AND item IS NULL
                          ORDER BY id LIMIT 256""",source).fetchall()
        for row in rows:
            if not left:break
            existing=c.execute("""SELECT id FROM items WHERE size=? AND mtime=? AND state IN ('ready','duplicate','rejected')
                AND id=(SELECT max(id) FROM items WHERE source_path=? AND state NOT IN ('reviewed','cancelled'))""",
                (row['size'],row['mtime'],row['source_path'])).fetchone()
            if existing:
                item=existing['id']
                c.execute("UPDATE runs SET skips=skips+1 WHERE id=?",(rid,))
            else:
                item=c.execute("""INSERT INTO items(run,path,size,mtime,state,updated,storage,source_path)
                    VALUES(?,?,?,?,'pending',?,?,?)""",
                    (rid,row['path'],row['size'],row['mtime'],time.time(),storage,row['source_path'])).lastrowid
                left-=1
            c.execute("UPDATE scan_files SET item=? WHERE id=?",(item,row['id']))
        remaining=c.execute("""SELECT 1 FROM scan_files WHERE storage=? AND scope=? AND item IS NULL
            UNION ALL SELECT 1 FROM scan_frontier WHERE storage=? AND scope=? AND visited=0 LIMIT 1""",
            (*source,*source)).fetchone()
        if not left or not remaining:
            c.execute("DELETE FROM dirs WHERE run=?",(rid,))
            c.execute("UPDATE runs SET cut=?,error='' WHERE id=?",(int(bool(remaining)),rid))


def scan(run):
    if run['checkpoint']:
        return scan_incremental(run)
    rid=run['id']
    with db() as c:
        # Descend into the first product before listing every sibling batch on the NAS.
        d=c.execute('SELECT * FROM dirs WHERE run=? ORDER BY id DESC LIMIT 1',(rid,)).fetchone()
        left=run['cap']-c.execute('SELECT count(*) FROM items WHERE run=?',(rid,)).fetchone()[0]
    if not d:return
    path=d['path']
    storage=run['storage']
    current=folder(path,storage)
    files,dirs=directory_entries(current,path)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if not c.execute("SELECT 1 FROM runs WHERE id=? AND status='running'",(rid,)).fetchone():return
        c.execute('DELETE FROM dirs WHERE id=?',(d['id'],))
        c.executemany('INSERT OR IGNORE INTO dirs(run,path) VALUES(?,?)',((rid,p) for p in reversed(dirs)))
        skipped=0
        for rel,size,mtime,source_path in files:
            if c.execute("""SELECT 1 FROM items WHERE size=? AND mtime=? AND state IN ('ready','duplicate','rejected')
                    AND id=(SELECT max(id) FROM items WHERE source_path=? AND state NOT IN ('reviewed','cancelled'))""",
                    (size,mtime,source_path)).fetchone():
                skipped+=1;continue
            if not left:break
            c.execute("INSERT INTO items(run,path,size,mtime,state,updated,storage,source_path) VALUES(?,?,?,?,'pending',?,?,?)",
                      (rid,rel,size,mtime,time.time(),storage,source_path))
            left-=1
        c.execute("UPDATE runs SET skips=skips+?,cut=?,error='' WHERE id=?",(skipped,int(not left),rid))
        if not left:c.execute('DELETE FROM dirs WHERE run=?',(rid,))

def mark(c,i,state,detail='',ref=None,due=0):
    now=time.time()
    c.execute('UPDATE items SET state=?,error=?,ref=coalesce(?,ref),due=?,updated=? WHERE id=?',(state,detail,ref,due,now,i))
    c.execute('INSERT INTO import_log(item,at,state,detail) VALUES(?,?,?,?)',(i,now,state,detail))

def perform(row):
    i=row['id'];p=row['path']
    # A committed catalog change may precede the task checkpoint on a worker crash.
    with native.db() as c:
        c.execute("SELECT asset_id,action FROM changes WHERE action IN (%s,%s) ORDER BY seq DESC LIMIT 1",('import:'+str(i),'duplicate:'+str(i)))
        existing=c.fetchone()
        if existing:return dict(id=existing['asset_id'],status='duplicate' if existing['action'].startswith('duplicate:') else 'queued')
    storage=row['storage']
    directory=directories.root(storage)
    folder(Path(p).parent.as_posix() if '/' in p else '',storage)
    if row['size']>(ingress.LIMIT if Path(p).suffix[1:].lower() in ingress.VIDEO else 64*1024**2):
        raise HTTPException(413,'文件过大')
    def admit(raw):
        with s.ev.trace(s.ROOT,-i,'admission'):
            return s.merch.review(s.ROOT,raw,-i)
    with ExitStack() as stack:
        file=share.open_source(stack,directory,p.split('/'))
        before=os.fstat(file.fileno())
        if not stat.S_ISREG(before.st_mode) or (before.st_size,before.st_mtime_ns)!=(row['size'],row['mtime']):
            raise HTTPException(409,'Source changed')
        if row['preview']:
            digest=ingress.preflight(file,Path(p).suffix[1:].lower(),row['size'],row['mtime'])
            with native.db() as cursor:
                cursor.execute("SELECT id FROM asset WHERE digest=%s AND deleted IS NULL LIMIT 1",(digest,))
                duplicate=bool(cursor.fetchone())
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                if duplicate or c.execute('SELECT 1 FROM items WHERE run=? AND digest=? AND id!=?',(row['run'],digest,i)).fetchone():
                    c.execute('UPDATE runs SET duplicates=duplicates+1 WHERE id=?',(row['run'],))
                c.execute('UPDATE items SET digest=? WHERE id=?',(digest,i))
                mark(c,i,'reviewed')
            return
        src=dict(path=p,mtime=int(before.st_mtime),mtime_ns=row['mtime'],size=row['size'],storage=storage,
                 item=i,expected=row['key'],meta=provenance.provenance(directory,p,row['size'],
                    provenance.batch_roots(row['run']) if '/' not in p else (),batch=row['run']))
        result=ingress.upload(SimpleNamespace(filename=Path(p).name,file=file),admit,src)
    for moved in directories.retire_moved(storage,directory,p,src['digest']):
        with db() as c:
            c.execute('UPDATE items SET mtime=-1 WHERE source_path=? AND id<?',(os.path.normcase(str(directory/moved)),i))
    return result

def handle(i):
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute("""SELECT i.*,r.preview FROM items i JOIN runs r ON r.id=i.run WHERE i.id=? AND r.status='running'
            AND i.state IN ('pending','retry','reading') AND i.due<=?""",(i,time.time())).fetchone()
        if not row:return
        n=row['tries']+1
        mark(c,i,'reading')
        c.execute('UPDATE items SET tries=? WHERE id=?',(n,i))
    try:
        result=perform(row)
        if result is None:return
    except Exception as exc:
        reason=type(exc).__name__
        if exc.args and type(exc.args[0])==int:reason+=' ('+str(exc.args[0])+')'
        retry=n<=3
        due=time.time()+(5,20,60)[min(n-1,2)]
        state='failed'
        if isinstance(exc,OSError):
            reason={
                errno.ENOENT:'找不到源文件或临时目录',
                errno.EACCES:'没有读取源文件或写入临时目录的权限',
                errno.ENOSPC:'本机临时目录所在磁盘空间不足',
                errno.EIO:'文件读写失败，请检查来源磁盘或网络连接',
            }.get(exc.errno,reason)
        if isinstance(exc,s.billing.BudgetLimit):
            retry=True;due=s.billing.next_day()
        if isinstance(exc,HTTPException):
            reason=str(exc.detail)[:120]
            if '预检未通过' in reason:state='rejected'
            if exc.status_code in (413,415,422) or reason=='Source changed':retry=False
            if reason=='Source changed':reason='扫描后源文件的大小、修改时间或内容已变化，请重新扫描'
        with db() as c:
            if isinstance(exc,s.billing.BudgetLimit):c.execute('UPDATE items SET tries=tries-1 WHERE id=?',(i,))
            mark(c,i,'retry' if retry else state,reason,due=due if retry else 0)
        return
    with db() as c:
        if result['status']=='duplicate':
            mark(c,i,'duplicate',ref=result['id'])
        else:mark(c,i,'analysis',ref=result['id'])

def sync(c,rid):
    for row in c.execute("""SELECT i.*,j.status js,j.detail jd,v.status vs,v.detail vd
        FROM items i LEFT JOIN jobs j ON j.ref=i.ref LEFT JOIN vectors v ON v.ref=i.ref
        WHERE i.run=? AND i.state IN ('analysis','index')""",(rid,)).fetchall():
        a,b=row['js'],row['vs']
        state='analysis';detail=row['jd'] or ''
        if a in ('failed','stale','denied'):state='failed'
        elif a in ('done','protected'):
            if b is None:
                state='ready'
            else:
                state='ready' if b=='ready' else 'failed' if b in ('failed','removed','stale') else 'index'
            detail=row['vd'] or ''
        if state!=row['state'] or detail!=row['error']:mark(c,row['id'],state,detail)
    if not c.execute("SELECT 1 FROM dirs WHERE run=? UNION ALL SELECT 1 FROM items WHERE run=? AND state NOT IN ('ready','duplicate','failed','rejected','reviewed') LIMIT 1",(rid,rid)).fetchone():
        c.execute("UPDATE runs SET status='done',ended=? WHERE id=? AND status='running'",(time.time(),rid))

def capacity(run):
    maximum=throughput.limits()['importer']
    return min(run['workers'] or maximum,maximum)


def import_slots(c,run,now):
    """Reserve room for stills before tasks enter the FIFO broker.

    Allow analysis to overlap indexing on their separate workers, but cap
    the downstream backlog. Return reading rows for crash recovery.
    """
    rid,limit=run['id'],capacity(run)
    reading=c.execute("""SELECT id FROM items WHERE run=? AND state='reading'
                         ORDER BY id LIMIT ?""",(rid,limit)).fetchall()
    free=limit-len(reading)
    if not free:return reading
    video='('+' OR '.join('LOWER(path) LIKE ?' for _ in ingress.VIDEO)+')'
    suffixes=tuple('%.'+ext for ext in sorted(ingress.VIDEO))
    def pending(kind):
        return c.execute("""SELECT id FROM items WHERE run=? AND state IN ('pending','retry')
                            AND due<=? AND """+kind+" ORDER BY id LIMIT ?",
                         (rid,now,*suffixes,free)).fetchall()
    images=pending('NOT '+video)
    videos=pending(video)
    if not images or not videos:
        return [*reading,*(images or videos)]
    active,indexing=c.execute("""SELECT COUNT(*),COUNT(CASE WHEN state='index' THEN 1 END)
        FROM items WHERE run=? AND state IN ('reading','analysis','index') AND """+video,
        (rid,*suffixes)).fetchone()
    quota=max(1,limit//4)
    # One indexing video per reserved slot can overlap the next analysis.
    active-=min(indexing,quota)
    # If only one slot is free, keep FIFO unless an earlier video is still in flight.
    if free==1 and not active:
        return [*reading,min(images[0],videos[0],key=lambda r:r['id'])]
    take=min(len(videos),max(free-len(images),min(free-1,quota-active)))
    return [*reading,*videos[:take],*images[:free-take]]


def schedule():
    from assethub_backend.queue import celery_tasks as t
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        storage=directories.due(c)
    if storage:
        try:
            create('',10000,0,storage=storage)
        except (ValueError,OSError) as exc:
            with db() as c:
                c.execute('UPDATE schedules SET error=? WHERE storage=?',(str(exc),storage))
    with db() as c:
        run=c.execute("SELECT * FROM runs WHERE status='running'").fetchone()
        for cancelled in c.execute("SELECT DISTINCT i.run FROM items i JOIN runs r ON r.id=i.run WHERE r.status='cancelled' AND i.state IN ('analysis','index','reading','retry')").fetchall():
            old=cancelled[0]
            sync(c,old)
            for item in c.execute("SELECT id FROM items WHERE run=? AND state IN ('reading','retry')",(old,)).fetchall():
                with t.lock('import-'+str(item[0])) as free:
                    if free:mark(c,item[0],'cancelled')
        if not run:return
        rid=run['id']
        sync(c,rid)
        scanning=c.execute('SELECT 1 FROM dirs WHERE run=? LIMIT 1',(rid,)).fetchone()
        rows=import_slots(c,run,time.time())
    if scanning and t.broker().set('scan:'+str(rid),1,nx=True,ex=60):t.walk.apply_async(args=[rid],queue='importer')
    for r in rows:
        i=r['id']
        with t.lock('import-'+str(i)) as acquired:
            if acquired and t.broker().set('item:'+str(i),1,nx=True,ex=60):
                t.import_one.apply_async(args=[i],queue='importer')

def walk_dirs(rid):
    deadline=time.time()+8
    while time.time()<deadline:
        with db() as c:
            run=c.execute("SELECT * FROM runs WHERE id=? AND status='running'",(rid,)).fetchone()
            if not run or not c.execute('SELECT 1 FROM dirs WHERE run=?',(rid,)).fetchone():return
        try:scan(run)
        except (OSError,ValueError) as exc:
            with db() as c:c.execute("UPDATE runs SET status='paused',error=? WHERE id=? AND status='running'",('目录读取失败 '+type(exc).__name__,rid))
            return

def action(rid,op):
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if op in ('pause','resume','cancel'):
            if op=='resume' and not c.execute("SELECT 1 FROM runs WHERE id=? AND status='paused'",(rid,)).fetchone():
                raise ValueError('只能继续已暂停的任务')
            if op=='pause' and not c.execute("SELECT 1 FROM runs WHERE id=? AND status='running'",(rid,)).fetchone():
                raise ValueError('只能暂停正在运行的任务')
            state={'pause':'paused','resume':'running','cancel':'cancelled'}[op]
            c.execute("UPDATE runs SET status=?,ended=?,error='' WHERE id=? AND status IN ('paused','running')",(state,time.time() if op=='cancel' else None,rid))
            if op=='cancel':
                c.execute("UPDATE items SET state='cancelled' WHERE run=? AND state IN ('pending','retry')",(rid,))
                c.execute("DELETE FROM dirs WHERE run=?",(rid,))
        elif op=='retry':
            if c.execute("SELECT 1 FROM runs WHERE id<>? AND status IN ('running','paused')",(rid,)).fetchone():raise ValueError('已有其他批次在执行')
            for item in c.execute("SELECT * FROM items WHERE run=? AND state='failed'",(rid,)).fetchall():
                if item['ref']:
                    c.execute("""UPDATE jobs SET payload=json_set(payload,'$.compact',1)
                      WHERE ref=? AND status='failed' AND detail='InvalidResponse'""",(item['ref'],))
                    for table in ['jobs','vectors']:
                        if c.execute(f"UPDATE {table} SET status='queued',attempts=0,due=0,detail='' WHERE ref=? AND status='failed'",(item['ref'],)).rowcount:
                            mark(c,item['id'],'analysis');break
                else:
                    mark(c,item['id'],'pending')
                    c.execute('UPDATE items SET tries=0 WHERE id=?',(item['id'],))
            c.execute("UPDATE runs SET status='running',ended=NULL WHERE id=? AND status<>'cancelled'",(rid,))
        else:raise ValueError('无效操作')

def monitor(c,now):
    config=throughput.limits()
    active=c.execute("SELECT workers FROM runs WHERE status='running'").fetchone()
    queues={}
    for name,table,done in [('analysis','jobs','done'),('index','vectors','ready')]:
        states=dict(c.execute(f"""SELECT status,count(*) FROM {table}
            WHERE status IN ('queued','retry','running') GROUP BY status"""))
        recent=c.execute(f'SELECT count(*) FROM {table} WHERE status=? AND updated>?',(done,now-60)).fetchone()[0]
        queues[name]=dict(waiting=states.get('queued',0),running=states.get('running',0),
                          retry=states.get('retry',0),speed=recent,limit=config[name])
    states=dict(c.execute("""SELECT i.state,count(*) FROM items i JOIN runs r ON i.run=r.id
        WHERE (r.status='running' OR i.state='reading')
        AND i.state IN ('reading','pending','retry') GROUP BY i.state"""))
    recent=c.execute("""SELECT count(*) FROM import_log WHERE at>? AND state IN
        ('analysis','reviewed','duplicate','rejected','failed')""",(now-60,)).fetchone()[0]
    queues['importer']=dict(waiting=states.get('pending',0),running=states.get('reading',0),
        retry=states.get('retry',0),speed=recent,limit=capacity(active) if active else config['importer'])
    return dict(queues=queues,rpm=config['rpm'],**throughput.usage())


def estimate(c,run,remaining,dirs,now):
    if run['status']!='running' or dirs or not remaining:return None
    elapsed=min(300,now-run['started'])
    if elapsed<10:return None
    finished=c.execute("""SELECT count(*) FROM items WHERE run=? AND updated>=?
        AND state IN ('ready','duplicate','rejected','reviewed','failed')""",
        (run['id'],now-elapsed)).fetchone()[0]
    if not finished:return None
    return max(1,round(remaining*elapsed/finished))


def report(rid=0,offset=0,errors=False):
    with db() as c:
        runs=[dict(r) for r in c.execute('SELECT * FROM runs ORDER BY id DESC LIMIT 100')]
        now=time.time()
        metrics=monitor(c,now)
        if not runs:return dict(runs=[],monitor=metrics)
        rid=rid or runs[0]['id']
        r=c.execute('SELECT * FROM runs WHERE id=?',(rid,)).fetchone()
        if not r:raise ValueError('找不到批次')
        if r['status']=='cancelled':sync(c,rid)
        counts=dict(c.execute('SELECT state,count(*) FROM items WHERE run=? GROUP BY state',(rid,)))
        dirs=c.execute('SELECT count(*) FROM dirs WHERE run=?',(rid,)).fetchone()[0]
        items=[dict(x) for x in c.execute("""SELECT i.id,i.path,i.size,i.state,i.tries,i.ref,i.error,i.updated,i.due,
            j.attempts analyses,v.attempts indexes,v.points FROM items i LEFT JOIN jobs j ON j.ref=i.ref
            LEFT JOIN vectors v ON v.ref=i.ref WHERE i.run=? AND (?=0 OR i.error!='')
            ORDER BY i.id LIMIT 51 OFFSET ?""",(rid,int(errors),offset))]
        videos=c.execute("SELECT count(*) FROM items WHERE run=? AND lower(substr(path,-4)) IN ('.mov','.mp4','.m4v')",(rid,)).fetchone()[0]
        calls=[]
        usage_error=False
        usage=s.ROOT/'usage.db'
        try:
            mysql=getattr(c,'mysql',False)
            if not r['preview'] and (mysql or usage.exists()):
                if not mysql:
                    c.execute("ATTACH DATABASE ? AS usage",(usage.resolve().as_uri()+'?mode=ro',))
                ledger='ah_billing_calls' if mysql else 'usage.calls'
                start=datetime.fromtimestamp(r['started'],s.billing.ZONE).isoformat(timespec='seconds')
                calls=[dict(x) for x in c.execute(f"""SELECT model,calls.state,count(*) n,sum(micros) micros,sum(inputs) inputs,sum(outputs) outputs
                    FROM {ledger} calls WHERE ref IN (SELECT -id FROM items WHERE run=? UNION SELECT ref FROM items WHERE run=? AND state!='duplicate')
                    AND created>=? GROUP BY model,calls.state""",(rid,rid,start))]
        except (OSError,*task_store.ERRORS):
            usage_error=True
            s.log.warning('Usage report unavailable for batch %s',rid,exc_info=True)
        remaining=sum(counts.get(k,0) for k in ('pending','retry','reading','analysis','index'))
        eta=estimate(c,r,remaining,dirs,now)
        return dict(runs=runs,run=dict(r),monitor=metrics,eta=eta,videos=videos,mode=s.sf.ENGINE,counts=counts,dirs=dirs,items=items[:50],more=len(items)>50,calls=calls,usage_error=usage_error)

def request(data):
    try:
        op=data.get('op','list')
        rid=int(data.get('id',0))
        if op=='settings':return preferences.settings()
        if op=='save_settings':return preferences.settings(data)
        if op=='directories':
            with db() as c:return directories.listing(c,data.get('check',False))
        if op in ('add','configure'):
            with db() as c:return directories.configure(c,data)
        if op in ('create','preview'):
            if op=='create' and data.get('confirmed') is not True:raise ValueError('需要确认云分析及费用')
            rid=create(data['folder'],data['limit'],data.get('workers',0),storage=int(data.get('storage',1)),preview=op=='preview',quick=data.get('quick') is True)
        elif op!='list':action(rid,op)
        return report(rid,max(0,int(data.get('offset',0))),bool(data.get('errors')))
    except (KeyError,TypeError,ValueError,OSError) as e:return dict(error=str(e) if isinstance(e,ValueError) else '请检查目录、挂载及参数')
