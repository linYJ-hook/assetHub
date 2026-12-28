"""Read-only field contract. The provider supplies observations, never IDs or status."""
import re
import unicodedata

from assethub_backend.media import media_contract as mc
from assethub_backend.taxonomy.resolve import canonical_item, local_item, dictionary_version, resolve_item
from assethub_backend.taxonomy.snapshot import RULE_VERSION, RELEASE, MAPPING

INTENTS={'包装展示':'包装展示','拆封':'开箱','开盒':'开箱','取出商品':'开箱','装箱':'装箱','商品展示':'商品展示','细节展示':'细节展示','空镜':'空镜','穿搭展示':'穿搭展示','上脚展示':'上脚展示','尺码表':'尺码表','图文说明':'图文说明'}
PHOTO={'shoot':'质检实拍 棚拍 场景实拍 试穿 图文拼图','display':'平铺 手持 摆拍 悬挂 上身 上脚 多图拼接','background':'白底 纯色背景 绿色背景 室内背景 户外背景 透明背景','prop':'测量尺 鞋盒 衣架 包装袋 无道具','visibility':'完整 局部 遮挡','human':'有人物 仅手部 无人物','watermark':'有水印 无水印','lettering':'有文字 无文字'}
SHOE={'shoe_type':'板鞋 跑鞋 篮球鞋 帆布鞋 休闲鞋 拖鞋 凉鞋 靴子 皮鞋 高跟鞋 乐福鞋','upper_height':'低帮 中帮 高帮','fastening':'系带 魔术贴 套脚 拉链 搭扣 混合闭合','toe':'圆头 方头 尖头 露趾'}
OTHER={'logo_at':'鞋侧 鞋舌 鞋底 后跟 鞋面 胸前 背部 衣袖 裤腿 腰部 吊牌 包身','quantity':'单件 多件 单只 一双 多双','usage':'日常 出街 运动 通勤 户外 正式 居家','palette':'纯色 拼色 撞色 渐变 多色'}
PRINTS=['文字印花','图形印花','图文印花','标志','满版印花','无印花']
PLACEMENT=['胸前居中','左胸','右胸','背部','裤腿','袖口','下摆','全身','其他']
TAX=mc.dictionary()
CATEGORY={name:group for group,names in TAX['categories'].items() for name in names}
BASE={tone:family for family,tones in TAX['colors'].items() for tone in tones}
OPTIONS={'单品':list(CATEGORY),'颜色':list(TAX['colors']),'细分色':list(BASE),
         **TAX['attributes'],**TAX['facets']}


STRUCTURE = {k:TAX['design']['options'][v] for k,v in TAX['design']['fields'].items()}
DETAILS = TAX['design']['options']['细节部位']
PRODUCT = {**mc.CLOTH, **mc.PRODUCT}
OPTIONS.update({
    '品类': list(TAX['categories']), '印花类型': PRINTS, '印花位置': PLACEMENT,
    '镜头用途': list(INTENTS), '包装状态': list(mc.PACKAGING),
    '商品构成': ['单品','同款双色','多个独立商品','人物穿搭','人物商品展示','非商品主体','未确认'],
    '标签校验': ['待补充','核心齐全'],
    '场景': '室内 户外 室外 街道 摄影棚 商场 店铺 仓库 办公室 居家 运动场 海边 公园'.split(),
    '动作': '站立 行走 坐姿 奔跑 转身 跳跃 手持 展示 拆封 开盒 取出商品 试穿 装箱'.split(),
    '适用场合': OTHER['usage'].split(),
    '画面主体': [*CATEGORY, *'人物 手 纸箱 包装盒 包装袋 鞋盒 包装纸 卷尺 局部细节 尺码表 商品'.split()],
    '服装': list(CATEGORY), '配饰': TAX['categories']['配饰'], '服装颜色': list(TAX['colors']),
    **{mc.FRAME[k]:v.split() for k,v in PHOTO.items()},
    **{PRODUCT[k]:v.split() for k,v in {**SHOE, **OTHER}.items()},
    **{PRODUCT[k]:list(TAX['colors']) for k in ('accent','upper','outsole')},
    **TAX['design']['options'],
})


def text(v):
    return ' '.join(unicodedata.normalize('NFKC', v).split()) if isinstance(v,str) else ''


def standard(key, value):
    value = text(value)
    if not value:
        return ''
    if key == '单品':
        return canonical_item(value)
    if key in ('服装','配饰','画面主体'):
        value = canonical_item(value) or value
    if key in ('服装颜色','辅色','鞋面主色','鞋底颜色'):
        key = '颜色'
    if key=='细分色':
        value=TAX['aliases']['颜色'].get(value,value)
    value = TAX['aliases'].get(key, {}).get(value, value)
    return next((x for x in OPTIONS.get(key, ()) if x.casefold()==value.casefold()), '')


def model_number(value):
    # Model identifiers are evidence, never a trusted SKU or a new vocabulary entry.
    code = text(value).upper()
    if (re.fullmatch(r'[A-Z0-9]+(?:[ .-][A-Z0-9]+)*',code) and len(code)<=24
            and re.search(r'[0-9]',code) and not re.search(r'[0-9]{7}|TOKEN|PASSWORD|SECRET',re.sub(r'[ .-]', '',code))):
        return code
    return ''


def brands(values):
    result = []
    for v in (values if isinstance(values,list) else [values]):
        name = ''.join(text(v).split()).upper()
        name = mc.BRANDS.get(name, name)
        if (len(name)<=24 and re.fullmatch(r'[一-鿿A-Z0-9]+(?:[&.-][一-鿿A-Z0-9]+)*°?',name)
                and not re.search(r'[0-9]{7}|TOKEN|PASSWORD|SECRET',re.sub(r'[&.-]', '',name))
                and (not name.isdecimal() or name=='361') and name not in
                ('无','未知','不明','NONE','不确定','无品牌','其他') and name not in result):
            result.append(name)
    return result[:3]


class UnpublishedField(ValueError):
    """A deterministic validation failure. Repeating inference cannot publish a value."""


class SnapshotMismatch(ValueError):
    """Never silently reinterpret an analysis task under another published snapshot."""


def check_version(record, *, required=False):
    version = record.get('dictionary_version')
    if (required or version is not None) and version != dictionary_version():
        raise SnapshotMismatch('dictionary version unavailable')
    if record.get('rule_version', RULE_VERSION) != RULE_VERSION:
        raise SnapshotMismatch('rule version unavailable')


def stamp():
    version=dictionary_version()
    return dict(dictionary_version=version, rule_version=RULE_VERSION,
                dictionary=TAX['version'], language='zh-CN', mapping_version=MAPPING['version'],
                taxonomy_version=None if version.startswith('local-') else RELEASE)


def short_text(value, limit=72):
    value = text(value)
    if not 1 <= len(value) <= limit or not re.fullmatch(r"[一-鿿A-Za-z0-9 &.·'-]+",value):
        return ''
    if re.search(r'\d{7}|https?|www\.|按图|未知|看不清|token|bearer|[a-z0-9_-]{22}',value,re.I):
        return ''
    return '' if value.upper() in ('无','不详','NONE','NULL','不确定','不明','其他') else value


def applicable(key, p):
    category = p.get('category')
    garment = category in ('上装','外套','裙装','裤装')
    if key in SHOE or key in ('upper','outsole'):
        return category == '鞋履'
    if key == 'waistband':
        return category in ('裤装','裙装')
    if key in ('neckline','sleeve','strap','depth','tails'):
        return category in ('上装','外套') or p.get('item') in ('连体裤','连衣裙')
    if key in STRUCTURE:
        return garment
    if key in ('material','placement','logo_at','usage'):
        return bool(category)
    if key == 'pattern':
        return True
    return category in TAX['applies'].get(PRODUCT[key], ()) if PRODUCT[key] in TAX['attributes'] else True


REQUIRED_PHOTO = ['拍摄类型','展示方式','商品完整度','背景类型','人物出现']
REQUIRED = {'*':['color'],'上装':['neckline','sleeve'], '外套':['neckline','sleeve'],
            '裤装':['length'], '鞋履':['shoe_type','upper','quantity'], '箱包':['item']}


_INVISIBLE = {"看不清", "无法确认", "未展示", "不可见", "未露出", "未显示", "看不到", "不确定", "未知", "无法判断", "不清晰", "未看到"}
_UNREADABLE = {"无法识别", "未识别", "无法辨认", "未识别到"}


def observation(row, *, sole_detail=False):
    """Provider boundary. Do not promote a sidewall, trim or a guess to an outsole."""
    record = dict(row)
    hidden = row.get("hidden")
    masked = {k for k in hidden if isinstance(k, str) and k in PRODUCT} if isinstance(hidden, list) else set()
    if (not sole_detail or row.get("outsole_visible") is not True) and (row.get("outsole") or
            CATEGORY.get(canonical_item(row.get("item"))) == "鞋履"):
        masked.add("outsole")
    if "color" in masked:
        masked.update(("upper", "shade"))
    for k in masked - {"item", "category"}:
        record["brand" if k == "label_brand" else k] = None
    p = product(record)
    if p:
        for k in masked:
            if k not in p and k not in ("item", "category") and applicable(k, p):
                p["field_reasons"][k] = "not_visible"
    return p


def _visible(row, raw, p):
    features = row.get("visible_features")
    values = {v for v in features[:12] if isinstance(v, str)} if isinstance(features, list) else set()
    for token, label in MAPPING["style_terms"].items():
        if any(token in name and not any(x in name for x in ("无", "非", "不含"))
               for name in (raw, p.get("cut", ""), p.get("pattern", ""))):
            values.add(label)
    # _facts applies the category restriction after the local vocabulary check.
    return sorted(values.intersection({v for k in MAPPING["visual"] for v in MAPPING["attributes"][k][1]}))


def product(row, *, replay=False):
    """Rebuild a single observation from the allowlist, also after focus/colour corrections."""
    raw = short_text((row.get('raw_item') if replay else None) or row.get('item'), 40)
    if not raw:
        return None
    p = {'raw_item':raw}
    item = local_item(raw)
    if item:
        p.update(item=item, category=CATEGORY[item])
    elif raw in TAX['categories']:
        p['category'] = raw
    issues = {}
    for key, label in PRODUCT.items():
        if key in ('category','item','label_brand'):
            continue
        value = row.get(key)
        if key == 'shoe_type' and not value and raw in SHOE[key].split():
            value = raw
        if value in (None,'',[]):
            continue
        if text(value) in _INVISIBLE | _UNREADABLE:
            issues[key] = 'not_visible' if text(value) in _INVISIBLE else 'unrecognized'
            continue
        if not applicable(key,p):
            issues[key] = 'not_applicable'
            continue
        if key=='model_number':
            cleaned=model_number(value)
        elif key in ('cut','print_text'):
            cleaned = short_text(value)
            if key == 'print_text':
                cleaned = cleaned.upper()
        else:
            cleaned = standard(label, value)
            if key in ('color','accent','upper','outsole') and not cleaned:
                shade = standard('细分色', value)
                cleaned = BASE.get(shade)
                if cleaned and key == 'color':
                    p['shade'] = shade
        if cleaned:
            p[key] = cleaned
        else:
            if key not in ('cut','print_text','model_number') and re.fullmatch(r'[一-鿿]{1,12}', text(value)):
                p.setdefault('rejected_values', {})[key] = text(value)
            issues[key] = 'invalid_text' if key in ('cut','print_text','model_number') else 'invalid_enum'
    brand = brands(row.get('label_brand') if replay else row.get('brand'))
    if len(brand)==1:
        p['label_brand'] = brand[0]
    if p.get('shade'):
        if p.setdefault('color', BASE[p['shade']]) != BASE[p['shade']]:
            p.pop('shade')
            issues['shade'] = 'conflict'
    if p.get('upper') and not p.get('color'):
        p['color'] = p['upper']
    if p.get('accent') and p['accent']==p.get('color'):
        p.pop('accent')
    if p.get('accent') and p.get('palette')=='纯色':
        p['palette'] = '拼色'
    if p.get('depth') and p.setdefault('neckline','V领') != 'V领':
        p.pop('depth')
        issues['depth'] = 'conflict'
    if replay:
        for k,v in row.get('field_reasons',{}).items():
            if v == 'not_applicable' and k in PRODUCT and applicable(k, p):
                continue
            if k in PRODUCT and k not in p and v in ('invalid_text','invalid_enum','not_applicable','conflict','not_visible','unrecognized'):
                issues.setdefault(k,v)
                raw_value = row.get('rejected_values',{}).get(k)
                if v == 'invalid_enum' and isinstance(raw_value,str) and re.fullmatch(r'[一-鿿]{1,12}',raw_value):
                    p.setdefault('rejected_values', {})[k] = raw_value
    for key in REQUIRED['*']+REQUIRED.get(p.get('category'), []):
        if not p.get(key):
            issues.setdefault(key, 'not_visible')
    features = _visible(row, raw, p)
    resolved = resolve_item(raw, dict(p, visible_features=features))
    accepted = [v['value'] for v in resolved.get('taxonomy_detail', {}).get('values', [])
                if v['field'] in MAPPING['visual']]
    if accepted:
        p['visible_features'] = sorted(accepted)
    p.update(resolved)
    if not item and p.get('category') and not p['category_gid']:
        p.update(classification_status='parent',reason='local_parent')
    p['field_reasons'] = issues
    p['rule_version'] = RULE_VERSION
    return p


def inventory():
    """Serializable reference for maintenance reports. No source or relationship inputs."""
    from assethub_backend.taxonomy.resolve import ITEM_ALIASES
    fields = []
    frame = dict(mc.FRAME, clothing='服装',accessories='配饰',clothing_color='服装颜色')
    multiple = {'品牌','包装品牌','商品品牌','全片品牌','细节部位','镜头用途','素材用途','画面主体',
                '服装','配饰','服装颜色','场景','景别','动作','适用场合','季节','风格','拍摄角度'}
    for scope, definitions in [('product',dict(PRODUCT,raw_item='原始单品名')),('frame',frame)]:
        for key,label in definitions.items():
            is_product = scope == 'product'
            applies = []
            if is_product:
                applies = [category for category,items in TAX['categories'].items()
                           if key=='raw_item' or any(applicable(key,dict(category=category,item=i)) for i in items)]
            entity = '品牌' in label or key=='model_number'
            aliases = ITEM_ALIASES if key=='item' else mc.BRANDS if '品牌' in label else TAX['aliases'].get(label,{})
            fields.append(dict(
                key=key,label=label,scope=scope,type='entity' if entity else 'enum' if label in OPTIONS else 'text',
                multiple=label in multiple,nullable=True,options=list(OPTIONS.get(label, ())),
                aliases=dict(aliases),applies=applies,
                evidence='system' if key in ('category','quality','composition') else 'visible',
                required_for=[g for g,keys in REQUIRED.items() if key in keys] if is_product
                else ['商品展示'] if label in REQUIRED_PHOTO else []))
    return fields


def validate_observations(objects,purposes):
    if (not isinstance(objects,list) or len(objects)!=1 or not isinstance(objects[0],dict)
            or not set(purposes)&{'开箱','细节展示'} or set(purposes)&{'空镜','尺码表','图文说明'}):
        raise ValueError('invalid partial observation')
    p=objects[0]
    check_version(p,required=True)
    if (not p or p.get('item')=='套装' or p.get('quantity') in ('多件','多双')
            or p!=product(p,replay=True)):
        raise ValueError('unverified partial facts')


def validate_labels(labels):
    """Verify persisted observations against the pinned snapshot before the write transaction."""
    check_version(labels,required=True)
    if any(labels.get(k)!=v for k,v in stamp().items()):
        raise SnapshotMismatch('inconsistent label snapshot')
    permitted_tags=set()
    links=[]
    for shot in labels['shots']:
        for label,values in shot['fields'].items():
            if not isinstance(values,list) or not values:
                raise ValueError('invalid field values')
            if label in ('包装品牌','商品品牌','全片品牌'):
                invalid=[v for v in values if brands(v)!=[v]]
            else:
                invalid=[v for v in values if not v or standard(label,v)!=v]
            if invalid:
                from assethub_backend.operations import ingest_events as ev
                name=ev.diagnostic_token(label)
                bad=[ev.diagnostic_token(v) for v in invalid[:3]]
                ev.event('validate_labels','unpublished_field',field=name,values=bad,frame=shot.get('n'))
                raise UnpublishedField(f'unpublished field value {name}={bad}')
            permitted_tags.update(values)
        if shot.get('style_scope','scene') not in ('product','scene'):
            raise ValueError('invalid style scope')
        if shot.get('composition') and not standard('商品构成',shot['composition']):
            raise ValueError('invalid composition')
        if shot.get('observations'):
            if shot.get('products'):raise ValueError('duplicate product evidence')
            validate_observations(shot['observations'],shot['fields'].get('素材用途',[]))
        if shot.get('products'):
            from assethub_backend.analysis.merch import replay_items, color_variants
            items=shot['products']
            if items!=replay_items(items) or (len(items)>1 and
                    (shot.get('composition')!='同款双色' or not color_variants(items))):
                raise ValueError('invalid product facts')
        for p in shot.get('wearables',[]):
            check_version(p,required=True)
            if p!=dict(product(p,replay=True),person=p['person']) or not 1<=p['person']<=4:
                raise ValueError('invalid clothing facts')
            if p.get('color'):permitted_tags.add(p['color'])
            if not p.get('item'):continue
            permitted_tags.add(p['item'])
            attrs={v:p[k] for k,v in mc.CLOTH.items() if k in p and k not in ('item','category','color')}
            permitted_tags.update(attrs.values())
            link=[p['item'],p.get('color',''),p['person'],shot['n']]
            if attrs:link.append(attrs)
            if link not in links:links.append(link)
    if not set(labels['tags'])<=permitted_tags or sorted(labels['rows'],key=repr)!=sorted(links,key=repr):
        raise ValueError('invalid derived labels')
