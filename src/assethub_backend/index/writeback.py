"""Apply AI results only to the revision that requested them."""
from assethub_backend.storage import runtime_paths as runtime
from PIL import Image
import json,hashlib,re,subprocess
from assethub_backend.catalog import native
from assethub_backend.providers import bailian
from assethub_backend.taxonomy import normalize as norm

def composition(f):
    fields=f.get('fields',{})
    uses=set(fields.get('素材用途',[]))
    products=f.get('products') or []
    if '穿搭展示' in uses and '无人物' in fields.get('人物出现',[]) and not products:return '未确认'
    if uses&{'上脚展示','穿搭展示'} or set(fields.get('展示方式',[]))&{'上身','上脚'}:return '人物穿搭'
    if f.get('observations') and not products:
        return '非商品主体' if '开箱' in uses else '未确认'
    if f.get('composition'):return f['composition']
    if products and '有人物' in fields.get('人物出现',[]):return '人物商品展示'
    if products:return '多个独立商品' if len(products)>1 else '单品'
    if uses&{'包装展示','开箱','装箱','空镜','尺码表','图文说明'}:return '非商品主体'
    return '未确认'

def live_key(path):
    if path.suffix.lower() not in ('.jpg','.jpeg','.heic','.mov'):return
    try:
        v=subprocess.check_output([runtime.EXIFTOOL,'-s3','-ContentIdentifier',str(path)],timeout=8,stderr=subprocess.DEVNULL).strip().lower()
        if re.fullmatch(b'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}',v) and v.strip(b'0-'):return hashlib.sha256(v).hexdigest()
    except (OSError,subprocess.SubprocessError):pass

def caption(shots,tags):
    if not shots:return ' · '.join(tags[2:5])
    f=shots[0]['fields']
    products=shots[0].get('products') or []
    if len(products)==1:
        p=products[0]
        parts=[p.get('label_brand'),'配'.join(filter(None,[p.get('color'),p.get('accent')])),p.get('upper_height'),p.get('shoe_type') or p.get('item') or p.get('raw_item')]
        keys=('拍摄类型','展示方式','拍摄角度')
    else:parts=[];keys=('画面主体','素材用途','拍摄角度','景别')
    parts.extend((f.get(k) or [''])[0] for k in keys)
    return ' · '.join(dict.fromkeys(filter(None,parts))) or ' · '.join(tags[2:5])

def process_record(job):
    ref=job['ref']
    obj=job.get('objects') or {}
    if 'tags' in job:
        norm.check_version(job)
        if obj:
            norm.check_version(obj,required=True)
            norm.validate_labels(obj)
    with native.db() as c:
        c.execute('SELECT * FROM asset WHERE id=%s AND deleted IS NULL FOR UPDATE',(ref,))
        row=c.fetchone()
        if not row:return dict(status='denied')
        if row['digest']!=job['stored'] or row['revision']!=job.get('revision'):return dict(status='stale')
        paths=native.files(row)
        if row['state']=='ready':return dict(status='done')
        if not paths['preview'].is_file():return dict(status='waiting')
        if 'tags' not in job:
            if not job.get('shared'):
                with paths['original'].open('rb') as h:
                    if hashlib.file_digest(h,'sha256').hexdigest()!=job['stored']:return dict(status='stale')
            elif row['kind']=='video' and not paths['video'].is_file():
                return dict(status='stale')
            return dict(status='preview',is_pre=True,path=str(paths['preview']),semantic=True,
                        video=str(paths['video']) if row['kind']=='video' else None)
        doc=json.loads(row['doc'])
        if doc['source']=='人工校对':return dict(status='protected')
        with Image.open(paths['preview']) as img:w,h=img.size
        tags=['视频' if row['kind']=='video' else '图片',row['ext'].upper(),'方形' if w==h else ('横屏' if w>h else '竖屏'),*job['tags'],*obj.get('tags',[])]
        shots=obj.get('shots') or [dict(n=1,fields={})]
        for shot in shots:
            shot['fields']['商品构成']=[composition(shot)]
        live=job.get('live') if job.get('shared') else live_key(paths['original'])
        if live:shots[0]['live_key']=live
        if doc.get('shots') and doc.get('shots')!=shots:
            history=doc.setdefault('classification_history',[])
            history.append(dict(
                revision=row['revision'],dictionary_version=doc.get('dictionary_version'),
                rule_version=doc.get('rule_version'),shots=doc['shots'],links=doc.get('links',[])))
            del history[:-8]
        doc.pop('video_product',None)
        if row['kind']=='video':
            from assethub_backend.analysis.aggregate import video_product
            if inferred := video_product(shots):
                doc['video_product']=inferred
        if obj:doc.update({k:obj[k] for k in norm.stamp()})
        doc.update(tags=list(dict.fromkeys(tags)),title=caption(shots,tags)+' #'+str(ref),
                   shots=shots,links=obj.get('rows',[]),source='本地分析' if bailian.ENGINE=='local' else 'AI 识别')
        c.execute("UPDATE asset SET doc=%s,state='ready',pending=NULL WHERE id=%s",(native.dump(doc),ref))
        native.event(c,ref,'analysis')
        return dict(status='done')
