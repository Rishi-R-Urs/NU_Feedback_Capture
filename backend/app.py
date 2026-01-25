# Activate system: python backend/app.py

import os
import csv
import uuid
import re
from datetime import datetime, timezone

from flask import Flask, request, jsonify, render_template, send_from_directory
from PIL import Image
import pytesseract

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
# Sentiment + CSAT (Custom dictionary / keyword scoring)
# ------------------------------------------------------------

# 50–60 common student words/phrases across dining, laundry, mail, bookstore, facilities
NEG_WORDS = {
    # strong negative / profanity
    "fuck", "fucking", "fuckass", "shit", "shitty", "bullshit", "wtf", "tf", "damn", "hell", "ass",
    "hate", "hated", "horrible", "terrible", "awful", "worst", "disgusting",
    "gross", "nasty", "vile", "trash", "garbage", "ridiculous", "pathetic",
    "unacceptable", "insane", "crazy", "scam", "ripoff", "overpriced", "chud", "chunc", "unc", "chopped",
    "enemy", "op", "F***", "a**", "fricking", "wrong", "complaints", "lack", "underwhelmed", "upset",
    "disorderliness", "explain", "mf", "mofo", "dogshit", "hoe", "bitch", "bitchass", "dumbass",
    # health / safety
    "poison", "poisoning", "sick", "ill", "vomit", "vomiting", "nausea", "nauseous",
    "diarrhea", "mold", "moldy", "raw", "undercooked", "stale", "spoiled", "rotten",
    "burnt", "cold", "greasy", "rat", "dirty",
    # service / ops
    "rude", "mean", "useless", "broken", "dirty", "filthy", "smelly", "stinks",
    "slow", "late", "missing", "lost", "steal", "stolen", "charge", "charged",
    "refund", "refunds", "queue", "line", "wait", "waiting", "ignored", "mid",
    # laundry/mail specific
    "wet", "soaked", "shrunk", "ruined", "jammed", "clogged", "flooded", "leaking",
    "package", "packages", "delayed", "delay", "returned"
}

POS_WORDS = {
    "good", "great", "awesome", "amazing", "solid", "decent", "nice", "love",
    "loved", "friendly", "helpful", "kind", "quick", "fast", "clean", "fresh",
    "tasty", "delicious", "yummy", "hot", "warm", "reliable", "smooth", "easy",
    "efficient", "resolved", "fixed", "thanks", "thank", "appreciate", "perfect",
    "excellent", "clutch", "goated", "peak", "slay", "gas"
}

# Extra weighting for strong phrases (add/remove as you want)
PHRASE_WEIGHTS = {
    "food poisoning": -1,
    "made me sick": -1,
    "undercooked": -2,
    "raw chicken": -4,
    "moldy": -3,
    "lost package": -3,
    "never again": -3,
    "long line": -3,
    "so overpriced": -2,
    "crash out": -2,
    "worth it": +2,
    "super helpful": +3,
    "really nice": +2,
    "very clean": +2
}

NEGATIONS = {"not", "no", "never", "hardly", "barely", "dont", "don't", "isnt", "isn't", "wasnt", "wasn't"}

def _tokenize(text: str) -> list[str]:
    # keep words, @handles, and simple contractions
    return re.findall(r"[A-Za-z@']+", (text or "").lower())

def custom_sentiment(title: str, comment: str) -> tuple[float, str, int]:
    """
    Simple lexicon sentiment:
    - word hits add +/- points
    - phrase hits add extra weighting
    - convert to compound in [-1,1]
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

    # handle negation flipping for the next 1 token
    negate_next = 0
    for t in tokens:
        if t in NEGATIONS:
            negate_next = 1
            continue

        if t in POS_WORDS:
            score += (-1 if negate_next else 1)
        elif t in NEG_WORDS:
            score += (1 if negate_next else -1)

        if negate_next:
            negate_next = 0

    # normalize score to [-1, 1] using a soft cap
    # (increase divisor if you see too many extremes)
    compound = max(-1.0, min(1.0, score / 8.0))

    # label thresholds (tweak if needed)
    if compound >= 0.10:
        label = "Positive"
    elif compound <= -0.10:
        label = "Negative"
    else:
        label = "Neutral"

    # same CSAT mapping as before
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
