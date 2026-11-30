#!/usr/bin/env python3
"""Chrome Hearts 上新監控 -> 只推播 Telegram

用法:
  export TG_TOKEN="123456:ABC..."
  export TG_CHAT_ID="123456789"
  pip install requests beautifulsoup4
  python ch_monitor_tg.py          # 跑一次 (適合 cron / GitHub Actions)
  python ch_monitor_tg.py --loop   # 常駐，每 INTERVAL 秒檢查一次
"""
import json, os, re, sys, time, html
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ============ 設定 ============
TG_TOKEN = os.environ["9031772015:AAFatYVFmbWQJ7GWBf1OBMIy2ni2WXXCt-I"]
TG_CHAT_ID = os.environ["-5309881823"]
LIST_URL = "https://www.chromehearts.com/new-arrivals/"  # 改成你要監控的列表頁
BASE = "https://www.chromehearts.com"
INTERVAL = 60                      # --loop 模式的秒數
STATE_FILE = Path("state.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                  "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "Accept-Language": "en-US,en;q=0.9",
}
# ==============================


def tg_send(text, photo=None):
    base = f"https://api.telegram.org/bot{TG_TOKEN}"
    if photo:
        r = requests.post(f"{base}/sendPhoto", timeout=20, data={
            "chat_id": TG_CHAT_ID, "photo": photo,
            "caption": text, "parse_mode": "HTML"})
        if r.ok:
            return
    requests.post(f"{base}/sendMessage", timeout=20, data={
        "chat_id": TG_CHAT_ID, "text": text,
        "parse_mode": "HTML", "disable_web_page_preview": False})


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"seen": [], "pending": {}}  # pending: 已上新但尚未可買


def save_state(st):
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1))


def fetch(url):
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return BeautifulSoup(r.text, "html.parser")


def parse_list():
    """回傳 {sku: {name, price, url, img}}"""
    soup = fetch(LIST_URL)
    items = {}
    for a in soup.select('a[href$=".html"]'):
        href = a.get("href", "")
        m = re.search(r"/([^/]+)\.html$", href)
        if not m:
            continue
        sku = m.group(1)
        tile = a.find_parent(["li", "article", "div"]) or a
        img = tile.find("img")
        name = (a.get("title") or (img.get("alt") if img else "") or a.get_text(" ", strip=True))
        name = name.strip()
        if not name:
            continue
        pm = re.search(r"\$[\d,]+(?:\.\d{2})?", tile.get_text(" ", strip=True))
        img_url = ""
        if img:
            img_url = img.get("src") or img.get("data-src") or ""
        items[sku] = {
            "name": name,
            "price": pm.group(0) if pm else "N/A",
            "url": urljoin(BASE, href),
            "img": urljoin(BASE, img_url) if img_url else "",
        }
    return items


def check_stock(url):
    """回傳 (buyable: bool, 尺碼狀態文字)。依實際頁面結構可再微調。"""
    soup = fetch(url)
    text = soup.get_text(" ", strip=True).lower()
    btn = soup.find(
        lambda t: t.name in ("button", "a")
        and re.search(r"add to (cart|bag)", t.get_text(" ", strip=True), re.I)
        and not t.has_attr("disabled"))
    buyable = bool(btn) and "sold out" not in text[:3000]
    sizes = []
    for el in soup.select("[data-attr-value], .size, .swatch"):
        label = el.get_text(strip=True)
        if re.fullmatch(r"(XXS|XS|S|M|L|XL|XXL|XXXL|\d{1,2})", label, re.I):
            sold = "unavailable" in " ".join(el.get("class", [])) or el.has_attr("disabled")
            sizes.append(f"{label}{'❌' if sold else '✅'}")
    return buyable, " ".join(dict.fromkeys(sizes))


def esc(s):
    return html.escape(s, quote=False)


def notify_new(it, buyable, sizes):
    status = ("✅ <b>可購買 In stock</b>" if buyable else
              "⏳ <b>尚不可買</b>：頁面已上線但顯示售罄，通常是庫存還沒放出，放貨後會再通知。\n"
              "Not buyable yet. We'll ping you the moment it goes live.")
    text = (f"🆕 <b>New Arrival 上新</b>\n\n"
            f"Item: {esc(it['name'])}\n"
            f"SKU: <code>{esc(it['sku'])}</code>\n"
            f"Price: {esc(it['price'])}\n"
            f"{'Sizes: ' + sizes + chr(10) if sizes else ''}"
            f"\n{status}\n\n"
            f"<a href=\"{it['url']}\">開啟商品頁 Open</a>")
    tg_send(text, it["img"] or None)


def notify_live(it, sizes):
    text = (f"🔔 <b>庫存已放出 Now in stock!</b>\n\n"
            f"{esc(it['name'])}  {esc(it['price'])}\n"
            f"{'Sizes: ' + sizes + chr(10) if sizes else ''}"
            f"<a href=\"{it['url']}\">立即前往 Buy now</a>")
    tg_send(text, it["img"] or None)


def run_once():
    st = load_state()
    first_run = not st["seen"]
    items = parse_list()
    if not items:
        print("列表解析為空：網站結構可能不同或被擋，請檢查 parse_list()")
        return

    # 1) 新品
    for sku, it in items.items():
        if sku in st["seen"]:
            continue
        st["seen"].append(sku)
        if first_run:
            continue  # 第一次只建立基準，不洗版
        it["sku"] = sku
        try:
            buyable, sizes = check_stock(it["url"])
        except Exception as e:
            print("stock check fail", sku, e)
            buyable, sizes = False, ""
        notify_new(it, buyable, sizes)
        if not buyable:
            st["pending"][sku] = {**it, "since": time.time()}

    # 2) 追蹤「已上新但未放貨」的商品 (監控 5 小時)
    for sku, it in list(st["pending"].items()):
        if time.time() - it["since"] > 5 * 3600:
            del st["pending"][sku]
            continue
        try:
            buyable, sizes = check_stock(it["url"])
        except Exception as e:
            print("pending check fail", sku, e)
            continue
        if buyable:
            notify_live(it, sizes)
            del st["pending"][sku]

    save_state(st)
    print(f"ok: {len(items)} items, pending {len(st['pending'])}")


if __name__ == "__main__":
    if "--loop" in sys.argv:
        while True:
            try:
                run_once()
            except Exception as e:
                print("error:", e)
            time.sleep(INTERVAL)
    else:
        run_once()
