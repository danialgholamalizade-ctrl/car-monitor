"""Free WhatsApp channel (showcase): at most ONE ad per run, only 7-10% below comparable ads.
Uses Whapi.cloud. Needs WHAPI_TOKEN and WHATSAPP_CHANNEL_ID; without them nothing happens.
Any failure here is only printed: it never affects Telegram or price tracking."""
import os
import sys
from datetime import datetime, timedelta

import requests

import analysis as A

MIN_PCT, MAX_PCT = 7, 10
MIN_GAP = timedelta(minutes=25)  # manual runs must not add extra posts
FOOTER = ("📡 پیشنهادهای کامل‌تر، با تخفیف‌های بیشتر، در کانال تلگرام رادارو\n"
          "۷ روز رایگان: https://t.me/RadaroJoinBot")


def choose(picks):
    """The biggest discount inside the range (as shown to the reader); family-wide comparisons are left out."""
    ok = [(r, a) for r, a in picks if MIN_PCT <= round(a["discount"] * 100) <= MAX_PCT and not a.get("coarse")]
    return max(ok, key=lambda p: p[1]["discount"]) if ok else None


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
    L += ["", f"🔗 {rec['link']}", "", FOOTER]
    return "\n".join(L)


def post_one(db, picks, now=None):
    token, channel = os.environ.get("WHAPI_TOKEN", "").strip(), os.environ.get("WHATSAPP_CHANNEL_ID", "").strip()
    if not token or not channel:
        return False
    try:
        best = choose(picks)
        if not best:
            print("whatsapp: no ad in the 7-10% range in this run")
            return False
        now = now or datetime.utcnow()
        db.execute("CREATE TABLE IF NOT EXISTS wa_sent(listing_id TEXT PRIMARY KEY, sent_at TEXT)")
        last = db.execute("SELECT MAX(sent_at) FROM wa_sent").fetchone()[0]
        if last and now - datetime.fromisoformat(last) < MIN_GAP:
            return False
        r = requests.post("https://gate.whapi.cloud/messages/text",
                          headers={"authorization": f"Bearer {token}", "accept": "application/json"},
                          json={"to": channel, "body": format_post(*best)}, timeout=30)
        if not r.ok:
            print(f"whatsapp: send failed (HTTP {r.status_code}): {r.text[:200]}", file=sys.stderr)
            return False
        db.execute("INSERT OR REPLACE INTO wa_sent VALUES(?,?)", (best[0]["id"], now.isoformat(timespec="seconds")))
        db.commit()
        print("whatsapp: one ad posted")
        return True
    except Exception as e:
        print(f"whatsapp: failed: {type(e).__name__}", file=sys.stderr)
        return False
