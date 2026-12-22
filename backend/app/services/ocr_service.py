import io
import re
from typing import Dict, Any, List, Optional, Tuple
from PIL import Image, ImageOps
import pypdfium2 as pdfium

try:
    import pytesseract
except ImportError:
    pytesseract = None

# Tesseract reads Gujarati and Hindi; RapidOCR's default model does not.
TESS_LANGS = {"gu": ("guj", "eng"), "hi": ("hin", "eng"), "en": ("eng",)}
MAX_SIDE = 2200      # keeps memory low on small servers
MAX_PDF_PAGES = 3

# Gujarati and Devanagari digits -> 0-9
DIGITS = str.maketrans("૦૧૨૩૪૫૬૭૮૯०१२३४५६७८९", "01234567890123456789")
LETTERS = r"[A-Za-z\u0900-\u097F\u0A80-\u0AFF]{2,}"
SURVEY_VALUE = (
    r"^(?=.*\d)[0-9A-Za-z\u0900-\u097F\u0A80-\u0AFF]+"
    r"(?:[/\-][0-9A-Za-z\u0900-\u097F\u0A80-\u0AFF]+)*$"
)

_rapid_engine = None

LABEL_NOISE = re.compile(
    r"^(?:district|taluka|tehsil|ward|village(?:\s*code\s*/\s*name)?|survey\s*(?:no|number)?|"
    r"khasra\s*(?:no|number)?|khata\s*(?:no|number)?|owner\s*(?:name)?|occupant|"
    r"khatedar|area(?:\s*in\s*sq\.?m)?|land\s*(?:type|use\s*/\s*crop)|tenure(?:\s*type)?|"
    r"assessment(?:\s*\(akar\))?|remarks(?:\s*/\s*details)?|encumbrance\s*/\s*loan|"
    r"જિલ્લો|તાલુકો|ગામ|સર્વે|ખાતા|ખાતેદાર|ક્ષેત્રફળ|આકાર|सत्ताप्रकार|जिला|तहसील|ग्राम|खसरा|खातेदार|क्षेत्रफल)\s*[:/\-]?\s*$",
    re.IGNORECASE,
)


def _clean_text(text: str) -> str:
    return re.sub(r"^[\s:\-\|]+|[\s:\-\|]+$", "", text).strip()


def _is_noise(text: str) -> bool:
    t = _clean_text(text)
    if not t or len(t) < 2:
        return True
    return bool(LABEL_NOISE.match(t))


def _find_value_spatial(
    items: List[Dict[str, Any]],
    label_regex: str,
    value_validator: Optional[str] = None,
) -> Optional[str]:
    pat = re.compile(label_regex, re.IGNORECASE)

    for idx, item in enumerate(items):
        txt = item["text"].strip()

        inline = re.search(rf"(?:{label_regex})[^:\-\n\d]*[:\-]\s*(.+)$", txt, re.IGNORECASE)
        if inline:
            val = _clean_text(inline.group(1))
            if not _is_noise(val):
                if not value_validator or re.search(value_validator, val, re.IGNORECASE):
                    return val

        if pat.search(txt) and item.get("has_box"):
            lx, ly = item["cx"], item["cy"]
            candidates: List[Tuple[float, str]] = []

            for j, other in enumerate(items):
                if j == idx or not other.get("has_box"):
                    continue
                otxt = _clean_text(other["text"])
                if _is_noise(otxt):
                    continue
                if value_validator and not re.search(value_validator, otxt, re.IGNORECASE):
                    continue

                dx = other["cx"] - lx
                dy = other["cy"] - ly

                if abs(dy) <= 40 and dx > 15:
                    candidates.append((abs(dy) * 3 + dx * 0.2, otxt))
                elif abs(dx) <= 100 and 10 < dy <= 80:
                    candidates.append((dy * 2 + abs(dx), otxt))

            if candidates:
                candidates.sort(key=lambda x: x[0])
                return candidates[0][1]

    return None


def _find_value_sequential(
    lines: List[str],
    label_regex: str,
    value_validator: Optional[str] = None,
) -> Optional[str]:
    pat = re.compile(label_regex, re.IGNORECASE)
    for idx, line in enumerate(lines):
        txt = line.strip()

        inline = re.search(rf"(?:{label_regex})[^:\-\n\d]*[:\-]\s*(.+)$", txt, re.IGNORECASE)
        if inline:
            val = _clean_text(inline.group(1))
            if not _is_noise(val) and (not value_validator or re.search(value_validator, val, re.IGNORECASE)):
                return val

        found = pat.search(txt)
        if found:
            rest = _clean_text(txt[found.end():]).lstrip(". ")
            if rest and value_validator in (SURVEY_VALUE, r"\d"):
                if value_validator == SURVEY_VALUE:
                    rest = rest.split()[0]
                elif not rest[0].isdigit():
                    rest = ""
                if rest and re.search(value_validator, rest):
                    return rest

            for offset in range(1, 5):
                if idx + offset < len(lines):
                    cand = _clean_text(lines[idx + offset])
                    if not cand or _is_noise(cand):
                        continue
                    if not value_validator or re.search(value_validator, cand, re.IGNORECASE):
                        return cand
    return None


def _extract_field(
    items: List[Dict[str, Any]],
    lines: List[str],
    label_regex: str,
    value_validator: Optional[str] = None,
) -> Optional[str]:
    return _find_value_spatial(items, label_regex, value_validator) or _find_value_sequential(
        lines, label_regex, value_validator
    )


def _parse_area_string(text: str) -> Optional[float]:
    """Parses Ha-Are-Sq.m (e.g. 1-02-50) or explicit units (sq.m, guntha, vigha, acre) into Sq.m."""
    # 1. Explicit sq.m / guntha / vigha / acre
    unit_match = re.search(
        r"(\d+(?:\.\d+)?)\s*(sq\.?\s*m|sqm|ચો\.\s*મી|चौ\.\s*मी|वर्ग\s*मीटर|guntha|ગુંઠા|vigha|વીઘા|acre|એકર)",
        text,
        re.IGNORECASE,
    )
    if unit_match:
        val = float(unit_match.group(1))
        unit = unit_match.group(2).lower()
        if "guntha" in unit or "ગુંઠા" in unit:
            return round(val * 101.17, 2)
        if "vigha" in unit or "વીઘા" in unit:
            return round(val * 1618.7, 2)
        if "acre" in unit or "એકર" in unit:
            return round(val * 4046.86, 2)
        return round(val, 2)

    # 2. Hectare-Are-Sqm (e.g., 1-02-50 or 0-50-00) — ignores 4-digit years like 2026
    ha_are_match = re.search(r"\b(\d{1,3})\s*[\-\.]\s*(\d{1,2})\s*[\-\.]\s*(\d{1,2}(?:\.\d+)?)\b", text)
    if ha_are_match:
        ha = float(ha_are_match.group(1))
        are = float(ha_are_match.group(2))
        sqm = float(ha_are_match.group(3))
        # Reject date patterns where third group is >= 1900 or > 99
        if sqm < 100 and are < 100:
            return round(ha * 10000.0 + are * 100.0 + sqm, 2)

    return None


def parse_land_fields(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    items = [{**it, "text": it["text"].translate(DIGITS)} for it in items]
    lines = [it["text"].strip() for it in items if it["text"].strip()]
    full_text = "\n".join(lines)

    # 1. Survey / Khasra Number
    survey_number = _extract_field(
        items,
        lines,
        r"Survey\s*(?:Number|No\.?)?|Khasra\s*(?:Number|No\.?)?|સર્વે\s*નંબર|સર્વે\s*નં\.?|ખસરા|खसरा",
        SURVEY_VALUE,
    )
    if not survey_number:
        for line in lines:
            if "7/12" in line or "8-A" in line or "8A" in line:
                continue
            m = re.search(r"\b(\d{1,5}/[A-Za-z0-9\-]{1,6})\b", line)
            if m:
                survey_number = m.group(1)
                break

    # 2. Owner / Khatedar Name
    owner_name = (
        _extract_field(
            items,
            lines,
            r"Owner\s*Name|Occupant\s*/\s*Owner\s*Name|Occupant|Owner|Khatedar|ખાતેદારનું\s*નામ|ખાતેદાર|માલિક|खातेदार",
            LETTERS,
        )
        or None
    )

    # 3. District, Taluka/Tehsil, Village Code
    district = (
        _extract_field(items, lines, r"District|જિલ્લો|जिला", LETTERS)
        or "Anand"
    )
    taluka = (
        _extract_field(items, lines, r"Taluka|Tehsil|Ward|તાલુકો|तहसील", LETTERS)
        or district
    )
    village_raw = (
        _extract_field(items, lines, r"Village|ગામ|ग्राम", r"[A-Za-z0-9\u0900-\u097F\u0A80-\u0AFF\-]{2,}")
        or "AUTO-GIS-01"
    )
    code_match = re.search(r"\b([A-Z]{2}-[A-Z]{2,4}-\d{1,4})\b", village_raw)
    village_code = code_match.group(1) if code_match else village_raw.split("(")[0].strip()[:30]

    # 4. Area Extraction (First check strictly next to Area/Kshetrafal label, then fallback)
    area_sqm: Optional[float] = None
    area_field_val = _extract_field(
        items,
        lines,
        r"Area(?:\s*in\s*Sq\.?m)?|ક્ષેત્રફળ|क्षेत्रफल|Hectare",
        r"\d",
    )
    if area_field_val:
        area_sqm = _parse_area_string(area_field_val)
        # If bare number was right next to "Area in Sq.m", treat directly as sq.m
        if area_sqm is None:
            bare_num = re.search(r"(\d+(?:\.\d+)?)", area_field_val)
            if bare_num:
                area_sqm = round(float(bare_num.group(1)), 2)

    if area_sqm is None:
        area_sqm = _parse_area_string(full_text)

    return {
        "survey_number": survey_number,
        "owner_name": owner_name,
        "district": district,
        "taluka": taluka,
        "village_code": village_code,
        "area_sqm": area_sqm,
        "raw_text": full_text,
    }


def _tesseract_languages(language_code: str) -> Optional[str]:
    """Returns e.g. 'guj+eng' if Tesseract and those language packs are installed."""
    if pytesseract is None:
        return None
    wanted = TESS_LANGS.get(language_code, ("eng",))
    try:
        installed = set(pytesseract.get_languages(config=""))
    except Exception:
        return None
    return "+".join(wanted) if set(wanted) <= installed else None


def _prepare_image(img: Image.Image) -> Image.Image:
    img = ImageOps.exif_transpose(img).convert("RGB")   # fixes sideways phone photos
    longest = max(img.size)
    if longest > MAX_SIDE or longest < 1500:
        scale = (MAX_SIDE if longest > MAX_SIDE else 1500) / longest
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    return img


def _run_tesseract(img: Image.Image, langs: str):
    data = pytesseract.image_to_data(
        ImageOps.grayscale(img), lang=langs, config="--psm 3",
        timeout=60, output_type=pytesseract.Output.DICT,
    )
    rows: Dict[tuple, list] = {}
    for i, word in enumerate(data["text"]):
        conf = float(data["conf"][i])
        if word.strip() and conf >= 0:
            key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
            rows.setdefault(key, []).append(
                (data["left"][i], data["top"][i], data["width"][i], data["height"][i], word.strip(), conf / 100)
            )

    items, scores = [], []
    for words in rows.values():
        words.sort()
        cells = [[words[0]]]
        for w in words[1:]:
            prev = cells[-1][-1]
            # a wide gap means a new table cell (label | value)
            if w[0] - (prev[0] + prev[2]) > 1.5 * max(prev[3], w[3]):
                cells.append([w])
            else:
                cells[-1].append(w)
        for cell in cells:
            left = min(c[0] for c in cell)
            right = max(c[0] + c[2] for c in cell)
            items.append({
                "text": " ".join(c[4] for c in cell),
                "cx": (left + right) / 2,
                "cy": sum(c[1] + c[3] / 2 for c in cell) / len(cell),
                "has_box": True,
            })
            scores.extend(c[5] for c in cell)
    return items, scores


def _run_rapidocr(img: Image.Image):
    global _rapid_engine
    if _rapid_engine is None:
        from rapidocr import RapidOCR
        _rapid_engine = RapidOCR()

    res = _rapid_engine(img)
    items, scores = [], []
    if getattr(res, "txts", None):
        for i, txt in enumerate(res.txts):
            box = res.boxes[i]
            items.append({
                "text": str(txt),
                "cx": float(sum(pt[0] for pt in box)) / len(box),
                "cy": float(sum(pt[1] for pt in box)) / len(box),
                "has_box": True,
            })
            scores.append(float(res.scores[i]))
    return items, scores


def extract_land_record_fields(file_bytes: bytes, filename: str = "", language_code: str = "gu") -> Dict[str, Any]:
    """Entry point used by routers/records.py."""
    warnings: List[str] = []
    items: List[Dict[str, Any]] = []
    scores: List[float] = []
    images = []
    parsed = None

    if filename.lower().endswith(".pdf") or file_bytes[:4] == b"%PDF":
        pdf = pdfium.PdfDocument(file_bytes)
        pages = min(len(pdf), MAX_PDF_PAGES)
        native = []
        for n in range(pages):
            text = pdf[n].get_textpage().get_text_range() or ""
            native += [ln.strip() for ln in text.splitlines() if ln.strip() not in ("", ":", "-", "|")]

        if len(native) >= 4:
            candidate_items = [{"text": ln, "cx": 0.0, "cy": i * 25.0, "has_box": False} for i, ln in enumerate(native)]
            candidate = parse_land_fields(candidate_items)
            if candidate["survey_number"] and candidate["area_sqm"] is not None:
                items, parsed, scores = candidate_items, candidate, [0.995]

        if parsed is None:
            for n in range(pages):
                page = pdf[n]
                scale = min(300 / 72, MAX_SIDE / max(page.get_size()))
                images.append(page.render(scale=scale).to_pil())
    else:
        images = [Image.open(io.BytesIO(file_bytes))]

    if parsed is None:
        langs = _tesseract_languages(language_code)
        if not langs and language_code != "en":
            warnings.append(
                f"OCR language pack for '{language_code}' is not installed on the server, "
                "so only English text and numbers can be read."
            )
        y_offset = 0.0
        for img in images:
            img = _prepare_image(img)
            page_items, page_scores = _run_tesseract(img, langs) if langs else _run_rapidocr(img)
            for it in page_items:
                it["cy"] += y_offset
            items += page_items
            scores += page_scores
            y_offset += img.height
        parsed = parse_land_fields(items)

    return {
        "survey_number": parsed["survey_number"],
        "owner_name": parsed["owner_name"],
        "ocr_area_sqm": parsed["area_sqm"],
        "ocr_confidence": round(sum(scores) / len(scores) * 100, 2) if scores else 0.0,
        "extracted_lines": [it["text"] for it in items],
        "warnings": warnings,
    }
