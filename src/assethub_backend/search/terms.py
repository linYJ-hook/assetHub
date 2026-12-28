"""Deterministic Chinese phrase binding. Preserve unknown terms for literal matching."""
from functools import lru_cache
import re
from assethub_backend.media.media_contract import BRANDS, CLOTH, FRAME, PRODUCT
from assethub_backend.taxonomy.normalize import OPTIONS, TAX, text
from assethub_backend.taxonomy.resolve import ITEM_ALIASES


BROAD = {'鞋':'鞋履','鞋子':'鞋履','包':'箱包','包包':'箱包','上衣':'上装','裙子':'裙装','裤子':'裤装'}
BRANCHES = {'帽子':'aa-2-17','长裤':'aa-1-12','玩具':'tg-5'}


def vocabulary():
    terms = {}
    keys = ('color','shade','item','category','material','pattern','fit','sleeve','neckline',
            'waist','length','upper_height','shoe_type','fastening','toe','print_type',
            'background','display','shoot','angle','shot','action','scene','style','season',
            'visibility','detail','purpose','human','prop')
    labels = CLOTH | PRODUCT | FRAME
    for key in keys:
        label = labels[key]
        for value in OPTIONS.get(label,()):
            terms.setdefault(value.casefold(), {key:value})
        for word,value in TAX['aliases'].get(label,{}).items():
            if value in OPTIONS.get(label,()):
                terms.setdefault(word.casefold(),{key:value})
    for category in TAX['categories']:terms[category.casefold()]={'category':category}
    for alias,item in ITEM_ALIASES.items():
        facts = {'item':item}
        if alias in OPTIONS['鞋款']:facts['shoe_type']=alias
        if alias=='牛仔外套':facts['material']='牛仔布'
        terms[alias.casefold()] = facts
    for brand in (*BRANDS,*BRANDS.values()):
        if brand.isdecimal():continue
        terms[brand.casefold()] = {'label_brand':BRANDS.get(brand,brand)}
    for word,category in BROAD.items():
        if category in TAX['categories']:
            terms[word]={'category':category}
    for word,code in BRANCHES.items():
        terms[word]={'category_gid':'gid://shopify/TaxonomyCategory/'+code}
    return terms


TERMS = vocabulary()
LONGEST = max(map(len,TERMS))


def parse_word(value):
    word = text(value).casefold()
    if len(word)>64:return None

    @lru_cache(None)
    def parse(start):
        if start==len(word):return ()
        if start and word[start]=='的' and start+1<len(word) and word[start+1]!='的':
            return parse(start+1)
        for end in range(min(start+LONGEST,len(word)),start,-1):
            facts=TERMS.get(word[start:end])
            if facts:
                rest=parse(end)
                if rest is not None:return (facts,*rest)
        return None
    return parse(0)


PRIVATE = re.compile('客户|姓名|联系人|文件|路径|内部|私密|订单|微信|手机号码|key|user|admin|密码|密钥|令牌|电话|地址|账号|邮箱|身份证|secret|token|password|bearer',re.I)


def safe_words(query):
    words=query.split()
    if (1<=len(words)<=3 and all(re.fullmatch(r'[一-鿿a-zA-Z]{1,16}',w) for w in words)
            and not PRIVATE.search(''.join(words))):
        return words
    return []


def bind(q,rows):
    if not q.query or q.wear:return q,rows
    row=dict(rows[0]) if rows else {}
    fields={}
    literal=[]
    tokens=safe_words(q.query)
    for token in q.query.split():
        parts=parse_word(token)
        if not parts:
            literal.append(token)
            continue
        for facts in parts:
            for key,value in facts.items():
                if key=='category_gid':
                    if q.category_gid:
                        if q.category_gid!=value:
                            literal.append(next(word for word,code in BRANCHES.items() if value.endswith('/'+code)))
                        continue
                    if fields.get(key,value)!=value:return q,None
                    fields.update(category_gid=value,descendants=True)
                    continue
                target=fields if key in FRAME else row
                current=target.get(key) or (getattr(q,key,'') if key in FRAME else '')
                if current and current!=value:return q,None
                target[key]=value
    if row.get('shade') and row.get('color') and row['shade'] not in TAX['colors'].get(row['color'],()):
        return q,None
    # Keep the shopper's original noun for the independent visual channel.
    if any(t in BROAD or t in BRANCHES for t in tokens) and not (q.semantic or rows or q.category_gid
            or q.similar or q.same_style or q.related or q.mode=='exact'):
        fields['semantic']=q.query
    return q.model_copy(update=dict(fields,query=' '.join(literal))),[row] if row else []
