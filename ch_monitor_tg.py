#!/usr/bin/env python3
"""Chrome Hearts 上新監控 -> 只推播 Telegram (GitHub Actions 優化版)

環境變數:
  TG_TOKEN, TG_CHAT_ID  必填
  RUN_SECONDS           單次執行持續掃描幾秒；0 = 只掃一次 (預設 0)
  INTERVAL              連續掃描時每輪間隔秒數 (預設 60)

設計重點:
- 「上新」只看商品列表有沒有出現新的 SKU，與地區、庫存無關，一定會通知。
- 通知成功才標記為已看過；發送失敗下一輪會自動重試，不會漏。
- 每發一則通知就立刻存檔，執行被中斷也不會重複通知。
- 多個分類頁並行抓取；每輪只掃第 1 頁，每 FULL_EVERY 輪才完整翻頁。
- 連續多輪抓不到列表會傳 TG 警告 (可能被擋或網站改版)，恢復時也會通知。
"""
import html, json, os, random, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ============ 設定 ============
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
RUN_SECONDS = int(os.getenv("RUN_SECONDS", "0"))
INTERVAL = int(os.getenv("INTERVAL", "60"))

BASE = "https://www.chromehearts.com"
LIST_URLS = [                      # 要監控的分類頁，可自行增加
    "https://www.chromehearts.com/scents",
    # "https://www.chromehearts.com/baccarat",
    # "https://www.chromehearts.com/socks",
]
PAGE_SIZE = 12                     # 每頁商品數，用於「More Results」翻頁
MAX_PAGES = 5
FULL_EVERY = 10                    # 每幾輪做一次完整翻頁
PENDING_HOURS = 5                  # 已上新但未放貨，追蹤幾小時
FAIL_ALERT = 5                     # 連續幾輪失敗就發警告
STATE_FILE = Path("state.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}
# ==============================

session = requests.Session()
session.headers.update(HEADERS)
_last_saved = None


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def esc(s):
    return html.escape(s or "", quote=False)


# ---------- Telegram ----------
def _post(method, data):
    api = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    for _ in range(3):
        try:
            r = requests.post(api, data=data, timeout=20)
        except Exception as e:
            log("tg error", e)
            time.sleep(2)
            continue
        if r.ok:
            return True
        if r.status_code == 429:
            try:
                wait = r.json()["parameters"]["retry_after"]
            except Exception:
                wait = 3
            time.sleep(min(wait, 20))
            continue
        log(f"tg {method} failed {r.status_code}: {r.text[:150]}")
        return False
    return False


def tg_send(text, photo=None):
    """成功回傳 True。圖片失敗會退回純文字。"""
    if photo and _post("sendPhoto", {"chat_id": TG_CHAT_ID, "photo": photo,
                                      "caption": text, "parse_mode": "HTML"}):
        return True
    return _post("sendMessage", {"chat_id": TG_CHAT_ID, "text": text,
                                 "parse_mode": "HTML"})


# ---------- 抓取與解析 ----------
def fetch(url, retries=3):
    last = None
    for i in range(retries):
        try:
            r = session.get(url, timeout=(8, 20))
            r.raise_for_status()
            return BeautifulSoup(r.text, "html.parser")
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


def parse_page(url):
    """一頁商品 -> {sku: {name, price, url, img}}"""
    soup = fetch(url)
    items = {}
    for a in soup.select('a[href$=".html"]'):
        href = a["href"]
        path = urlparse(urljoin(BASE, href)).path
        parts = [x for x in path.split("/") if x]
        # 商品頁路徑形如 /scents/xxx/SKU.html (3 段)，排除 /terms.html 等
        if len(parts) < 3 or not parts[-1].endswith(".html"):
            continue
        sku = parts[-1][:-5]
        it = items.setdefault(sku, {"sku": sku, "name": "", "price": "", "img": "",
                                    "url": urljoin(BASE, href)})
        img = a.find("img")
        if img:
            if not it["name"]:
                it["name"] = (img.get("alt") or img.get("title") or "").strip()
            if not it["img"]:
                src = img.get("src") or img.get("data-src") or ""
                it["img"] = urljoin(BASE, src)
        txt = a.get_text(" ", strip=True)
        if txt.startswith("$") and len(txt) < 14:
            it["price"] = txt
        elif txt and not it["name"]:
            it["name"] = txt
    return {k: v for k, v in items.items() if v["name"]}


def parse_category(url, full):
    """full=True 才翻頁 (?start=N&sz=PAGE_SIZE)，沒有新商品就停"""
    all_items = parse_page(url)
    if not full:
        return all_items
    for p in range(1, MAX_PAGES):
        try:
            more = parse_page(f"{url}?start={p * PAGE_SIZE}&sz={PAGE_SIZE}")
        except Exception:
            break
        new = {k: v for k, v in more.items() if k not in all_items}
        if not new:
            break
        all_items.update(new)
    return all_items


def check_stock(url):
    """回傳 True=可購買 / False=不可買 / None=無法判定(地區限制等)。
    地區提示 (not available in your country) 不會被當成「不可買」。"""
    soup = fetch(url)
    text = soup.get_text(" ", strip=True).lower()
    geo = "not available in your country" in text
    bad = [b for b in ("sold out", "out of stock", "coming soon", "notify me") if b in text]
    has_bag = "add to bag" in text
    log(f"stock {url.rsplit('/', 1)[-1]}: add_to_bag={has_bag} bad={bad} geo_msg={geo}")
    if has_bag and not bad:
        return True
    if bad:
        return False
    if geo:
        return None
    return False


def safe_stock(url):
    try:
        return check_stock(url)
    except Exception as e:
        log("stock check fail", url.rsplit("/", 1)[-1], e)
        return None


# ---------- 通知內容 ----------
def stock_line(status):
    if status is True:
        return "✅ <b>可購買 In stock</b>"
    if status is None:
        return ("🌐 <b>庫存無法自動判定</b>，請開連結確認是否可買。")
    return ("⏳ <b>尚不可買</b>：頁面已上線但無法購買，通常是庫存還沒放出，放貨後會再通知。\n"
            "Not buyable yet. We'll ping you the moment it goes live.")


def notify_new(it, status):
    return tg_send(
        f"🆕 <b>New Arrival 上新</b>\n\n"
        f"Item: {esc(it['name'])}\n"
        f"SKU: <code>{esc(it['sku'])}</code>\n"
        f"Price: {esc(it['price'] or 'N/A')}\n\n"
        f"{stock_line(status)}\n\n"
        f"<a href=\"{it['url']}\">開啟商品頁 Open</a>",
        it.get("img") or None)


def notify_live(it):
    return tg_send(
        f"🔔 <b>庫存已放出 Now in stock!</b>\n\n"
        f"{esc(it['name'])}  {esc(it['price'])}\n\n"
        f"<a href=\"{it['url']}\">立即前往 Buy now</a>",
        it.get("img") or None)


# ---------- 狀態 ----------
def load_state():
    st = {"seen": [], "pending": {}, "fails": 0}
    if STATE_FILE.exists():
        try:
            st.update(json.loads(STATE_FILE.read_text()))
        except Exception as e:
            log("state.json 壞了，重新建立基準:", e)
    return st


def save_state(st):
    """內容有變才寫檔，避免無謂的 commit。"""
    global _last_saved
    s = json.dumps(st, ensure_ascii=False, indent=1)
    if s != _last_saved:
        STATE_FILE.write_text(s)
        _last_saved = s


# ---------- 一輪掃描 ----------
def scan_once(st, cycle):
    """回傳 True=列表抓取成功。"""
    full = cycle % FULL_EVERY == 0
    items, ok_count = {}, 0
    with ThreadPoolExecutor(max_workers=min(4, len(LIST_URLS))) as ex:
        futs = {u: ex.submit(parse_category, u, full) for u in LIST_URLS}
        for u, f in futs.items():
            try:
                items.update(f.result())
                ok_count += 1
            except Exception as e:
                log("list fail", u, e)

    # 失敗監控
    if ok_count == 0 or not items:
        st["fails"] = st.get("fails", 0) + 1
        log(f"列表抓取失敗，連續 {st['fails']} 輪")
        if st["fails"] == FAIL_ALERT:
            tg_send("⚠️ <b>Chrome Hearts 監控異常</b>\n"
                    f"已連續 {FAIL_ALERT} 輪抓不到商品列表，可能被網站擋下或網站改版。")
        save_state(st)
        return False
    if st.get("fails", 0) >= FAIL_ALERT:
        tg_send("✅ <b>Chrome Hearts 監控已恢復正常</b>")
    st["fails"] = 0

    seen = set(st["seen"])
    first_run = not seen

    # 1) 新品：只要列表出現新 SKU 就通知，不受庫存/地區影響
    new_skus = [s for s in items if s not in seen]
    if first_run:
        st["seen"] = list(items)         # 第一次只建立基準，不洗版
        log(f"建立基準 {len(items)} 件")
    elif new_skus:
        with ThreadPoolExecutor(max_workers=4) as ex:
            stocks = list(ex.map(lambda s: safe_stock(items[s]["url"]), new_skus))
        for sku, status in zip(new_skus, stocks):
            it = items[sku]
            if notify_new(it, status):   # 通知成功才標記，失敗下一輪重試
                st["seen"].append(sku)
                if status is False:
                    st["pending"][sku] = {**it, "since": time.time()}
                save_state(st)           # 每則通知後立刻存檔
                log("已通知上新:", it["name"], sku)

    # 2) 追蹤「已上新但確定不可買」的商品，放貨時再通知
    for sku, it in list(st["pending"].items()):
        if time.time() - it["since"] > PENDING_HOURS * 3600:
            del st["pending"][sku]
            continue
        if safe_stock(it["url"]) is True and notify_live(it):
            del st["pending"][sku]
            log("已通知放貨:", it["name"], sku)

    save_state(st)
    log(f"ok: {len(items)} items, seen {len(st['seen'])}, pending {len(st['pending'])}")
    return True


def main():
    st = load_state()
    start = time.time()
    cycle, last_ok = 0, False
    while True:
        try:
            last_ok = scan_once(st, cycle)
        except Exception as e:
            log("scan error:", e)
            last_ok = False
        cycle += 1
        if RUN_SECONDS <= 0:
            break                                  # 單次模式
        wait = INTERVAL + random.uniform(-5, 5)    # 加一點隨機，避免太規律
        if time.time() - start + wait > RUN_SECONDS:
            break
        time.sleep(max(wait, 10))
    save_state(st)
    if RUN_SECONDS <= 0 and not last_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
