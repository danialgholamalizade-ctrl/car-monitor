"""
Peer-price analysis for car listings.

For each listing seen in the latest scan this module
  1. opens the ad page and reads its fields (model, year, mileage, color, engine/body status, description),
  2. compares the price with listings of the same model, similar year and similar mileage in the database,
  3. sends a message (link + numbers + description + risk notes) when the price is clearly below its peers.

Nothing here depends on CSS selectors except an optional description selector: fields are read from the
visible text of the page by their Persian labels, so it tolerates layout changes better. The labels are
configurable in LABELS below.
"""
import random
import html
import re
import statistics
import sys
import time
from datetime import datetime, timedelta

DEFAULTS = {
    "enabled": True,
    "max_details_per_run": 30,      # ad pages opened per search per run (30 = every ad on the results page)
    "detail_delay": [8, 20],        # random pause in seconds between ad pages
    "min_peers": 5,                 # comparable ads needed before a comparison is trusted
    "year_tolerance": 1,            # peers may differ by this many years
    "km_tolerance_pct": 40,         # ...and by this percent of mileage (but at least km_tolerance_min)
    "km_tolerance_min": 30000,
    "alert_discount_pct": 5,        # fallback threshold when discount_tiers is empty
    "discount_tiers": [],           # [[price below (toman), percent below peer median needed], ...]; None = no upper limit (config.json sets them)
    "peer_max_age_days": 10,        # compare only with ads seen in the last N days (inflation); 0 = use all
    "use_coarse": False,            # True = when an exact model has too few peers, compare with the model family (less reliable)
    "coarse_min_peers": 8,          # ...but demand more peers, because trims/versions differ in price
    "coarse_discount_pct": 10,      # ...and a bigger discount before alerting
    "body_adjust": True,            # compare with peers of the same body condition; see evaluate()
    "body_factor_min_samples": 5,   # ads of a body class needed to learn its price effect for one model
    "max_discount_pct": 25,         # (config.json: 17) a discount this big is almost always a hidden problem: no alert, and the ad is kept OUT of the peer prices
    "min_valid_price": 0,           # toman: "prices" below this are placeholders (e.g. 10 000), never used as peers
    "skip_holding": True,           # pre-sale / holding / delivery-later ads are not real used-car offers
    "desc_priority": True,          # the seller's description overrides the spec form when they disagree
    "skip_damaged": True,           # crashed/hit/scrap/replaced-cabin cars are cheap for a reason: never alert on them or use them as peers
    "show_peers": 3,                # (config.json: 5) nearest comparable ads listed under each alert
    "split_fuel": False,            # True = dual-fuel (CNG) cars are compared only with CNG cars, the rest only with the rest
    "keep_days": 0,                 # (config.json: 60) ads not seen for this many days are deleted from the database (0 = keep everything)
}

DAMAGE_WORDS = ("تصادف", "ضربه", "اوراق", "اتاق تعویض", "قطعه تعویض", "فقط معاوضه", "سقف رنگ", "آسیب شاسی")


def is_damaged(body, chassis, flags):
    """True when the structured body/chassis fields or the detected flags say the car was crashed or hit."""
    t = norm(" ".join(x or "" for x in (body, chassis, flags)))
    return any(w in t for w in DAMAGE_WORDS)


# ---------- heavily repainted cars: never alerted, never used as peers ----------
PAINT_FLOOR = (("رنگ شدگی در 1", 0.95), ("رنگ شدگی در 2", 0.91))  # least discount a painted car gets
HEAVY_PANELS = 3   # this many painted areas (or more) is too much; 1 or 2 are fine
_HEAVY_BODY = re.compile(r"دور ?رنگ|دورنگ|تمام ?رنگ|کامل ?رنگ|رنگ ?کامل|فول ?رنگ")
_PAINT_AREAS = re.compile(r"رنگ ?شدگی در (\d+) ناحیه")


def is_heavy_paint(body, description=None, title=None):
    """Two-tone / fully repainted, or paint in HEAVY_PANELS or more areas. 'چند لکه رنگ' is NOT counted."""
    t = norm(body)
    m = _PAINT_AREAS.search(t)
    if _HEAVY_BODY.search(t) or (m and int(m.group(1)) >= HEAVY_PANELS):
        return True
    # in free text, count it only when the phrase is about the car, not one panel ('گلگیر دوررنگ' is one area)
    for cl in _CLAUSE_SPLIT.split(norm(description or "")):
        cl = re.sub(r"رنگ ?کاملا|داش ?بو?رد\S* ?دو ?ر?نگ", " ", cl)  # 'رنگ کاملا فابریک', two-tone dashboard
        if _stated(_HEAVY_BODY, cl) and not (_NEG_CLAUSE.search(cl) or re.search(_PANEL, cl) or "قیمت" in cl):
            return True
    return False


def drop_heavy_paint(db):
    """Mark heavily repainted ads excluded (rows stay, so the same ad is not collected and alerted again)."""
    n = 0
    for lid, body, desc, title in db.execute(
            "SELECT id, body, description, title FROM listings WHERE COALESCE(excluded,0)=0").fetchall():
        if is_heavy_paint(body, desc, title):
            db.execute("UPDATE listings SET excluded=1, alerted=CASE WHEN alerted=0 THEN 2 ELSE alerted END "
                       "WHERE id=?", (lid,))
            n += 1
    db.commit()
    return n


NEW_COLUMNS = {
    "model_key": "TEXT", "year": "INTEGER", "km": "INTEGER", "color": "TEXT", "engine": "TEXT",
    "body": "TEXT", "chassis": "TEXT", "flags": "TEXT", "description": "TEXT",
    "details_at": "TEXT", "alerted": "INTEGER DEFAULT 0", "detail_tries": "INTEGER DEFAULT 0",
    "excluded": "INTEGER DEFAULT 0",   # 1 = suspicious / reported ad: never used as a peer price
    "fuel": "TEXT",                    # 'cng' | 'petrol' | 'unknown' (read from the title and the description)
}
MAX_DETAIL_TRIES = 3          # an ad page that stays incomplete is retried this many times, then given up
READY_TEXT = "کارکرد"         # label that must be on the page before it is read
READY_TIMEOUT_MS = 15000

# label on the ad page -> key. A label is matched when a line equals it (value on the next line)
# or starts with "label:" (value after the colon).
LABELS = {
    "brand": ["برند و مدل", "برند و تیپ", "برند"],
    "year": ["مدل (سال تولید)", "سال تولید"],
    "km": ["کارکرد"],
    "color": ["رنگ", "رنگ بدنه"],
    "engine": ["وضعیت موتور", "موتور"],
    "body": ["وضعیت بدنه", "بدنه"],
    "chassis": ["وضعیت شاسی ها", "وضعیت شاسی"],
}

# Words that often explain a low price. Matched on normalized text; negations ("بدون تصادف") are skipped.
FLAG_WORDS = [
    "تصادف", "دوررنگ", "دور رنگ", "تمام رنگ", "رنگ شده", "رنگ شدگی", "صافکاری", "خسارت",
    "آسیب دیده", "اوراقی", "وکالتی", "بدون سند", "سند مشکل", "تعمیر موتور", "موتور تعمیر",
    "موتور عوض", "گیربکس تعمیر", "شاسی خورده",
]
def is_clean_value(v):
    """Body/chassis value that is not a risk. Matched from the START of the value, so that
    'صافکاری بدون رنگ' (repaired) is NOT mistaken for 'بدون رنگ' (original paint)."""
    t = norm(v or "")
    return t.startswith(("سالم", "بی خط", "بدون خط", "صفر")) or t == "بدون رنگ"


# Typical price of a car with this body condition relative to a clean one (measured on ~1,500 Divar ads, Dec 2026;
# the last two rows rest on very few ads). First matching prefix wins; matched on normalized text.
BODY_FACTORS = [
    ("خط و خش جز", 1.00),          # minor scratches: no measurable price effect
    ("یک لکه رنگ", 0.97), ("دو لکه رنگ", 0.97), ("چند لکه رنگ", 0.95),
    ("رنگ شدگی در 1", 0.95), ("رنگ شدگی در 2", 0.91), ("رنگ شدگی در 3", 0.90),
    ("صافکاری", 0.93),
    ("دور رنگ", 0.85), ("دوررنگ", 0.85), ("تمام رنگ", 0.85),
]
DEFAULT_BODY_FACTOR = 0.93        # any other non-clean value


def body_factor(body):
    """1.0 for clean/unknown bodies, below 1.0 for bodies that are normally cheaper."""
    if not body or is_clean_value(body):
        return 1.0
    t = norm(body)
    for prefix, f in BODY_FACTORS:
        if t.startswith(prefix):
            return f
    return DEFAULT_BODY_FACTOR


def body_group(body):
    """Body condition class used to find like-for-like peers: 'clean' (also unknown and minor scratches), or the
    condition itself ('رنگ شدگی در 2 ناحیه', 'صافکاری', 'دوررنگ', ...)."""
    if not body or is_clean_value(body):
        return "clean"
    t = norm(body)
    if t.startswith("خط و خش جز"):
        return "clean"
    if t.startswith("صافکاری"):
        return "صافکاری"
    if t in ("دور رنگ", "دوررنگ"):
        return "دوررنگ"
    if "لکه رنگ" in t:
        return "لکه رنگ"
    return t


NEGATORS_BEFORE = ("بدون", "بی ", "عدم", "هیچ")
NEGATORS_AFTER = ("ندارد", "نداره", "نشده", "نخورده", "نکرده", "نیست", "ندیده")
_NOISE = re.compile(r"مدل|فروش|فوری|معاوضه|اتوماتیک|دنده|فول|سالم|تمیز|صفر|کارکرد|رنگ|بیمه")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "0123456789" * 2)


# ---------- text helpers ----------
def norm(text):
    """Latin digits, Persian letters, ZWNJ -> space, collapsed spaces (newlines kept)."""
    t = (text or "").translate(_DIGITS).replace("‌", " ").replace("ي", "ی").replace("ك", "ک").replace("ـ", "")   # also strips the kashida: 'تعویـض' 
    return "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in t.splitlines())


_FA = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(x):
    """Persian digits for display."""
    return str(x).translate(_FA)


def fmt_short(v):
    """2390000000 -> '۲٫۳۹ میلیارد', 450000000 -> '۴۵۰ میلیون'."""
    if v >= 1_000_000_000:
        n = f"{v / 1e9:.2f}".rstrip("0").rstrip(".").replace(".", "٫")
        return fa(n) + " میلیارد"
    return fa(f"{round(v / 1e6):,}".replace(",", "٬")) + " میلیون"


def fmt_km(n):
    return fa(f"{int(n):,}".replace(",", "٬"))


def esc(x):
    return html.escape(str(x), quote=False)


def fmt_toman(v):
    if v >= 1_000_000_000:
        b, rest = divmod(int(v), 1_000_000_000)
        return f"{b} میلیارد" + (f" و {rest // 1_000_000} میلیون" if rest >= 1_000_000 else "") + " تومان"
    return f"{int(v) // 1_000_000:,} میلیون تومان"


def extract_fields(text):
    """Read labelled fields from page text. Handles three layouts:
       "label: value" on one line, "label" then "value" on the next line, and a run of
       several labels in a row followed by their values in the same order (Divar's top block)."""
    lines = [ln for ln in norm(text).splitlines() if ln]
    labmap = {norm(lab): key for key, labs in LABELS.items() for lab in labs}
    is_label = [labmap.get(ln) for ln in lines]
    out = {}
    for i, ln in enumerate(lines):
        key = is_label[i]
        if key:
            if key in out:
                continue
            s = i
            while s > 0 and is_label[s - 1]:
                s -= 1
            e = i
            while e + 1 < len(lines) and is_label[e + 1]:
                e += 1
            idx = e + 1 + (i - s)  # a single label gives i + 1
            if idx < len(lines):
                out[key] = lines[idx]
            continue
        for lab, k in labmap.items():
            if k not in out and ln.startswith(lab) and ln[len(lab):len(lab) + 1] in (":", "："):
                val = ln[len(lab) + 1:].strip()
                if val:
                    out[k] = val
                break
    return out


def parse_year(val):
    """Solar Hijri year. Imported cars show only a Gregorian year (e.g. 2015); that is converted
    (minus 621, accurate to within a year, which the peer tolerance absorbs)."""
    t = norm(val)
    m = re.search(r"(?<!\d)(13\d{2}|14\d{2})(?!\d)", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)", t)
    return int(m.group(1)) - 621 if m else None


def parse_km(val):
    if not val:
        return None
    t = norm(val)
    if "صفر" in t:
        return 0
    t = re.sub(r"(?<=\d)[٬٫,،.](?=\d{3}(?!\d))", "", t).replace("٫", ".")
    m = re.search(r"\d+(?:\.\d+)?", t)
    if not m:
        return None
    n = float(m.group(0))
    return int(n * 1000) if "هزار" in t else int(n)


def find_flags(text):
    t = norm(text)
    found = []
    for w in FLAG_WORDS:
        for m in re.finditer(re.escape(w), t):
            before, after = t[max(0, m.start() - 12):m.start()], t[m.end():m.end() + 14]
            if any(n in before for n in NEGATORS_BEFORE) or any(n in after for n in NEGATORS_AFTER):
                continue
            found.append(w)
            break
    return found



# ---------- reading the seller's description ----------
HOLDING_RE = re.compile(r"هلدینگ|پیش ?فروش|نوبت تحویل|مدت تحویل|تحویل (?:ظرف|بعد از|پس از)\s*\S*\s*(?:روز|هفته|ماه)"
                        r"|تحویل\s*\d+\s*(?:روز|هفته|ماه)|تحویل در (?:آینده|ماه)")
# 'حواله' / 'ثبت نام' only count in the title or the first words of the text: "I'm selling because of my حواله" is a normal used car
HOLDING_HEAD_RE = re.compile(r"حواله|ثبت ?نام|هلدینگ|پیش ?فروش")
PANELS = ("درب", "کاپوت", "گلگیر", "کلگیر", "سقف", "صندوق", "سپر", "ستون", "رکاب")
_CLAUSE_SPLIT = re.compile(r"[\n.،؛;!؟?|•\-–—]+|\s{2,}")
_REST = re.compile(r"\s(?=(?:ما ?با ?قی|ما ?بقی|باقی|بقیه)(?!\S))")
_NEG_CLAUSE = re.compile(r"بدون|\bنه\b|بی ?(?:رنگ|صافکاری)|ندار[دهن]|نداشته|نشده|نخورده|نکرده|نیست|فابریک|اصل|کارخانه")
_PAINT_ALL = re.compile(r"دور ?رنگ|تمام ?رنگ|کامل ?رنگ|رنگ ?کامل|فول ?رنگ")
_PAINT_POS = re.compile(r"(?<!کم)رنگ ?(?:شده|شدگی|دار|خورده)|(?:\d+|دو|سه|چهار|پنج|شش)\s*تی?[کی]ه\s*رنگ|لکه ?رنگ|پلیسه|رنگ ?(?:\S+\s+){0,3}(?:تعویض|عوض)")
_PANEL = "(?:" + "|".join(PANELS) + ")"
_PANEL_NEAR_PAINT = re.compile(_PANEL + r"\S*(?:\s+\S+){0,4}?\s+(?<!کم)رنگ(?!\s*(?:سفید|مشکی|خاکستری|نقره|قرمز|آبی|ابی|سبز|بژ|طوسی|زرد|نارنجی|قهوه|کرم|مسی|سورمه))"
                                 r"|(?<!کم)رنگ(?!\s*(?:سفید|مشکی|خاکستری|نقره|قرمز|آبی|ابی|سبز|بژ|طوسی|زرد|نارنجی|قهوه|کرم|مسی|سورمه))"
                                 r"(?:\s+\S+){0,4}?\s+" + _PANEL)
_COLOR_AFTER = re.compile(r"رنگ\s*(?:سفید|مشکی|خاکستری|نقره|قرمز|آبی|ابی|سبز|بژ|طوسی|زرد|نارنجی|قهوه|کرم|مسی|سورمه)")
_BODYWORK = re.compile(r"صافکاری|ضربه ?خور|ترمیم|\bpdr\b|پی ?دی ?(?:آر|ار)", re.I)   # PDR (paintless dent repair) counts as bodywork
# 'اتاق تعویض' (replaced body shell), 'تعویض اتاق', 'اتاق 85' ...: a seriously repaired car
_CABIN = re.compile(r"اتاق\s*(?:\S+\s+){0,2}?(?:تعویض|عوض|تعویضی)|(?:تعویض|عوض)\s*(?:\S+\s+)?اتاق|اتاق\s*\d+"
                    r"|اتاقش\s+(?:\S+\s+){0,7}?(?:تعویض|عوض)|اتاق\S*\s+(?:\S+\s+){0,6}?قانونی\s+(?:تعویض|عوض)")
_CLEAN_CLAIM = re.compile(r"(?:بدون|بی) ?(?:هیچ ?)?(?:رنگ|صافکاری)|رنگ ?ندار[دهن]|هیچ ?(?:رنگ|صافکاری)ی? ?ندار|رنگ ?نشده")


# ---- statements that must count even when the same sentence also says 'فابریک' / 'بدون' about something else
_COLOURS = r"سفید|مشکی|خاکستری|نقره|قرمز|آبی|ابی|سبز|بژ|طوسی|زرد|نارنجی|قهوه|کرم|مسی|سورمه"
# a gap of a few words that does not turn the statement into a "not painted / healthy" one
_GAP = r"(?:(?!بدون|فابریک|سالم|پلم[پب]|بی\b|اصل|" + _COLOURS + r")\S+[\s\u200c]+){0,6}?"
_NOT_AFTER = re.compile(r"ندار|نداشت|نیست|نشده|نکرده|نخورده|ندیده")
_CHASSIS_HIT = re.compile(r"شاسی\S*[\s\u200c]+" + _GAP + r"(?:ضربه|خوردگی|خورده|جوشکاری|آسیب)")
_ROOF_PAINT = re.compile(r"(?<![^\s،(])(?<!غیر )(?<!جز )سقف\S*[\s\u200c]+(?:(?!\S*(?:بدون|فابریک|سالم|پلم|اصل|شرط|" + _COLOURS +
                         r")|بی\b|دور|تمام)\S+[\s\u200c]+){0,5}?(?<!کم)(?:رنگ|آبرنگ|ابرنگ)"
                         r"(?![\s\S]{0,20}?(?:فابریک|اصل|کارخان|کارخون|خودش))(?!\s*(?:" + _COLOURS + r"))")
_PANEL_PAINTED = re.compile(r"(?:درب|کاپوت|گلگیر|کلگیر|صندوق|ستون|رکاب)\S*[\s\u200c]+" + _GAP +
                            r"(?:(?<!کم)رنگ ?(?:شده|خورده)|[آا]برنگ)")
_HAND_PAINT = re.compile(r"کف ?دست\s*(?:\S+\s+)?رنگ")
_TWO_COLOUR = re.compile(r"(?<!داشبورد )(?<!داشبرد )(?<!داخل )(?<!رینگ )(?<!\S)دورنگ(?!\s*(?:" + _COLOURS + r"))")   # common spelling of 'دوررنگ'


def _stated(rx, cl):
    """The first match of `rx` in the clause that is not negated right before or right after it."""
    for m in rx.finditer(cl):
        if re.search(r"بدون|\bنه\b|هیچ", cl[max(0, m.start() - 10):m.start()]):
            continue
        if _NOT_AFTER.search(cl[m.end():m.end() + 18]):
            continue
        return m
    return None


# ---- "تعویض" rule: an ad that says some part was replaced (door, hood, engine ...) is never alerted nor used as a peer.
# Allowed: plate change, routine maintenance/consumables, gear-shift indicator, swap-for-another-car offers.
_PLATE = re.compile(r"تعویض\s*پلاک|پلاک\s*(?:\S+\s+){0,2}?تعویض|تعویض\s*شماره|عوض\s*کردن\s*پلاک")
# negations for "replaced" wording: unlike _NEG_CLAUSE, "کارخانه/فابریک/اصل" do NOT cancel it ("گلگیر تعویض کارخانه" is a replaced fender)
_NEG_REPL = re.compile(r"بدون|\bنه\b|ندار[دهن]|نداشته|نشده|نخورده|نکرده|نیست")
# "only for swapping": the price is not a real sale price
_SWAP_ONLY = re.compile(r"(?:فقط|صرفا|صرفاً|تنها)\s*(?:جهت|برای|به ?منظور|بهدف)?\s*(?:معاوضه|تعویض)")
_REPLACE = re.compile(r"تعویض|عوض\s*(?:شده|شد|کرده|کردم|کردیم|گردیده|شدن)")
_REPLACE_OK = re.compile(
    r"مصرفی|به ?موقع|روغن|فیلتر|لاستیک|تایر|چرخ|باتری|باطری|لنت|تسمه|شمع|وایر|کیت|هرزگرد|زنجیر|دینام|روکش|رادیات|رادیاتور|دیسک|صفحه|کلاچ|"
    r"ترمز|کمک ?فنر|برف ?پاک|مستهلک|سرویس|واتر ?پمپ|ضد ?یخ|بلبرینگ|"
    r"نشانگر|راهنمای تعویض|تعویض ?دنده|تعویض ?روغنی|"
    r"تعویض ?(?:با|به|هم|میکنم|می ?کنم|میشه|می ?شود|دارم|ندارم|نمیکنم)|(?:امکان|قابل|مشتری|پذیرای|فقط) ?تعویض|تعویض ?(?:ماشین|خودرو)|معاوضه")


def replacement_in(text):
    """First clause of `text` that says a part of the car was replaced (None when there is none or it is harmless)."""
    t = norm(text or "")
    for cl in _CLAUSE_SPLIT.split(t):
        cl = cl.strip()
        if not cl or _NEG_REPL.search(cl):
            continue
        cl = _PLATE.sub(" ", cl)
        if not _REPLACE.search(cl) or _REPLACE_OK.search(cl):
            continue
        rest = re.sub(r"\s+", "", _REPLACE.sub("", cl))
        if len(rest) < 3:      # only the bare verb
            continue
        return cl[:50]
    return None


def read_description(desc, title=""):
    """What the seller says about paint and bodywork, clause by clause (negations are understood: 'بدون رنگ',
    'رنگ ندارد', 'فابریک' make a clause clean). Returns
      {'holding': bool, 'paint': None | 'all' | n_zones, 'bodywork': bool, 'clean_claim': bool, 'evidence': [clauses]}"""
    t = norm(desc or "")
    head = norm(title or "") + " " + t[:100]
    head_hit = any(not re.search(r"(?:بخاطر|به ?خاطر|بدلیل|به ?دلیل|وجه|برنده شده)\s*\S*\s*$", head[max(0, m.start() - 22):m.start()])
                   for m in HOLDING_HEAD_RE.finditer(head))
    out = {"holding": bool(HOLDING_RE.search(t) or head_hit), "paint": None, "bodywork": False, "clean_claim": False,
           "cabin": False, "replaced": False, "swap_only": False, "evidence": []}
    zones = set()
    for cl in _CLAUSE_SPLIT.split(_REST.sub(". ", t)):
        cl = cl.strip()
        if not cl:
            continue
        if _CLEAN_CLAIM.search(cl):
            out["clean_claim"] = True
        if _SWAP_ONLY.search(cl):
            out["swap_only"] = True
        if _CABIN.search(cl) and not _NEG_REPL.search(cl):
            out["cabin"] = True; out["cabin_text"] = out.get("cabin_text") or cl[:50]
        if _stated(_CHASSIS_HIT, cl):
            out["chassis_hit"] = out.get("chassis_hit") or cl[:50]
        if _stated(_ROOF_PAINT, cl):
            out["roof_paint"] = out.get("roof_paint") or cl[:50]
        if _stated(_TWO_COLOUR, cl):
            out["paint"] = "all"; out["evidence"].append(cl[:60]); continue
        if _NEG_CLAUSE.search(cl):
            m = _stated(_PANEL_PAINTED, cl) or _stated(_HAND_PAINT, cl)
            if m:
                zones.add(m.group(0)[:20]); out["evidence"].append(m.group(0)[:60])
            continue
        if _PAINT_ALL.search(cl):
            out["paint"] = "all"; out["evidence"].append(cl[:60]); continue
        if _BODYWORK.search(cl):
            out["bodywork"] = True; out["evidence"].append(cl[:60])
        if "رنگ" not in cl:
            continue
        extra = _stated(_PANEL_PAINTED, cl) or _stated(_HAND_PAINT, cl)
        near = _PANEL_NEAR_PAINT.search(cl) or extra
        pos = _PAINT_POS.search(cl)
        if near or (pos and not _COLOR_AFTER.search(cl[pos.start():pos.end() + 12])):
            hits = {p for p in PANELS if p in cl}
            zones |= hits or {cl[:20]}
            out["evidence"].append(cl[:60])
    rep_cl = replacement_in(t) or replacement_in(title)
    if rep_cl and not out["cabin"]:
        out["replaced"] = True; out["replaced_text"] = rep_cl
    if out["paint"] != "all" and zones:
        out["paint"] = len(zones)
    return out


def body_from_description(spec_body, desc_info):
    """Body condition after the seller's own words are taken into account (description wins over the spec form).
    Returns (body_value, note) - note is None when nothing changed."""
    if desc_info["paint"] == "all":
        want = "دوررنگ"
    elif desc_info["paint"]:
        n = min(desc_info["paint"], 3)
        want = f"رنگ شدگی در {n} ناحیه"
    elif desc_info["bodywork"]:
        want = "صافکاری"
    else:
        want = None
    if want:
        if is_clean_value(spec_body) or not spec_body or body_group(spec_body) == "clean":
            return want, f"توضیحات آگهی: {want}"
        return spec_body, None            # both say there is paint work: keep the form's own value
    if desc_info["clean_claim"] and spec_body and (body_group(spec_body) == "لکه رنگ"
                                                   or norm(spec_body).startswith("رنگ شدگی")):
        return "سالم و بی خط و خش", "توضیحات آگهی: بدون رنگ/صافکاری"
    return spec_body, None


_FUEL_CNG = re.compile(r"دو ?گانه ?(?:سوز)?|گاز ?سوز|گاز ?سیمی|\bcng\b", re.I)
_FUEL_PETROL = re.compile(r"تک ?سوز|بنزینی|بدون گاز|گاز ندار|فاقد گاز|بی ?گاز|فقط بنزین|دو ?گانه ?(?:سوز)? ?(?:نیست|ندار)", re.I)


def fuel_of(title, desc):
    """'petrol' when the seller says single-fuel / no gas, 'cng' when dual-fuel or gas is mentioned, else 'unknown'."""
    t = norm((title or "") + " " + (desc or ""))
    if _FUEL_PETROL.search(t):
        return "petrol"
    return "cng" if _FUEL_CNG.search(t) else "unknown"


def fuel_group(fuel):
    return "cng" if fuel == "cng" else "other"


def fix_km(km, year, solar_now=None):
    """Sellers often type thousands: '42' for 42,000 km. Below 1000 km on a car that is not (almost) new is read as thousands."""
    if km is None or year is None:
        return km
    solar_now = solar_now or (datetime.now().year - 621)
    return km * 1000 if 0 < km < 1000 and year <= solar_now - 2 else km


def make_model_key(brand_field, title):
    s = norm(brand_field or title or "").lower()
    s = re.sub(r"(?<!\d)(13\d{2}|14\d{2}|19\d{2}|20\d{2})(?!\d)", " ", s)
    s = re.sub(r"[،,:؛\-_()/|.]", " ", s)
    s = _NOISE.sub(" ", s)
    return normalize_key(s.split()[:4])


def normalize_key(toks):
    """Brand and model stay in front; the trim words after them are sorted, so that
    'پژو 207i ای پانوراما' and 'پژو 207i پانوراما ای' (same trim, different word order) become one model."""
    toks = list(toks)
    return " ".join(toks[:2] + sorted(toks[2:])) or None


DESC_STOP_PREFIXES = ("گزارش آگهی", "آگهی های مشابه", "یادداشت", "اطلاعات تماس", "خودرو سواری و وانت",
                      "ثبت آگهی", "پشتیبانی", "ارزیابی قیمت", "بررسی و کارشناسی", "مشخصات فنی", "پیش از بازدید")


def extract_description(text):
    """Lines under the 'توضیحات' heading, up to the next page section."""
    raw = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for i, ln in enumerate(raw):
        if norm(ln) == "توضیحات":
            out = []
            for nxt in raw[i + 1:i + 31]:
                if any(norm(nxt).startswith(p) for p in DESC_STOP_PREFIXES):
                    break
                out.append(nxt)
            return "\n".join(out)[:1500]
    return ""


def guess_description(text):
    """Fallback when there is no 'توضیحات' heading: the longest line, ignoring known interface notes."""
    lines = [ln.strip() for ln in (text or "").splitlines()
             if len(ln.strip()) >= 40 and "یادداشت" not in ln]
    return max(lines, key=len) if lines else ""


# ---------- database ----------
def ensure_schema(db):
    have = {r[1] for r in db.execute("PRAGMA table_info(listings)")}
    for col, typ in NEW_COLUMNS.items():
        if col not in have:
            db.execute(f"ALTER TABLE listings ADD COLUMN {col} {typ}")
    if db.execute("PRAGMA user_version").fetchone()[0] < 1:   # one-time: merge keys that differ only in word order
        for (key,) in db.execute("SELECT DISTINCT model_key FROM listings WHERE model_key IS NOT NULL").fetchall():
            new = normalize_key(key.split())
            if new != key:
                db.execute("UPDATE listings SET model_key=? WHERE model_key=?", (new, key))
        db.execute("PRAGMA user_version=1")
    if db.execute("PRAGMA user_version").fetchone()[0] < 2:   # one-time: '42' typed for 42,000 km
        db.execute("UPDATE listings SET km=km*1000 WHERE km>0 AND km<1000 AND year IS NOT NULL AND year<=?",
                   (datetime.now().year - 621 - 2,))
        db.execute("PRAGMA user_version=2")
    db.execute("CREATE INDEX IF NOT EXISTS idx_listings_model ON listings(model_key)")
    db.commit()


def prune_old(db, now, days):
    """Delete ads (and their price history) that have not been seen for `days` days. Returns the number removed."""
    if not days:
        return 0
    try:
        cutoff = (datetime.fromisoformat(now) - timedelta(days=days)).isoformat(timespec="seconds")
    except (ValueError, TypeError):
        return 0
    ids = [r[0] for r in db.execute("SELECT id FROM listings WHERE last_seen<?", (cutoff,))]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        db.execute(f"DELETE FROM price_history WHERE id IN ({marks})", chunk)
        db.execute(f"DELETE FROM listings WHERE id IN ({marks})", chunk)
    db.commit()
    return len(ids)


def exclude_implausible(db, floor):
    """Ads whose price is a placeholder (10 000, 2 290 000 ... when the seller hides the price) must not be peers."""
    if not floor:
        return 0
    n = db.execute("UPDATE listings SET excluded=1 WHERE last_price IS NOT NULL AND last_price<? AND COALESCE(excluded,0)=0",
                   (floor,)).rowcount
    db.commit()
    return n


def cleanup_db(db, an, now, force=False):
    """One-time (PRAGMA user_version < 3) tidy-up of the stored ads with the current rules:
    1) re-read every stored description (holding ads, replaced cabin, paint/bodywork, PDR);
    2) keep ads that are suspiciously cheap (more than max_discount_pct under their peers) out of the peer prices.
    Returns a dict of counters."""
    if not force and db.execute("PRAGMA user_version").fetchone()[0] >= 3:
        return None
    stats = {"reparsed": 0, "holding": 0, "cabin": 0, "replaced": 0, "swap": 0, "body_changed": 0, "excluded": 0, "fuel_set": 0}
    for lid, title, desc in db.execute("SELECT id, title, description FROM listings WHERE fuel IS NULL").fetchall():
        db.execute("UPDATE listings SET fuel=? WHERE id=?", (fuel_of(title, desc), lid))
        stats["fuel_set"] += 1
    db.commit()
    rows = db.execute("SELECT id, title, body, flags, description FROM listings "
                      "WHERE description IS NOT NULL AND description!='' AND details_at IS NOT NULL").fetchall()
    for lid, title, body, flags, desc in rows:
        info = read_description(desc, title)
        stats["reparsed"] += 1
        fl = flags or ""
        add = []
        if info["holding"] and HOLDING_FLAG not in fl:
            add.append(HOLDING_FLAG); stats["holding"] += 1
        if info.get("cabin") and CABIN_FLAG not in fl:
            add.append(f"{CABIN_FLAG} ({info['cabin_text']})"); stats["cabin"] += 1
        elif info.get("replaced") and REPLACED_FLAG not in fl and CABIN_FLAG not in fl:
            add.append(f"{REPLACED_FLAG} ({info['replaced_text']})"); stats["replaced"] += 1
        if info.get("swap_only") and SWAP_FLAG not in fl:
            add.append(SWAP_FLAG); stats["swap"] += 1
        new_body, note = body_from_description(body, info)
        if note and new_body != body:
            stats["body_changed"] += 1
            add.append(f"{note} ({'؛ '.join(info['evidence'][:2])})" if info["evidence"] else note)
            body = new_body
        if add:
            db.execute("UPDATE listings SET body=?, flags=? WHERE id=?",
                       (body, " | ".join([x for x in [fl] + add if x]), lid))
    db.commit()
    limit = an.get("max_discount_pct")
    if limit:
        keys = ("id", "price", "year", "km", "model_key", "body", "chassis", "flags", "link", "fuel")
        for _ in range(2):   # a second pass: the medians are cleaner once the first outliers are out
            cutoff = peer_cutoff(now, an.get("peer_max_age_days") or 10)
            sql = ("SELECT id, last_price, year, km, model_key, body, chassis, flags, link, fuel FROM listings "
                   "WHERE last_price IS NOT NULL AND year IS NOT NULL AND km IS NOT NULL AND model_key IS NOT NULL "
                   "AND COALESCE(excluded,0)=0" + (" AND last_seen>=?" if cutoff else ""))
            changed = 0
            for row in db.execute(sql, [cutoff] if cutoff else []).fetchall():
                rec = dict(zip(keys, row))
                if is_damaged(rec["body"], rec["chassis"], rec["flags"]) or HOLDING_FLAG in (rec["flags"] or ""):
                    continue
                a, _need = evaluate(db, rec, an, now)
                if a and a["discount"] * 100 > limit:
                    db.execute("UPDATE listings SET excluded=1 WHERE id=?", (rec["id"],))
                    stats["excluded"] += 1; changed += 1
            db.commit()
            if not changed:
                break
    db.execute("PRAGMA user_version=3")
    db.commit()
    return stats


def peer_cutoff(now, days):
    """ISO timestamp 'days' before now, or None when the age filter is off or 'now' is not an ISO timestamp."""
    if not days:
        return None
    try:
        return (datetime.fromisoformat(now) - timedelta(days=days)).isoformat(timespec="seconds")
    except (ValueError, TypeError):
        return None


def coarse_key(model_key):
    """Model family: first two words ('پژو 206 تیپ 5' -> 'پژو 206'); three when the second is a short word ('ام جی 5')."""
    toks = (model_key or "").split()
    if len(toks) <= 2:
        return " ".join(toks) or None
    n = 3 if len(toks[1]) <= 2 and not toks[1].isdigit() else 2
    return " ".join(toks[:n])


def _site_of(link):
    return "bama" if "bama.ir" in (link or "") else "divar"


def get_peers(db, rec, an, now=None, coarse=False, group=None):
    return [p for p, _ in get_peer_rows(db, rec, an, now, coarse, group)]


def get_peer_rows(db, rec, an, now=None, coarse=False, group=None):
    return [(r[0], r[1]) for r in get_peer_rows_full(db, rec, an, now, coarse, group)]


def get_peer_rows_full(db, rec, an, now=None, coarse=False, group=None):
    """Prices of comparable ads (same model, similar year and mileage) seen within the last peer_max_age_days.
    coarse=True widens 'same model' to 'same model family' (any trim/version).
    group: only ads of this body_group (None = any body condition)."""
    if rec["year"] is None or rec["km"] is None:
        return []  # without year and mileage there is nothing reliable to compare against
    peers = []
    if coarse:
        fam = coarse_key(rec["model_key"])
        if not fam:
            return []
        sql = ("SELECT last_price, year, km, body, chassis, flags, link, fuel FROM listings WHERE (model_key=? OR substr(model_key,1,?)=?) "
               "AND id!=? AND last_price IS NOT NULL AND COALESCE(excluded,0)=0")
        args = [fam, len(fam) + 1, fam + " ", rec["id"]]
    else:
        sql = ("SELECT last_price, year, km, body, chassis, flags, link, fuel FROM listings "
               "WHERE model_key=? AND id!=? AND last_price IS NOT NULL AND COALESCE(excluded,0)=0")
        args = [rec["model_key"], rec["id"]]
    cutoff = peer_cutoff(now, an.get("peer_max_age_days"))
    if cutoff:
        sql += " AND last_seen>=?"
        args.append(cutoff)
    # the same car posted on two different sites (identical price, year and mileage) counts once
    seen = {(rec.get("price"), rec["year"], rec["km"]): {_site_of(rec.get("link"))}}
    split_fuel = an.get("split_fuel")
    want_fuel = fuel_group(rec.get("fuel"))
    for price, year, km, body, chassis, flags, link, fuel in db.execute(sql, args):
        if year is None or km is None:
            continue  # ads whose page could not be read are never used as peers
        sites = seen.setdefault((price, year, km), set())
        if sites and _site_of(link) not in sites:
            continue
        sites.add(_site_of(link))
        if an.get("skip_damaged") and is_damaged(body, chassis, flags):
            continue  # a crashed car's price says nothing about the price of a healthy one
        if HOLDING_FLAG in (flags or ""):
            continue  # pre-sale / holding prices are not used-car prices
        if split_fuel and fuel_group(fuel) != want_fuel:
            continue  # dual-fuel and petrol-only cars are compared separately
        if group is not None and body_group(body) != group:
            continue  # like-for-like: same body condition only
        if abs(year - rec["year"]) > an["year_tolerance"]:
            continue
        if abs(km - rec["km"]) > max(an["km_tolerance_min"], an["km_tolerance_pct"] / 100 * rec["km"]):
            continue
        peers.append((price, km, year, link))
    return peers


def assess(price, peers, min_peers):
    if len(peers) < min_peers:
        return None
    med = statistics.median(peers)
    return {"median": med, "discount": (med - price) / med, "n": len(peers), "min": min(peers), "max": max(peers)}


def learn_body_factor(db, rec, an, now, grp):
    """How much cheaper ads of body class `grp` are than clean ones, for THIS model: the median of
    price / (median price of its clean peers) over the model's ads of that class. Needs body_factor_min_samples
    such ads (each with >= 3 clean peers); otherwise falls back to the fixed table. Returns (factor, samples, source)."""
    cutoff = peer_cutoff(now, 3 * (an.get("peer_max_age_days") or 10))
    sql = ("SELECT id, last_price, year, km, body, chassis, flags FROM listings "
           "WHERE model_key=? AND last_price IS NOT NULL AND COALESCE(excluded,0)=0")
    args = [rec["model_key"]]
    if cutoff:
        sql += " AND last_seen>=?"
        args.append(cutoff)
    ads = [r for r in db.execute(sql, args) if r[2] is not None and r[3] is not None
           and not (an.get("skip_damaged") and is_damaged(r[4], r[5], r[6]))]
    clean = [r for r in ads if body_group(r[4]) == "clean"]
    ratios = []
    for r in ads:
        if body_group(r[4]) != grp or r[0] == rec["id"]:
            continue
        peers = [c[1] for c in clean if abs(c[2] - r[2]) <= an["year_tolerance"]
                 and abs(c[3] - r[3]) <= max(an["km_tolerance_min"], an["km_tolerance_pct"] / 100 * r[3])]
        if len(peers) >= 3:
            ratios.append(r[1] / statistics.median(peers))
    if len(ratios) >= an.get("body_factor_min_samples", 5):
        return statistics.median(ratios), len(ratios), "model"
    return body_factor(rec.get("body")), 0, "table"


def tier_need(price, an):
    """Percent below the peer median that is needed for an alert, by price level (cheaper cars need a bigger gap)."""
    for limit, pct in an.get("discount_tiers") or []:
        if limit is None or price < limit:
            return pct
    return an["alert_discount_pct"]


def evaluate(db, rec, an, now):
    """Peer comparison for one ad: exact model first, then (optionally) the model family.
    With body_adjust the ad is compared with peers of the SAME body condition; if there are too few of those,
    with clean-body peers scaled by how much cheaper this body condition is (learned for the model, else a table).
    Returns (assessment or None, discount percent needed for an alert)."""
    need = tier_need(rec["price"], an)
    adjust = an.get("body_adjust")
    grp = body_group(rec.get("body")) if adjust else None
    rows = get_peer_rows_full(db, rec, an, now, group=grp)
    a = assess(rec["price"], [r[0] for r in rows], an["min_peers"])
    if a is None and adjust and grp != "clean":
        rows = get_peer_rows_full(db, rec, an, now, group="clean")
        a = assess(rec["price"], [r[0] for r in rows], an["min_peers"])
        if a:
            f, n_samples, source = learn_body_factor(db, rec, an, now, grp)
            if f < 1.0:
                a["clean_median"], a["body_factor"], a["factor_source"] = a["median"], f, source
                a["median"] = a["median"] * f
                a["discount"] = (a["median"] - rec["price"]) / a["median"]
    elif a is not None and adjust and grp != "clean":
        a["same_body"] = rec.get("body")
    floor = next((f for p, f in PAINT_FLOOR if adjust and grp.startswith(p)), None) if grp else None
    if a and floor:
        clean_rows = get_peer_rows_full(db, rec, an, now, group="clean")
        c = assess(rec["price"], [r[0] for r in clean_rows], an["min_peers"])
        if c and a["median"] > c["median"] * floor:  # the data says paint costs less than the minimum: use the minimum
            c["clean_median"], c["body_factor"], c["factor_source"] = c["median"], floor, "table"
            c["median"] *= floor
            c["discount"] = (c["median"] - rec["price"]) / c["median"]
            a, rows = c, clean_rows
    if a is None and an.get("use_coarse"):
        rows = get_peer_rows_full(db, rec, an, now, coarse=True, group=grp)
        a = assess(rec["price"], [r[0] for r in rows], an["coarse_min_peers"])
        if a:
            a["coarse"] = True
            need = max(need, an["coarse_discount_pct"])
    if a:
        a["km_median"] = statistics.median([r[1] for r in rows])
        near = sorted(rows, key=lambda r: (abs(r[2] - rec["year"]), abs(r[1] - rec["km"])))
        a["nearest"] = near[:an.get("show_peers", 3)]
    return a, need


# ---------- fetching ad pages ----------
def read_product_ld(page):
    """schema.org Product block of the ad page (Bama publishes year, mileage, colour and price there); {} if absent."""
    import json
    try:
        blocks = page.eval_on_selector_all("script[type='application/ld+json']", "els => els.map(e => e.textContent)")
    except Exception:
        return {}
    for b in blocks:
        try:
            d = json.loads(b)
        except Exception:
            continue
        if isinstance(d, dict) and "Product" in (d.get("@type") if isinstance(d.get("@type"), list) else [d.get("@type")]):
            return d
    return {}


LEAF_LINES_JS = """() => {
  const out = [], w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = w.nextNode())) {
    const tag = n.parentElement ? n.parentElement.tagName : "";
    if (tag === "SCRIPT" || tag === "STYLE" || tag === "NOSCRIPT") continue;
    const t = n.textContent.trim();
    if (t) out.push(t);
  }
  return out;
}"""


def fetch_details(links, description_selector="", delay_range=(8, 20)):
    from playwright.sync_api import sync_playwright

    out = {}
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome")
        except Exception:
            browser = p.chromium.launch()
        page = browser.new_context(locale="fa-IR").new_page()
        for i, link in enumerate(links):
            if i:
                time.sleep(random.uniform(*delay_range))
            try:
                page.goto(link, wait_until="domcontentloaded", timeout=60000)
                try:  # the page fills in after loading; wait until the spec block is really there
                    page.wait_for_function(f"document.body && (document.body.innerText.includes('{READY_TEXT}') "
                                           f"|| document.body.innerText.includes('صفر کیلومتر'))",
                                           timeout=READY_TIMEOUT_MS)
                except Exception:
                    pass  # not found in time: read what is there; run() will retry incomplete pages later
                page.wait_for_timeout(1500)
                desc = ""
                if description_selector:
                    el = page.query_selector(description_selector)
                    desc = el.inner_text().strip() if el else ""
                ld = read_product_ld(page)
                out[link] = {"text": page.inner_text("body"), "description": desc, "ld": ld,
                             # one line per text node: independent of CSS layout (used for Bama pages)
                             "lines": page.evaluate(LEAF_LINES_JS) if ld else []}
            except Exception as e:
                print(f"[detail] failed {link}: {e}", file=sys.stderr)
        browser.close()
    return out


HOLDING_FLAG = "هلدینگ/پیش‌فروش"
CABIN_FLAG = "اتاق تعویض"
SWAP_FLAG = "فقط معاوضه"
REPLACED_FLAG = "قطعه تعویض"


def parse_detail(title, detail, desc_priority=True):
    """Turn raw ad-page text into the structured record stored in the database."""
    text = "\n".join(detail["lines"]) if detail.get("ld") and detail.get("lines") else detail["text"]
    f = extract_fields(text)
    desc = detail.get("description") or extract_description(text) or guess_description(text)
    structured = []
    for key, label in (("engine", "موتور"), ("body", "بدنه"), ("chassis", "شاسی")):
        v = f.get(key)
        if v and not is_clean_value(v):
            structured.append(f"{label}: {v}")
    flags = structured + find_flags(desc)
    body = f.get("body")
    if desc_priority:   # the seller's own words win over the spec form (and 'رنگ ندارد' etc. are understood)
        info = read_description(desc, title)
        body, note = body_from_description(body, info)
        if note:
            flags = [x for x in flags if not x.startswith("بدنه: ")] if body == "سالم و بی خط و خش" else flags
            flags.append(f"{note} ({'؛ '.join(info['evidence'][:2])})" if info["evidence"] else note)
        if info["holding"]:
            flags.append(HOLDING_FLAG)
        if info.get("cabin"):
            flags.append(f"{CABIN_FLAG} ({info['cabin_text']})")
        elif info.get("replaced"):
            flags.append(f"{REPLACED_FLAG} ({info['replaced_text']})")
        if info.get("chassis_hit"):
            flags.append(f"آسیب شاسی ({info['chassis_hit']})")
        if info.get("roof_paint"):
            flags.append(f"سقف رنگ‌دار ({info['roof_paint']})")
        if info.get("swap_only"):
            flags.append(SWAP_FLAG)
    ld = detail.get("ld") or {}
    year = parse_year(f.get("year"))
    if year is None and ld.get("productionDate"):
        year = parse_year(str(ld["productionDate"]))
    km = parse_km(f.get("km"))
    if km is None:
        v = ((ld.get("mileageFromOdometer") or {}).get("value"))
        km = int(v) if isinstance(v, (int, float)) else parse_km(str(v)) if v else None
    if km is None:
        m = re.search(r"کارکرد\s*([\d٬٫,،.]+|صفر)\s*(?:کیلومتر)?", norm(text))
        km = parse_km(m.group(1)) if m else None
    return {
        "model_key": make_model_key(f.get("brand"), title), "year": year,
        "km": fix_km(km, year), "color": f.get("color") or ld.get("color"), "engine": f.get("engine"),
        "body": body, "chassis": f.get("chassis"), "flags": " | ".join(flags),
        "description": desc, "fuel": fuel_of(title, desc), "fields_found": len(f),
    }


def site_name(link):
    return "باما" if "bama.ir" in (link or "") else "دیوار"


# ---------- run ----------
def format_alert(search, title, link, price, rec, a):
    """Telegram message (HTML parse mode): readable in five seconds - what car, how much cheaper, how it compares."""
    pct = fa(f"{a['discount'] * 100:.0f}")
    L = [f"🟢 <b>{pct}٪ ارزان‌تر از همرده‌ها</b>"]
    if a.get("coarse"):
        L.append("ℹ️ <i>مقایسه با کل خانواده‌ی این مدل؛ تیپ‌ها ممکنه فرق کنن</i>")
    if a.get("same_body"):
        L.append(f"ℹ️ <i>مقایسه با ماشین‌های هم‌بدنه ({esc(a['same_body'])})</i>")
    L += ["", f"🚗 <b>{esc(title)}</b>",
          f"💰 <b>{esc(fmt_short(price))} تومان</b>"]
    if a.get("body_factor"):
        pct_less = fa(f"{(1 - a['body_factor']) * 100:.0f}")
        src = "از آگهی‌های همین مدل" if a.get("factor_source") == "model" else "از جدول کلی"
        L += [f"      همرده‌های سالم: {esc(fmt_short(a['clean_median']))} تومان",
              f"      با تعدیل بدنه ({esc(rec['body'])}، {pct_less}٪ کمتر، {src}): {esc(fmt_short(a['median']))} تومان"]
    else:
        L.append(f"      همرده‌ها: {esc(fmt_short(a['median']))} تومان")
    L += ["", "━━━━━━━━━━━━"]
    days = f" در {fa(a['days'])} روز اخیر" if a.get("days") else ""
    L.append(f"📊 <b>همرده‌ها</b> · {fa(a['n'])} آگهی{days}")
    L.append(f"قیمت: {esc(fmt_short(a['min']))} تا {esc(fmt_short(a['max']))}")
    if a.get("km_median") is not None and rec["km"] is not None:
        L.append(f"کارکرد میانه: {fmt_km(a['km_median'])} (این ماشین: {fmt_km(rec['km'])})")
    if a.get("nearest"):
        L += ["", "🔗 <b>نزدیک‌ترین همرده‌ها</b>"]
        for price_, km_, year_, link_ in a["nearest"]:
            L.append(f'• {fa(year_)} · {fmt_km(km_)} کم · {esc(fmt_short(price_))} تومان · '
                     f'<a href="{html.escape(link_, quote=True)}">{site_name(link_)}</a>')
    L += ["━━━━━━━━━━━━", "", "🔧 <b>مشخصات</b>"]
    for label, val in (("سال", fa(rec["year"]) if rec["year"] else None),
                       ("کارکرد", fmt_km(rec["km"]) + " کیلومتر" if rec["km"] is not None else None),
                       ("رنگ", rec["color"]), ("موتور", rec["engine"]),
                       ("سوخت", {"cng": "دوگانه‌سوز", "petrol": "بنزینی"}.get(rec.get("fuel"))), ("بدنه", rec["body"]),
                       ("شاسی", rec["chassis"])):
        if val:
            L.append(f"{label}: {esc(val)}")
    if rec["flags"]:
        L += ["", f"⚠️ <b>ریسک:</b> {esc(rec['flags'])}"]
    if rec["description"]:
        d = rec["description"].strip()
        L += ["", "📝 " + esc(d[:300] + ("…" if len(d) > 300 else ""))]
    L += ["", f'🔗 <a href="{html.escape(link, quote=True)}">باز کردن آگهی در {site_name(link)}</a>']
    return "\n".join(L)


def run(db, search, now, an, send, fetcher=fetch_details, picks=None):
    """Open details for new ads, then alert on those clearly cheaper than their peers."""
    pending = db.execute(
        "SELECT id, link, title, COALESCE(detail_tries, 0), year, km FROM listings "
        "WHERE search=? AND last_seen=? AND details_at IS NULL AND COALESCE(detail_tries, 0) < ? "
        "ORDER BY first_seen DESC LIMIT ?",
        (search["name"], now, MAX_DETAIL_TRIES, an["max_details_per_run"])).fetchall()
    if pending:
        details = fetcher([r[1] for r in pending], search.get("description_selector", ""),
                          search.get("detail_delay", an["detail_delay"]))
        incomplete = complete = 0
        for lid, link, title, tries, card_year, card_km in pending:
            rec = parse_detail(title, details[link], an.get("desc_priority", True)) if link in details else None
            if rec is not None:  # the result card (Bama) already gave year/mileage: use it when the page did not
                rec["year"] = rec["year"] if rec["year"] is not None else card_year
                rec["km"] = rec["km"] if rec["km"] is not None else fix_km(card_km, rec["year"])
            if rec is None or rec["year"] is None or rec["km"] is None:
                # page failed or came back without year/mileage: count the attempt, retry on a later run
                incomplete += 1
                tries += 1
                if rec is not None and tries >= MAX_DETAIL_TRIES:
                    cols = [k for k in NEW_COLUMNS if k in rec]  # give up: keep what was read
                    db.execute(f"UPDATE listings SET {', '.join(c + '=?' for c in cols)}, details_at=?, "
                               f"detail_tries=? WHERE id=?", [rec[c] for c in cols] + [now, tries, lid])
                else:
                    db.execute("UPDATE listings SET detail_tries=? WHERE id=?", (tries, lid))
                continue
            complete += 1
            cols = [k for k in NEW_COLUMNS if k in rec]
            db.execute(f"UPDATE listings SET {', '.join(c + '=?' for c in cols)}, details_at=? WHERE id=?",
                       [rec[c] for c in cols] + [now, lid])
        db.commit()
        print(f"[{search['name']}] details read: {complete} complete, {incomplete} incomplete (of {len(pending)} ads)")
        if incomplete:
            print(f"[{search['name']}] NOTE: {incomplete} ad pages had no year/mileage; they will be retried on later "
                  f"runs (up to {MAX_DETAIL_TRIES} attempts). If it keeps happening, check them with --inspect-ad",
                  file=sys.stderr)

    drop_heavy_paint(db)  # before any comparison, so these ads are not peers either
    alerts = 0
    # ads seen in the last 24 hours are (re)checked: this retries failed Telegram sends and lets an ad that had
    # too few peers earlier be evaluated again once more peers have been collected
    since = peer_cutoff(now, 1)
    cond, arg = ("last_seen>=?", since) if since else ("last_seen=?", now)
    rows = db.execute(
        "SELECT id, title, link, last_price, model_key, year, km, color, engine, body, chassis, flags, description, fuel "
        f"FROM listings WHERE search=? AND {cond} AND alerted=0 AND details_at IS NOT NULL "
        "AND model_key IS NOT NULL AND COALESCE(excluded,0)=0", (search["name"], arg)).fetchall()
    keys = ("id", "title", "link", "price", "model_key", "year", "km", "color", "engine", "body", "chassis",
            "flags", "description", "fuel")
    for row in rows:
        rec = dict(zip(keys, row))
        if an.get("skip_damaged") and is_damaged(rec["body"], rec["chassis"], rec["flags"]):
            db.execute("UPDATE listings SET alerted=2 WHERE id=?", (rec["id"],))  # 2 = deliberately skipped
            continue
        if an.get("skip_holding", True) and HOLDING_FLAG in (rec["flags"] or ""):
            db.execute("UPDATE listings SET alerted=3 WHERE id=?", (rec["id"],))  # 3 = holding / pre-sale, skipped
            continue
        a, need = evaluate(db, rec, an, now)
        if a and an.get("max_discount_pct") and a["discount"] * 100 > an["max_discount_pct"]:
            db.execute("UPDATE listings SET alerted=3, excluded=1 WHERE id=?", (rec["id"],))  # too good to be true: no alert, and it must not drag the peer prices down
            print(f"[{search['name']}] skipped (discount {a['discount'] * 100:.0f}% > {an['max_discount_pct']}%): {rec['title']}")
            continue
        if a and a["discount"] * 100 >= need:
            a["days"] = an.get("peer_max_age_days")
            if send(format_alert(search, rec["title"], rec["link"], rec["price"], rec, a)) is False:
                continue  # delivery failed: leave it unalerted so the next run sends it again
            db.execute("UPDATE listings SET alerted=1 WHERE id=?", (rec["id"],))
            alerts += 1
            if picks is not None:  # candidates for the free WhatsApp channel
                picks.append((rec, a))
    db.commit()
    print(f"[{search['name']}] peer analysis: {len(rows)} ads checked, {alerts} alerts")
    return alerts
