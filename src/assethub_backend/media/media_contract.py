"""Shared preview and frame metadata contract for AssetHub API and indexer."""
from assethub_backend.storage import runtime_paths as runtime
from collections import defaultdict
from pathlib import Path
import subprocess,json,hashlib,tempfile,os
from contextlib import closing
DICT=Path(__file__).with_name('wardrobe.json')
CLOTH = dict(category='品类', item='单品', color='颜色', shade='细分色', fit='版型',
             material='材质', neckline='领型', sleeve='袖长', waist='腰型', length='裤长', pattern='图案')
PRODUCT=dict(model_number='商品型号',label_brand='单品品牌',accent='辅色',palette='配色',shoe_type='鞋款',upper_height='鞋帮高度',fastening='闭合方式',toe='鞋头',outsole='鞋底颜色',upper='鞋面主色',logo_at='标识位置',quantity='展示数量',usage='适用场景',strap='肩带',depth='领深',closure='开合',shaping='腰部设计',lacing='交叉绑带',tails='下摆垂带',waistband='裤腰设计',cut='款式',print_type='印花类型',print_text='印花文字',placement='印花位置')
FRAME = dict(composition='商品构成',shoot='拍摄类型',display='展示方式',background='背景类型',prop='辅助道具',visibility='商品完整度',human='人物出现',watermark='水印',lettering='可见文字',quality='标签校验',packaging='包装状态',intent='镜头用途',brand='品牌',packaging_brand='包装品牌',product_brand='商品品牌',clip_brand='全片品牌',detail='细节部位',purpose='素材用途',scene='场景', shot='景别', action='动作', style='风格', angle='拍摄角度',
             season='季节', subject='画面主体', occasion='适用场合')



def dictionary():
    return json.loads(DICT.read_text(encoding='utf8'))


PACKAGING=('闭合','已打开','拆封中','已装箱','无包装')
BRANDS={'OFF-WHITE':'OFF-WHITE','OFFWHITE':'OFF-WHITE','H&M':'H&M','G-STAR':'G-STAR',
        '3M':'3M','361°':'361°','361':'361°','ALOYOGA':'ALO','TNF':'THENORTHFACE','北面':'THENORTHFACE','冠军':'CHAMPION','斯图西':'STUSSY',
        'ABATHINGAPE':'BAPE','BAPESTA':'BAPE','LOUISVUITTON':'路易威登','LV':'路易威登','CONVERSE':'匡威','NIKE':'耐克','ADIDAS':'阿迪达斯'}
def normalize(tax,key,v):
    from assethub_backend.taxonomy.normalize import text, standard
    if key in ('单品品牌','品牌','包装品牌','商品品牌','全片品牌'):
        value=''.join(text(v).split()).upper()
        return BRANDS.get(value,value)
    return standard(key,v) or tax['aliases'].get(key,{}).get(v,v)


def describe(asset,tax):
    asset=dict(asset)
    asset.pop('revision',None)
    asset.pop('clues',None)
    frames={}
    def frame(n):
        return frames.setdefault(n,dict(n=n,seconds=None,fields={},outfit=[],products=[]))
    structured=set()
    manual=asset.get('source')=='人工校对'
    original={}
    shots=asset.pop('shots')
    inferred=asset.get('video_product')
    if manual or asset.get('type')!='video' or any(s.get('products') for s in shots):
        asset.pop('video_product',None)
        inferred=None
    for shot in shots:
        f=frame(shot['n'])
        f['products']=shot.get('products') or []
        if inferred and shot['n'] in inferred['supporting_frames']:
            f['products']=[inferred]
        if shot.get('observations'):f['observations']=shot['observations']
        if shot.get('wearables'):
            if manual:
                # Unknown items have no editable link. Keep them and untouched object facts.
                original[shot['n']]=list(shot['wearables'])
                f['outfit']=[p for p in shot['wearables'] if not p.get('item')]
            else:
                structured.add(shot['n'])
                f['outfit']=shot['wearables']
        if shot.get('style_scope'):f['style_scope']=shot['style_scope']
        f['seconds']=shot.get('seconds')
        f['fields']={k:[normalize(tax,k,v) for v in vs] for k,vs in (shot['fields'] or {}).items()}
        labels=f['fields']
        names=list(dict.fromkeys(labels.get('包装品牌',[])+labels.get('商品品牌',[])))
        if names:labels['品牌']=names
        if asset.get('type')=='video' and names and '全片品牌' not in labels:labels['全片品牌']=names
    for kind,color,person,n,*extra in asset.pop('links'):
        if n in structured:continue
        kind=normalize(tax,'单品',kind)
        color=normalize(tax,'颜色',color)
        attrs=dict(extra[0]) if extra else {}
        for base,shades in tax['colors'].items():
            if color in shades:
                attrs['细分色'],color=color,base
                break
        attrs.update(单品=kind,颜色=color,品类=next((k for k,vs in tax['categories'].items() if kind in vs),''))
        garment=dict(person=person,**{k:attrs[v] for k,v in CLOTH.items() if attrs.get(v)})
        for previous in original.get(n,[]):
            if previous['person']==person and all(previous.get(k)==garment.get(k) for k in CLOTH):
                garment=previous
                original[n].remove(previous)
                break
        frame(n)['outfit'].append(garment)
    if not frames:
        frame(1)
    for f in frames.values():f['fields'].setdefault('商品构成',['未确认'])
    asset['frames']=[frames[n] for n in sorted(frames)]
    asset['orientation']=next((k for k in ('横屏','竖屏','方形') if k in asset['tags']),None)
    url='/api/v1/assets/'+str(asset['id'])
    if asset.get('type')=='video':
        for f in asset['frames']:
            if f.get('seconds') is not None:f['preview_url']=url+'/preview?frame='+str(f['n'])
    asset.update(preview_url=url+'/preview',download_url=url+'/download')
    return asset



# Only known, locally normalized JPEGs may skip encoding. Never look up original files.
REGISTRY=runtime.AI / 'preview-fingerprints.db'

def registered(raw):
    from assethub_backend.storage import task_store
    if (not REGISTRY.exists() and not task_store.enabled(REGISTRY)) or len(raw)>2_000_000 or not raw.startswith(b'\xff\xd8\xff'):
        return False
    try:
        with closing(task_store.connect(REGISTRY)) as db:
            return bool(db.execute('SELECT 1 FROM canonical WHERE digest=?',(hashlib.sha256(raw).digest(),)).fetchone())
    except task_store.ERRORS:return False

def prepare(original,destination,expected):
    if original==destination or original.stat().st_size>16*1024*1024:return False
    content=original.read_bytes()
    if hashlib.sha256(content).hexdigest()!=expected:raise ValueError('changed source')
    try:raw=canonical(content)
    except (ValueError,TypeError):return False
    return install_preview(raw,destination)

def install_preview(raw,destination):
    from assethub_backend.storage import task_store
    with closing(task_store.connect(REGISTRY)) as db,db:
        if not getattr(db,'mysql',False):db.execute('CREATE TABLE IF NOT EXISTS canonical(digest BLOB PRIMARY KEY) WITHOUT ROWID')
        db.execute('INSERT OR IGNORE INTO canonical VALUES (?)',(hashlib.sha256(raw).digest(),))
    with tempfile.NamedTemporaryFile(dir=destination.parent,delete=False) as f:
        f.write(raw)
    try:
        os.chmod(f.name,destination.stat().st_mode & 0o777)
        os.replace(f.name,destination)
    finally:Path(f.name).unlink(missing_ok=True)
    return True

class PreviewError(ValueError):
    """Safe to show in task records. Never include decoder output or paths."""


def grid_preview(raw):
    """Retry a large tiled HEIC only when FFmpeg can assemble the whole primary image."""
    import re
    with tempfile.TemporaryDirectory() as folder:
        source=Path(folder)/'source.heic'
        source.write_bytes(raw)
        cmd=[runtime.FFMPEG,'-nostdin','-hide_banner','-protocol_whitelist','file',
             '-threads','1','-filter_complex_threads','1','-max_pixels','50000000',
             '-f','mov','-i',str(source)]
        # Explicitly mapping 0:v:0 would return only the first tile.
        probe=subprocess.run(cmd+['-frames:v','0','-threads','1','-c:v','wrapped_avframe','-f','null','-'],
                             capture_output=True,check=True,timeout=12)
        if b'Tile Grid: hevc' not in probe.stderr or b'xstack:default ->' not in probe.stderr:
            raise ValueError('missing HEIC grid')
        match=re.search(rb'Video: wrapped_avframe,[^\r\n]*? (\d+)x(\d+),',probe.stderr)
        if not match:raise ValueError('missing HEIC dimensions')
        w,h=map(int,match.groups())
        if not (0<w<=12000 and 0<h<=12000 and w*h<=50000000):
            raise ValueError('HEIC dimensions')
        ratio=min(1,768/max(w,h))
        size=f'{max(1,round(w*ratio))}x{max(1,round(h*ratio))}'
        return subprocess.run(cmd+['-frames:v','1','-threads','1','-s',size,'-map_metadata','-1',
                                   '-q:v','3','-c:v','mjpeg','-f','image2pipe','pipe:1'],
                              capture_output=True,check=True,timeout=12)


def canonical(raw,upload=False):
    if registered(raw):return raw
    if raw.startswith(b'\xff\xd8\xff'):fmt='jpeg'
    elif raw.startswith(b'\x89PNG\r\n\x1a\n'):fmt='png'
    elif raw[:4]==b'RIFF' and raw[8:12]==b'WEBP':fmt='webp'
    elif upload and raw[:4] in (b'II*\x00',b'MM\x00*'):fmt='tiff'
    elif upload and raw[:4]==b'GIF8':fmt='gif'
    elif upload and raw[:2]==b'BM':fmt='bmp'
    elif upload and raw[4:8]==b'ftyp' and raw[8:12] in (b'heic',b'mif1',b'avif',b'heix'):fmt='heic'
    else:raise TypeError('Expected JPEG, PNG or WebP')
    memory='256MiB'
    if fmt=='heic' and raw[8:12]!=b'avif':
        limit=os.getenv('AH_HEIC_CACHE_MIB','512')
        if not limit.isascii() or not limit.isdecimal() or not limit.strip('0'):
            raise PreviewError('AH_HEIC_CACHE_MIB 必须为正整数')
        memory=limit+'MiB'
    label='AVIF' if fmt=='heic' and raw[8:12]==b'avif' else fmt.upper()
    try:
        cmd=[runtime.CONVERT,'-limit','thread','2','-limit','memory',memory,
            '-limit','map','0','-limit','disk','0','-limit','width','12000','-limit','height','12000',
            fmt+':-[0]','-auto-orient','-thumbnail','768x768>','-background','white','-alpha','remove',
            '-strip','-quality','82','jpg:-']
        def render(args):
            return subprocess.run(args,input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=12,check=True)
        try:
            proc=render(cmd)
        except subprocess.CalledProcessError as err:
            if b'cache resources exhausted' not in (err.stderr or b'').lower():raise
            if label=='HEIC' and len(raw)>1024:
                try:proc=grid_preview(raw)
                except (ValueError,OSError,subprocess.CalledProcessError):raise err from None
            elif fmt=='jpeg':
                pos=cmd.index('jpeg:-[0]')
                proc=render(cmd[:pos]+['-define','jpeg:size=1536x1536']+cmd[pos:])
            else:raise
    except subprocess.TimeoutExpired:
        raise PreviewError(f'{label} 解码超时（12 秒）') from None
    except subprocess.CalledProcessError as exc:
        error=(exc.stderr or b'').lower()
        if b'cache resources exhausted' in error or b'memory allocation failed' in error:
            reason=f'像素缓存不足（上限 {memory[:-3]} MiB）'
        elif b'exceeds' in error and (b'width' in error or b'height' in error):
            reason='尺寸超过限制（宽高各不超过 12000 像素）'
        elif b'no decode delegate' in error:
            reason='缺少对应的 ImageMagick 解码器'
        else:
            reason='解码失败，请检查文件完整性和编码格式'
        raise PreviewError(f'{label} {reason}') from None
    if not proc.stdout.startswith(b'\xff\xd8') or len(proc.stdout)>2_000_000:
        raise PreviewError('输出不是有效的 JPEG 预览或超过 2 MB')
    return proc.stdout


def searchable_products(products):
    # Index each component independently, keeping the asset's top-level count intact.
    return [entry for product in products for entry in (product,*product.get('components',[]))]


def frame_payloads(raw):
    tax=dictionary()
    asset=describe(dict(title='',tags=[],links=[],shots=[]) | raw,tax)
    frames={}
    for f in asset['frames']:
        people=defaultdict(list)
        for garment in f['outfit']:
            people[garment['person']].append(garment)
        fields={k:f['fields'].get(label,[]) for k,label in FRAME.items()}
        frames[f['n']]=dict(**fields,orientation=asset['orientation'],tags=asset['tags'],
            has_products=bool(f['products']),has_outfit=bool(f['outfit']),products=searchable_products(f['products']),garments=f['outfit'],people=[dict(person=k,garments=v) for k,v in people.items()])
        if f.get('observations'):
            frames[f['n']]['observations']=f['observations']
    return frames

def metadata_digest(frames):
    return hashlib.sha256(json.dumps(frames,sort_keys=True).encode()).hexdigest()

def match_term(key,value):
    return {'key':key,'match':{'value':value}}

def nested(key,clauses):
    return {'nested':{'key':key,'filter':{'must':clauses}}}

def payload_filter(q,rows,tax):
    must=[match_term(k,getattr(q,k)) for k in ['type','orientation'] if getattr(q,k)]
    must.extend(match_term(k,normalize(tax,label,getattr(q,k))) for k,label in FRAME.items() if getattr(q,k))
    scope=getattr(q,'scope','any')
    if not rows and scope!='any':
        must.append(match_term('has_products' if scope=='product' else 'has_outfit',True))
    if rows:
        clothes=[nested('garments',[match_term(k,v) for k,v in r.items()]) for r in rows]
        if len(rows)>1 or scope=='outfit' or getattr(q,'wear',[]):
            must.append(clothes[0] if len(rows)==1 else nested('people',clothes))
        else:
            product=nested('products',[match_term(k,v) for k,v in rows[0].items()])
            must.append(product if scope=='product' or PRODUCT.keys() & rows[0].keys() else {'should':[clothes[0],product]})
    excluded=[match_term('trashed',True)]
    if q.similar:excluded.append(match_term('asset_id',q.similar))
    return {'must':must,'must_not':excluded}

if __name__=='__main__':
    import sys
    data=sys.stdin.buffer.read(128*1024*1024+1)
    if len(data)>128*1024*1024:sys.exit(2)
    sys.stdout.buffer.write(canonical(data,upload=True))
