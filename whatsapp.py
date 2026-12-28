"""Free WhatsApp showcase: ads from 2 billion toman, 8-10% below comparable ads (no Pride), sent 2 hours
after Telegram, 09:00-21:00 Tehran time. Uses Whapi.cloud; needs WHAPI_TOKEN and WHATSAPP_CHANNEL_ID.
Any failure here is only printed: it never affects Telegram or price tracking."""
import os
import sys
from datetime import datetime, timedelta

import requests

import analysis as A

MIN_PCT, MAX_PCT = 8, 10
MIN_PRICE = 2_000_000_000        # toman
DELAY = timedelta(hours=2)        # paying subscribers see every ad first
EXPIRE = timedelta(hours=16)      # older queued ads are dropped (evening finds can go out next morning)
MIN_GAP = timedelta(minutes=25)   # one post per run
OPEN_HOUR, CLOSE_HOUR = 9, 21     # Tehran time
TEHRAN = timedelta(hours=3, minutes=30)
TIPS = [  # one per post, in turn
    "⭐ مشترک‌های ویژهٔ تلگرام، آگهی‌های بالای ۱۰٪ تخفیف را هم می‌بینند.",
    "⭐ مشترک‌های ویژهٔ تلگرام، آگهی‌ها را حداقل ۲ ساعت زودتر می‌بینند.",
    "⭐ رادارو در تلگرام ۲۴ ساعت شبانه‌روز فعال است.",
    "⭐ دیوار و باما هر نیم ساعت بررسی می‌شوند.",
    "⭐ مشترک‌های ویژهٔ تلگرام، همهٔ آگهی‌های مناسبِ زیر قیمت را می‌بینند.",
]
LINK_LINE = "۷ روز اول رایگان است؛ ربات تلگرامی رادارو را امتحان کنید (لینک در توضیحات گروه)."


def eligible(rec, a):
    """Price and discount (as shown to the reader) inside the range; no Pride, no family-wide comparisons."""
    return (rec["price"] >= MIN_PRICE and "پراید" not in rec["title"]
            and MIN_PCT <= round(a["discount"] * 100) <= MAX_PCT and not a.get("coarse"))


def format_post(rec, a):
    L = [f"🟢 *{A.fa(round(a['discount'] * 100))}٪ ارزان‌تر از همرده‌ها*", "",
         f"🚗 *{rec['title']}*", f"💰 {A.fmt_short(rec['price'])} تومان",
         f"میانه‌ی همرده‌ها: {A.fmt_short(a['median'])} تومان"]
    if rec.get("year"):
        L.append(f"سال: {A.fa(rec['year'])}")
    if rec.get("km") is not None:
        L.append(f"کارکرد: {A.fmt_km(rec['km'])} کیلومتر")
    if rec.get("body"):
        L.append(f"بدنه: {rec['body']}")
    if rec.get("flags"):
        L.append(f"⚠️ ریسک: {rec['flags']}")
    L += ["", f"🔗 {rec['link']}"]
    return "\n".join(L)


def footer(n):
    return "\n".join([TIPS[n % len(TIPS)], "", LINK_LINE])


def still_valid(db, listing_id, price):
    """Not reported/excluded or removed since it was queued, and the price is unchanged."""
    row = db.execute("SELECT COALESCE(excluded,0), last_price FROM listings WHERE id=?", (listing_id,)).fetchone()
    return bool(row) and not row[0] and row[1] in (None, price)


def post_one(db, picks, now=None):
    token, channel = os.environ.get("WHAPI_TOKEN", "").strip(), os.environ.get("WHATSAPP_CHANNEL_ID", "").strip()
    if not token or not channel:
        return False
    try:
        now = now or datetime.utcnow()
        db.execute("CREATE TABLE IF NOT EXISTS wa_sent(listing_id TEXT PRIMARY KEY, sent_at TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS wa_queue(listing_id TEXT PRIMARY KEY, queued_at TEXT, "
                   "price INTEGER, discount REAL, body TEXT)")
        for rec, a in picks:
            if eligible(rec, a):
                db.execute("INSERT OR IGNORE INTO wa_queue VALUES(?,?,?,?,?)",
                           (rec["id"], now.isoformat(timespec="seconds"), rec["price"], a["discount"],
                            format_post(rec, a)))
        db.execute("DELETE FROM wa_queue WHERE queued_at<?", ((now - EXPIRE).isoformat(timespec="seconds"),))
        db.commit()

        local = now + TEHRAN
        if not OPEN_HOUR <= local.hour < CLOSE_HOUR:
            print("whatsapp: outside sending hours")
            return False
        last = db.execute("SELECT MAX(sent_at) FROM wa_sent").fetchone()[0]
        if last and now - datetime.fromisoformat(last) < MIN_GAP:
            print("whatsapp: waiting between posts")
            return False

        ripe = db.execute("SELECT listing_id, price, body FROM wa_queue WHERE queued_at<=? ORDER BY discount DESC",
                          ((now - DELAY).isoformat(timespec="seconds"),)).fetchall()
        for listing_id, price, body in ripe:
            if not still_valid(db, listing_id, price):
                db.execute("DELETE FROM wa_queue WHERE listing_id=?", (listing_id,))
                db.commit()
                continue
            n = db.execute("SELECT COUNT(*) FROM wa_sent").fetchone()[0]
            r = requests.post("https://gate.whapi.cloud/messages/text",
                              headers={"authorization": f"Bearer {token}", "accept": "application/json"},
                              json={"to": channel, "body": body + "\n\n" + footer(n)}, timeout=30)
            if not r.ok:
                print(f"whatsapp: send failed (HTTP {r.status_code}): {r.text[:200]}", file=sys.stderr)
                return False
            db.execute("INSERT OR REPLACE INTO wa_sent VALUES(?,?)", (listing_id, now.isoformat(timespec="seconds")))
            db.execute("DELETE FROM wa_queue WHERE listing_id=?", (listing_id,))
            db.commit()
            print("whatsapp: one ad posted")
            return True
        print(f"whatsapp: nothing ready ({db.execute('SELECT COUNT(*) FROM wa_queue').fetchone()[0]} queued)")
        return False
    except Exception as e:
        print(f"whatsapp: failed: {type(e).__name__}", file=sys.stderr)
        return False
