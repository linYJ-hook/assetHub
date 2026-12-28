"""Local append-only ingest events. No image bytes, prompt, remote response or credentials."""
from contextvars import ContextVar
from contextlib import closing,contextmanager
from pathlib import Path
from datetime import datetime, timezone
import re
import time,json,uuid,logging,traceback
from assethub_backend.storage import task_store
ctx=ContextVar('ingest',default=None)
VERSION='catalog-4'

def connect(root):
    db=task_store.connect(Path(root)/'ingest-events.db')
    if getattr(db,'mysql',False):return db
    db.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,at TEXT,run TEXT,ref INTEGER,digest TEXT,batch TEXT,stage TEXT,status TEXT,ms INTEGER,info TEXT)')
    db.execute('CREATE INDEX IF NOT EXISTS event_asset ON events(ref,id)')
    db.execute('CREATE INDEX IF NOT EXISTS event_hash ON events(digest,id)')
    return db

def diagnostic_token(value):
    if (isinstance(value,str) and re.fullmatch(r'[一-鿿A-Za-z_&.-]{1,24}',value)
            and not re.search('客户|密码|密钥|令牌|电话|地址|账号|邮箱|身份证|secret|token|password|bearer',value,re.I)):
        return value
    return '[redacted]'


def event(stage,status='ok',**info):
    state=ctx.get()
    if not state:return
    root,run,ref,digest,batch,start=state
    try:
        with closing(connect(root)) as db,db:
            db.execute('INSERT INTO events(at,run,ref,digest,batch,stage,status,ms,info) VALUES(?,?,?,?,?,?,?,?,?)',
                (datetime.now(timezone.utc).isoformat(timespec='milliseconds'),run,ref,digest,batch,stage,status,int(1000*(time.monotonic()-start)),json.dumps(dict(version=VERSION,**info),ensure_ascii=False)))
    except (OSError,*task_store.ERRORS,TypeError):
        logging.getLogger('uvicorn.error').exception('ingest event write failed: %s',stage)

@contextmanager
def trace(root,ref,stage,digest='',batch='',**info):
    tok=ctx.set((root,uuid.uuid4().hex,ref,digest or '',batch,time.monotonic()))
    try:
        event(stage,'started',**info)
        yield
    except Exception as ex:
        frame=traceback.extract_tb(ex.__traceback__)[-1]
        event(stage,'failed',error=type(ex).__name__,location=f'{Path(frame.filename).name}:{frame.lineno}')
        raise
    else:event(stage,'finished')
    finally:ctx.reset(tok)

def history(root,ref,limit=500):
    path=Path(root)/'ingest-events.db'
    if not path.exists() and not task_store.enabled(path):return []
    with closing(task_store.connect(path)) as db:
        rows=db.execute("""SELECT id,at,run,ref,batch,stage,status,ms,info FROM events
            WHERE ref=? OR (ref=0 AND digest IN (SELECT digest FROM events WHERE ref=? AND digest<>''))
            ORDER BY id DESC LIMIT ?""",(ref,ref,limit)).fetchall()
    return [dict(dict(r),info=json.loads(r['info'])) for r in reversed(rows)]
