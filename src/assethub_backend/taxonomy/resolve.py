"""Read-only classification, paged reference views and optional prompt fragments."""
from .snapshot import CATEGORY, MAPPING, WARDROBE, RELEASE, dictionary_version, key, reader

ITEM_ALIASES = {}
_ITEMS = {key(name): name for group in WARDROBE["categories"].values() for name in group}
for aliases in (WARDROBE["aliases"]["单品"], MAPPING["aliases"]):
    for alias, target in aliases.items():
        if target not in _ITEMS.values() or _ITEMS.setdefault(key(alias), target) != target:
            raise ValueError("conflicting item alias")
        ITEM_ALIASES[alias] = target
_RULES = {key(name): (mode, codes if isinstance(codes, list) else [codes])
          for mode in ("direct", "parent", "conditional", "specific")
          for name, codes in MAPPING[mode].items()}


def branch_aliases(gid):
    """Reviewed direct aliases for unresolved objects in older search projections."""
    if not gid or not gid.startswith(CATEGORY):
        return ()
    prefix=gid[len(CATEGORY):]+'-'
    return tuple(alias for alias,target in MAPPING['aliases'].items()
                 if (MAPPING['direct'].get(target,'')+'-').startswith(prefix))


def canonical_item(name):
    return _ITEMS.get(key(name), "") if isinstance(name, str) else ""


def local_item(name):
    """Preserve specific terms while selecting the nearest reviewed local item."""
    item = canonical_item(name)
    if item or not name:
        return item
    # An exact official node takes precedence over a partial name match.
    with reader(dictionary_version()) as db:
        if db:
            matches = _exact(db, name)
            if len(matches) == 1:
                ancestors = db.execute("""SELECT ancestor FROM ancestry JOIN category
                    ON gid=ancestor WHERE descendant=? ORDER BY level DESC""", (matches[0],))
                for row in ancestors:
                    names = {canonical_item(term) for term in _ITEMS
                             if (rule := _rule(term)) and rule[0] in ("direct", "parent")
                             and CATEGORY+rule[1][0] == row[0]}
                    if len(names) == 1:
                        return names.pop()
                return ""
    # Only strip known modifiers. Never classify arbitrary suffixes like a phone-case accessory.
    rest = name
    for _ in range(3):
        prefix = next((v for v in MAPPING["modifiers"] if rest.startswith(v)), None)
        if not prefix:
            break
        rest = rest[len(prefix):]
        if canonical_item(rest):
            return canonical_item(rest)
    return ""


def _pinned(version):
    active = dictionary_version()
    if version is not None and version != active:
        raise ValueError("taxonomy version mismatch")
    return active


def category_name(gid, version=None):
    if not isinstance(gid, str) or not gid.startswith(CATEGORY):
        return ""
    with reader(_pinned(version)) as db:
        row = db.execute("SELECT name FROM category WHERE gid=?", (gid,)).fetchone() if db else None
        return row[0] if row else ""


def _rule(name):
    return _RULES.get(key(name)) or _RULES.get(key(canonical_item(name)))


def summary():
    version = dictionary_version()
    with reader(version) as db:
        counts = dict(db.execute("SELECT * FROM metadata").fetchone()) if db else {}
    return dict(available=bool(counts), release=RELEASE, local_items=sum(map(len, WARDROBE["categories"].values())),
                version=version, **{k: v for k, v in counts.items() if k != "version"})


def _page(db, version, query, params, limit, cursor):
    offset = int(cursor or 0)
    if offset < 0 or offset > 1000000 or not 1 <= limit <= 100:
        raise ValueError("invalid taxonomy page")
    rows = []
    total = 0
    if db:
        total = db.execute("SELECT count(*) FROM (" + query + ")", params).fetchone()[0]
        rows = [dict(row) for row in db.execute(query + " LIMIT ? OFFSET ?", (*params, limit, offset))]
    more = offset + len(rows) < total
    return dict(version=version, items=rows, total=total, truncated=more,
                next_cursor=offset + len(rows) if more else None)


def lookup(q="", parent_gid=None, limit=8, cursor=0, version=None):
    version = _pinned(version)
    query = "SELECT gid,name,name_en,path,parent_gid,level,has_children FROM category WHERE "
    params = []
    if not q.strip():
        query += "parent_gid IS ?"
        params.append(parent_gid or None)
    else:
        rule = _rule(q)
        if rule:
            params = [CATEGORY + code for code in rule[1]]
            query += "gid IN (" + ",".join("?" for _ in params) + ")"
        else:
            query += "(zh_key=? OR en_key=?)"
            params = [key(q), key(q)]
        if parent_gid:
            query += " AND gid IN (SELECT descendant FROM ancestry WHERE ancestor=?)"
            params.append(parent_gid)
    with reader(version) as db:
        return _page(db, version, query + " ORDER BY gid", params, limit, cursor)


def attributes(category_gid, limit=6, cursor=0, version=None):
    version = _pinned(version)
    with reader(version) as db:
        page = _page(db, version, """SELECT gid,name,handle,extended,enabled FROM applicability
                    WHERE category=? ORDER BY enabled DESC,handle""", [category_gid], limit, cursor)
        options = {item["gid"]: [] for item in page["items"]}
        if options:
            placeholders = ",".join("?" for _ in options)
            rows = db.execute(f"""SELECT * FROM (
                SELECT attribute,gid,name,handle,row_number() OVER (PARTITION BY attribute ORDER BY gid) n
                FROM option WHERE attribute IN ({placeholders})
            ) WHERE n<=9 ORDER BY attribute,n""", tuple(options))
            for attribute, gid, name, handle, _ in rows:
                options[attribute].append(dict(gid=gid, name=name, handle=handle))
        for item in page["items"]:
            values = options[item["gid"]]
            item.update(values=values[:8], values_truncated=len(values)>8)
        return page


def _facts(db, gid, facts):
    rows = db.execute("""SELECT f.field,f.local_value,f.attribute,f.value,a.name,o.name,o.handle
        FROM field_map f JOIN applicability a ON a.gid=f.attribute AND a.enabled=1
        JOIN option o ON o.gid=f.value AND o.attribute=f.attribute
        WHERE a.category=? ORDER BY f.field""", (gid,))
    mapped, display = [], []
    for field, local, attribute, value, name, label, handle in rows:
        if facts.get(field) != local:
            continue
        mapped.append(dict(attribute_gid=attribute, value_gid=value, source="visible"))
        display.append(dict(field=field, name=name, value=local, official=label, handle=handle))
    return mapped, display


def _under(db, gid, root):
    return bool(db.execute("SELECT 1 FROM ancestry WHERE ancestor=? AND descendant=?",
                           (root, gid)).fetchone())


def _exact(db, name):
    if not isinstance(name, str) or not name.strip():
        return []
    return [row[0] for row in db.execute(
        "SELECT gid FROM category WHERE zh_key=? OR en_key=?", (key(name), key(name)))]


def _refine(db, roots, facts, name):
    """Intersect typed evidence with the approved branches, never choose a sibling by depth."""
    candidates = {}
    for code, conditions in MAPPING["refinements"]:
        if all(facts.get(field) in values for field, values in conditions.items()):
            gid = CATEGORY + code
            if any(_under(db, gid, root) for root in roots):
                candidates.setdefault(gid, set()).update(conditions)
    # A style can name a descendant in any vertical, including non-apparel.
    # Only exact, unambiguous dictionary terms may narrow the item.
    for field in ("cut", "shoe_type"):
        term = facts.get(field)
        if not isinstance(term, str) or not term or key(term) == key(name):
            continue
        rule = _rule(term)
        if rule and rule[0] == "conditional":
            continue
        matches = [g for g in _exact(db, term) if any(_under(db, g, root) for root in roots)]
        if len(matches) == 1:
            candidates.setdefault(matches[0], set()).add(field)
    if not candidates:
        return None, [], False
    deepest = [g for g in candidates if all(_under(db, g, parent) for parent in candidates)]
    if len(deepest) != 1:
        return None, [], True
    return deepest[0], sorted(set.union(*candidates.values())), False


def resolve_item(name, facts=None, *, version=None, trusted_parent_gid=None):
    """Only pass trusted_parent_gid from a verified source mapping, never model output."""
    version = _pinned(version)
    facts = dict(facts or {})
    name = name if isinstance(name, str) else ""
    item = canonical_item(name)
    rule = _rule(name)
    result = dict(category_gid=None, classification_status="pending", dictionary_version=version,
                  ancestor_gids=[], attributes=[], reason="unmapped")
    with reader(version) as db:
        if db is None:
            return dict(result, reason="snapshot_unavailable")
        if item and facts.get("item") and canonical_item(facts["item"]) != item:
            return dict(result, reason="conflict")
        if item:
            facts["item"] = item
        if rule:
            mode, codes = rule
            roots = [CATEGORY + code for code in codes]
        else:
            # A new local alias is never created. Only exact published names qualify.
            roots = _exact(db, name)
            mode = "official"
            if not roots:
                base = local_item(name)
                if not base or not _rule(base):
                    return result
                return resolve_item(base, facts, version=version, trusted_parent_gid=trusted_parent_gid)
        if trusted_parent_gid:
            compatible = [g for g in roots if _under(db, g, trusted_parent_gid)]
            if not compatible:
                return dict(result, reason="conflict")
            if mode == "conditional" and len(compatible) == 1 and len(roots) > 1:
                mode = "specific"
            roots = compatible
        if item == "卫衣" and mode == "specific":
            neck = facts.get("neckline")
            if neck in ("圆领", "V领", "连帽") and (neck == "连帽") != (CATEGORY+"aa-1-13-13" in roots):
                return dict(result, reason="conflict")
        if item == "运动鞋" and mode == "specific":
            shoe = facts.get("shoe_type")
            if shoe in ("板鞋", "篮球鞋", "跑鞋") and (shoe == "板鞋") != (CATEGORY+"aa-8-8" in roots):
                return dict(result, reason="conflict")
        for field in MAPPING["visual"]:
            allowed = MAPPING["attributes"][field][1]
            labels = facts.get("visible_features") or []
            values = {v for v in labels if isinstance(v, str) and v in allowed}
            if len(values) == 1:
                facts[field] = values.pop()
        gid, evidence, conflict = _refine(db, roots, facts, name)
        reason = "conflict" if conflict else mode
        if gid:
            reason = "joint"
        elif mode == "conditional" or len(roots) != 1:
            fallback = MAPPING["fallback"].get(item)
            if not fallback:
                return dict(result, reason="conflict" if conflict else "ambiguous")
            gid = CATEGORY + fallback
            if trusted_parent_gid and not _under(db, gid, trusted_parent_gid):
                return dict(result, reason="conflict")
            reason = "conflict" if conflict else "ambiguous"
        else:
            gid = roots[0]
        row = db.execute("SELECT path,name_en,has_children FROM category WHERE gid=?", (gid,)).fetchone()
        if not row:
            raise ValueError("taxonomy mapping unavailable")
        ancestors = [r[0] for r in db.execute("""SELECT ancestor FROM ancestry
            JOIN category ON gid=ancestor WHERE descendant=? ORDER BY level""", (gid,))]
        attributes, display = _facts(db, gid, facts)
        result.update(category_gid=gid, classification_status="parent" if row[2] else "classified",
                      ancestor_gids=ancestors, reason=reason, attributes=attributes,
                      taxonomy_detail=dict(path=row[0], name_en=row[1], evidence=evidence, values=display))
        return result


def context(names, category_gids=()):
    """Return a single bounded fragment for the whole request. Only text goes to a model."""
    version = dictionary_version()
    lines, choices, fields = [], {}, set()
    truncated = False
    for index, name in enumerate(names):
        rule = _rule(name)
        if not name or (rule and rule[0] != "conditional"):
            continue
        if len(lines) == 8:
            truncated = True
            break
        page = lookup(name, limit=8-len(lines), version=version)
        batch = [f"{len(lines)+i} {row['path']}" for i, row in enumerate(page["items"], 1)]
        if page["truncated"] or len("\n".join(lines + batch)) > 800:
            truncated = True
            continue
        for row in page["items"]:
            choices[len(choices)+1] = (index, row["gid"])
        lines.extend(batch)
    category_text = "\n".join(lines)
    for gid in dict.fromkeys(category_gids):
        for attr in attributes(gid, version=version)["items"]:
            if not attr["enabled"] or attr["handle"] in fields:
                continue
            field = next(values for handle, values in MAPPING["attributes"].values() if handle == attr["handle"])
            line = attr["name"] + " " + "/".join(list(field)[:8])
            if len(fields) >= 6 or len("\n".join(lines+[line])) > 1600:
                truncated = True
                continue
            lines.append(line)
            fields.add(attr["handle"])
            truncated |= len(field) > 8
    return dict(version=version, text="\n".join(lines), category_text=category_text,
                choices=choices, truncated=truncated)


def choice_gid(fragment, index, number, name, *, parent_gid=None):
    """Validate a temporary, per-object choice. A suggestion cannot publish a new rule."""
    if type(number) is not int or fragment["version"] != dictionary_version():
        return None
    choice = fragment["choices"].get(number)
    if not choice or choice[0] != index:
        return None
    page = lookup(name, parent_gid, version=fragment["version"])
    if not page["truncated"] and any(row["gid"] == choice[1] for row in page["items"]):
        return choice[1]
    return None
