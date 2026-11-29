"""
Prescription processing

    image -> text (Tesseract) -> closest medicine name in the database
          -> keep the match only if the similarity is high enough

Rules
-----
* A line is only matched to a medicine if its similarity score is at least
  MIN_MATCH_SCORE (default 70, out of 100). Hospital names, addresses, phone
  numbers etc. score far below that and are simply ignored.
* A line that clearly *is* a medicine row (it has a dose pattern like 1-0-1)
  but matches nothing is still saved, with no medicine chosen, so the
  pharmacist can see it.
* Works with any file storage (local disk or Cloudinary).
* On a real failure the reason is stored in `extracted_text`.
"""

import io
import logging
import os
import re

import pytesseract
from django.conf import settings
from PIL import Image, ImageOps
from rapidfuzz import fuzz

from .models import Medicine, PrescriptionMedicine

logger = logging.getLogger(__name__)

# Optional (Windows, if Tesseract is not on PATH), in settings.py:
#   TESSERACT_CMD = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
_tesseract_cmd = getattr(settings, "TESSERACT_CMD", "") or os.environ.get("TESSERACT_CMD", "")
if _tesseract_cmd:
    pytesseract.pytesseract.tesseract_cmd = _tesseract_cmd

# Below this similarity (0-100) the medicine is NOT chosen.
# Raise it to be stricter, lower it to be more forgiving.
MIN_MATCH_SCORE = getattr(settings, "MEDICINE_MATCH_MIN_SCORE", 70)

# Two lines are merged into one medicine only if both match it this well.
MERGE_SCORE = 85


# ============================================================
# 1. Image -> text
# ============================================================

def _load_image(field_file):
    """Read the upload through Django's storage API and return an RGB image."""

    field_file.open("rb")
    try:
        data = field_file.read()
    finally:
        field_file.close()

    image = Image.open(io.BytesIO(data))
    image = ImageOps.exif_transpose(image)  # phone photos are often rotated via EXIF

    if image.mode in ("RGBA", "LA", "P"):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        return background

    return image.convert("RGB")


def _otsu_threshold(gray):
    hist = gray.histogram()
    total = sum(hist)
    sum_all = sum(i * h for i, h in enumerate(hist))
    sum_b, w_b, best, threshold = 0, 0, 0, 127

    for i in range(256):
        w_b += hist[i]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += i * hist[i]
        between = w_b * w_f * (sum_b / w_b - (sum_all - sum_b) / w_f) ** 2
        if between > best:
            best, threshold = between, i

    return threshold


def _ocr_variants(image):
    """(image, tesseract mode) attempts, cleanest first."""

    resample = getattr(Image, "Resampling", Image).LANCZOS

    w, h = image.size
    scale = min(2400 / max(w, h), 3.0)   # text a good size for Tesseract

    if abs(scale - 1.0) > 0.05:
        image = image.resize((max(1, int(w * scale)), max(1, int(h * scale))), resample)

    gray = ImageOps.autocontrast(ImageOps.grayscale(image), cutoff=1)

    yield gray, 6   # one uniform block of text: best for lists and tables
    yield gray, 3   # automatic layout

    threshold = _otsu_threshold(gray)
    yield gray.point(lambda p: 255 if p > threshold else 0), 6


def _word_count(text):
    return len(re.findall(r"[A-Za-z]{3,}", text))


def extract_text(field_file):
    """
    OCR the prescription. Stops at the first attempt that reads enough words
    (OCR is the slow part); otherwise keeps the attempt with the most words.
    """

    image = _load_image(field_file)

    best_text, best_count, last_error = "", -1, None

    for variant, psm in _ocr_variants(image):
        try:
            text = pytesseract.image_to_string(
                variant, lang="eng", config=f"--oem 3 --psm {psm}"
            )
        except pytesseract.pytesseract.TesseractNotFoundError:
            raise RuntimeError(
                "Tesseract is not installed or not on PATH. "
                "Install it, or set TESSERACT_CMD in settings.py."
            )
        except Exception as e:
            last_error = e
            logger.warning("OCR attempt (psm %s) failed: %s", psm, e)
            continue

        count = _word_count(text)

        if count > best_count:
            best_text, best_count = text, count

        if count >= 12:
            break

    if best_count < 0:
        raise RuntimeError(f"OCR failed on every attempt: {last_error}")

    return best_text.replace("\x00", "")


# ============================================================
# 2. Header fields (doctor, hospital, patient...) - best effort
# ============================================================

def extract_header_fields(text):

    fields = {
        "doctor_name": "", "hospital_name": "", "op_number": "",
        "prescription_date": "", "patient_name": "", "age": "",
        "address": "", "diagnosis": "",
    }

    lines = [line.strip() for line in text.splitlines() if line.strip()]

    for line in lines[:10]:
        if "hospit" in line.lower() and not fields["hospital_name"]:
            fields["hospital_name"] = line
        if re.match(r"^Dr\.?\s", line, re.IGNORECASE) and not fields["doctor_name"]:
            fields["doctor_name"] = line

    def find(pattern):
        match = re.search(pattern + r"\s*[:\-]?\s*(.+)", text, re.IGNORECASE)
        return match.group(1).strip() if match else ""

    fields["op_number"] = find(r"OP\s*Number")
    fields["prescription_date"] = find(r"(?<!OP )\bDate\b")
    fields["patient_name"] = find(r"(?<!Brand )\bName\b")
    fields["age"] = find(r"\bAge\b")
    fields["address"] = find(r"\bAddress\b")
    fields["diagnosis"] = find(r"DIAGNOSIS")

    stop = r"\b(?:Age|Gender|Sex|Date|DOB|Address|Name|Phone|Email|Diagnosis)\b"

    for key in ("op_number", "prescription_date", "patient_name", "age", "address", "diagnosis"):
        fields[key] = re.split(stop, fields[key], flags=re.IGNORECASE)[0].strip(" :\n-")

    return fields


# ============================================================
# 3. Matching text to the Medicine table
# ============================================================

_FORM_WORDS = {
    "tab", "tabs", "tablet", "tablets", "cap", "caps", "capsule", "capsules",
    "syrup", "syp", "susp", "suspension", "inj", "injection", "drop", "drops",
    "cream", "lotion", "gel", "spray", "rotacaps", "rotacap", "sachet",
    "oint", "ointment", "mg", "mcg", "ml", "gm", "iu",
}

# "1-0-1" dosing. OCR often reads 0 as O and 1 as I or l.
_FREQ_RE = re.compile(r"\b[0-9OoIl]\s*[-\u2013]\s*[0-9OoIl]\s*[-\u2013]\s*[0-9OoIl]\b")


def _is_filler(word):
    """TAB / CAP / MG ... and OCR-glued versions such as 'MGTAB' or 'MGTAD'."""

    word = word.strip(".,-")

    if word in _FORM_WORDS:
        return True

    if len(word) >= 4 and word.isalpha():
        return any(fuzz.ratio(word, glued) >= 80 for glued in ("mgtab", "mgcap", "mgtablet"))

    return False


def clean_name(name):
    """
    Normalise a medicine name for comparison (used for BOTH the OCR text and
    the database names): lower case, no TAB/CAP/MG filler, "500 mg" -> "500".
    Strengths and SR/OD/XR/DSR are kept - they identify the product.
    """

    name = (name or "").lower()
    name = re.sub(r"[*_~|\[\]{}<>()]+", " ", name)
    name = name.replace("+", " + ")
    name = re.sub(r"(\d)\s*(?:mg|mcg|ml|gm|iu)\b", r"\1", name)
    name = re.sub(r"[^a-z0-9./+%\- ]", " ", name)

    words = [w for w in name.split() if not _is_filler(w)]

    return re.sub(r"\s+", " ", " ".join(words)).strip()


def _compact(text):
    return re.sub(r"[^a-z0-9]", "", text)


def _numbers(text):
    return set(re.findall(r"\d+(?:\.\d+)?", text))


def _similarity(a, b):
    """0-100. Compares word-by-word AND with spaces/punctuation removed, so
    'LOSAR25MG' and 'Losar 25 mg' still agree."""

    if not a or not b:
        return 0.0

    return max(
        fuzz.token_sort_ratio(a, b),
        fuzz.ratio(_compact(a), _compact(b)),
    )


def _load_index():
    """Every medicine (including substitutes), names pre-cleaned once."""

    index = []

    for medicine in Medicine.objects.all():
        brand = clean_name(medicine.medicine_name)
        if not brand:
            continue
        index.append({
            "medicine": medicine,
            "brand": brand,
            "generic": clean_name(medicine.generic_name),
        })

    return index


def _score(query, hint, entry):
    """Similarity of an OCR name (and optional composition hint) to one medicine."""

    brand_score = _similarity(query, entry["brand"])

    # Same brand text but a different strength is a different product.
    q_nums, b_nums = _numbers(query), _numbers(entry["brand"])
    if q_nums and b_nums and not (q_nums & b_nums):
        brand_score *= 0.85

    score = brand_score

    if entry["generic"]:
        # The line may be a generic name, or the composition printed under
        # the brand can confirm / rescue a brand that was misread.
        score = max(score, 0.9 * _similarity(query, entry["generic"]))
        if hint:
            score = max(score, 0.9 * _similarity(hint, entry["generic"]))

    return score


def _best_match(query, hint, index):
    """(medicine, score) for the closest medicine. Prefers in-stock on ties."""

    best, best_score = None, 0.0

    for entry in index:
        score = _score(query, hint, entry)
        medicine = entry["medicine"]

        better = score > best_score + 1e-9
        tie = abs(score - best_score) <= 1e-9 and best is not None \
            and medicine.available and not best.available

        if better or tie:
            best, best_score = medicine, score

    return best, round(best_score, 1)


def match_medicine(ocr_name, ocr_generic_name=""):
    """
    Closest database medicine for one OCR name.
    Returns (medicine, score). If the score is below MIN_MATCH_SCORE the
    medicine is NOT chosen: (None, score).
    """

    index = _load_index()

    if not index:
        return None, 0.0

    medicine, score = _best_match(
        clean_name(ocr_name), clean_name(ocr_generic_name), index
    )

    if score < MIN_MATCH_SCORE:
        return None, score

    return medicine, score


def _parse_line(line):
    """Split one OCR line into the name part and its dose / days / quantity."""

    # leading "1.", "2)", "- ", "1 " numbering (but not "2.5 mg")
    line = re.sub(
        r"^\s*(?:[\-\*\u2022\u00b7]+\s*|\d{1,2}\s*[\.\)\:](?!\d)\s*|\d{1,2}\s*[_|~]+\s*|\d{1,2}\s+(?=[A-Za-z]))",
        "", line,
    )

    frequency = duration = quantity = ""
    match = _FREQ_RE.search(line)

    if match:
        frequency = match.group(0).replace(" ", "")
        frequency = frequency.replace("O", "0").replace("o", "0")
        frequency = frequency.replace("I", "1").replace("l", "1")

        name_part, tail = line[:match.start()], line[match.end():]

        days = re.search(r"\d+\s*(?:days?|weeks?|months?)\b", tail, re.IGNORECASE)
        numbers = re.findall(r"\d+", tail)

        if days:
            duration = days.group(0)
        elif len(numbers) >= 2:
            duration, quantity = numbers[0], numbers[1]
        elif len(numbers) == 1:
            duration = numbers[0]
    else:
        name_part = line
        days = re.search(r"\b\d+\s*(?:days?|weeks?|months?)\b", line, re.IGNORECASE)
        if days:
            duration = days.group(0)
            name_part = line[:days.start()] + " " + line[days.end():]

    name_part = re.sub(r"[*_~|]+", " ", name_part)
    name_part = re.sub(r"\s+", " ", name_part).strip(" -:;,.")

    return {
        "name": name_part, "frequency": frequency,
        "duration": duration, "quantity": quantity,
        "is_medicine_row": bool(frequency),
    }


def match_prescription_text(text):
    """
    OCR text -> list of medicines:
    [{extracted_name, generic_name, frequency, duration, quantity,
      confidence_score, medicine (or None)}]
    """

    index = _load_index()

    if not index:
        return []

    # ---- 1. lines -> candidates ----
    candidates = []

    for raw in text.splitlines():

        line = raw.strip()

        if not line:
            continue

        # "(ASPIRIN 75 MG + ...)" printed under a brand = its composition
        if re.match(r"^[^A-Za-z0-9(]*\(", line) and candidates:
            candidates[-1]["hint"] = clean_name(line)
            continue

        parsed = _parse_line(line)
        query = clean_name(parsed["name"])

        letters = len(re.findall(r"[a-z]", query))
        symbols = len(re.sub(r"\s", "", query))

        # skip phone numbers, dates, page furniture: too few letters
        if letters < 3 or letters < 0.5 * symbols:
            continue

        parsed.update(query=query, hint="")
        candidates.append(parsed)

    # ---- 2. closest medicine for each candidate ----
    results = []

    for c in candidates:

        medicine, score = _best_match(c["query"], c["hint"], index)

        if medicine is not None and score >= MIN_MATCH_SCORE:
            chosen = medicine                      # good match: choose it
        elif c["is_medicine_row"]:
            chosen = None                          # a medicine row, no good match
        else:
            continue                               # not a medicine: ignore it

        results.append({
            "extracted_name": c["name"],
            "generic_name": c["hint"],
            "frequency": c["frequency"],
            "duration": c["duration"],
            "quantity": c["quantity"],
            "confidence_score": score,
            "medicine": chosen,
        })

    # ---- 3. merge duplicate strong matches (e.g. brand line + composition) ----
    merged, seen = [], {}

    for item in results:

        medicine = item["medicine"]

        if medicine is None or item["confidence_score"] < MERGE_SCORE:
            merged.append(item)
            continue

        position = seen.get(medicine.pk)

        if position is None:
            seen[medicine.pk] = len(merged)
            merged.append(item)
        elif item["confidence_score"] > merged[position]["confidence_score"]:
            merged[position] = item

    return merged


def get_alternatives(medicine):
    """Substitutes listed for a medicine, each with its availability."""

    if not medicine:
        return []

    return [
        {
            "id": link.alternative_medicine_id,
            "medicine_name": link.alternative_medicine.medicine_name,
            "available": link.alternative_medicine.available,
            "reason": link.reason,
        }
        for link in medicine.alternatives.select_related("alternative_medicine")
    ]


# ============================================================
# 4. Saving results
# ============================================================

def _fit(model_or_obj, field_name, value):
    """Trim a string to the field's max_length; None if the field doesn't exist."""

    try:
        field = model_or_obj._meta.get_field(field_name)
    except Exception:
        return None

    value = "" if value is None else str(value).strip()
    max_len = getattr(field, "max_length", None)

    return value[:max_len] if max_len else value


def _assign(obj, **values):
    for name, value in values.items():
        fitted = _fit(obj, name, value)
        if fitted is not None:
            setattr(obj, name, fitted)


def _create_prescription_medicine(prescription, item):

    values = {
        "prescription": prescription,
        "medicine": item["medicine"],
        "extracted_name": item["extracted_name"],
        "generic_name": item["generic_name"],
        "frequency": item["frequency"],
        "duration": item["duration"],
        "quantity": item["quantity"],
        "confidence_score": item["confidence_score"],
        "pharmacist_verified": False,
    }

    existing = {f.name for f in PrescriptionMedicine._meta.get_fields()}
    kwargs = {}

    for key, value in values.items():
        if key not in existing:
            continue  # model has no such column: skip it rather than crash
        if isinstance(value, str):
            value = _fit(PrescriptionMedicine, key, value)
        kwargs[key] = value

    PrescriptionMedicine.objects.create(**kwargs)


def _process(prescription):

    text = extract_text(prescription.prescription_file)

    if not text.strip():
        raise ValueError("No readable text was found in the image.")

    prescription.extracted_text = text

    try:
        header = extract_header_fields(text)
    except Exception:
        logger.exception("Header extraction failed for prescription %s", prescription.pk)
        header = {}

    _assign(
        prescription,
        doctor_name=header.get("doctor_name"),
        hospital_name=header.get("hospital_name"),
        op_number=header.get("op_number"),
        prescription_date=header.get("prescription_date"),
        diagnosis=header.get("diagnosis"),
    )

    patient = prescription.patient

    if patient:
        if header.get("patient_name") and not patient.name:
            _assign(patient, name=header["patient_name"])
        if header.get("age"):
            _assign(patient, age=header["age"])
        if header.get("address"):
            _assign(patient, address=header["address"])
        patient.save()

    try:
        items = match_prescription_text(text)
    except Exception:
        logger.exception("Medicine matching failed for prescription %s", prescription.pk)
        items = []

    prescription.medicines.all().delete()

    for item in items:
        try:
            _create_prescription_medicine(prescription, item)
        except Exception:
            logger.exception("Could not save medicine line %r", item.get("extracted_name"))

    prescription.status = "completed"
    prescription.save()


def process_prescription_full(prescription):
    """
    Entry point for the API view and the management command. Never raises.
    On failure: status "failed", reason written to prescription.extracted_text.
    """

    prescription.status = "processing"
    prescription.save()

    try:
        _process(prescription)
    except Exception as e:
        logger.exception("Prescription %s failed", prescription.pk)
        prescription.status = "failed"
        prescription.extracted_text = f"[processing error] {type(e).__name__}: {e}"
        prescription.save()

    return prescription