"""Admin feedback loop for bad alerts.

The admin forwards an alert from the channel to the alert bot (private chat). On the next run the monitor
  1) finds the ad behind the alert (the last link of the message),
  2) marks it as reported: it is never alerted again and never used as a peer price (listings.excluded=1, alerted=4),
  3) deletes the alert from the channel (the bot posted it, so it may delete it within 48 hours),
  4) stores the report (text of the alert + the reason) in the `reports` table for later review.
A plain text message from the admin after a forward (or a reply to the forwarded message) is saved as the reason."""
import hashlib
import re
import sys
import time
from datetime import datetime


def ensure(db):
    db.execute("CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, listing_id TEXT, link TEXT, "
               "title TEXT, price INTEGER, alert_text TEXT, reason TEXT, channel_message_id INTEGER, "
               "reported_at TEXT, deleted INTEGER DEFAULT 0)")
    db.execute("CREATE TABLE IF NOT EXISTS sent_alerts(listing_id TEXT PRIMARY KEY, message_id INTEGER, sent_at TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    db.commit()


def listing_id(link):
    return hashlib.sha1(link.split("?")[0].encode()).hexdigest()[:16]


_URL = re.compile(r"https?://[^\s<>\"']*(?:divar\.ir|bama\.ir)[^\s<>\"']*")


def link_in_text(text):
    """The last Divar/Bama link written in a plain text (what the admin pastes into the bot)."""
    urls = _URL.findall(text or "")
    return urls[-1] if urls else None


def record_sent(db, sent, now=None):
    """Remember which channel message belongs to which ad: [(ad link, telegram message id), ...]. Lets the admin report
    an alert by pasting the ad link (the channel forbids forwarding)."""
    ensure(db)
    now = now or datetime.now().isoformat(timespec="seconds")
    for link, mid in sent:
        if link and mid:
            db.execute("INSERT OR REPLACE INTO sent_alerts(listing_id, message_id, sent_at) VALUES(?,?,?)",
                       (listing_id(link), int(mid), now))
    db.commit()


def remove_alerts(db, is_unwanted, channel_id, token, admin_id=None, api=None):
    """Delete channel messages of ads that are now unwanted. is_unwanted(body, description, title) -> bool.
    Messages Telegram refuses to delete are listed to the admin once, to be removed by hand."""
    if not (channel_id and token):
        return 0, []
    ensure(db)
    if api is None:
        import requests

        def api(method, payload):
            r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=30)
            data = r.json()
            if not data.get("ok"):
                raise RuntimeError(data.get("description", f"HTTP {r.status_code}"))
            return data["result"]
    rows = db.execute("SELECT s.listing_id, s.message_id, l.link, l.body, l.description, l.title "
                      "FROM sent_alerts s JOIN listings l ON l.id=s.listing_id").fetchall()
    deleted, failed = 0, []
    for lid, mid, link, body, desc, title in rows:
        if not is_unwanted(body, desc, title):
            continue
        try:
            api("deleteMessage", {"chat_id": channel_id, "message_id": mid})
            deleted += 1
        except Exception as e:
            print(f"[paint] could not delete channel message {mid}: {e}", file=sys.stderr)
            failed.append(link)
        db.execute("DELETE FROM sent_alerts WHERE listing_id=?", (lid,))  # try each message only once
        db.commit()
        time.sleep(0.5)
    if failed and admin_id:
        for i in range(0, len(failed), 20):
            try:
                api("sendMessage", {"chat_id": admin_id, "disable_web_page_preview": True,
                                    "text": "این آگهی‌های پررنگ رو دستی از کانال پاک کن:\n\n" + "\n".join(failed[i:i + 20])})
            except Exception as e:
                print(f"[paint] could not tell the admin: {e}", file=sys.stderr)
    return deleted, failed


def ad_link_of(msg):
    """The ad link of an alert: the LAST link to Divar/Bama in the message (the 'open the ad' line is the last one)."""
    ents = (msg.get("entities") or []) + (msg.get("caption_entities") or [])
    urls = [e["url"] for e in ents if e.get("type") == "text_link" and e.get("url")]
    text = msg.get("text") or msg.get("caption") or ""
    for e in ents:
        if e.get("type") == "url":
            urls.append(text[e["offset"]:e["offset"] + e["length"]])
    urls = [u for u in urls if "divar.ir" in u or "bama.ir" in u]
    return urls[-1] if urls else None


def _forward_info(m):
    """(chat dict, channel message id) when the message is a forward from a channel, else (None, None)."""
    fo = m.get("forward_origin") or {}
    if fo.get("type") == "channel":
        return fo.get("chat") or {}, fo.get("message_id")
    if m.get("forward_from_chat") and m.get("forward_from_message_id"):
        return m["forward_from_chat"], m["forward_from_message_id"]
    return None, None


def process_reports(db, admin_id, channel_id, token, api=None, now=None):
    """Read what the admin sent to the bot since the last run. Returns the number of ads reported."""
    if not (admin_id and token):
        return 0
    ensure(db)
    if api is None:
        import requests

        def api(method, payload):
            r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=30)
            data = r.json()
            if not data.get("ok"):
                raise RuntimeError(data.get("description", f"HTTP {r.status_code}"))
            return data["result"]
    now = now or datetime.now().isoformat(timespec="seconds")
    row = db.execute("SELECT value FROM meta WHERE key='tg_offset'").fetchone()
    offset = int(row[0]) if row else 0
    try:
        updates = api("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["message"]})
    except Exception as e:
        print(f"[reports] getUpdates failed: {e}", file=sys.stderr)
        return 0

    def say(text):
        try:
            api("sendMessage", {"chat_id": admin_id, "text": text})
        except Exception as e:
            print(f"[reports] reply failed: {e}", file=sys.stderr)

    count = 0
    for u in updates:
        offset = u["update_id"] + 1
        m = u.get("message")
        if m and (m.get("from") or {}).get("id") == admin_id and (m.get("chat") or {}).get("type") == "private":
            try:
                count += _handle(db, m, channel_id, api, say, now)
            except Exception as e:
                print(f"[reports] could not handle a message: {e}", file=sys.stderr)
        db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('tg_offset',?)", (str(offset),))
        db.commit()
    if count:
        print(f"[reports] {count} ad(s) reported by the admin")
    return count


def _handle(db, m, channel_id, api, say, now):
    text = (m.get("text") or "").strip()
    ch, ch_msg = _forward_info(m)
    if ch_msg:
        if str(ch.get("id")) != str(channel_id):
            say("این پیام از کانال رادارو نیست؛ نادیده گرفته شد.")
            return 0
        if db.execute("SELECT 1 FROM reports WHERE channel_message_id=?", (ch_msg,)).fetchone():
            say("این پیام قبلاً گزارش شده بود.")
            return 0
        link = ad_link_of(m)
        lid = listing_id(link) if link else None
        ad = db.execute("SELECT id, title, last_price FROM listings WHERE id=?", (lid,)).fetchone() if lid else None
        if ad:
            db.execute("UPDATE listings SET excluded=1, alerted=4 WHERE id=?", (ad[0],))
        deleted = 0
        try:
            api("deleteMessage", {"chat_id": channel_id, "message_id": ch_msg})
            deleted = 1
        except Exception as e:
            print(f"[reports] could not delete channel message {ch_msg}: {e}", file=sys.stderr)
        db.execute("INSERT INTO reports(listing_id, link, title, price, alert_text, reason, channel_message_id, "
                   "reported_at, deleted) VALUES(?,?,?,?,?,?,?,?,?)",
                   (ad[0] if ad else None, link, ad[1] if ad else None, ad[2] if ad else None,
                    (m.get("text") or m.get("caption") or "")[:3500], None, ch_msg, now, deleted))
        db.commit()
        parts = ["✅ گزارش ثبت شد."]
        parts.append("آگهی از مقایسه‌ها کنار رفت." if ad else "⚠️ آگهی توی دیتابیس پیدا نشد (فقط پیام ثبت شد).")
        parts.append("پیام از کانال حذف شد." if deleted else
                     "⚠️ پیام از کانال حذف نشد (ربات باید ادمین کانال با دسترسی Delete messages باشه و پیام کمتر از ۴۸ ساعت قدمت داشته باشه).")
        parts.append("اگه می‌خوای دلیلش رو بنویسی، همین‌جا یه پیام متنی بفرست.")
        say("\n".join(parts))
        return 1
    link = (ad_link_of(m) or link_in_text(text)) if text else None
    if link and not text.startswith("/"):
        return _report_by_link(db, m, text, link, channel_id, api, say, now)
    if text and not text.startswith("/"):
        target = None
        rt = m.get("reply_to_message") or {}
        _, rmsg = _forward_info(rt) if rt else (None, None)
        if rmsg:
            target = db.execute("SELECT id FROM reports WHERE channel_message_id=?", (rmsg,)).fetchone()
        if not target:
            target = db.execute("SELECT id FROM reports WHERE reason IS NULL ORDER BY id DESC LIMIT 1").fetchone()
        if target:
            db.execute("UPDATE reports SET reason=? WHERE id=?", (text[:1000], target[0]))
            db.commit()
            say("📝 دلیل ثبت شد.")
        return 0
    if text.startswith(("/start", "/help")):
        say("لینک آگهیِ بد رو (از داخل اعلان باز کن و آدرسش رو کپی کن) برام بفرست؛ می‌تونی تو همون پیام بعد از لینک دلیلش رو هم بنویسی. حذف می‌شه و از مقایسه‌ها کنار می‌ره.")
    return 0


def _report_by_link(db, m, text, link, channel_id, api, say, now):
    """Report an ad by its link: exclude it, delete its channel alert (when we know the message id), save the reason."""
    lid = listing_id(link)
    if db.execute("SELECT 1 FROM reports WHERE listing_id=?", (lid,)).fetchone():
        say("این آگهی قبلاً گزارش شده بود.")
        return 0
    ad = db.execute("SELECT id, title, last_price FROM listings WHERE id=?", (lid,)).fetchone()
    sent = db.execute("SELECT message_id FROM sent_alerts WHERE listing_id=?", (lid,)).fetchone()
    ch_msg = sent[0] if sent else None
    if ad:
        db.execute("UPDATE listings SET excluded=1, alerted=4 WHERE id=?", (ad[0],))
    deleted = 0
    if ch_msg:
        try:
            api("deleteMessage", {"chat_id": channel_id, "message_id": ch_msg})
            deleted = 1
        except Exception as e:
            print(f"[reports] could not delete channel message {ch_msg}: {e}", file=sys.stderr)
    reason = _URL.sub("", text).strip(" \n:-–—،") or None
    db.execute("INSERT INTO reports(listing_id, link, title, price, alert_text, reason, channel_message_id, "
               "reported_at, deleted) VALUES(?,?,?,?,?,?,?,?,?)",
               (lid, link, ad[1] if ad else None, ad[2] if ad else None, None,
                reason[:1000] if reason else None, ch_msg, now, deleted))
    db.commit()
    parts = ["✅ گزارش ثبت شد."]
    parts.append("آگهی از مقایسه‌ها کنار رفت." if ad else "⚠️ آگهی توی دیتابیس پیدا نشد (فقط گزارش ثبت شد).")
    if deleted:
        parts.append("پیام از کانال حذف شد.")
    elif not ch_msg:
        parts.append("⚠️ شماره‌ی پیام این اعلان ذخیره نشده (اعلان‌های قبل از این نسخه)؛ پیام رو خودت از کانال پاک کن.")
    else:
        parts.append("⚠️ پیام از کانال حذف نشد (ربات باید دسترسی Delete messages داشته باشه و پیام کمتر از ۴۸ ساعت قدمت داشته باشه).")
    if not reason:
        parts.append("اگه می‌خوای دلیلش رو بنویسی، همین‌جا یه پیام متنی بفرست.")
    say("\n".join(parts))
    return 1
