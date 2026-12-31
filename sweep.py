#!/usr/bin/env python3
"""eBay Browse API 行情扫描（只读查价，不登录、不购买、不出价）。

用法:
  python3 sweep.py                 # 查询全部型号，写 api_sweep_latest.json 并打印摘要
  python3 sweep.py A4000 P2000     # 只查指定型号
  python3 sweep.py --all A4000     # 同上，并把上限内的全部候选都打印出来（默认只打印可直接买/可还价）
  python3 sweep.py --list          # 列出当前查询的型号
  python3 sweep.py --board         # 查询后把结果写进同目录 index.html（行情板）
  python3 sweep.py --board --gate  # 同上，但只在阿姆斯特丹 08:00–00:50 之间运行
  python3 sweep.py --bulk --board  # 高数量板：只留可买数量 > 10 的，价格上限 = 目标 x1.40
  python3 sweep.py --wide --board  # 按 x1.40 查一次并保存 api_sweep_latest.json（供高数量板共用），行情板只显示 x1.15 以内
  python3 sweep.py --bulk --board --from-json=FILE   # 不调用 API，用已保存的结果更新高数量板
凭据: 环境变量 EBAY_CLIENT_ID / EBAY_CLIENT_SECRET（GitHub Actions secrets），
      或本机 ~/.ebay_api.env 里写这两行。只用 Python 标准库。
"""
import base64, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ENV = os.path.expanduser("~/.ebay_api.env")
TOKEN_CACHE = os.path.expanduser("~/.ebay_api_token.json")
API = "https://api.ebay.com"
ZIP = "19713"
CAP = 1.15                      # 搜索用的价格上限（--bulk / --wide 时改为 1.30）
PRICE_CAP = 1.15                # 行情板：还价上限 = 目标 x1.15
BULK_CAP = 1.40                 # 高数量板：价格上限 = 目标 x1.40（用户 2026-11-26 从 1.30 放宽）
BULK_MIN = 10                   # 高数量板：可买数量必须 > 10（含 eBay 只显示“超过 10 件”的）
LOW = 0.5                       # 总价低于目标的一半 → 标题加“价格异常低,请核实”
AMS = ZoneInfo("Europe/Amsterdam")
EXCLUDE_IDS = {                 # 用户确认过的永久排除
    "377595218856", "206680618249", "227279680039", "256055431624", "305497274750",
    "366661759506", "267777199999", "278437041334", "128105830282",
    "206726057794",
    "146893898458", "178538730092",             # Kingston KTH-PL421LQ/32G = 4Rx4 LRDIMM
    "406687413059",                             # 用户 2026-11-29 永久排除
    "227654991385",                             # 用户 2026-12-11 永久排除（笔记本配件）
    "336939901261",                             # 用户 2026-12-13 永久排除（卖家账号很新、零评价）
    "880222877967",                             # 用户 2026-12-21 永久排除
    "960368248323",                             # 用户 2026-12-31 永久排除（卖家 kw_4656 零评价）
    "128276787827"}                             # 用户 2026-12-31 永久排除（卖家 cr7950 零评价）
EXCLUDE_SELLERS = {             # 用户不买的卖家（小写用户名），两块板都不显示
    "airshipgambler",                           # 用户 2026-12-11 排除
    "kw_4656",                                  # 用户 2026-12-31 排除（零评价）
    "cr7950"}                                   # 用户 2026-12-31 排除（零评价）
GPU_CAT = "27386"
ACC = re.compile(r"bracket|cooler|adapter", re.I)   # 便宜且标题带这些词 = 配件；价格正常的是“带挡板/带转接线”的整卡（adapter 用户 2026-12-11 从 BAD 移到这里）
BAD = re.compile(
    r"for parts|not working|broken|faulty|defective|as[- ]is|untested|no video|"
    r"laptop|mobile|mxm|fan only|heatsink|heat sink|shroud|backplate|retention|extender|baffle|"
    r"thermal|copper|\bplate\b|\bpads?\b|\bcable\b|replacement fan|\bfan for\b|"
    r"box only|empty box|water ?block|passive|fanless|lrdimm|4rx4|ddr3|pc3l?-|read desc|"
    r"load.?reduced|quad.?rank|\bk[a-z]{2}-[a-z]{2}\d{3}lq|-l\b(?=.*pc4)|pc4-\d{4,5}[a-z]?-l\b|"   # LRDIMM 的其他写法（Kingston 料号 …LQ/32G、PC4-2133P-L）
    # 笔记本/迷你工作站显卡模块、改装配件、多件打包
    r"precision ?m?\d{4}|\bdell 7[5-7]\d0\b|thinkpad|zbook|z2 mini|\bp1[5-7]\b|\bn1[7-9][ep]-|\bqn20|"
    r"\bls-[a-z]\d|shunt|resistor|\bmod\b|overclocked|lot of ([2-9]|\d\d)|\d+ ?x nvidia|fury|tjfrk", re.I)

# 型号: (搜索词, 目标价, 最低数量, 必须匹配, 不能匹配, 类目)
MODELS = {
# 型号和目标价按用户 2026-11-30 的清单；带 # 的行是暂停查询的型号，恢复时去掉行首的 #
 "RTX 4000":     ("Quadro RTX 4000 8GB",    170, 1, r"rtx ?4000", r"ada|a4000|sff|20 ?gb|16 ?gb", GPU_CAT),
# "RTX 5000":     ("Quadro RTX 5000 16GB",   425, 1, r"rtx ?5000", r"ada|a5000|32 ?gb", GPU_CAT),
 "RTX 6000":     ("Quadro RTX 6000 24GB",   780, 1, r"rtx ?6000", r"ada|a6000|48 ?gb", GPU_CAT),
 "A2000":        ("RTX A2000",              300, 1, r"a2000", r"\b[48] ?gb", GPU_CAT),
 "A4000":        ("RTX A4000 16GB",         900, 1, r"a4000", r"a4000h", GPU_CAT),
 "A5000":        ("RTX A5000 24GB",        2000, 1, r"a5000", r"", GPU_CAT),
# "A6000":        ("RTX A6000 48GB",        3500, 1, r"a6000", r"", GPU_CAT),
 "RTX 4000 Ada": ("RTX 4000 Ada 20GB",     1000, 1, r"4000.*ada|ada.*4000", r"", GPU_CAT),
 "RTX 5000 Ada": ("RTX 5000 Ada 32GB",     3200, 1, r"5000.*ada|ada.*5000", r"", GPU_CAT),
 "RTX 6000 Ada": ("RTX 6000 Ada 48GB",     6500, 1, r"6000.*ada|ada.*6000", r"", GPU_CAT),
# "RTX 5880 Ada": ("RTX 5880 Ada 48GB",     5000, 1, r"5880", r"", GPU_CAT),
 "P4000":        ("Quadro P4000 8GB",       150, 3, r"p4000", r"", GPU_CAT),
 "P5000":        ("Quadro P5000 16GB",      220, 1, r"p5000", r"", GPU_CAT),   # 用户 2026-12-10 添加
# "T1000 4GB":    ("NVIDIA T1000 4GB",       180, 1, r"t1000", r"8 ?gb", GPU_CAT),
# "T1000 8GB":    ("NVIDIA T1000 8GB",       240, 1, r"t1000.*8 ?gb|8 ?gb.*t1000", r"", GPU_CAT),
 "P2000":        ("Quadro P2000 5GB",        70, 5, r"p2000", r"", GPU_CAT),
 "P2200":        ("Quadro P2200 5GB",        80, 5, r"p2200", r"", GPU_CAT),
# "P1000":        ("Quadro P1000 4GB",        40, 5, r"p1000", r"", GPU_CAT),
# 内存暂时不买（用户 2026-11-29）；恢复时去掉下一行开头的 #
# "DDR4 ECC 32GB":("32GB DDR4 ECC",        100, 1, r"32 ?gb.*2rx4|2rx4.*32 ?gb", r"(?<!\d)(8|16|64|128) ?gb|sodimm|so-dimm|udimm|\b([2-9]|\d\d) ?x ?32 ?gb|32 ?gb ?x ?([2-9]|\d\d)\b", ""),
}
CALLS = {"token": 0, "search": 0, "item": 0, "skipped": 0}
TRACE = ""                      # --trace=商品编号：在日志里打印这件商品在每一步的情况
QTY_CACHE = os.path.join(HERE, "api_qty_cache.json")
NEW_H = 24                      # 行情板：首次出现不到 24 小时的候选标“新”（用户 2026-12-14）
RECHECK_H = 6                   # 行情板范围以外、且上次查到数量 ≤10 的商品，每 6 小时才重新读一次库存（省 API 额度）
DIAG = []                       # 每个型号的搜索诊断，打印在日志里


def creds():
    cid, sec = os.environ.get("EBAY_CLIENT_ID"), os.environ.get("EBAY_CLIENT_SECRET")
    if cid and sec:
        return cid.strip(), sec.strip()
    if not os.path.exists(ENV):
        sys.exit(f"没有凭据：请设置环境变量 EBAY_CLIENT_ID / EBAY_CLIENT_SECRET，或新建 {ENV}。")
    d = {}
    for line in open(ENV, encoding="utf-8"):
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.strip().split("=", 1)
            d[k.strip()] = v.strip().strip('"').strip("'")
    if not d.get("EBAY_CLIENT_ID") or not d.get("EBAY_CLIENT_SECRET"):
        sys.exit(f"{ENV} 里缺少 EBAY_CLIENT_ID 或 EBAY_CLIENT_SECRET。")
    return d["EBAY_CLIENT_ID"], d["EBAY_CLIENT_SECRET"]


def http(req, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(2 ** i * 2)
                continue
            raise RuntimeError(f"HTTP {e.code}: {body}")
        except urllib.error.URLError as e:
            if i < tries - 1:
                time.sleep(2 ** i)
                continue
            raise RuntimeError(f"网络错误: {e}")


def token():
    """应用令牌有效约 2 小时；本机运行时缓存到文件，避免每轮重新申请。"""
    try:
        c = json.load(open(TOKEN_CACHE))
        if c["exp"] > time.time() + 120:
            return c["tok"]
    except Exception:
        pass
    cid, sec = creds()
    req = urllib.request.Request(
        API + "/identity/v1/oauth2/token",
        data=urllib.parse.urlencode({"grant_type": "client_credentials",
                                     "scope": "https://api.ebay.com/oauth/api_scope"}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": "Basic " + base64.b64encode(f"{cid}:{sec}".encode()).decode()})
    CALLS["token"] += 1
    r = http(req)
    try:
        fd = os.open(TOKEN_CACHE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"tok": r["access_token"], "exp": time.time() + r["expires_in"]}, f)
    except OSError:
        pass
    return r["access_token"]


def get(path, tok):
    return http(urllib.request.Request(API + path, headers={
        "Authorization": "Bearer " + tok, "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
        "X-EBAY-C-ENDUSERCTX": "contextualLocation=" + urllib.parse.quote(f"country=US,zip={ZIP}", safe="")}))


def ship_cost(opts):
    """最低运费；没有任何配送选项（只能自提）返回 None。"""
    costs = [float(o["shippingCost"]["value"]) for o in (opts or [])
             if o.get("shippingCost", {}).get("value") is not None]
    return min(costs) if costs else None


def title_ok(model, title):
    _, _, _, must, mustnot, _ = MODELS[model]
    if BAD.search(title) or not re.search(must, title, re.I):
        return False
    return not (mustnot and re.search(mustnot, title, re.I))


def search(model, tok):
    q, target, need, _, _, cat = MODELS[model]
    flt = (f"buyingOptions:{{FIXED_PRICE|BEST_OFFER}},itemLocationCountry:US,"
           f"price:[..{target * CAP:.2f}],priceCurrency:USD")
    out, offset = [], 0
    while offset < 400:                       # 每型号最多 2 页 x 200 条
        params = {"q": q, "filter": flt, "sort": "price", "limit": 200, "offset": offset}
        if cat:
            params["category_ids"] = cat
        CALLS["search"] += 1
        r = get("/buy/browse/v1/item_summary/search?" + urllib.parse.urlencode(params), tok)
        out += r.get("itemSummaries", [])
        offset += 200
        if offset >= r.get("total", 0):
            break
    rows, rejected = [], []
    if TRACE and model == "P2000" or TRACE and TRACE in {i.get("legacyItemId") for i in out}:
        hit = [i for i in out if i.get("legacyItemId") == TRACE]
        print(f"TRACE {model}: 搜索返回 {len(out)} 条，其中{'有' if hit else '没有'} {TRACE}")
        for i in hit:
            print("TRACE summary:", json.dumps({k: i.get(k) for k in ("title", "price", "shippingOptions", "buyingOptions",
                  "conditionId", "itemLocation")}, ensure_ascii=False)[:900])
            print("TRACE title_ok:", title_ok(model, i.get("title", "")), "ship_cost:", ship_cost(i.get("shippingOptions")))
    for it in out:
        iid, title = it.get("legacyItemId", ""), it.get("title", "")
        if iid in EXCLUDE_IDS or str(it.get("conditionId")) == "7000" or not title_ok(model, title):
            if float(it.get("price", {}).get("value", 0)) >= target * LOW:
                rejected.append(f"{iid} ${it['price']['value']} {title[:70]}")
            continue
        if ACC.search(title) and float(it["price"]["value"]) < target * LOW:
            continue
        if "FIXED_PRICE" not in it.get("buyingOptions", []):
            continue
        if (it.get("seller", {}).get("username") or "").lower() in EXCLUDE_SELLERS:
            continue                          # 用户不买的卖家
        if not it.get("shippingOptions"):
            continue                          # 没有任何配送选项 = 只能自提，排除
        sc = ship_cost(it.get("shippingOptions"))   # None = 按地址计算的运费，搜索结果里不给金额，稍后从商品详情取
        price = float(it["price"]["value"])
        total = round(price + (sc or 0), 2)
        if total > target * CAP:
            continue
        s = it.get("seller", {})
        rows.append({"model": model, "id": iid, "apiId": it["itemId"], "title": title, "price": price,
                     "shipping": sc, "total": total, "target": target, "need": need,
                     "bestOffer": "BEST_OFFER" in it.get("buyingOptions", []),
                     "condition": it.get("condition"), "seller": s.get("username"),
                     "feedback": s.get("feedbackScore"), "positive": s.get("feedbackPercentage"),
                     "url": f"https://www.ebay.com/itm/{iid}"})
    DIAG.append(f"{model}: 搜到 {len(out)} 条，保留 {len(rows)} 条" +
                ("".join("\n      被过滤: " + x for x in rejected[:6]) if not rows else ""))
    return rows


def detail(row, tok):
    """逐件读取实时库存；已下架/售罄标记 gone。"""
    CALLS["item"] += 1
    try:
        r = get("/buy/browse/v1/item/" + urllib.parse.quote(row["apiId"], safe=""), tok)
    except RuntimeError as e:
        row["qty"], row["qtyText"], row["gone"] = None, "读取失败", "HTTP 404" in str(e)
        row["detailError"] = str(e)[:120]
        return row
    a = (r.get("estimatedAvailabilities") or [{}])[0]
    if TRACE and row["id"] == TRACE:
        print("TRACE item:", json.dumps({"avail": r.get("estimatedAvailabilities"), "price": r.get("price"),
              "shippingOptions": r.get("shippingOptions")}, ensure_ascii=False)[:900])
    row["gone"] = a.get("estimatedAvailabilityStatus") == "OUT_OF_STOCK"
    row["sold"] = a.get("estimatedSoldQuantity")
    if a.get("estimatedAvailableQuantity") is not None:
        row["qty"], row["qtyMore"] = a["estimatedAvailableQuantity"], False
        row["qtyText"] = f"{row['qty']} 件可买"
    elif a.get("availabilityThreshold") is not None:
        row["qty"], row["qtyMore"] = a["availabilityThreshold"], True
        row["qtyText"] = f"超过 {row['qty']} 件（eBay 只显示下限）"
    else:
        row["qty"], row["qtyMore"], row["qtyText"] = None, False, "数量未显示"
    sc = ship_cost(r.get("shippingOptions"))
    if r.get("price"):
        row["price"] = float(r["price"]["value"])
    if sc is not None:
        row["shipping"] = sc
    row["total"] = round(row["price"] + (row["shipping"] or 0), 2)
    row["returns"] = "接受退货" if r.get("returnTerms", {}).get("returnsAccepted") else "不接受退货"
    return row


def status(r):
    if r["total"] < r["target"] * LOW:
        return "价格异常低，需核实"
    if r.get("shipping") is None:
        return "运费未显示，需在页面确认"
    if r["total"] <= r["target"]:
        return "可直接买" if (r.get("qty") or 1) >= r["need"] else "价格合格，数量不够"
    return "可还价" if r["bestOffer"] else "略超，不可还价"


def is_bulk(r):  # noqa: E302
    q = r.get("qty")
    return q is not None and (q > BULK_MIN or (r.get("qtyMore") and q >= BULK_MIN))


def sweep(models, bulk=False):
    t0 = time.time()
    tok = token()
    rows, errors = [], []
    for m in models:
        try:
            rows += search(m, tok)
        except RuntimeError as e:
            errors.append(f"{m}: {e}")
    if TRACE and rows:                           # 顺便试一下批量接口 getItems 返回什么
        try:
            ids = ",".join(r["apiId"] for r in rows[:3])
            b = get("/buy/browse/v1/item/?item_ids=" + urllib.parse.quote(ids, safe=","), tok)
            its = b.get("items", [])
            print("TRACE getItems: top keys", list(b)[:6], "n=", len(its))
            if its:
                print("TRACE getItems item keys:", sorted(its[0])[:60])
                print("TRACE getItems avail:", json.dumps(its[0].get("estimatedAvailabilities"), ensure_ascii=False)[:300])
        except RuntimeError as e:
            print("TRACE getItems failed:", str(e)[:300])
    # 省额度：含运费总价在行情板范围内的、上次数量 >10 的、没见过的、价格或运费变了的，每轮都重新读库存；
    # 其余（只可能进高数量板、但上次确认数量 ≤10）每 RECHECK_H 小时才重读一次。
    try:
        cache = json.load(open(QTY_CACHE, encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    now, skipped = time.time(), 0
    todo = []
    for r in rows:
        c = cache.get(r["id"])
        r["_st"] = r["total"]                     # 搜索阶段看到的总价，用来发现运费/价格变化
        # 搜索结果已给出运费时按“含运费总价”判断是否在行情板范围内；运费未知时才退回按商品价判断。
        # （商品价在范围内但加运费后超出的，不可能上行情板，只可能进高数量板，按下面的 6 小时规则处理。）
        known = r["shipping"] is not None
        in_price_range = (r["total"] if known else r["price"]) <= r["target"] * PRICE_CAP
        if (in_price_range or not c or now - c["t"] > RECHECK_H * 3600 or c.get("bulk") or c.get("price") != r["price"] or c.get("total", r["total"]) != r["total"]
                or r["id"] == TRACE):
            todo.append(r)
        else:
            skipped += 1
    with ThreadPoolExecutor(4) as ex:
        rows = list(ex.map(lambda r: detail(r, tok), todo))
    for r in rows:
        if not r.get("detailError"):
            cache[r["id"]] = {"t": int(now), "bulk": bool(is_bulk(r)), "price": r["price"], "total": r.get("_st", r["total"])}
    cache = {k: v for k, v in cache.items() if now - v["t"] < 3 * 86400}
    with open(QTY_CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, separators=(",", ":"))
    CALLS["skipped"] = skipped
    errors += [f"{r['id']}: {r['detailError']}" for r in rows if r.get("detailError") and not r.get("gone")]
    rows = [r for r in rows if not r.get("gone") and not r.get("detailError") and r["total"] <= r["target"] * CAP]
    if bulk:
        rows = [r for r in rows if is_bulk(r)]
    for r in rows:
        r["status"] = status(r)
        r.pop("apiId", None)
        r.pop("_st", None)
    order = list(MODELS)
    rows.sort(key=lambda r: (order.index(r["model"]), r["total"]))
    return {"queryTimeAmsterdam": datetime.now(AMS).strftime("%Y-%m-%d %H:%M"), "shipTo": ZIP,
            "apiCalls": dict(CALLS), "seconds": round(time.time() - t0, 1), "errors": errors, "items": rows}


# ---------- 行情板 ----------
def mark_new(res, prev_seen):
    """记录每个行情板候选第一次出现的时间（存在 api_sweep_latest.json 的 seen 里），给 NEW_H 小时内新出现的加 firstSeen。
    prev_seen 为 None = 以前没有记录（功能上线后的第一轮）：全部当作旧的，不标新。"""
    now = int(time.time())
    seen = dict(prev_seen or {})
    for r in res["items"]:
        if r["total"] > r["target"] * PRICE_CAP:
            continue
        s = seen.get(r["id"])
        if s:
            s["l"] = now
        else:
            s = seen[r["id"]] = {"f": 0 if prev_seen is None else now, "l": now}
        if s["f"] and now - s["f"] < NEW_H * 3600:
            r["firstSeen"] = datetime.fromtimestamp(s["f"], AMS).strftime("%m-%d %H:%M")
            r["newThisRound"] = s["f"] == now
    res["seen"] = {k: v for k, v in seen.items() if now - v["l"] < 3 * 86400}   # 消失超过 3 天再出现的算新


def skip_note(c):
    n = c.get("skipped", 0)
    return f"（另有 {n} 件数量 ≤10 的沿用 {RECHECK_H} 小时内的记录）" if n else ""


def js(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def qty_code(r):
    """模板 q() 认识的数量文本：'7a'、'10+a'、'Last one'、'hiddenbox'，可还价加 ' BO'。"""
    if r.get("qty") is None:
        s = "hiddenbox"
    elif r.get("qtyMore"):
        s = f"{r['qty']}+a"
    elif r["qty"] == 1:
        s = "Last one"
    else:
        s = f"{r['qty']}a"
    return s + (" BO" if r["bestOffer"] else "")


def render_board(res, path):
    html = open(path, encoding="utf-8").read()
    m = re.search(r"^var SM=(\{.*\});?\s*$", html, re.M)
    old_sm = json.loads(m.group(1)) if m else {}
    since = {v[0]: v[1] for v in old_sm.values() if v and v[0] and len(v) > 1 and v[1]}  # 卖家注册时间缓存
    D, PS, SM = [], {}, {}
    for r in res["items"]:
        fb = r.get("feedback")
        pos = r.get("positive")
        fbtxt = "未显示" if fb is None else (f"{fb} / {float(pos):g}%" if pos not in (None, "", "0.0") else f"{fb} / 好评率未显示")
        title = r["title"][:70]
        if r["shipping"] is None:
            title += "(运费未显示,总价未含运费)"
        if r["total"] < r["target"] * LOW:
            title += "(价格异常低,请核实)"
        elif fb is not None and fb < 100:
            title += f"(卖家只有 {fb} 条反馈)"
        D.append([r["model"], r["id"], r["total"], r["target"], qty_code(r), "", fbtxt, title])
        PS[r["id"]] = [f"{r['price']:,.2f}", "?" if r["shipping"] is None else "Free" if not r["shipping"] else f"US ${r['shipping']:.2f}"]
        SM[r["id"]] = [r.get("seller") or "", since.get(r.get("seller") or "", "")]
    NEW = {r["id"]: r["firstSeen"] for r in res["items"] if r.get("firstSeen")}   # 24 小时内新出现: 编号 → 首次出现时间
    c = res["apiCalls"]
    stat = f"{c['search']} 次搜索 · {c['item']} 次库存读取{skip_note(c)} · {len(res['errors'])} 个错误 · 用时 {res['seconds']:.0f} 秒"
    subs = [
        (r"^var D=.*$", "var D=" + js(D) + ";"),
        (r"^var PS=.*$", "var PS=" + js(PS) + ";"),
        (r"^var SM=.*$", "var SM=" + js(SM) + ";"),
        (r"^var NEW=.*$", "var NEW=" + js(NEW) + ";"),
        (r"^var ORDER=.*$", "var ORDER=" + js(list(MODELS)) + ";"),
        (r"(查询时间（阿姆斯特丹）<b>)[^<]*(</b>)", r"\g<1>" + res["queryTimeAmsterdam"] + r"\g<2>"),
        (r"<span>(金丝雀|数据来源)[^<]*<b>[^<]*</b></span>", "<span>数据来源 eBay 官方 API <b>" + stat + "</b></span>"),
        (r"<li>(散热方式|数据来自)[^<]*</li>",
         "<li>数据来自 eBay 官方 Browse API，每小时自动更新（阿姆斯特丹 8:00–02:00）。散热方式和照片没有逐件核对，"
         "购买前请在页面里确认带风扇；卖家注册时间 API 不提供，只沿用以前查到的。</li>"),
    ]
    for pat, rep in subs:
        html, n = re.subn(pat, lambda _m, rep=rep: _m.expand(rep) if "\\g<" in rep else rep, html, count=1, flags=re.M)
        if n != 1:
            sys.exit(f"行情板模板里找不到要替换的位置: {pat}")
    open(path, "w", encoding="utf-8").write(html)


def fb_text(r):
    fb, pos = r.get("feedback"), r.get("positive")
    if fb is None:
        return "未显示"
    return f"{fb} / {float(pos):g}%" if pos not in (None, "", "0.0") else f"{fb} / 好评率未显示"


def render_bulk(res, path):
    """高数量板：模板结构与行情板不同（D 多行、带增量说明）。"""
    html = open(path, encoding="utf-8").read()
    m = re.search(r"^var SM=(\{.*\});?\s*$", html, re.M)
    old_sm = json.loads(m.group(1)) if m else {}
    since = {re.split(r"[（(]", v[0])[0].strip().lower(): v[1] for v in old_sm.values() if v and v[0] and len(v) > 1 and v[1]}
    dm = re.search(r"^var D=\[.*?\];[ \t]*$", html, re.M | re.S)
    if not dm:
        sys.exit("高数量板模板里找不到 var D")
    old_ids = set(re.findall(r'\["[^"]+",\s*"(\d{12})"', dm.group(0)))
    D, PS, SM = [], {}, {}
    for r in res["items"]:
        D.append([r["model"], r["id"], r["total"], r["target"], qty_code(r),
                  "" if r.get("sold") is None else str(r["sold"]), fb_text(r),
                  r["title"][:80] + ("(运费未显示,总价未含运费)" if r["shipping"] is None else "")])
        PS[r["id"]] = [f"{r['price']:,.2f}", "?" if r["shipping"] is None else "Free" if not r["shipping"] else f"US ${r['shipping']:.2f}"]
        SM[r["id"]] = [r.get("seller") or "", since.get((r.get("seller") or "").lower(), "")]
    ids = [r["id"] for r in res["items"]]
    new, gone = [i for i in ids if i not in old_ids], sorted(old_ids - set(ids))
    inside = sum(1 for r in res["items"] if r["total"] <= r["target"])
    c = res["apiCalls"]
    stat = f"{c['search']} 次搜索 · {c['item']} 次库存读取{skip_note(c)} · {len(res['errors'])} 个错误 · 用时 {res['seconds']:.0f} 秒（eBay 官方 API）"
    delta = f"合格 {len(ids)} 条（上轮 {len(old_ids)} 条）；新出现 {len(new)} 条；消失 {len(gone)} 条"
    notes = [
        f"总价 = 商品价 + 邮费。价格上限 = 目标价 ×{BULK_CAP:.2f}；目标价和“超目标 %”按每个型号单独设置。"
        + (f"本轮有 {inside} 条在目标价以内。" if inside else "本轮没有目标价以内的商品。"),
        "数量门槛：可买数量超过 10。eBay 有时只给下限（“超过 10 件”），真实库存看不出来，页面标“10+（上限显示）”。",
        "本轮新出现：" + ("、".join(new) if new else "无") + "。",
        "本轮消失（售出、下架、涨价或数量降到 10 以下）：" + ("、".join(gone) if gone else "无") + "。",
        "数据来自 eBay 官方 Browse API，每小时自动更新（阿姆斯特丹 8:00–02:00）。API 不提供“Buy N or more”阶梯价，本页只按单件价判断，阶梯价能进上限的商品可能漏掉。",
        "照片、风扇和卖家注册时间 API 不提供；注册时间只沿用以前查到的。购买前请在商品页确认。",
        "已排除：坏件、配件（支架、挡板、散热片等）、笔记本/MXM 模块、无风扇被动卡、4Rx4 / LRDIMM 内存、只能自提的商品。",
    ]
    subs = [
        (r"^var D=\[.*?\];[ \t]*$", "var D=" + js(D) + ";", re.M | re.S),
        (r"^var PS=.*$", "var PS=" + js(PS) + ";", re.M),
        (r"^var SM=.*$", "var SM=" + js(SM) + ";", re.M),
        (r"^var ORDER=.*$", "var ORDER=" + js(list(MODELS)) + ";", re.M),
        (r"(?<=查询时间（阿姆斯特丹）<b>)[^<]*(?=</b>)", res["queryTimeAmsterdam"], re.M),
        (r"<span>本轮 <b>[^<]*</b></span>", "<span>本轮 <b>" + stat + "</b></span>", re.M),
        (r"<span>增量 <b>[^<]*</b></span>", "<span>增量 <b>" + delta + "</b></span>", re.M),
        (r'<p class="sub">[^<]*</p>', '<p class="sub">美国 eBay，送到 19713，仅美国发货。只列可买数量超过 10 的（含 eBay 只显示“超过 10 件”的）、'
         f'总价不超过目标价 {BULK_CAP * 100:.0f}% 的显卡和内存。</p>', re.M),
        (r"^var CAP=[\d.]+;", f"var CAP={BULK_CAP};", re.M),
        (r"(?<=<b>说明</b>\n)\s*<ul>.*?</ul>", "    <ul>\n" + "".join(f"      <li>{n}</li>\n" for n in notes) + "    </ul>", re.S),
    ]
    for pat, rep_, fl in subs:
        html, n = re.subn(pat, lambda _m, rep_=rep_: rep_, html, count=1, flags=fl)
        if n != 1:
            sys.exit(f"高数量板模板里找不到要替换的位置: {pat}")
    open(path, "w", encoding="utf-8").write(html)
    return len(ids), len(new), len(gone)


def main():
    args = sys.argv[1:]
    global CAP, TRACE
    TRACE = next((a.split("=", 1)[1] for a in args if a.startswith("--trace=")), "")
    board, gate, bulk, wide = "--board" in args, "--gate" in args, "--bulk" in args, "--wide" in args
    if bulk or wide:
        CAP = BULK_CAP
    from_json = next((a.split("=", 1)[1] for a in args if a.startswith("--from-json=")), None)
    if "--quota" in args:                       # 只查 eBay 的 API 额度，不查商品
        r = get("/developer/analytics/v1_beta/rate_limit/?api_name=browse&api_context=buy", token())
        for api in r.get("rateLimits", []):
            for res in api.get("resources", []):
                for rate in res.get("rates", []):
                    print(f"QUOTA {api.get('apiName')} {res.get('name')}: limit={rate.get('limit')} remaining={rate.get('remaining')} "
                          f"reset={rate.get('reset')} window={rate.get('timeWindow')}s")
        if not r.get("rateLimits"):
            print("QUOTA raw:", json.dumps(r)[:500])
        return
    if "--list" in args:
        print("\n".join(MODELS))
        return
    names = [a for a in args if not a.startswith("--")]
    bad = [n for n in names if n not in MODELS]
    if bad:
        sys.exit(f"未知型号: {bad}；可选: {list(MODELS)}")
    _n = datetime.now(AMS)
    if gate and 50 <= _n.hour * 60 + _n.minute < 8 * 60:   # 运行时段 08:00–00:30（留 20 分钟给延迟的触发）
        print("阿姆斯特丹 00:50–08:00 之间不查询，本轮跳过。")
        return
    min_iv = next((int(a.split("=", 1)[1]) for a in args if a.startswith("--min-interval=")), 0)
    if gate and min_iv and 8 <= _n.hour < 12:   # 08:00–12:00（美国非工作时间）只每小时一轮
        min_iv = max(min_iv, 50)
    if min_iv and not from_json:                # 定时任务每小时触发多次，距上一轮不足 N 分钟就跳过
        try:
            last = json.load(open(os.path.join(HERE, "api_sweep_latest.json"), encoding="utf-8"))["queryTimeAmsterdam"]
            age = (datetime.now(AMS) - datetime.strptime(last, "%Y-%m-%d %H:%M").replace(tzinfo=AMS)).total_seconds() / 60
            if 0 <= age < min_iv:
                print(f"上一轮在 {age:.0f} 分钟前（{last}），不足 {min_iv} 分钟，本次跳过。")
                return
        except (OSError, KeyError, ValueError):
            pass
    if from_json:                               # 仅用于离线测试渲染
        res = json.load(open(from_json, encoding="utf-8"))
        res["items"] = [r for r in res["items"] if r["id"] not in EXCLUDE_IDS and (r.get("seller") or "").lower() not in EXCLUDE_SELLERS and r["model"] in MODELS and title_ok(r["model"], r["title"])]
        for r in res["items"]:
            r.setdefault("qtyMore", r.get("qtyText", "").startswith("超过"))
        if bulk and board:
            cur = re.search(r"查询时间（阿姆斯特丹）<b>([^<]*)</b>", open(os.path.join(HERE, "index.html"), encoding="utf-8").read())
            if cur and cur.group(1) == res["queryTimeAmsterdam"]:
                print(f"高数量板已经是 {cur.group(1)} 这一轮的数据，不重复更新。")
                return
    else:
        try:
            prev_seen = json.load(open(os.path.join(HERE, "api_sweep_latest.json"), encoding="utf-8")).get("seen")
        except (OSError, ValueError, AttributeError):
            prev_seen = None
        res = sweep([m for m in MODELS if not names or m in names], bulk and not wide)
        if bulk and not wide:
            res["seen"] = prev_seen or {}
        else:
            mark_new(res, prev_seen)
        with open(os.path.join(HERE, "api_sweep_latest.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    if bulk:
        res["items"] = [r for r in res["items"] if is_bulk(r)]
    else:
        res["items"] = [r for r in res["items"] if r["total"] <= r["target"] * PRICE_CAP]
    rows = res["items"]
    print(f"查询时间（阿姆斯特丹）{res['queryTimeAmsterdam']} · {len(rows)} 条候选 · 用时 {res['seconds']}s · API 调用 {res['apiCalls']}")
    for e in res["errors"]:
        print("  出错:", e)
    for d in DIAG:
        print("  " + d)
    for r in rows:
        if bulk or "--all" in args or r.get("status") in ("可直接买", "可还价"):
            print(f"[{r['status']}] {r['model']} ${r['total']:.2f}（目标 ${r['target']}）{r['qtyText']} "
                  f"{'可还价' if r['bestOffer'] else '不可还价'} {r['seller']} {r['url']}")
    for r in rows:
        if r.get("newThisRound") and not bulk:
            print(f"[本轮新候选] {r['model']} ${r['total']:.2f}（目标 ${r['target']}）{r['qtyText']} "
                  f"{'可还价' if r['bestOffer'] else '不可还价'} 状态:{r['status']} {r['seller']} {r['url']}")
    if board:
        if res["errors"] and not from_json:
            sys.exit("本轮有请求失败，结果不完整，不更新行情板。")
        if names:
            sys.exit("只查了部分型号，不更新行情板。")
        if bulk:
            n, new, gone = render_bulk(res, os.path.join(HERE, "index.html"))
            print(f"高数量板已更新: 合格 {n} 条，新出现 {new}，消失 {gone}")
        else:
            render_board(res, os.path.join(HERE, "index.html"))
            print("行情板已更新: index.html")


if __name__ == "__main__":
    main()
