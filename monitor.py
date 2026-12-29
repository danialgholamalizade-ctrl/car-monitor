#!/usr/bin/env python3
"""
Car price monitor for Iranian listing sites.

Opens each configured search page in a real browser (Playwright), reads listing cards with CSS
selectors you control in config.json, stores them in SQLite and sends alerts for:
  NEW   - a new listing at or below your target price
  DROP  - a known listing whose price dropped
  DEAL  - a new listing well below the median of what this search usually shows

Usage:
  python3 monitor.py --dry-run     # fetch and print parsed listings only (use this to tune selectors)
  python3 monitor.py               # normal run: store + alert
  python3 monitor.py --report      # price statistics per search from the database

Environment (optional): TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID. Without them alerts are printed.
"""
import argparse
import hashlib
import html
import json
import os
import random
import re
import sqlite3
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

import analysis
import reports
import whatsapp

BASE = Path(__file__).resolve().parent
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "0123456789" * 2)


# ---------- price parsing ----------
def parse_price_toman(text):
    """Return the price in toman as int, or None for 'negotiable' / unparseable text."""
    if not text:
        return None
    t = text.translate(DIGITS)
    # thousands separators (٬ ٫ , ،) followed by exactly 3 digits are removed; a lone ٫ is a decimal point
    t = re.sub(r"(?<=\d)[٬٫,،](?=\d{3}(?!\d))", "", t)
    t = t.replace("٫", ".")
    total, found = 0.0, False
    m = re.search(r"(\d+(?:\.\d+)?)\s*میلیارد", t)
    if m:
        total += float(m.group(1)) * 1_000_000_000
        found = True
    m = re.search(r"(\d+(?:\.\d+)?)\s*میلیون", t)
    if m:
        total += float(m.group(1)) * 1_000_000
        found = True
    if found:
        return int(total)
    m = re.search(r"(\d{5,})", t)
    if m:
        v = int(m.group(1))
        return v // 10 if "ریال" in t else v
    return None


def fmt_toman(v):
    if v >= 1_000_000_000:
        b, rest = divmod(v, 1_000_000_000)
        return f"{b} میلیارد" + (f" و {rest // 1_000_000} میلیون" if rest >= 1_000_000 else "") + " تومان"
    return f"{v // 1_000_000:,} میلیون تومان"


# ---------- storage ----------
def open_db(path):
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS listings (
            id TEXT PRIMARY KEY, search TEXT, title TEXT, link TEXT,
            first_price INTEGER, last_price INTEGER, first_seen TEXT, last_seen TEXT);
        CREATE TABLE IF NOT EXISTS price_history (
            id TEXT, price INTEGER, seen TEXT);
        """
    )
    analysis.ensure_schema(db)
    return db


def listing_id(link):
    return hashlib.sha1(link.split("?")[0].encode()).hexdigest()[:16]


# ---------- core logic ----------
def passes_filters(item, s):
    title = item["title"].lower()
    if any(w.lower() in title for w in s.get("exclude_words", [])):
        return False
    if analysis.replacement_in(item["title"]):   # a part was replaced (plate change, maintenance, swap offers are fine)
        return False
    inc = s.get("include_words", [])
    if inc and not any(w.lower() in title for w in inc):
        return False
    p = item["price"]
    return s.get("min_price", 0) <= p <= s.get("max_price_cap", 10**13)


def below_median(db, lid, an, now):
    """True only if the ad's (already updated) price is under the median of its comparable ads."""
    keys = ("id", "price", "model_key", "year", "km", "body", "fuel")
    row = db.execute("SELECT id, last_price, model_key, year, km, body, fuel FROM listings WHERE id=?", (lid,)).fetchone()
    rec = dict(zip(keys, row))
    if analysis.is_heavy_paint(rec["body"]):
        return False  # heavily repainted: no price-drop alert either
    if not rec["model_key"] or rec["year"] is None or rec["km"] is None:
        return False  # ad details not read: there is nothing to compare with
    a, _ = analysis.evaluate(db, rec, an, now)
    return bool(a) and rec["price"] < a["median"]


def process(search, items, db, notify, now=None, an=None):
    """Store items and emit alerts through notify(kind, search, item, extra). Returns counts."""
    now = now or datetime.now().isoformat(timespec="seconds")
    name = search["name"]
    first_run = db.execute("SELECT COUNT(*) FROM listings WHERE search=?", (name,)).fetchone()[0] == 0
    alert_first = search.get("alert_on_first_run", False)
    prices = [r[0] for r in db.execute(
        "SELECT last_price FROM listings WHERE search=? AND last_price IS NOT NULL", (name,))]
    median = statistics.median(prices) if len(prices) >= search.get("min_samples", 8) else None
    target = search.get("target_price")
    drop_pct = search.get("drop_pct", 3) / 100
    deal_pct = search.get("deal_pct", 0) / 100  # 0 = off; peer comparison is done by analysis.py instead
    new = drops = 0

    for it in items:
        if it.get("price") is None or not passes_filters(it, search):
            continue
        lid = listing_id(it["link"])
        row = db.execute("SELECT last_price FROM listings WHERE id=?", (lid,)).fetchone()
        if row is None:
            db.execute("INSERT INTO listings (id, search, title, link, first_price, last_price, first_seen, last_seen) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (lid, name, it["title"], it["link"], it["price"], it["price"], now, now))
            db.execute("INSERT INTO price_history VALUES (?,?,?)", (lid, it["price"], now))
            if it.get("year") or it.get("km") is not None:  # Bama cards already show year and mileage
                db.execute("UPDATE listings SET year=?, km=? WHERE id=?",
                           (analysis.parse_year(str(it["year"])) if it.get("year") else None,
                            analysis.fix_km(it.get("km"), analysis.parse_year(str(it["year"])) if it.get("year") else None), lid))
            new += 1
            if first_run and not alert_first:
                continue
            tags = []
            if target and it["price"] <= target:
                tags.append("NEW")
            if median and deal_pct > 0 and it["price"] <= median * (1 - deal_pct):
                tags.append("DEAL")
            if tags:
                notify("+".join(tags), search, it, {"median": median})
        else:
            old = row[0]
            db.execute("UPDATE listings SET last_seen=? WHERE id=?", (now, lid))
            if it.get("year") or it.get("km") is not None:  # fill in what an earlier run could not read
                db.execute("UPDATE listings SET year=COALESCE(year, ?), km=COALESCE(km, ?) WHERE id=?",
                           (analysis.parse_year(str(it["year"])) if it.get("year") else None,
                            analysis.fix_km(it.get("km"), analysis.parse_year(str(it["year"])) if it.get("year") else None), lid))
            if old and it["price"] != old:
                db.execute("UPDATE listings SET last_price=? WHERE id=?", (it["price"], lid))
                db.execute("INSERT INTO price_history VALUES (?,?,?)", (lid, it["price"], now))
                if it["price"] < old * (1 - drop_pct):
                    info = db.execute("SELECT year, km, color, engine, body, chassis, flags, excluded, alerted "
                                      "FROM listings WHERE id=?", (lid,)).fetchone()
                    info = dict(zip(("year", "km", "color", "engine", "body", "chassis", "flags", "excluded", "alerted"),
                                    info or ()))
                    # no drop alert for: a huge "drop" (the seller fixed a typo / hid the price), damaged or replaced-part
                    # or holding ads, and ads the admin reported or the system excluded
                    why = None
                    if it["price"] < old * (1 - search.get("max_drop_pct", 30) / 100):
                        why = "drop too big, probably a price edit"
                    elif info.get("excluded") or info.get("alerted") == 4:
                        why = "excluded / reported ad"
                    elif analysis.is_damaged(info.get("body"), info.get("chassis"), info.get("flags")) or \
                            analysis.HOLDING_FLAG in (info.get("flags") or ""):
                        why = "damaged / replaced part / holding ad"
                    elif an is not None and not below_median(db, lid, an, now):
                        why = "new price is not below the peer median (or too few comparable ads)"
                    if why:
                        print(f"[{name}] drop alert skipped ({why}): {it['title'][:40]}")
                        continue
                    drops += 1
                    notify("DROP", search, it, {"old": old, "info": info})
    db.commit()
    return {"new": new, "drops": drops, "first_run": first_run}


# ---------- notifications ----------
SENT = []   # (ad link, telegram message id) of the alerts delivered in this run; saved to the db by flush_sent


def _remember_sent(text, r):
    try:
        mid = r.json()["result"]["message_id"]
        links = re.findall(r"https?://[^\s<>\"']*(?:divar\.ir|bama\.ir)[^\s<>\"']*", html.unescape(text))
        if links:
            SENT.append((links[-1], mid))
    except Exception:
        pass


def flush_sent(db):
    if db is None or not SENT:
        return
    try:
        reports.record_sent(db, SENT)
    except Exception as e:
        print(f"[reports] could not save message ids: {e}", file=sys.stderr)
    SENT.clear()


def send_text(text):
    """Print the alert and, if configured, send it to Telegram."""
    print("[alert]\n" + text + "\n")
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        # Not configured: say so loudly and keep the alert pending, so it is sent as soon as Telegram works
        print("[telegram] NOT CONFIGURED: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set for this run; "
              "alert was NOT sent", file=sys.stderr)
        return False
    import requests
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        r = requests.post(url, data={"chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
                                     "disable_web_page_preview": "true"}, timeout=30)
        if r.status_code == 400:  # Telegram could not parse the HTML: resend as plain text without tags
            plain = re.sub(r"<[^>]+>", "", text)
            r = requests.post(url, data={"chat_id": chat, "text": plain[:4000],
                                         "disable_web_page_preview": "true"}, timeout=30)
        if r.ok:
            _remember_sent(text, r)
            return True
        print(f"[telegram] not delivered, HTTP {r.status_code}", file=sys.stderr)
    except Exception as e:
        print(f"[telegram] failed: {e}", file=sys.stderr)
    return False  # the caller keeps the alert pending and tries again on the next run


def make_notifier():
    A = analysis

    def notify(kind, search, item, extra):
        price, old, info = item["price"], extra.get("old"), extra.get("info") or {}
        if old:
            cut = old - price
            head = f"🔻 <b>کاهش قیمت {A.fa(f'{cut / old * 100:.0f}')}٪</b>"
        else:
            head = f"🆕 <b>آگهی جدید ({A.esc(kind)})</b>"
        L = [head, "", f"🚗 <b>{A.esc(item['title'])}</b>", f"💰 <b>{A.esc(A.fmt_short(price))} تومان</b>"]
        if old:
            L.append(f"      قبلاً: {A.esc(A.fmt_short(old))} تومان ({A.esc(A.fmt_short(old - price))} کمتر)")
        if extra.get("median"):
            L.append(f"      میانه‌ی بازار این جستجو: {A.esc(A.fmt_short(int(extra['median'])))} تومان")
        specs = [("سال", A.fa(info["year"]) if info.get("year") else None),
                 ("کارکرد", A.fmt_km(info["km"]) + " کیلومتر" if info.get("km") is not None else None),
                 ("رنگ", info.get("color")), ("موتور", info.get("engine")), ("بدنه", info.get("body")),
                 ("شاسی", info.get("chassis"))]
        specs = [f"{k}: {A.esc(v)}" for k, v in specs if v]
        if specs:
            L += ["", "🔧 <b>مشخصات</b>"] + specs
        if info.get("flags"):
            L += ["", f"⚠️ <b>ریسک:</b> {A.esc(info['flags'])}"]
        L += ["", f'🔗 <a href="{html.escape(item["link"], quote=True)}">باز کردن آگهی در {A.site_name(item["link"])}</a>']
        send_text("\n".join(L))

    return notify


# ---------- fetching ----------
YEAR_LINE = re.compile(r"^(13\d{2}|14\d{2}|19\d{2}|20\d{2})$")


BAMA_CARDS_JS = """els => els.map(e => {
  const a = e.querySelector("a[href*='/car/detail-']");
  if (!a) return null;
  const out = [], w = document.createTreeWalker(e, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = w.nextNode())) { const t = n.textContent.trim(); if (t) out.push(t); }
  return {href: a.href, text: out.join("\\n")};
})"""


def parse_bama_card(href, text):
    """One Bama result card (link + visible text) -> {"title", "price", "link", ...} or None.
    Card lines look like: [photo count], 'برند، مدل', trim..., year, '.', 'کارکرد 81,000 کیلومتر', time, place, price, 'تومان'."""
    lines = [ln.strip().translate(DIGITS) for ln in (text or "").splitlines() if ln.strip()]
    if lines and re.fullmatch(r"\d{1,2}", lines[0]):
        lines = lines[1:]  # photo counter
    if not lines:
        return None
    model = re.sub(r"\s+", " ", lines[0].replace("،", " ")).strip()
    trim, year = [], None
    for ln in lines[1:]:
        if YEAR_LINE.match(ln):
            year = int(ln)
            break
        if ln.startswith("کارکرد") or ln == ".":
            break
        trim.append(ln)
    if year is None:
        m = re.search(r"-(13\d{2}|14\d{2}|19\d{2}|20\d{2})$", href.split("?")[0])
        year = int(m.group(1)) if m else None
    km = None
    m = re.search(r"کارکرد\s*([\d,٬]+)\s*کیلومتر", "\n".join(lines))
    if m:
        km = int(re.sub(r"\D", "", m.group(1)))
    elif any("صفر کیلومتر" in ln or (ln.startswith("کارکرد") and "صفر" in ln) for ln in lines):
        km = 0
    m = re.search(r"([\d,٬]{7,})\s*تومان", "\n".join(lines))
    price = int(re.sub(r"\D", "", m.group(1))) if m else None
    title = " ".join(x for x in [model, " ".join(trim), str(year) if year else ""] if x)
    return {"title": title, "price": price, "link": href, "year": year, "km": km}


def fetch_listings_bama(search):
    """Bama's result list is virtualised (only ~8 cards exist in the page at once), so cards are collected
    after every scroll step instead of once at the end."""
    from playwright.sync_api import sync_playwright

    sel = "article a[href*='/car/detail-']"
    found = {}
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome")
        except Exception:
            browser = p.chromium.launch()
        page = browser.new_context(locale="fa-IR").new_page()
        page.goto(search["url"], wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_selector(sel, timeout=search.get("wait_timeout", 45000))
        except Exception:
            try:
                page.screenshot(path=str(BASE / "debug.png"), full_page=False)
                (BASE / "debug.html").write_text(page.content(), encoding="utf-8")
                print(f"[debug] Bama cards not found. page title: {page.title()!r}, url: {page.url}", file=sys.stderr)
            finally:
                browser.close()
            raise
        for _ in range(search.get("scrolls", 8)):
            cards = page.eval_on_selector_all("article", BAMA_CARDS_JS)
            for c in cards:
                if c and c["href"] not in found:
                    item = parse_bama_card(c["href"], c["text"])
                    if item:
                        found[c["href"]] = item
            page.mouse.wheel(0, 1500)
            page.wait_for_timeout(1500)
        browser.close()
    return list(found.values())


def fetch_listings(search):
    if search.get("source") == "bama":
        return fetch_listings_bama(search)
    from playwright.sync_api import sync_playwright

    sel = search["selectors"]
    items = []
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome")
        except Exception:
            browser = p.chromium.launch()
        ctx = browser.new_context(locale="fa-IR")
        page = ctx.new_page()
        page.goto(search["url"], wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_selector(sel["card"], timeout=search.get("wait_timeout", 45000))
        except Exception:
            # save what the browser actually saw, so a blank page, captcha or changed markup can be told apart
            try:
                page.screenshot(path=str(BASE / "debug.png"), full_page=False)
                (BASE / "debug.html").write_text(page.content(), encoding="utf-8")
                print(f"[debug] selector '{sel['card']}' not found. page title: {page.title()!r}, url: {page.url}\n"
                      f"[debug] saved debug.png and debug.html in {BASE}", file=sys.stderr)
            finally:
                browser.close()
            raise
        for _ in range(search.get("scrolls", 3)):
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(1500)
        for card in page.query_selector_all(sel["card"]):
            t = card.query_selector(sel["title"])
            pr = card.query_selector(sel["price"])
            link = card.evaluate(
                "e => { const a = e.closest('a') || e.querySelector('a'); return a ? a.href : null; }")
            if not (t and link):
                continue
            items.append({
                "title": (t.inner_text() or "").strip(),
                "price": parse_price_toman(pr.inner_text() if pr else ""),
                "link": link,
            })
        browser.close()
    return items


# ---------- diagnose ----------
def diagnose(db_path, limit=3):
    """Open up to `limit` ads whose year/mileage could not be read and save their text and a screenshot in
    diagnose.zip, so the problem can be seen without guessing."""
    import sqlite3
    import zipfile
    from playwright.sync_api import sync_playwright

    db = sqlite3.connect(db_path)
    rows = db.execute("SELECT title, link FROM listings WHERE year IS NULL AND COALESCE(detail_tries, 0) > 0 "
                      "ORDER BY detail_tries DESC LIMIT ?", (limit,)).fetchall()
    db.close()
    if not rows:
        return print("no incomplete ads in the database")
    folder = BASE / "diagnose"
    folder.mkdir(exist_ok=True)
    lines = []
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome")
        except Exception:
            browser = p.chromium.launch()
        page = browser.new_context(locale="fa-IR").new_page()
        for n, (title, link) in enumerate(rows, 1):
            if n > 1:
                time.sleep(random.uniform(8, 15))
            try:
                page.goto(link, wait_until="domcontentloaded", timeout=60000)
                try:
                    page.wait_for_function(
                        f"document.body && document.body.innerText.includes('{analysis.READY_TEXT}')",
                        timeout=analysis.READY_TIMEOUT_MS)
                    ready = "yes"
                except Exception:
                    ready = "NO (label never appeared)"
                page.wait_for_timeout(1500)
                text = page.inner_text("body")
                page.screenshot(path=str(folder / f"ad{n}.png"), full_page=True)
                (folder / f"ad{n}.txt").write_text(f"{title}\n{link}\n\n{text}", encoding="utf-8")
                fields = analysis.extract_fields(text)
                lines.append(f"ad{n}: {title} | label appeared: {ready} | text length: {len(text)} | "
                             f"fields: {sorted(fields)} | page title: {page.title()!r}")
            except Exception as e:
                lines.append(f"ad{n}: {title} | FAILED to load: {e}")
        browser.close()
    (folder / "summary.txt").write_text("\n".join(lines), encoding="utf-8")
    zpath = BASE / "diagnose.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(folder.iterdir()):
            z.write(f, f"diagnose/{f.name}")
    print("\n".join(lines))
    print(f"\nsaved {zpath} - send this file")


# ---------- main ----------
def tidy(db, an):
    """Housekeeping at the start of every real run; a failure here must never stop the price tracking."""
    stamp = datetime.now().isoformat(timespec="seconds")
    try:
        stats = analysis.cleanup_db(db, an, stamp)
        if stats:
            print(f"[cleanup] one-time database tidy-up: {stats}")
    except Exception as e:
        print(f"[cleanup] failed: {e}", file=sys.stderr)
    try:
        n = analysis.exclude_implausible(db, an.get("min_valid_price"))
        if n:
            print(f"[cleanup] {n} ads with a placeholder price kept out of the peer prices")
    except Exception as e:
        print(f"[cleanup] price check failed: {e}", file=sys.stderr)
    try:
        removed = analysis.prune_old(db, stamp, an.get("keep_days"))
        if removed:
            print(f"[cleanup] removed {removed} ads not seen for {an.get('keep_days')} days")
    except Exception as e:
        print(f"[cleanup] prune failed: {e}", file=sys.stderr)
    try:
        admin = os.environ.get("TELEGRAM_ADMIN_ID", "").strip()      # a GitHub secret: the id is not written in the public repo
        reports.process_reports(db, int(admin) if admin.lstrip("-").isdigit() else None,
                                os.environ.get("TELEGRAM_CHAT_ID"), os.environ.get("TELEGRAM_BOT_TOKEN"), now=stamp)
    except Exception as e:
        print(f"[reports] failed: {e}", file=sys.stderr)
    try:
        n = analysis.drop_heavy_paint(db)
        deleted, failed = reports.remove_alerts(db, analysis.is_heavy_paint, os.environ.get("TELEGRAM_CHAT_ID"),
                                                os.environ.get("TELEGRAM_BOT_TOKEN"),
                                                os.environ.get("TELEGRAM_ADMIN_ID", "").strip() or None)
        if n or deleted or failed:
            print(f"[paint] excluded {n} ads, deleted {deleted} channel messages, {len(failed)} left for the admin")
    except Exception as e:
        print(f"[paint] failed: {e}", file=sys.stderr)


def report(db):
    for (name,) in db.execute("SELECT DISTINCT search FROM listings"):
        ps = [r[0] for r in db.execute("SELECT last_price FROM listings WHERE search=?", (name,)) if r[0]]
        if ps:
            print(f"{name}: {len(ps)} listings | min {fmt_toman(min(ps))} | "
                  f"median {fmt_toman(int(statistics.median(ps)))} | max {fmt_toman(max(ps))}")


def main():
    # Windows redirects stdout to the legacy cp1252 codepage when run from Task Scheduler (output to a file),
    # which cannot print Persian. Force UTF-8 so logs and alerts never crash the run.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print parsed listings, store nothing, alert nothing")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--telegram-test", action="store_true", help="send one test message to Telegram and show the result")
    ap.add_argument("--inspect-ad", metavar="URL", help="open ONE ad page and print what the analysis reads from it")
    ap.add_argument("--diagnose", action="store_true",
                    help="open up to 3 ads whose year/mileage could not be read and save text+screenshot in diagnose.zip")
    ap.add_argument("--dump-ad", metavar="URL", help="open ONE ad page and save its text to ad_text.txt (for debugging)")
    ap.add_argument("--config", default=str(BASE / "config.json"))
    args = ap.parse_args()

    if args.telegram_test:
        ok = send_text("✅ test message from car-monitor")
        return print("Telegram test:", "SENT" if ok else "FAILED (see messages above)")

    if args.dump_ad:
        d = analysis.fetch_details([args.dump_ad]).get(args.dump_ad)
        if not d:
            return print("could not load the ad page")
        (BASE / "ad_text.txt").write_text(d["text"], encoding="utf-8")
        print(f"saved {len(d['text'])} characters to {BASE / 'ad_text.txt'}")
        return

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    an = {**analysis.DEFAULTS, **cfg.get("analysis", {})}
    db_path = BASE / cfg.get("db_file", "cars.db")
    if args.report:
        return report(open_db(db_path))
    if args.diagnose:
        return diagnose(db_path)
    if args.inspect_ad:
        sel = next((s.get("description_selector", "") for s in cfg["searches"]), "")
        d = analysis.fetch_details([args.inspect_ad], sel).get(args.inspect_ad)
        if not d:
            return print("could not load the ad page")
        rec = analysis.parse_detail("", d)
        for k in ("model_key", "year", "km", "color", "engine", "body", "chassis", "flags", "fields_found"):
            print(f"{k:13}: {rec[k]}")
        print("description  :", rec["description"][:500] or "(none found)")
        return
    # --dry-run must not touch the filesystem, so the database is opened only for real runs
    db = None if args.dry_run else open_db(db_path)
    if db is not None:
        tidy(db, an)

    notify = make_notifier()
    picks = []
    for i, s in enumerate(x for x in cfg["searches"] if x.get("enabled", True)):
        if i:
            time.sleep(random.uniform(5, 15))  # be polite: space out requests
        try:
            items = fetch_listings(s)
        except Exception as e:
            print(f"[{s['name']}] fetch failed: {e}", file=sys.stderr)
            continue
        with_price = [x for x in items if x["price"] is not None]
        print(f"[{s['name']}] {len(items)} cards, {len(with_price)} with a price")
        if args.dry_run:
            for x in items[:15]:
                print(f"  {fmt_toman(x['price']) if x['price'] else 'no price':>22} | {x['title'][:50]} | {x['link']}")
            continue
        stamp = datetime.now().isoformat(timespec="seconds")
        res = process(s, items, db, notify, now=stamp, an=an)
        print(f"[{s['name']}] new={res['new']} drops={res['drops']}" + (" (first run: seeded, no alerts)" if res["first_run"] else ""))
        if an["enabled"]:
            try:
                analysis.run(db, s, stamp, an, send_text, picks=picks)
            except Exception as e:  # analysis problems must never break price tracking
                print(f"[{s['name']}] analysis failed: {e}", file=sys.stderr)
        flush_sent(db)

    whatsapp.post_one(db, picks)  # at most one ad per run; does nothing without WHAPI_TOKEN


if __name__ == "__main__":
    main()
