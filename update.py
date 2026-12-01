"""ギルド用の AION2 相場ページを作る（GitHub Actions で毎時実行）。

1. 公開中のページから、これまでの値動き（history.json）と日本語名（names.json）を受け取る
   - 初回だけは seed/ の中身を使う
2. Aion2Market から今の最安値を取り込み、値動きに足す（60日より古い分は捨てる）
3. site/ に index.html・history.json・names.json を書き出す（GitHub Pages がこれを公開する）

外部ライブラリは使わない（GitHub Actions の Python だけで動くように）。
"""
import bisect
import gzip
import json
import os
import re
import statistics as st
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

BASE = Path(__file__).resolve().parent
SITE = BASE / 'site'
SEED = BASE / 'seed'
SITE_URL = os.environ.get('SITE_URL', '').rstrip('/')   # 公開中のページの URL（Actions が渡す）
SERVER = 11503  # バイゼル（AS・天族）
API = 'https://aion2.exchange/api'
SECTIONS = ['materials', 'consumables', 'accessories', 'weapons', 'armor', 'skins', 'other']
SELL_FEE, LIST_FEE = 0.10, 0.02  # 出典: Space4Games「AION 2 Marketplace」2026/10/12
KEEP_DAYS = 60  # 曜日の傾向を出すのに4週間以上の記録が要る
NAMES_PER_RUN = 80
JST = timezone(timedelta(hours=9))
UA = {'User-Agent': 'aion2-guild-market-page/1.0 (hourly)'}
SKILL_JA = {'Jewelcrafting': '細工', 'Blacksmithing': '鍛冶', 'Tailoring': '裁縫', 'Alchemy': '錬金'}  # 公式の表記は未確認


def get(url, as_json=True, tries=5):
    waits = [5, 15, 30, 60]
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                body = r.read().decode('utf-8')
            return json.loads(body) if as_json else body
        except urllib.error.HTTPError as e:
            if e.code == 404 or i == tries - 1:
                raise
        except Exception:
            if i == tries - 1:
                raise
        time.sleep(waits[min(i, len(waits) - 1)])


def load_previous(name):
    """公開中のページから前回の分を受け取る。まだ公開前（404）なら seed を使う。"""
    if SITE_URL:
        try:
            return get(f'{SITE_URL}/{name}?t={int(time.time())}')
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise  # 一時的な不調で記録を消さないよう、ここで止める
    p = SEED / name
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}


def hour_iso(s):
    t = datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(timezone.utc)
    return t.replace(minute=0, second=0, microsecond=0)


def fetch_items():
    items = []
    for sec in SECTIONS:
        off = 0
        while True:
            j = get(f'{API}/items?server={SERVER}&sort=name&order=asc&window=24h&limit=50&offset={off}&section={sec}')
            items += j['items']
            off += 50
            time.sleep(0.5)
            if off >= j['total'] or not j['items']:
                break
    return items


# 真龍王から光る冥龍王までの6段。上の段は「移し替え製作」で、前の段の品を土台にして作り直す（失敗しない・強化値と刻印は引き継ぐ）。
# 土台の組み合わせは AllThings.How の段の順（真→光る真→白→冥→光る冥）による。光る白龍王は光る真龍王と同じ形（白龍王が土台）と推定。
# データベースのレシピには土台が載っていないので、計算で足す（調査: ~/research/aion2-true-dragon-lord-craft）
DRAGON_TIERS = [('真龍王', '01'), ('光る真龍王', '11'), ('白龍王', '12'), ('光る白龍王', '13'), ('冥龍王', '14'), ('光る冥龍王', '15')]
DRAGON_BASE = {'光る真龍王': '真龍王', '白龍王': '光る真龍王', '光る白龍王': '白龍王', '冥龍王': '白龍王', '光る冥龍王': '冥龍王'}
THGL = 'https://aion2.th.gl/ja/db'


def gather_list(html):
    """AION 2 データベースの「採取・購入」欄（材料の合計）を読む。[[個数, 品目ID, 名前, 商店価格 or None], ...]"""
    i = html.find('採取・購入</h3>')
    if i < 0:
        return None
    out = []
    for li in html[i:html.find('</ul>', i)].split('<li')[1:]:
        m = re.search(r'>(\d+)<!-- -->×</span>.*?it_(\d+)">([^<]+)</a>', li, re.S)
        if m:
            # 日本語ページの商店価格は「ギーナ」表記（英語ページは Kina）。複数の商店に並ぶ品は安い方
            shops = [int(p.replace(',', '')) for p in re.findall(r'· ([\d,]+) (?:Kina|ギーナ)', li)]
            out.append([int(m.group(1)), m.group(2), unescape(m.group(3)), min(shops) if shops else None])
    return out or None


def dragon_recipes(true_key):
    """真龍王の1部位について、6段のレシピを読む。{品目ID: {name, series, mats}}
    レシピの番号は、真龍王が末尾01、光る真龍王〜光る冥龍王が11〜15の順に並んでいる。"""
    page = get(f'{THGL}/inventory/it_{true_key}', as_json=False, tries=2)
    rid = next((r for r in re.findall(r'/ja/db/recipes/r_(\d+)"', page) if r.endswith('01')), None)
    out = {}
    for series, tail in DRAGON_TIERS if rid else []:
        time.sleep(0.3)
        try:
            html = get(f'{THGL}/recipes/r_{rid[:-2]}{tail}', as_json=False, tries=2)
        except Exception:
            continue
        prod = re.search(r'生産物.*?<a title="([^"]+)"[^>]*it_(\d+)"', html, re.S)
        mats = gather_list(html)
        name = unescape(prod.group(1)) if prod else ''
        if mats and name.startswith(series + 'の'):  # 番号の並びが違う部位は取り込まない
            out[prod.group(2)] = dict(name=name, series=series, mats=mats)
    return out


def dragon_costs(recipes, names, price_of, craft_cost):
    """6段の材料費を今の相場で計算する。上の段は、土台（前の段を取引所で買うか作るかの安い方）の値段を足す。"""
    order = {s: n for n, (s, _) in enumerate(DRAGON_TIERS)}
    rows, best = [], {}
    for k, r in sorted(recipes.items(), key=lambda kv: order.get(kv[1]['series'], 99)):
        series, nm = r['series'], r['name']
        base_name = DRAGON_BASE[series] + nm[len(series):] if series in DRAGON_BASE else None
        total, known, detail = 0, True, []
        if base_name:
            base = best.get(base_name)
            if base:
                detail.append([f'{base_name}（移し替えの土台）', 1, base[0], base[1], round(base[0])])
                total += base[0]
            else:
                known = False
                detail.append([f'{base_name}（移し替えの土台）', 1, None, '不明', 0])
        for qty, mk, mname, shop in r['mats']:
            cands = [(p, src) for p, src in [(price_of.get(mk), '取引所'), (shop, '商店'), (craft_cost.get(mk), '製作')] if p]
            unit, src = min(cands) if cands else (None, '不明')
            known = known and unit is not None
            total += (unit or 0) * qty
            detail.append([names.get(mk) or mname, qty, unit, src, round((unit or 0) * qty)])
        mp = price_of.get(k)
        cands = [(c, s) for c, s in [(mp, '取引所'), (total if known else None, '材料から作る')] if c]
        if cands:
            best[nm] = min(cands)
        net = mp * (1 - SELL_FEE - LIST_FEE) - total if (mp and known) else None
        rows.append(dict(key=k, name=nm, series=series, base=base_name, cost=round(total), complete=known, price=mp,
                         net=round(net) if net is not None else None, mats=detail))
    rows.sort(key=lambda r: (order.get(r['series'], 99), r['name']))
    return rows


def fetch_dragon(names):
    """名前が「真龍王の」で始まる品目（取引所に出たことのある部位）ごとに、6段のレシピを読む。"""
    out = {}
    for k, nm in names.items():
        if nm.startswith('真龍王の'):
            try:
                out.update(dragon_recipes(k))
            except Exception:
                pass
    return out


def is_current(recipes):
    """6段に広げる前の形（品目ID→材料の一覧）で保存された分は使わない。"""
    return bool(recipes) and all(isinstance(v, dict) for v in recipes.values())


SPIKE = 10  # 材料の最安値がふだん（過去3日の中央値）の何倍を超えたら、一時的な品薄とみなすか


def reprice(details, price_of, usual_of):
    """製作の内訳を今の相場で計算し直し、品目ごとの合計費用を返す。{品目ID: 合計}
    取引所で買う材料は毎時の最安値を使う。ふだんの10倍を超えていたら一時的な品薄とみなし、ふだんの値段で
    計算して、今の最安値を spike に残す（2026/11/30 0時台に職人の精錬石が約2千万になり、全品の費用が7億を超えた）。
    足し方は相場サイトと同じ：各段の費用＝材料の小計の合計、合計＝各段の費用の合計、
    各段の光る品1個の平均費用（tcost）＝そこまでの費用の合計÷次の段の回数（最上段は合計）。"""
    totals = {}
    for top, steps in details.items():
        if not steps or not all(s.get('attempts') for s in steps):
            continue  # 古い形の控え
        run = 0
        for n, s in enumerate(steps):
            for m in s['mats']:
                m.pop('spike', None)
                if m.get('method') != 'buy' or m.get('exp') is None:
                    continue  # 材料から作る分は、相場サイトの試算のまま
                now = price_of.get(str(m.get('key'))) or m.get('unit')
                usual = usual_of(str(m.get('key')))
                if now and usual and now > usual * SPIKE:
                    m['spike'], now = now, usual
                if now:
                    m['unit'], m['sub'] = now, round(m['exp'] * now)
            s['cost'] = sum(m['sub'] for m in s['mats'])
            run += s['cost']
            s['tcost'] = run / steps[n + 1]['attempts'] if n + 1 < len(steps) else run
        totals[top] = run
    return totals


def step_rows(details, price_of, key_of):
    """下のレア度の製作を、光る品を1個作るまでの損得で見る（個人用アプリの collector.py と同じ計算）。
    1段目は普通の品ができ、大成功（約25%）なら光る品。2段目からは前の段の光る品を土台にして、
    職人の〜（大成功で職人の光る〜）、達人の〜（大成功で達人の光る〜）ができる。
    光る品が1個できるまでに何回も作る。途中でできた普通の品は売らない前提（本人の使い方）。
    失敗すると材料と土台はなくなる（Aion2Market の試算と同じ前提）。"""
    keep = 1 - SELL_FEE - LIST_FEE
    out = []
    for top, steps in details.items():
        best = None  # 前の段の光る品を1個手に入れるいちばん安い道（費用, 取引所で買う品）
        for n, s in enumerate(steps):
            if not (s.get('attempts') and s.get('success') and s.get('combo')) or 'key' not in s:
                best = None
                continue  # 古い形の控え（段の品目IDが無い）
            plain = s['name'].replace('光る', '', 1)
            ps = price_of.get(str(s['key']))
            base = buy = None
            if n:
                b = steps[n - 1]
                # 土台は、取引所で買うのと自分で作る（その段もいちばん安い道で作る）のうち安い方
                bought = price_of.get(str(b.get('key')))
                made, made_buy = best or (b.get('tcost'), None)
                base, buy = (bought, b['name']) if bought and not (made and made <= bought) else (made, made_buy)
            per = 1 / (s['success'] * s['combo'])   # 光る品が1個できるまでの平均回数
            normal = per * s['success'] * (1 - s['combo'])   # その間にできる普通の品の数（売らない）
            cost = (s['cost'] / s['attempts'] + (base or 0)) * per
            cost_ok = not n or base is not None
            best = (cost, buy) if cost_ok else None
            # buy＝途中で取引所で買う光る品（いちばん上の段のもの）。無ければ材料から全部作る
            out.append(dict(tier=n + 1, top=top, name=s['name'], plain=plain, base=steps[n - 1]['name'] if n else None,
                            per=round(per, 1), normal=round(normal, 1), ps=ps, cost=round(cost), buy=buy,
                            net=round(ps * keep - cost) if ps and cost_ok else None, costOk=cost_ok))
    out.sort(key=lambda r: r['net'] if r['net'] is not None else -1e18, reverse=True)
    return out


def dragon_rows(names, price_of, craft_cost, previous, refresh):
    """レシピは6時間ごとに読み直し、値段は毎時の相場で計算する。"""
    recipes = fetch_dragon(names) if refresh or not is_current(previous) else {}
    recipes = recipes or (dict(previous) if is_current(previous) else {})  # 読み直せなかったときは前回の分
    return recipes, dragon_costs(recipes, names, price_of, craft_cost)


def _corr(a, b):
    ma, mb = st.mean(a), st.mean(b)
    den = (sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) ** .5
    return round(sum((x - ma) * (y - mb) for x, y in zip(a, b)) / den, 2) if den else None


def time_pattern(pts):
    """時間帯（4時間ごと・日本時間）と曜日ごとに、まわりの値段より何%高い・安いか（試験中の機能）。個人用アプリ（collector.py）と同じ計算。
    pts は [(日本時間の datetime, 最安値)] を古い順に。相場全体がじわじわ下がっていると「朝が高く夜が安い」に見えるので、
    時間帯は前後12時間の中央値、曜日は前後3日の中央値と比べる。hr・wr は、データを2つに分けて同じ傾向が出るか（相関。1に近いほど確か）。"""
    ts = [t for t, _ in pts]
    out = {}
    halves, every = ({}, {}), {}
    for t, p in pts:
        i0, i1 = bisect.bisect_left(ts, t - timedelta(hours=12)), bisect.bisect_right(ts, t + timedelta(hours=12))
        if i1 - i0 < 18:
            continue
        r = p / st.median(q for _, q in pts[i0:i1])
        b = t.hour // 4
        halves[t.toordinal() % 2].setdefault(b, []).append(r)   # 日付の奇数・偶数で2つに分ける
        every.setdefault(b, []).append(r)
    if all(len(h.get(b, [])) >= 8 for h in halves for b in range(6)):
        full = [st.median(every[b]) for b in range(6)]
        out['h'] = [round((x - 1) * 100, 1) for x in full]
        out['hr'] = _corr(*[[st.median(h[b]) for b in range(6)] for h in halves])
    byday = {}
    for t, p in pts:
        byday.setdefault(t.date(), []).append(p)
    dmed = {d: st.median(v) for d, v in byday.items() if len(v) >= 12}
    days = sorted(dmed)
    halves, every = ({}, {}), {}
    for d in days:
        win = [dmed[x] for x in days if abs((x - d).days) <= 3]
        if len(win) < 6:
            continue
        r = dmed[d] / st.median(win)
        halves[d.isocalendar()[1] % 2].setdefault(d.weekday(), []).append(r)  # 週の奇数・偶数で2つに分ける
        every.setdefault(d.weekday(), []).append(r)
    if all(len(h.get(w, [])) >= 2 for h in halves for w in range(7)):
        full = [st.median(every[w]) for w in range(7)]
        out['w'] = [round((x - 1) * 100, 1) for x in full]
        out['wr'] = _corr(*[[st.median(h[w]) for w in range(7)] for h in halves])
    out['days'] = len(days)
    return out


def main():
    history = load_previous('history.json')       # {key: [[UNIX秒(1時間単位), 最安値, 出品数], ...]}
    names = load_previous('names.json')           # {key: 日本語名}
    # 2026/11/30 に個人用アプリの記録（約7週間分）から1回だけ作った補充分。公開中の記録に入り終わったら消してよい
    old = SEED / 'history_old.json.gz'
    if old.exists():
        for k, v in json.loads(gzip.decompress(old.read_bytes())).items():
            have = {p[0] for p in history.get(k, [])}
            history[k] = sorted(history.get(k, []) + [p for p in v if p[0] not in have])
    for attempt in range(3):  # 相場サイトがときどき止まるので、少し待って取り直す
        try:
            items = fetch_items()
            break
        except Exception as e:
            if attempt == 2:
                raise
            print(f'取り込みに失敗、2分後にやり直し: {e}')
            time.sleep(120)
    captured = max(i['captured_at'] for i in items if i.get('captured_at'))
    now = hour_iso(captured)
    stamp = int(now.timestamp())
    cutoff = int((now - timedelta(days=KEEP_DAYS)).timestamp())
    for it in items:
        if not (it['listed'] and it['price']):
            continue
        pts = [p for p in history.get(str(it['item_key']), []) if p[0] >= cutoff and p[0] != stamp]
        pts.append([stamp, round(it['price']), it['listings'] or 0])
        history[str(it['item_key'])] = sorted(pts)
    history = {k: [p for p in v if p[0] >= cutoff] for k, v in history.items()}
    history = {k: v for k, v in history.items() if v}

    # 日本語名（足りない分だけ、1回に少しずつ取りに行く）
    missing = [str(i['item_key']) for i in items if i['listed'] and str(i['item_key']) not in names][:NAMES_PER_RUN]
    for k in missing:
        try:
            html = get(f'https://aion2.th.gl/ja/db/inventory/it_{k}', as_json=False, tries=1)
            s = html.find('<title>')
            title = unescape(html[s + 7:html.find('</title>', s)]) if s >= 0 else ''
            names[k] = title.split(' – ')[0].strip() if ' – ' in title else ''
        except Exception:
            pass
        time.sleep(0.3)

    crafts = get(f'{API}/crafts?server={SERVER}&sort=name&order=asc')
    # 製作の詳細（段階・材料・費用の内訳）。ゆっくりしか変わらないので6時間に1回だけ取り直し、
    # それ以外は前回の分を使う（相場サイトへのアクセスを増やしすぎないため）。取れなかった品は一覧だけ出す
    previous = load_previous('crafts.json')
    refresh = not previous or now.hour % 6 == 0
    details = {}  # この回に取り直した分（品目IDのまま）
    for t in crafts.get('targets', []) if refresh else []:
        try:
            d = get(f'{API}/crafts/{t["target_key"]}?server={SERVER}', tries=2)
        except Exception:
            continue
        tcost = {x['item_key']: x.get('cost') for x in d.get('tiers', [])}  # 各段の光る品を1個作る平均費用
        details[str(t['target_key'])] = [dict(
            key=s['result_key'], tcost=tcost.get(s['result_key']), name=s['result_name'], mastery=s.get('mastery_level'), success=s.get('success_rate'),
            combo=s.get('combo_probability'), attempts=s.get('attempts'), cost=round(s.get('step_cost') or 0),
            mats=[dict(key=m['material_key'], name=m['name'], per=m.get('per_attempt'), exp=m.get('expected'),
                       unit=m.get('unit_price'), sub=round(m.get('subtotal') or 0), method=m.get('method'),
                       via=[v.get('item_key') for v in m.get('via', [])]) for m in s.get('materials', [])],
        ) for s in d.get('steps', [])]
        time.sleep(0.3)
    if refresh:  # 取り直した回だけ、品目IDを日本語名に置き換える（前回分は置き換え済み）
        craft_keys = {str(x) for st_ in details.values() for s in st_ for x in [s['key']] + [m['key'] for m in s['mats']]}
        for k in [k for k in craft_keys if k not in names][:NAMES_PER_RUN]:   # 材料の日本語名
            try:
                html = get(f'https://aion2.th.gl/ja/db/inventory/it_{k}', as_json=False, tries=1)
                s = html.find('<title>')
                title = unescape(html[s + 7:html.find('</title>', s)]) if s >= 0 else ''
                names[k] = title.split(' – ')[0].strip() if ' – ' in title else ''
            except Exception:
                pass
            time.sleep(0.3)
        for steps in details.values():
            for s in steps:
                s['name'] = names.get(str(s['key'])) or s['name']
                for m in s['mats']:
                    m['name'] = names.get(str(m['key'])) or m['name']
                    m['via'] = [names.get(str(v)) or '' for v in m['via'] if v]
    details = {**previous, **details}  # 取り直せなかった品は前回の分を使う

    # 分析（品目ごと）
    t0 = now - timedelta(days=7)
    rows, hist_out = [], {}
    for it in items:
        k = str(it['item_key'])
        if not (it['listed'] and it['price']) or k not in history:
            continue
        pts = [p for p in history[k] if p[0] >= int(t0.timestamp())]
        if not pts:
            continue
        p72 = [p[1] for p in pts if p[0] > stamp - 72 * 3600]
        prev = [p[1] for p in pts if p[0] <= stamp - 23 * 3600]
        low72 = sorted(p72)
        price = it['price']
        rows.append(dict(
            k=int(k), ja=names.get(k) or it['name'] or k, en=it['name'] or '', sec=(it.get('category') or {}).get('section_id') or 'other',
            cat=(it.get('category') or {}).get('name') or 'Other items',  # 分類が空の品目もある
            now=price, lst=it['listings'], a24=prev[-1] if prev else None, f7=pts[0][1], m72=st.median(p72),
            mn=min(p[1] for p in pts), mx=max(p[1] for p in pts), q20=low72[int(len(low72) * 0.2)],
            c24=(price / prev[-1] - 1) if prev else None, c7=price / pts[0][1] - 1,
        ))
        hist_out[k] = [x for p in pts for x in (round((p[0] - t0.timestamp()) / 3600, 2), p[1], p[2])]
    rows.sort(key=lambda r: (r['sec'], r['cat'], r['ja']))

    price_of = {str(i['item_key']): i['price'] for i in items if i['listed'] and i['price']}
    recent = {k: [p[1] for p in v if p[0] > stamp - 72 * 3600] for k, v in history.items()}
    totals = reprice(details, price_of, lambda k: st.median(recent[k]) if recent.get(k) else None)
    steps = step_rows(details, price_of, {ja: k for k, ja in names.items() if ja})
    # 途中の段の光る品を取引所で買う道（最上段の行）。材料から全部作るより安ければ、見出しの費用にする
    route = {r['top']: r for r in steps if r['buy'] and r['costOk'] and r['tier'] == len(details[r['top']])}
    craft_rows = []
    for t in crafts.get('targets', []):
        t['cost'] = totals.get(str(t['target_key']), t['cost'])  # 内訳と見出しの費用をそろえる
        r = route.get(str(t['target_key']))
        buy = r['buy'] if r and r['cost'] < t['cost'] else None
        if buy:
            t['cost'] = r['cost']
        mp = t.get('market_price')
        net = mp * (1 - SELL_FEE - LIST_FEE) - t['cost'] if mp else None
        craft_rows.append([names.get(str(t['target_key'])) or t['name'], SKILL_JA.get(t['skill'], t['skill']),
                           round(t['cost']), mp, t.get('listings'), round(net) if net is not None else None,
                           str(t['target_key']), buy])
    craft_rows.sort(key=lambda r: r[5] if r[5] is not None else -1e18, reverse=True)
    craft_cost = {str(t['target_key']): t['cost'] for t in crafts.get('targets', [])}
    dragon_recipes, dragon = dragon_rows(names, price_of, craft_cost, load_previous('dragon.json'), refresh)

    data = dict(stamp=now.astimezone(JST).strftime('%m/%d %H:%M'), built=datetime.now(JST).strftime('%m/%d %H:%M'),
                capturedIso=now.strftime('%Y-%m-%dT%H:%M:%SZ'), t0Iso=t0.strftime('%Y-%m-%dT%H:%M:%SZ'),
                items=rows, hist=hist_out, crafts=craft_rows, craftDetail=details, dragon=dragon,
                steps=steps,
                timing={k: time_pattern([(datetime.fromtimestamp(p[0], JST), p[1]) for p in v]) for k, v in history.items()})
    html = (BASE / 'template.html').read_text(encoding='utf-8')
    html = html.replace('/*DATA*/null', json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/'))
    icon = BASE / 'icon64.b64'
    if icon.exists():
        uri = 'data:image/png;base64,' + icon.read_text().strip()
        html = html.replace('<!--ICON-->', f'<link rel="icon" href="{uri}"><link rel="apple-touch-icon" href="{uri}">')

    SITE.mkdir(exist_ok=True)
    (SITE / 'index.html').write_text(html, encoding='utf-8')
    (SITE / 'history.json').write_text(json.dumps(history, separators=(',', ':')), encoding='utf-8')
    (SITE / 'names.json').write_text(json.dumps(names, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    (SITE / 'crafts.json').write_text(json.dumps(details, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    (SITE / 'dragon.json').write_text(json.dumps(dragon_recipes, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    print(f'ok data={data["stamp"]} items={len(rows)} names+={len(missing)}')


if __name__ == '__main__':
    sys.exit(main())
