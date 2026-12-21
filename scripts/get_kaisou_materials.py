#!/usr/bin/env python3
"""
get_kaisou_materials.py - Generate kaisou_materials.json for poi-plugin-leveling-plan

Data sources (replaces the old api_start2 + main.js-switch-regex pipeline):
  1. api_start2.json (from https://api.kcwiki.moe/start2):
     - remodel graph: api_aftershipid / api_afterlv edges (incl. reversible cycles)
     - ammo/steel costs: api_afterbull / api_afterfuel
     - api_mst_shipupgrade: blueprint/catapult/report/aviation/arms/boiler/tech
       (authoritative for the fields it carries; also used as fallback)
  2. en.kancollewiki.net structured data modules:
     - Module:Data/Ship/<Name>   : per-form remodel costs (_remodel_* fields,
       incl. _remodel_arsenal = Arsenal Resource and _remodel_equipment with
       optional stars)
     - Module:Data/Equipment/*   : equipment name -> game equip id
  The game client's main.js is no longer parsed: its mirrors are stale and the
  obfuscation constants drift, which silently dropped devkit/buildkit data.

Output schema (one entry per remodel edge, keyed by the pre-remodel form id):
  "<cur_ship_id>": {
    "ammo": int,            # api_afterbull of the pre-remodel form
    "steel": int,           # api_afterfuel
    "consumable": [[useitem_id, count], ...],
    "equipment":   [[equip_id, count, stars?], ...]   # stars optional;
                  # stars=10 means star-max, stars=N means star N or above
  }
  Legacy dual-emit (transition period): old plugin releases (<=0.4.0) cannot
  read the `equipment` field, so every boiler equipment row is mirrored into
  `consumable` under the legacy pseudo-useitem id 899. The new plugin parser
  maps 899 back to equipment 87 and drops it whenever the real equipment row
  is present, so neither side double-counts. Retire this together with the
  plugin-side LEGACY_CONSUMABLE_ALIASES once adoption is high enough.

Usage: python3 get_kaisou_materials.py <api_start2.json> <output.json>
"""
import json
import re
import sys
import time
import urllib.parse
import urllib.request

WIKI_API = 'https://en.kancollewiki.net/w/api.php'
UA = 'poi-equip-ships-data sync script (github.com/aabbcco/poi-equip-ships-data)'
MODULE_NS = 828
SHIP_PREFIX = 'Data/Ship/'
EQUIP_PREFIX = 'Data/Equipment/'
FETCH_PAUSE = 0.3

# wiki _remodel_* field -> game useitem id
CONSUMABLE_FIELDS = [
    ('_remodel_blueprint', 58),             # 改装设计图
    ('_remodel_catapult', 65),             # 试制甲板用弹射器
    ('_remodel_report', 78),               # 战斗详报
    ('_remodel_development_material', 3),  # 开发资材
    ('_remodel_construction_material', 2), # 高速建造材
    ('_remodel_gunmat', 75),               # 新型砲熕兵装资材
    ('_remodel_airmat', 77),               # 新型航空兵装资材
    ('_remodel_armmat', 94),               # 新型兵装资材
    ('_remodel_overseas', 100),            # 海外舰最新技术
    ('_remodel_arsenal', 104),             # 工厂资源 (Arsenal Resource)
    ('_remodel_screw', 4),                 # 改修资材
]
# reverse-conversion fields (block-internal reversion), same item ids
CONSUMABLE_TO_FIELDS = [(f.replace('_remodel_', '_remodel_to_'), uid)
                        for f, uid in CONSUMABLE_FIELDS]
BOILER_EQUIP_ID = 87  # 新型高温高圧缶 is slotitem 87, NOT a useitem
LEGACY_BOILER_ID = 899  # 旧插件兼容的虚构 useitem id（过渡期双发，勿扩大使用范围）

# wiki field (without _remodel_ prefix) per useitem id, for the fields the
# api also carries - used for the direction-aware merge below
WIKI_FIELD_BY_UID = {
    58: 'blueprint',
    65: 'catapult',
    78: 'report',
    77: 'airmat',
    94: 'armmat',
    100: 'overseas',
}

# api_mst_shipupgrade field -> useitem id (cross-check / fallback)
API_FIELD_MAP = {
    'api_drawing_count': 58,
    'api_catapult_count': 65,
    'api_report_count': 78,
    'api_aviation_mat_count': 77,
    'api_arms_mat_count': 94,
    'api_tech_count': 100,
}

warnings = []


def warn(msg):
    warnings.append(msg)
    print('WARN: ' + msg, file=sys.stderr)


# ---------------- wiki fetching ----------------

def api_get(params):
    url = WIKI_API + '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read().decode('utf-8'))


def enumerate_modules(prefix):
    titles, cont = [], None
    while True:
        params = {'action': 'query', 'list': 'allpages', 'apnamespace': MODULE_NS,
                  'apprefix': prefix, 'aplimit': '500', 'format': 'json'}
        if cont:
            params['apcontinue'] = cont
        d = api_get(params)
        titles += [p['title'] for p in d['query']['allpages']
                   if not p['title'].endswith('/doc')]
        cont = (d.get('continue') or {}).get('apcontinue')
        if not cont:
            return titles


def fetch_contents(titles):
    out = {}
    for i in range(0, len(titles), 50):
        batch = titles[i:i + 50]
        d = api_get({'action': 'query', 'prop': 'revisions', 'rvprop': 'content',
                     'rvslots': 'main', 'titles': '|'.join(batch), 'format': 'json'})
        for p in d['query']['pages'].values():
            revs = p.get('revisions')
            if not revs:
                warn('no revision for %s' % p.get('title'))
                continue
            rev = revs[0]
            content = rev.get('slots', {}).get('main', {}).get('*', rev.get('*'))
            if content is not None:
                out[p['title']] = content
        time.sleep(FETCH_PAUSE)
    return out


# ---------------- lua data-module parsing ----------------

def strip_lua_comment(line):
    """Remove a trailing -- comment that is not inside a string."""
    in_str = False
    i = 0
    while i < len(line) - 1:
        ch = line[i]
        if ch == '"':
            in_str = not in_str
        elif not in_str and ch == '-' and line[i + 1] == '-':
            return line[:i].rstrip()
        i += 1
    return line


def parse_ship_module(text, base_name):
    """Parse a Module:Data/Ship/<Name> page into a list of form dicts."""
    forms, cur, in_equip, equip_list, skip = [], None, False, None, 0
    for raw in text.splitlines():
        line = strip_lua_comment(raw).strip()
        if not line or line.startswith('--') or line == 'return {':
            continue
        if skip > 0:
            skip += line.count('{') - line.count('}')
            continue
        m = re.match(r'^\["(.*)"\]\s*=\s*\{$', line)
        if m and cur is None and not in_equip:
            cur = {'base': base_name, 'suffix': m.group(1)}
            forms.append(cur)
            continue
        if cur is None:
            continue
        if re.match(r'^seasonals\s*=\s*\{', line):
            break  # seasonal forms never carry remodel costs
        if in_equip:
            if line == '},':
                in_equip = False
            else:
                em = re.match(r'^\{\s*(.+?)\s*\},?$', line)
                if em:
                    entry = {}
                    for k, v in re.findall(r'(\w+)\s*=\s*("[^"]*"|\d+|true|false)',
                                            em.group(1)):
                        entry[k] = v.strip('"') if k == 'equipment' else (
                            int(v) if v.isdigit() else (v == 'true'))
                    if entry.get('equipment'):
                        equip_list.append(entry)
            continue
        if line == '},':
            cur = None
            continue
        if line == '}':
            break
        fm = re.match(r'^(_[A-Za-z0-9_]+)\s*=\s*(.*)$', line)
        if not fm:
            continue
        field, value = fm.group(1), fm.group(2).rstrip(',').strip()
        if value == '{':
            if field == '_remodel_equipment':
                in_equip, equip_list = True, cur.setdefault('remodel_equipment', [])
            else:
                skip = 1
            continue
        if value.startswith('{'):
            continue  # single-line table (dates, types, ...)
        if value == 'false':
            cur[field] = False
        elif value == 'true':
            cur[field] = True
        elif value == 'nil':
            cur[field] = None
        elif re.match(r'^-?\d+$', value):
            cur[field] = int(value)
        elif value.startswith('"') and value.endswith('"'):
            cur[field] = value[1:-1]
        else:
            cur[field] = value
    return forms


def parse_equip_module(text):
    """Extract _name/_japanese_name/_id from a flat Module:Data/Equipment page."""
    def grab(field):
        m = re.search(r'^\s*%s\s*=\s*"([^"]*)"' % field, text, re.M)
        return m.group(1) if m else None
    m = re.search(r'^\s*_id\s*=\s*(\d+)', text, re.M)
    return {'id': int(m.group(1)) if m else None,
            'name': grab('_name'), 'ja': grab('_japanese_name')}


# ---------------- main ----------------

def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    api_path, out_path = sys.argv[1], sys.argv[2]

    with open(api_path, 'r', encoding='utf8') as f:
        api = json.load(f)
    data = api.get('api_data', api)
    ships = {s['api_id']: s for s in data['api_mst_ship'] if s['api_id'] < 1500}
    upgrades = {}
    for it in data.get('api_mst_shipupgrade', []):
        cur = it.get('api_current_ship_id', 0)
        if cur > 0:
            upgrades[cur] = it

    print('Enumerating wiki ship modules ...')
    ship_titles = enumerate_modules(SHIP_PREFIX)
    print('  %d ship modules' % len(ship_titles))
    print('Enumerating wiki equipment modules ...')
    equip_titles = enumerate_modules(EQUIP_PREFIX)
    print('  %d equipment modules' % len(equip_titles))

    print('Fetching module contents ...')
    ship_texts = fetch_contents(ship_titles)
    equip_texts = fetch_contents(equip_titles)
    print('  got %d ship pages, %d equipment pages'
          % (len(ship_texts), len(equip_texts)))

    # equipment name -> id
    equip_ids, equip_ja = {}, {}
    for title, text in equip_texts.items():
        e = parse_equip_module(text)
        if e['id'] is None:
            continue
        mod_name = title[len('Module:Data/Equipment/'):]
        for key in filter(None, (mod_name, e['name'])):
            equip_ids.setdefault(key, e['id'])
        if e['ja']:
            equip_ja.setdefault(e['ja'], e['id'])

    def resolve_equip(name):
        if name in equip_ids:
            return equip_ids[name]
        if name in equip_ja:
            return equip_ja[name]
        # lazy single-page fetch as a last resort (new equipment)
        try:
            d = api_get({'action': 'query', 'prop': 'revisions', 'rvprop': 'content',
                         'rvslots': 'main', 'titles': 'Module:Data/Equipment/' + name,
                         'format': 'json', 'redirects': 1})
            for p in d['query']['pages'].values():
                rev = (p.get('revisions') or [{}])[0]
                content = rev.get('slots', {}).get('main', {}).get('*', rev.get('*'))
                if content:
                    e = parse_equip_module(content)
                    if e['id'] is not None:
                        equip_ids[name] = e['id']
                        return e['id']
        except Exception:
            pass
        return None

    # ship forms
    forms_by_id, refmap = {}, {}
    for title, text in ship_texts.items():
        base = title[len('Module:Data/Ship/'):]
        # alternate-universe modules (Mist:*, Vita:*, ...) reuse real api ids
        # and would shadow the canon forms
        if ':' in base:
            continue
        for blk in parse_ship_module(text, base):
            refmap[(base, blk['suffix'])] = blk
            aid = blk.get('_api_id')
            if isinstance(aid, int) and aid not in forms_by_id:
                blk['module_base'] = base
                forms_by_id[aid] = blk

    def resolve_ref(ref):
        if not ref:
            return None
        base, _, suffix = ref.partition('/')
        return refmap.get((base, suffix))

    def materials_from(block, prefix, equip_list):
        cons = []
        for field, uid in (CONSUMABLE_FIELDS if prefix == '_remodel_'
                            else CONSUMABLE_TO_FIELDS):
            v = block.get(field)
            if isinstance(v, bool):
                v = 1 if v else 0
            if isinstance(v, int) and v > 0:
                cons.append([uid, v])
        equip = []
        for e in (equip_list or []):
            eid = resolve_equip(e['equipment'])
            if eid is None:
                warn('unresolvable equipment name in remodel cost: %r' % e)
                continue
            row = [eid, int(e.get('count') or 1)]
            if isinstance(e.get('stars'), int):
                row.append(e['stars'])
            equip.append(row)
        # reverse conversions track the boiler as _remodel_to_boiler
        if prefix == '_remodel_to_':
            b = block.get('_remodel_to_boiler')
            if isinstance(b, int) and b > 0:
                equip.append([BOILER_EQUIP_ID, b])
        return cons, equip

    output = {}
    wiki_edges, fallback_edges = 0, 0
    for cur_id, s in sorted(ships.items()):
        after_id = int(s.get('api_aftershipid') or 0)
        if after_id <= 0:
            continue
        cur_blk, after_blk = forms_by_id.get(cur_id), forms_by_id.get(after_id)
        cons, equip, source, matched = [], [], 'fallback', False
        # 1) forward conversion: costs live on the target form's block
        if after_blk is not None and after_blk.get('_remodel_from') \
                and cur_blk is not None:
            frm = after_blk['_remodel_from']
            prev_ref = '%s/%s' % (after_blk['module_base'], cur_blk['suffix'])
            if frm == prev_ref or resolve_ref(frm) is cur_blk:
                cons, equip = materials_from(after_blk, '_remodel_',
                                              after_blk.get('remodel_equipment'))
                source, matched = 'wiki-forward', True
        # 2) reversible conversion: costs live on the current form's block
        if not matched and cur_blk is not None and cur_blk.get('_remodel_to_level') \
                and cur_blk.get('_remodel_to'):
            tgt = resolve_ref(cur_blk['_remodel_to'])
            if tgt is not None and after_blk is not None \
                    and tgt.get('_api_id') == after_blk.get('_api_id'):
                cons, equip = materials_from(cur_blk, '_remodel_to_', None)
                source, matched = 'wiki-reverse', True
        if not matched:
            fallback_edges += 1
            up = upgrades.get(cur_id)
            if up:
                for api_field, uid in API_FIELD_MAP.items():
                    v = up.get(api_field, 0) or 0
                    if v > 0:
                        cons.append([uid, v])
                b = up.get('api_boiler_count', 0) or 0
                if b > 0:
                    equip.append([BOILER_EQUIP_ID, b])
            if after_id in forms_by_id or cur_id in forms_by_id:
                warn('edge %d->%d: wiki blocks exist but no cost match '
                     '(forward ref / reverse level)' % (cur_id, after_id))
            else:
                warn('edge %d->%d: missing on en-wiki, api-fallback only '
                     '(devkit/buildkit/gunmat/arsenal/equipment unknown)'
                     % (cur_id, after_id))
        else:
            wiki_edges += 1
            # merge with api_mst_shipupgrade: the api is authoritative for the
            # fields it carries (straight from the game server; the wiki lags
            # on e.g. _remodel_armmat for recently implemented remodels)
            up = upgrades.get(cur_id)
            if up:
                blk = after_blk if source == 'wiki-forward' else cur_blk
                rev = source == 'wiki-reverse'
                cons_map = {c[0]: c[1] for c in cons}
                for api_field, uid in API_FIELD_MAP.items():
                    api_v = up.get(api_field, 0) or 0
                    field = ('_remodel_to_%s' if rev else '_remodel_%s') \
                        % WIKI_FIELD_BY_UID[uid]
                    wiki_v = block_int(blk, field)
                    if api_v > 0 and wiki_v != api_v:
                        if wiki_v > 0:
                            warn('edge %d->%d: %s api=%d overrides wiki=%d'
                                 % (cur_id, after_id, api_field, api_v, wiki_v))
                        cons_map[uid] = api_v
                # boiler: forward wiki models it inside _remodel_equipment,
                # reverse inside _remodel_to_boiler; api counts win on conflict
                api_boiler = up.get('api_boiler_count', 0) or 0
                wiki_boiler = sum(r[1] for r in equip if r[0] == BOILER_EQUIP_ID)
                if api_boiler > 0 and wiki_boiler != api_boiler:
                    if wiki_boiler > 0:
                        warn('edge %d->%d: boiler api=%d overrides wiki=%d'
                             % (cur_id, after_id, api_boiler, wiki_boiler))
                    equip = [r for r in equip if r[0] != BOILER_EQUIP_ID]
                    equip.append([BOILER_EQUIP_ID, api_boiler])
                order = {uid: i for i, (_, uid) in enumerate(CONSUMABLE_FIELDS)}
                cons = sorted(([uid, v] for uid, v in cons_map.items() if v > 0),
                              key=lambda c: order.get(c[0], 99))
        output[str(cur_id)] = {
            'ammo': int(s.get('api_afterbull') or 0),
            'steel': int(s.get('api_afterfuel') or 0),
            'consumable': cons,
            'equipment': equip,
        }

    # ---------------- legacy dual-emit (transition period) ----------------
    # mirror boiler equipment rows into consumable under the legacy pseudo id
    # 899 so old plugin releases (<=0.4.0) keep showing the boiler; the new
    # plugin parser converts 899 back to equipment 87 and drops the mirror
    # whenever the real equipment row is present (see docstring)
    for entry in output.values():
        boiler_rows = [r for r in entry['equipment'] if r[0] == BOILER_EQUIP_ID]
        if boiler_rows and not any(c[0] == LEGACY_BOILER_ID
                                   for c in entry['consumable']):
            entry['consumable'].append(
                [LEGACY_BOILER_ID, sum(r[1] for r in boiler_rows)])

    # ---------------- sanity assertions (fail loudly, never regress silently)
    def cons_map(sid):
        return {tuple(c) for c in output[sid]['consumable']}

    def equip_map(sid):
        return {tuple(r) for r in output[sid]['equipment']}

    errors = []
    EXPECTED_TEI = {
        '158': ({(3, 55), (2, 22), (104, 3)}, {(129, 1, 10), (28, 1, 4)}),
        '264': ({(3, 120), (2, 36), (104, 4)}, {(129, 2, 10), (30, 1, 4)}),
        '488': ({(3, 55), (2, 22), (104, 3)}, {(129, 1, 10), (30, 1, 4)}),
        '649': ({(3, 36), (2, 18), (104, 2)}, {(129, 1, 10), (28, 1, 4)}),
    }
    for sid, (cons, equip) in EXPECTED_TEI.items():
        if sid not in output:
            errors.append('%s missing' % sid)
        else:
            if cons_map(sid) != cons:
                errors.append('%s consumable mismatch: %s' % (sid, sorted(cons_map(sid))))
            if equip_map(sid) != equip:
                errors.append('%s equipment mismatch: %s' % (sid, sorted(equip_map(sid))))
    if '136' not in output:
        errors.append('136 (Yamato Kai -> Kai Ni) missing')
    else:
        # (899, 2) is the legacy dual-emit mirror of the boiler equipment row
        if cons_map('136') != {(58, 3), (78, 1), (75, 3), (899, 2)}:
            errors.append('136 consumable mismatch: %s' % sorted(cons_map('136')))
        if equip_map('136') != {(87, 2)}:
            errors.append('136 equipment mismatch: %s' % sorted(equip_map('136')))
    if '202' not in output or cons_map('202') != {(3, 20), (2, 5), (75, 1)}:
        errors.append('202 (Shirayuki Kai -> Kai Ni) devkit data lost')
    if '228' not in output or not {(58, 1), (94, 2)} <= cons_map('228'):
        errors.append('228 (Yukikaze Kai -> Tangyang) api merge lost: %s'
                      % sorted(cons_map('228')))
    if '151' not in output or not {(58, 2), (78, 1), (94, 2)} <= cons_map('151'):
        errors.append('151 (Haruna Kai Ni -> Kai Ni Otsu) api merge lost: %s'
                      % sorted(cons_map('151')))
    # legacy 899 is allowed ONLY alongside a real boiler equipment row
    for sid, entry in output.items():
        has_boiler_equip = any(r[0] == BOILER_EQUIP_ID for r in entry['equipment'])
        for c in entry['consumable']:
            if c[0] == LEGACY_BOILER_ID and not has_boiler_equip:
                errors.append('legacy boiler id 899 without equipment row in %s' % sid)
    if fallback_edges > 8:
        errors.append('too many api-fallback edges (%d) - wiki data incomplete?'
                       % fallback_edges)

    with open(out_path, 'w', encoding='utf8') as f:
        json.dump(output, f, ensure_ascii=False, separators=(',', ':'))

    print('Entries: %d (wiki %d, api-fallback %d)'
          % (len(output), wiki_edges, fallback_edges))
    print('Warnings: %d' % len(warnings))
    if errors:
        print('SANITY CHECK FAILED:', file=sys.stderr)
        for e in errors:
            print('  ERROR: ' + e, file=sys.stderr)
        sys.exit(1)
    print('Sanity checks passed.')


def block_int(block, field):
    v = block.get(field)
    if isinstance(v, bool):
        return 1 if v else 0
    return v if isinstance(v, int) else 0


if __name__ == '__main__':
    main()
