"""Evaluate catalog facts on one frame and one subject before ranking files."""
from collections import defaultdict

from assethub_backend.media.media_contract import FRAME, searchable_products, normalize
from assethub_backend.search.grouping import relationship


def check(values, expected, missing, key):
    if not isinstance(values, (list, tuple, set)):
        values = [values]
    known = [v for v in values if v and v not in ('未知', '未确认', '不详', 'unknown')]
    if not known:
        missing.append(key)
        return True
    return expected in known


def product_match(product, row, q):
    missing = []
    if not all(check(product.get(k), value, missing, k) for k,value in row.items()):
        return None
    if q.sku and (product.get('trusted') is not True or product.get('sku') != q.sku):
        return None
    if q.category_gid:
        gids = [product.get('category_gid')]
        if q.descendants:
            gids.extend(product.get('ancestor_gids') or [])
            if not any(gids) and product.get('classification_status')=='pending':
                from assethub_backend.taxonomy.resolve import branch_aliases
                if product.get('raw_item') in branch_aliases(q.category_gid):
                    gids.append(q.category_gid)
        if not check(gids, q.category_gid, missing, 'category_gid'):
            return None
    for attr in q.attributes:
        key, value = attr.split('=', 1)
        values = [a.get('value_gid') for a in product.get('attributes') or []
                  if a.get('attribute_gid') == key]
        if not check(values, value, missing, key):
            return None
    return missing


def outfit_match(garments, rows):
    # Assign each garment once. The mask has at most four requested bits.
    best = {0: []}
    for garment in garments:
        for mask, previous in list(best.items()):
            for i, row in enumerate(rows):
                bit = 1 << i
                if mask & bit:
                    continue
                missing = []
                if all(check(garment.get(k), value, missing, k) for k,value in row.items()):
                    candidate = previous + missing
                    if mask|bit not in best or len(candidate) < len(best[mask|bit]):
                        best[mask|bit] = candidate
    return best.get((1 << len(rows)) - 1)


def subjects(frame, q, rows):
    clothes = frame['outfit']
    products = searchable_products(frame['products'])
    observations = frame.get('observations',[])
    product_only = q.scope == 'product' or q.sku
    if q.scope=='any' and not q.wear and not q.sku:
        products.extend(observations)
    if not q.wear and q.scope != 'outfit':
        for product in products:
            missing = product_match(product, rows[0] if rows else {}, q)
            if missing is not None:
                yield product, missing, None
    if not product_only:
        people = defaultdict(list)
        for garment in clothes:
            people[garment['person']].append(garment)
        for person, garments in people.items():
            if q.wear:
                missing = outfit_match(garments,rows)
                if missing is not None:
                    yield None, missing, person
            else:
                for garment in garments:
                    missing = product_match(garment, rows[0] if rows else {}, q)
                    if missing is not None:
                        yield garment, missing, person
    if not products and not clothes and not observations:
        missing = [k for row in rows for k in row]
        if q.sku:
            return
        if q.category_gid:
            missing.append('category_gid')
        missing.extend(q.attributes)
        if q.scope != 'any' or q.wear:
            missing.append('scope')
        yield None, missing, None


def frame_hits(asset, frame, q, rows, tax, seed, shared, visual, target, preferences):
    if q.type and asset['type'] != q.type:
        return
    common = []
    if q.orientation and not check(asset.get('orientation'), q.orientation, common, 'orientation'):
        return
    for k, label in FRAME.items():
        value = getattr(q, k)
        if k=='style' and value and (q.scope=='product' or seed is not None or q.category_gid or q.sku
                                     or (rows and frame['products'] and not frame['outfit'])) and frame.get('style_scope')!='product':
            common.append('style_scope')
            continue
        if value and not check(frame['fields'].get(label), normalize(tax,label,value), common,k):
            return
    for product, missing, person in subjects(frame, q, rows):
        obj = product or {}
        missing = common + missing
        if q.query:
            terms = [str(asset['id']), '#'+str(asset['id']), asset['title'], *asset['tags']]
            terms.extend(v for v in obj.values() if isinstance(v,str))
            terms.extend(v for g in frame['outfit'] if not product and g.get('person') == person
                         for v in g.values() if isinstance(v,str))
            text = ' '.join(terms).casefold()
            if not all(w.casefold() in text for w in q.query.split()):
                missing.append('query')
        evidence = []
        if seed is not None:
            group, evidence = relationship(seed, obj, shared, visual)
            if not group:
                continue
            if missing:
                group = 'similar'
        else:
            group = 'exact' if target and not missing else 'reference'
        if group not in ('exact','confirmed') and (not visual or q.strict):
            continue
        hit = dict(frame)
        if product:
            if person is not None:
                hit['matched_wearables'] = [product]
            elif any(product is p for p in frame.get('observations',())):
                hit['matched_observations'] = [product]
            else:
                hit['matched_products'] = [product]
        if person is not None:
            hit['matched_person'] = person
        preference = sum(value in frame['fields'].get(FRAME[k], []) if k in FRAME
                         else obj.get(k) == value for k,value in preferences)
        yield group, sorted(set(missing)), evidence, hit, preference
