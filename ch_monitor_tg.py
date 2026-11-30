#!/usr/bin/env python3
"""Chrome Hearts 上新監控 -> 只推播 Telegram (GitHub Actions 版)

環境變數: TG_TOKEN, TG_CHAT_ID
依賴: requests, beautifulsoup4

設計重點:
- 「上新」只看商品列表有沒有出現新的 SKU，與地區、庫存狀態無關，一定會通知。
- 庫存狀態只是附註: 可買 / 尚不可買 / 無法判定(地區限制，請手動切 US 確認)。
"""
import html, json, os, sys, time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ============ 設定 ============
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
BASE = "https://www.chromehearts.com"
LIST_URLS = [                      # 要監控的分類頁，可自行增加
    "https://www.chromehearts.com/scents",
    # "https://www.chromehearts.com/baccarat",
    # "https://www.chromehearts.com/socks",
]
PAGE_SIZE = 12                     # 每頁商品數，用於「More Results」翻頁
MAX_PAGES = 5
PENDING_HOURS = 5                  # 已上新但未放貨，追蹤幾小時
STATE_FILE = Path("state.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
# ==============================


def esc(s):
    return html.escape(s or "", quote=False)


def tg_send(text, photo=None):
    api = f"https://api.telegram.org/bot{TG_TOKEN}"
    if photo:
        r = requests.post(f"{api}/sendPhoto", timeout=20, data={
            "chat_id": TG_CHAT_ID, "photo": photo,
            "caption": text, "parse_mode": "HTML"})
        if r.ok:
            return
        print("sendPhoto failed, fallback:", r.text[:200])
    r = requests.post(f"{api}/sendMessage", timeout=20, data={
        "chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"})
    if not r.ok:
        print("sendMessage failed:", r.text[:200])


def fetch(url, retries=3):
    last = None
    for i in range(retries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=25)
            r.raise_for_status()
            return BeautifulSoup(r.text, "html.parser")
        except Exception as e:
            last = e
            time.sleep(2 * (i + 1))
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


def parse_category(url):
    """含翻頁：?start=N&sz=PAGE_SIZE，沒有新商品就停"""
    all_items = parse_page(url)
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
    print(f"stock {url.rsplit('/', 1)[-1]}: add_to_bag={has_bag} bad={bad} geo_msg={geo}")
    if has_bag and not bad:
        return True
    if bad:
        return False
    if geo:
        return None          # 地區限制頁：看不到購買按鈕，不代表沒貨
    return False


def stock_line(status):
    if status is True:
        return "✅ <b>可購買 In stock</b>"
    if status is None:
        return ("🌐 <b>庫存無法自動判定</b>（地區限制）。\n"
                "請開連結後把頁面底部國家切換成 US 確認是否可買。")
    return ("⏳ <b>尚不可買</b>：頁面已上線但無法購買，通常是庫存還沒放出，放貨後會再通知。\n"
            "Not buyable yet. We'll ping you the moment it goes live.")


def notify_new(it, status):
    tg_send(
        f"🆕 <b>New Arrival 上新</b>\n\n"
        f"Item: {esc(it['name'])}\n"
        f"SKU: <code>{esc(it['sku'])}</code>\n"
        f"Price: {esc(it['price'] or 'N/A')}\n\n"
        f"{stock_line(status)}\n\n"
        f"<a href=\"{it['url']}\">開啟商品頁 Open</a>",
        it.get("img") or None)


def notify_live(it):
    tg_send(
        f"🔔 <b>庫存已放出 Now in stock!</b>\n\n"
        f"{esc(it['name'])}  {esc(it['price'])}\n\n"
        f"<a href=\"{it['url']}\">立即前往 Buy now</a>\n"
        f"（若顯示地區限制，請把頁面底部國家切換成 US）",
        it.get("img") or None)


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception as e:
            print("state.json 壞了，重新建立基準:", e)
    return {"seen": [], "pending": {}}


def main():
    st = load_state()
    first_run = not st["seen"]
    items = {}
    for url in LIST_URLS:
        try:
            items.update(parse_category(url))
        except Exception as e:
            print("list fail", url, e)
    if not items:
        print("列表解析為空：網站結構可能改了或被擋")
        sys.exit(1)

    # 1) 新品：只要列表出現新 SKU 就通知，不受庫存/地區影響
    for sku, it in items.items():
        if sku in st["seen"]:
            continue
        st["seen"].append(sku)
        if first_run:
            continue  # 第一次只建立基準，不洗版
        try:
            status = check_stock(it["url"])
        except Exception as e:
            print("stock check fail", sku, e)
            status = None
        notify_new(it, status)
        if status is False:
            st["pending"][sku] = {**it, "since": time.time()}

    # 2) 追蹤「已上新但確定不可買」的商品，放貨時再通知
    for sku, it in list(st["pending"].items()):
        if time.time() - it["since"] > PENDING_HOURS * 3600:
            del st["pending"][sku]
            continue
        try:
            if check_stock(it["url"]) is True:
                notify_live(it)
                del st["pending"][sku]
        except Exception as e:
            print("pending check fail", sku, e)

    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    print(f"ok: {len(items)} items, seen {len(st['seen'])}, pending {len(st['pending'])}")


if __name__ == "__main__":
    main()
