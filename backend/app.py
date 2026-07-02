# Activate .venv: source .venv/bin/activate
# Activate system: python backend/app.py
import os
import csv
import uuid
import re
from datetime import datetime, timezone
 
from flask import Flask, request, jsonify, render_template, send_from_directory
from PIL import Image
import pytesseract
pytesseract.pytesseract.tesseract_cmd = "/opt/homebrew/bin/tesseract"
 
# ------------------------------------------------------------
# Folder Layout (matches YOUR structure)
# ------------------------------------------------------------
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
 
TEMPLATES_DIR = os.path.join(PROJECT_ROOT, "frontend", "templates")
STATIC_DIR = os.path.join(PROJECT_ROOT, "frontend", "static")
 
DATA_DIR = os.path.join(BACKEND_DIR, "data")
UPLOAD_DIR = os.path.join(BACKEND_DIR, "uploads")
CSV_PATH = os.path.join(DATA_DIR, "feedback_master.csv")
 
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)
 
CSV_COLUMNS = [
    "id",
    "created_at_utc",
    "service",
    "source",
    "user",
    "title",
    "rating",
    "comment",
    "sentiment_compound",
    "sentiment_label",
    "csat_score",
    "image_filename",
    "raw_text",
]
 
ALLOWED_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
 
# ------------------------------------------------------------
# CSV Helpers
# ------------------------------------------------------------
def _normalize_cell(s) -> str:
    """Force every CSV cell into ONE LINE and keep it PowerBI/Excel-safe."""
    if s is None:
        return ""
    s = str(s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("\n", " ").replace("\t", " ")
    s = " ".join(s.split())
    return s.strip()
 
def ensure_csv_exists():
    """
    Ensure CSV exists and has exact expected header.
    If header differs, it backs up old file to feedback_master_BAD_*.csv and recreates.
    """
    expected_header = ",".join(CSV_COLUMNS)
 
    if (not os.path.exists(CSV_PATH)) or os.path.getsize(CSV_PATH) == 0:
        with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=CSV_COLUMNS,
                lineterminator="\n",
                quoting=csv.QUOTE_MINIMAL,
                doublequote=True,
            )
            writer.writeheader()
        return
 
    with open(CSV_PATH, "r", encoding="utf-8") as f:
        first_line = f.readline().strip()
 
    if first_line != expected_header:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        bad_path = os.path.join(DATA_DIR, f"feedback_master_BAD_{ts}.csv")
        os.replace(CSV_PATH, bad_path)
 
        with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=CSV_COLUMNS,
                lineterminator="\n",
                quoting=csv.QUOTE_MINIMAL,
                doublequote=True,
            )
            writer.writeheader()
 
def append_row(row: dict):
    ensure_csv_exists()
    safe_row = {k: _normalize_cell(row.get(k, "")) for k in CSV_COLUMNS}
    with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=CSV_COLUMNS,
            lineterminator="\n",
            quoting=csv.QUOTE_MINIMAL,
            doublequote=True,
        )
        writer.writerow(safe_row)
 
def read_rows():
    ensure_csv_exists()
    rows = []
    with open(CSV_PATH, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != CSV_COLUMNS:
            return []
        for r in reader:
            rows.append({k: _normalize_cell(r.get(k, "")) for k in CSV_COLUMNS})
    rows.sort(key=lambda x: x.get("created_at_utc", ""), reverse=True)
    return rows
 
# ------------------------------------------------------------
# OCR
# ------------------------------------------------------------
def ocr_image(image_path: str) -> str:
    img = Image.open(image_path)
    text = pytesseract.image_to_string(img)
    return (text or "").strip()
 
# ------------------------------------------------------------
# Parsing: user / title / comment / rating
# ------------------------------------------------------------
def parse_user(raw_text: str) -> str:
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    joined = " ".join(lines)
 
    m_user = re.search(r"@([A-Za-z0-9_\.]{2,})", joined)
    if m_user:
        return "@" + m_user.group(1)
 
    for ln in lines[:6]:
        if re.match(r"^[A-Za-z0-9_\-]{3,30}$", ln):
            return ln
 
    return lines[0][:80] if lines else ""
 
def parse_rating(raw_text: str) -> str:
    joined = " ".join([ln.strip() for ln in raw_text.splitlines() if ln.strip()])
 
    m = re.search(r"\b([1-5])\s*/\s*5\b", joined)
    if not m:
        m = re.search(r"\b([1-5])\s*(out of|of)\s*5\b", joined, re.IGNORECASE)
    if not m:
        m = re.search(r"\brating\s*[:\-]?\s*([1-5])\b", joined, re.IGNORECASE)
    if m:
        return m.group(1)
 
    star_count = len(re.findall(r"[★⭐]", joined))
    if 1 <= star_count <= 5:
        return str(star_count)
 
    return ""
 
def parse_title_comment(raw_text: str) -> tuple[str, str]:
    """
    Heuristic:
    - If multi-line: first substantial line = title, rest = comment
    - If one line: title blank, comment = that line
    """
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
 
    cleaned = []
    for ln in lines:
        if re.search(r"^r\/\w+", ln, re.IGNORECASE):
            continue
        if re.search(r"\bago\b", ln, re.IGNORECASE):
            continue
        cleaned.append(ln)
    lines = cleaned if cleaned else lines
 
    if not lines:
        return "", ""
 
    if len(lines) == 1:
        return "", lines[0][:1500]
 
    title = lines[0][:200]
    comment = " ".join(lines[1:])[:3000]
    return title, comment

# ------------------------------------------------------------
# Sentiment + CSAT (Custom dictionary / keyword scoring) — FINAL
# (Words unchanged; scoring made more sensitive)
# ------------------------------------------------------------

# 50–60 common student words/phrases across dining, laundry, mail, bookstore, facilities
NEG_WORDS = {
    "ass", "ate", "attitude", "awful", "backorder", "backordered", "bitch",
    "bitchass", "bland", "blurry", "boot", "booted", "broken", "bs", "bug", "bugs", "bullshit",
    "buns", "burned", "burnt", "card", "chaos", "chaotic", "charge", "charged", "chewy", "chopped",
    "chud", "chunc", "citation", "clogged", "cold", "complaints", "confusing", "copier", "crazy",
    "cropped", "crowded", "crying", "damaged", "damn", "damp", "delay", "delayed", "devil",
    "diabolical", "diarrhea", "dirty", "disgusting", "disorderliness", "dogshit", "down", "dry",
    "dryer", "dumbass", "enemy", "exchange", "expensive", "expired", "faded", "fentfolded",
    "fight", "filthy", "fine", "flat", "flavorless", "flies", "flooded", "fricking", "frozen",
    "fuck", "fuckass", "fucking", "full", "garage", "garbage", "gate", "ghosted", "gnats",
    "greasy", "gross", "hair", "hate", "hated", "hell", "hoe", "horrible", "ignored", "ill", "ink",
    "insane", "jam", "jammed", "kms", "lack", "late", "laundry", "leaking", "line", "lint", "lost",
    "lot", "loud", "lukewarm", "machine", "mean", "messy", "mf", "microwaved", "mid", "mildew",
    "missing", "mofo", "mold", "moldy", "money", "mushy", "musty", "nasty", "nausea", "nauseous",
    "no", "noisy", "offline", "op", "opened", "out", "overcharged", "overcooked", "overcrowded",
    "overdone", "overheated", "overpriced", "oversalted", "packed", "paper", "parking", "pathetic",
    "permit", "person", "pigs", "poison", "poisoning", "pressed", "pricey", "print", "printer",
    "printing", "queue", "rat", "rats", "raw", "reader", "receipt", "refund", "refunds", "return",
    "returned", "revolt", "ridiculous", "ripoff", "ripped", "roach", "roaches", "rotten",
    "rubbery", "rude", "ruined", "salty", "scam", "scan", "scanner", "scanning", "shit", "shitty",
    "shrank", "shrunk", "sick", "size", "sketchy", "slow", "smelly", "soaked", "soggy", "sold",
    "soldout", "spoiled", "spot", "spots", "stained", "stale", "starving", "steal", "sticky",
    "stinks", "stinky", "stole", "stolen", "stuck", "suicide", "sus", "tap", "terrible", "tf",
    "ticket", "ticketed", "toner", "torn", "tow", "towed", "trash", "unacceptable", "unc",
    "undercooked", "underdone", "underwhelmed", "unsafe", "unsatisfying", "unseasoned", "upset",
    "useless", "vending", "vile", "vomit", "vomiting", "wait", "waiting", "washer", "weird", "wet",
    "worst", "wrong", "wtf", "boycott", "confused", "chungus"
}

POS_WORDS = {
    "affordable", "amazing", "appreciate", "available", "awesome", "balanced", "bomb", "bussin",
    "clean", "clear", "clutch", "convenient", "crisp", "cute", "deal", "decent", "delicious",
    "delish", "discount", "dried", "drip", "dub", "durable", "easy", "efficient", "elite", "empty",
    "excellent", "fast", "filling", "fire", "fixed", "flavorful", "fresh", "friendly", "fye",
    "gas", "generous", "goated", "good", "great", "healthy", "hearty", "heat", "heaven", "helpful",
    "hits", "hot", "kind", "lit", "love", "loved", "nice", "nutritious", "open", "options",
    "organized", "peak", "perfect", "plenty", "portion", "portions", "quality", "quick",
    "reasonable", "reliable", "resolved", "responsive", "restocked", "safe", "sale", "satisfying",
    "scrumptious", "seasoned", "secure", "sharp", "slaps", "slay", "smacks", "smooth", "solid",
    "stocked", "tahnks", "tasty", "thank", "thanks", "variety", "w", "warm", "well", "working",
    "works", "yummy", "best"
}

# Extra weighting for strong phrases (add/remove as you want)
PHRASE_WEIGHTS = {
    "24/7": 1,
    "a**": -1,
    "hell": -1,
    "teasing":-1,
    "step it up": -1,
    "out of order": -2,
    "banger dinner": 4,
    "serving tiger testicles and coyote urine the rest of the time": -5,
    "fired": -2,
    "burnt": -5,
    "took away": -2,
    "inflation at": -2,
    "hate northeastern dining": -4,
    "so rude": -4,
    "fucking love": 5,
    "#ew": -2,
    "roach in": -4,
    "back in IV": 3,
    "diabolical": -2,
    "tasted off": -2,
    "see mold on the food": -5,
    "tastes like river water": -4,
    "miss the": 3,
    "missing the": 4,
    "er for food poisoning": -5,
    "not nu dining priding themselves about locally- sourced food then why does the dining hall butter have sysco written on them": -2,
    "phenomenal today": 5,
    "fries lowk bomb asf": 5,
    "does anyone know": -3,
    "balls": -3,
    "boycott": -2, 
    "good consistency": 3,
    "rats running around": -4,
    "can't do math": -3,
    "ugh": -1,
    "see this nonsense": -2,
    "cockroach": -3,
    "unfortunate": -2,
    "sucks so bad": -2,
    "confused look": -2,
    "criminal": -2,
    "clueless look": -2,
    "desert": -2,
    "absolute joke": -3,
    "yogurt is frozen": -3,
    "the concept of steast being your last meal": -3,
    "make it flawlessly": 5,
    "expert sandwich makers": 4,
    "hogging all the seats": -3,
    "feast at steast?": -1,
    "steast get your shit together": -2,
    "empty shelves": -3,
    "restaurants closed": -1,
    "highkey suck": -4,
    "A MISS": -3,
    "a miss": -2,
    "sold out": -1,
    "chicken so dry": -3,
    "out of hand": -3,
    "serving the same food everyday": -3,
    "chud ass fuckass fucking": -5,
    "lines at steast": -2,
    "budget is cut": -1,
    "buns": -1,
    "hair": -3,
    "petition to get wollys on uber eats": 3,
    "cancelling": -2,
    "severely lacking": -2,
    "ripped up and burnt": -3,
    "never have chicken ready": -2,
    "no grilled chicken no egg wites": -2,
    "steast food is ass": -3,
    "I could hunt and kill a chicken and still have it ready to eat before the workers at steast": -3,
    "actually bussin": 3,
    "actually delicious": 2,
    "#blessed": 4,
    "#notstarving": 3,
    "getting a wollys sandwich tomorrow cause I've earned one": 4,
    "rubbery": -4,
    "I do not trust": -2,
    "donuts lowkey slap": 5,
    "makes me believe in joy again": 5,
    "actually stocked": 2,
    "mouse caught": -3,
    "god bless": 4,
    "such a slut for steast breadsticks": 5,
    "underrated": 3,
    "best": 2,
    "all the machines are full": -2,
    "open": 0,
    "closed": -1,
    "allergy not labeled": -2,
    "app didn't work": -2,
    "app down": -2,
    "app is broken": -4,
    "app is confusing": -2,
    "appeal denied": -2,
    "apple pay worked": 2,
    "are you serious": -3,
    "ate my money": -2,
    "ate that": 0,
    "backordered textbook": -2,
    "bathroom is dirty": -3,
    "big l": 0,
    "big w": 0,
    "binding fell apart": -2,
    "binding was clean": 2,
    "book is damaged": -3,
    "booted my car": -5,
    "box destroyed": -2,
    "broken again": -2,
    "bruh moment": -3,
    "bug in my food": -5,
    "burnt my clothes": -4,
    "came out blurry": -2,
    "came out wet": -2,
    "cannot find": -4,
    "card reader broken": -2,
    "card reader not working": -2,
    "cashier was rude": -4,
    "caught an attitude": -2,
    "charged but didn't print": -2,
    "charged me twice": -2,
    "mouse spotted": -4,
    "charged twice": -2,
    "circled for 30 minutes": -2,
    "clean and organized": 2,
    "clean dining hall": 2,
    "clean garage": 2,
    "clean room": 2,
    "closed during class rush": -2,
    "closed early": -2,
    "closed early again": -2,
    "closed for no reason": -2,
    "closed when i needed it": -2,
    "clothes still wet": -4,
    "clutch at night": 2,
    "clutch before class": 2,
    "clutch during move-in": 2,
    "clutch during storm": 2,
    "clutch for finals": 2,
    "clutch for supplies": 4,
    "clutch late night": 2,
    "clutch on sunday": 2,
    "clutch service": 1,
    "cold drink": 2,
    "cold food": -2,
    "colors are off": -2,
    "could not find": -4,
    "couldn't find a spot": -3,
    "crash out": -3,
    "cross contamination": -2,
    "cut wrong": -2,
    "cycle ended early": -2,
    "damaged package": -3,
    "delayed again": -2,
    "delivered to wrong address": -2,
    "delivered to wrong building": -2,
    "didn't dispense": -3,
    "didn't drop": -2,
    "didn't dry": -2,
    "didn't find": -4,
    "didn't get an email": -2,
    "dirty cups": -3,
    "dirty plates": -3,
    "discount actually worked": 2,
    "do you actually have tastebuds": -2,
    "doesn't work": -2,
    "double charged": -2,
    "double swipe": -1,
    "dryer actually dried": 2,
    "dryer actually works": 2,
    "dryer ate my hoodie": -4,
    "dryer doesn't dry": -4,
    "dryer too hot": -2,
    "easy entry": 2,
    "easy payment": 2,
    "easy permit": 2,
    "easy pickup": 2,
    "easy return": 2,
    "easy to pay": 2,
    "elevator broken": -2,
    "email never sent": -2,
    "expired snack": -4,
    "explosive diarrhea": -5,
    "f***": -1,
    "fair price": 1,
    "fast line": 2,
    "fast turnaround": 2,
    "felt safe": 2,
    "file got cropped": -2,
    "fix that": -2,
    "flat soda": -2,
    "flies everywhere": -4,
    "flooded the floor": -3,
    "food poisoning": -5,
    "food was cold": -2,
    "food was dry": -2,
    "food was fire": 2,
    "food was stale": -2,
    "found a spot fast": 2,
    "found what i needed": 2,
    "fresh and hot": 2,
    "fresh food": 2,
    "gamble of": -2,
    "garage full": -2,
    "garage was full": -3,
    "gate is broken": -3,
    "gate worked": 2,
    "gate wouldn't open": -2,
    "gave me food poisoning": -2,
    "goated meal": 2,
    "good deals": 2,
    "good lighting": 2,
    "good options": 2,
    "good portions": 2,
    "good selection": 2,
    "good variety": 2,
    "google says open": -2,
    "got a refund fast": 2,
    "got a ticket": -4,
    "got my package fast": 2,
    "got ticketed": -4,
    "got towed": -5,
    "greasy af": -2,
    "great options": 2,
    "had it in stock": 2,
    "hair in my food": -4,
    "healthy options": 2,
    "helped me track it": 2,
    "helpful attendant": 2,
    "hidden fee": -2,
    "hits every time": 2,
    "hold mail messed up": -2,
    "hot and fresh": 2,
    "hours are trash": -2,
    "hours are wrong": -2,
    "hours make no sense": -2,
    "hours posted wrong": -2,
    "i hate it here": -3,
    "i'm crashing out": -3,
    "i'm done": -3,
    "i'm fuming": -3,
    "i'm heated": -3,
    "i'm pissed": -3,
    "i'm scared": -4,
    "i'm so annoyed": -3,
    "ice cold": -2,
    "ice everywhere": -2,
    "inventory incorrect": -2,
    "kiosk not working": -3,
    "lamination bubbled": -2,
    "laundry room disgusting": -2,
    "laundry was quick": 2,
    "leaking everywhere": -3,
    "left me on read": -2,
    "left stains": -3,
    "line moved fast": 2,
    "line out the door": -2,
    "line was insane": -2,
    "line wraps around": -3,
    "lint everywhere": -2,
    "lock in": -1,
    "long ass line": -3,
    "long line": -2,
    "long wait": -2,
    "lost my laundry": -4,
    "lost my order": -2,
    "fall off": -5,
    "lost package": -3,
    "lot full": -2,
    "machine ate my card": -2,
    "machine ate my clothes": -4,
    "machine ate my money": -4,
    "machine broken again": -1,
    "machines always full": -2,
    "machines down": -2,
    "machines were available": 2,
    "machines were free": 2,
    "made me rage": -3,
    "made me sick": -5,
    "main character": 0,
    "maintenance fixed it": 2,
    "manager was rude": -2,
    "meal swipe didn't work": -2,
    "menu is repetitive": -2,
    "menu lied": -2,
    "meter broken": -2,
    "mice at": -5,
    "microwaved vibes": -2,
    "missed my deadline": -4,
    "mold on": -5,
    "mold smell": -3,
    "smell so bad": -3,
    "needs seasoning": -2,
    "never again": -3,
    "never got a notification": -2,
    "worse than normal": -2,
    "pushing boulder": 2,
    "much oil": -2,
    "needs salt": -1,
    "unstable": -2,
    "gross": -2,
    "never got my package": -3,
    "slow": -3,
    "in shambles": -2,
    "shitting my guts out": -4,
    "cheese and crust the same color": -3,
    "send help": -3,
    "never works": -1,
    "no cap": 0,
    "no flavor": -2,
    "no gluten free": -2,
    "no halal options": -2,
    "no help": -2,
    "no issues": 2,
    "no machines available": -2,
    "no notification": -2,
    "no one answered": -2,
    "no open washers": -2,
    "no options": -2,
    "no pickup email": -2,
    "no refund option": -2,
    "no response": -2,
    "no seats": -3,
    "no signage": -2,
    "no spots": -3,
    "no vegan options": -2,
    "no vegetarian options": -2,
    "not available": -4,
    "not worth the swipe": -2,
    "notification was quick": 2,
    "options were solid": 2,
    "order never arrived": -2,
    "organized process": 2,
    "out of ink": -2,
    "out of options": -2,
    "out of order": -2,
    "out of paper": -2,
    "out of stock": -1,
    "out of toner": -2,
    "overcharged me": -3,
    "overpriced meal": -2,
    "overpriced snack": -2,
    "overpriced textbooks": -2,
    "overpriced establishment": -2,
    "package damaged": -2,
    "package is missing": -3,
    "package missing": -2,
    "package was opened": -4,
    "packed af": -2,
    "paid and still ticketed": -2,
    "paper jam": -3,
    "payment failed": -2,
    "perfectly cooked": 2,
    "permit not working": -3,
    "permit price is insane": -2,
    "pickup took forever": -2,
    "pickup was smooth": 2,
    "please help me": -2,
    "portion is tiny": -2,
    "portion too small": -2,
    "portion was tiny": -2,
    "price gouging": -3,
    "price is crazy": -3,
    "price is insane": -3,
    "prices are insane": -3,
    "print came out perfect": 2,
    "print queue stuck": -2,
    "printed perfectly": 2,
    "printer ate my assignment": -4,
    "printer is down": -2,
    "printer jam": -1,
    "printer out of order": -2,
    "prints came out blurry": -2,
    "processing forever": -2,
    "quality was amazing": 2,
    "quality was great": 2,
    "quick checkout": 2,
    "quick exchange": 2,
    "quick fix": 2,
    "quick line": 2,
    "quick service": 2,
    "quick snack": 2,
    "quick wash": 2,
    "ran out": -2,
    "ran out of food": -2,
    "random fee": -2,
    "rats at": -5,
    "raw chicken": -4,
    "raw inside": -3,
    "really nice": 2,
    "receipt missing": -2,
    "refund denied": -1,
    "refund me": -3,
    "refund quick": 1,
    "refund took forever": -3,
    "refund was easy": 2,
    "reprint was free": 2,
    "restock was fast": 2,
    "restock was solid": 2,
    "return denied": -2,
    "return process is annoying": -2,
    "return to sender": -2,
    "returned my package": -2,
    "returned to sender": -3,
    "rude at the desk": -2,
    "rude staff": -2,
    "ruined my clothes": -4,
    "s***": -1,
    "sale was fire": 2,
    "same day turnaround": 2,
    "same food every day": -2,
    "saved me": 2,
    "saved me at 2am": 3,
    "saved my assignment": 2,
    "saved my grade": 3,
    "say less": 0,
    "scanner not working": -2,
    "screen frozen": -2,
    "security was around": 2,
    "sent back": -3,
    "server down": -2,
    "shrank my clothes": -3,
    "shrunk my clothes": -2,
    "side quest": 0,
    "sign says open": -2,
    "signage was clear": 2,
    "sketchy at night": -2,
    "skill issue": 0,
    "small portion": -2,
    "smells bad": -2,
    "smells like": -2,
    "smells like mildew": -3,
    "smooth pickup": 2,
    "smooth process": 2,
    "snack got stuck": -3,
    "snack stuck": -2,
    "snow not cleared": -2,
    "so bland": -2,
    "so clutch": 2,
    "so fire": 2,
    "so good": 2,
    "so mad": -3,
    "so many options": 2,
    "so overpriced": -3,
    "soggy fries": -2,
    "sold out": -2,
    "someone stole my laundry": -4,
    "staff amazing": 1,
    "staff fixed it fast": 2,
    "staff found it": 2,
    "staff ignored me": -2,
    "staff saved me": 4,
    "staff useless": -1,
    "staff walked me through": 2,
    "staff was helpful": 2,
    "staff was mean": -2,
    "staff was nice": 2,
    "staff was rude": -2,
    "staff was super nice": 2,
    "stairs stink": -2,
    "stale bread": -2,
    "stale chips": -3,
    "still hungry": -2,
    "still wet": -2,
    "stocked and ready": 2,
    "stole my money": -2,
    "stressed me out": -3,
    "stressed the fuck out": -3,
    "stresses me out": -2,
    "stuck in queue": -2,
    "stuck item": -2,
    "super clean machines": 2,
    "super convenient": 1,
    "super friendly staff": 2,
    "super helpful": 3,
    "super helpful cashier": 2,
    "super helpful staff": 3,
    "super organized": 2,
    "system down": -2,
    "tables are dirty": -2,
    "taking forever": -2,
    "tap to pay not working": -2,
    "tap worked": 2,
    "tastes like cardboard": -3,
    "textbook backorder": -2,
    "they closed": -2,
    "they held it for me": 2,
    "they ignored me": -2,
    "this is insane": -3,
    "this is unacceptable": -3,
    "this is wild": -3,
    "this ruined my day": -3,
    "this slaps": 2,
    "ticketed for no reason": -2,
    "tiny portions": -2,
    "too crowded": -2,
    "too expensive": -1,
    "took 6+ days to process": -2,
    "took ages": -2,
    "took forever": -2,
    "took forever to print": -2,
    "took mad long": -2,
    "took my money": -2,
    "touch grass": 0,
    "tow threat": -2,
    "tow truck": -3,
    "unfair ticket": -2,
    "unsafe at night": -4,
    "unsafe garage": -2,
    "very clean": 2,
    "waited forever": -2,
    "warm soda": -2,
    "washer ate my clothes": -4,
    "washer didn't drain": -4,
    "waste of time": -1,
    "website broken": -2,
    "website down": -2,
    "website says open": -2,
    "well lit garage": 2,
    "what the actual": -3,
    "why is it so expensive": -2,
    "worked first try": 2,
    "worked perfectly": 2,
    "works perfectly": 1,
    "worth it": 2,
    "worth the swipe": 2,
    "wrong book": -3,
    "wrong edition": -2,
    "wrong person picked it up": -4,
    "wrong size": -2,
    "wrong size print": -2,
    "☠️": -2,
    "⚠️": -2,
    "✅": 2,
    "✨": 2,
    "❌": -2,
    "❤️": 2,
    "⭐": 2,
    "🌟": 2,
    "👍": 2,
    "👎": -2,
    "👏": 2,
    "💀": -2,
    "💯": 2,
    "🔥": 2,
    "🗑️": -2,
    "😁": 2,
    "😄": 2,
    "😊": 2,
    "😋": 2,
    "😍": 2,
    "😎": 2,
    "😒": -2,
    "😔": -2,
    "😞": -2,
    "😡": -2,
    "😢": -2,
    "😤": -2,
    "😫": -2,
    "😬": -2,
    "😭": -2,
    "😮‍💨(bad)": -2,
    "😮‍💨(good)": 2,
    "🙂": 2,
    "🙄": -2,
    "🙌": 2,
    "🚫": -2,
    "🤝": 2,
    "🤢": -2,
    "🤬": -2,
    "🤮": -2,
    "🥰": 2,
    "🥳": 2
}

NEGATIONS = {
    "not", "no", "never", "hardly", "barely", "dont", "don't", "isnt", "isn't", "wasnt", "wasn't",
    "can't", "cannot", "won't", "aint", "ain't", "didnt", "didn't", "doesnt", "doesn't",
    "havent", "haven't", "hasnt", "hasn't", "without", "zero", "none"
}

def _tokenize(text: str) -> list[str]:
    # keep words, @handles, and simple contractions
    return re.findall(r"[A-Za-z@']+", (text or "").lower())


def custom_sentiment(title: str, comment: str) -> tuple[float, str, int]:
    """
    More-sensitive lexicon sentiment:
    - word hits add +/- points (stronger weights)
    - phrase hits add extra weighting
    - negation flips the next 2 tokens (more realistic)
    - normalize to compound in [-1,1] with a tighter divisor so results spread
    - map to label + csat 1..5
    """
    text = f"{title} {comment}".strip().lower()
    if not text:
        return 0.0, "Neutral", 3

    score = 0

    # phrase weights first
    for phrase, w in PHRASE_WEIGHTS.items():
        if phrase in text:
            score += w

    tokens = _tokenize(text)

    # handle negation flipping for the next 2 tokens (was 1)
    negate_next = 0
    for t in tokens:
        if t in NEGATIONS:
            negate_next = 2
            continue

        # stronger per-word weight (was +/-1)
        if t in POS_WORDS:
            score += (-2 if negate_next else 2)
        elif t in NEG_WORDS:
            score += (2 if negate_next else -2)

        if negate_next:
            negate_next -= 1

    # normalize score to [-1, 1] using a tighter divisor for more spread (was / 8.0)
    compound = max(-1.0, min(1.0, score / 3.0))

    # label thresholds (slightly wider neutral band to avoid noisy flips)
    if compound >= 0.20:
        label = "Positive"
    elif compound <= -0.20:
        label = "Negative"
    else:
        label = "Neutral"

    # CSAT mapping: -1 -> 1, 0 -> 3, +1 -> 5
    csat = int(round(((compound + 1) / 2) * 4 + 1))
    csat = max(1, min(5, csat))

    return compound, label, csat
     
# ------------------------------------------------------------
# Flask App
# ------------------------------------------------------------
app = Flask(__name__, template_folder=TEMPLATES_DIR, static_folder=STATIC_DIR)
ensure_csv_exists()
 
@app.get("/brand-logo")
def brand_logo():
    """
    Serves the logo file that lives in PROJECT ROOT:
    /NU_FEEDBACK_CAPTURE/NEU_Branding.jpg.webp
    """
    return send_from_directory(PROJECT_ROOT, "NEU_Branding.jpg.webp")
 
@app.get("/")
def home():
    return render_template("index.html")
 
@app.get("/api/rows")
def api_rows():
    return jsonify({"rows": read_rows()})
 
@app.post("/api/upload")
def api_upload():
    if "file" not in request.files:
        return jsonify({"error": "Missing file"}), 400
 
    service = (request.form.get("service") or "").strip()
    source = (request.form.get("source") or "").strip()
    if not service or not source:
        return jsonify({"error": "Missing service or source"}), 400
 
    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "Empty filename"}), 400
 
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        return jsonify({"error": "Upload a PNG/JPG/WEBP image"}), 400
 
    image_filename = f"{uuid.uuid4().hex}{ext}"
    image_path = os.path.join(UPLOAD_DIR, image_filename)
    file.save(image_path)
 
    raw_text = ocr_image(image_path)
 
    user_guess = parse_user(raw_text)
    rating_guess = parse_rating(raw_text)
    title_guess, comment_guess = parse_title_comment(raw_text)
 
    # Optional overrides
    user_override = (request.form.get("user") or "").strip()
    rating_override = (request.form.get("rating") or "").strip()
    title_override = (request.form.get("title") or "").strip()
    comment_override = (request.form.get("comment") or "").strip()
 
    title_final = title_override or title_guess
    comment_final = comment_override or comment_guess
 
    compound, label, csat = custom_sentiment(title_final, comment_final)
 
    row = {
        "id": uuid.uuid4().hex,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "service": service,
        "source": source,
        "user": user_override or user_guess,
        "title": title_final,
        "rating": rating_override or rating_guess,
        "comment": comment_final,
        "sentiment_compound": f"{compound:.4f}",
        "sentiment_label": label,
        "csat_score": str(csat),
        "image_filename": image_filename,
        "raw_text": raw_text,
    }
 
    append_row(row)
    return jsonify({"ok": True, "row": row})
 
if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)