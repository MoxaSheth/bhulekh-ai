import gc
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
TESS_LANGS = {"gu": ("eng", "guj"), "hi": ("eng", "hin"), "en": ("eng",)}
MAX_SIDE = 1280      # keeps peak RAM low and avoids timeouts on Render Free Tier (512 MB)
MIN_SIDE = 960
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
    return re.sub(r"^[\s:\-\|\*]+|[\s:\-\|\*]+$", "", text).strip()


def _normalize_survey_number(val: Optional[str]) -> Optional[str]:
    if not val:
        return None
    s = _clean_text(val)
    s = re.sub(r"\s*([/\-])\s*", r"\1", s)
    # Fix OCR letter O mistaken for digit 0 inside survey codes like 3O5/1 -> 305/1
    s = re.sub(r"(?<=\d)[Oo](?=[\d/\-])|(?<=^)[Oo](?=\d)", "0", s)
    return s or None


def _clean_owner_name(val: Optional[str]) -> Optional[str]:
    if not val:
        return None
    s = _clean_text(val)
    s = re.sub(r"\*\*+.*$", "", s).strip()
    s = re.sub(r"[,;\-\|]+$", "", s).strip()
    return s or None


def _is_noise(text: str) -> bool:
    t = _clean_text(text)
    if not t or len(t) < 2:
        return True
    return bool(LABEL_NOISE.match(t))


def _matches_validator(val: str, value_validator: Optional[str]) -> Optional[str]:
    if not value_validator:
        return val
    if value_validator == SURVEY_VALUE:
        compact = re.sub(r"\s*([/\-])\s*", r"\1", val)
        if re.search(SURVEY_VALUE, compact, re.IGNORECASE):
            return compact
        first_tok = _clean_text(compact.split()[0]) if compact.split() else ""
        if first_tok and re.search(SURVEY_VALUE, first_tok, re.IGNORECASE):
            return first_tok
        return None
    if re.search(value_validator, val, re.IGNORECASE):
        return val
    return None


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
                matched = _matches_validator(val, value_validator)
                if matched:
                    return matched

        found = pat.search(txt)
        if found:
            rest = _clean_text(txt[found.end():]).lstrip(". ")
            if rest and value_validator == SURVEY_VALUE:
                first_tok = _clean_text(rest.split()[0]) if rest.split() else ""
                if first_tok and not _is_noise(first_tok) and re.search(SURVEY_VALUE, first_tok, re.IGNORECASE):
                    return first_tok

        if found and item.get("has_box"):
            lx, ly = item["cx"], item["cy"]
            candidates: List[Tuple[float, str]] = []

            for j, other in enumerate(items):
                if j == idx or not other.get("has_box"):
                    continue
                otxt = _clean_text(other["text"])
                if _is_noise(otxt):
                    continue
                matched = _matches_validator(otxt, value_validator)
                if not matched:
                    continue

                dx = other["cx"] - lx
                dy = other["cy"] - ly

                if abs(dy) <= 40 and dx > 15:
                    candidates.append((abs(dy) * 3 + dx * 0.2, matched))
                elif abs(dx) <= 100 and 10 < dy <= 80:
                    candidates.append((dy * 2 + abs(dx), matched))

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
            if not _is_noise(val):
                matched = _matches_validator(val, value_validator)
                if matched:
                    return matched

        found = pat.search(txt)
        if found:
            rest = _clean_text(txt[found.end():]).lstrip(". ")
            if rest and value_validator == r"\d":
                rest = re.sub(r"^\s*(?:in\s*)?(?:\(\s*sq\.?\s*m\s*\)|sq\.?\s*m|sqm)\s*[:\-]?\s*", "", rest, flags=re.IGNORECASE)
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
                    matched = _matches_validator(cand, value_validator)
                    if matched:
                        return matched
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
    # Remove thousands commas inside numbers like 10,250.00 -> 10250.00
    normalized = re.sub(r"(\d),(\d{3})\b", r"\1\2", text)
    normalized = re.sub(r"(\d),(\d{3})\b", r"\1\2", normalized)

    # 1. Explicit sq.m / guntha / vigha / acre
    unit_match = re.search(
        r"(\d+(?:\.\d+)?)\s*(sq\.?\s*m|sqm|ચો\.\s*મી|चौ\.\s*मी|वर्ग\s*मीटर|guntha|ગુંઠા|vigha|વીઘા|acre|એકર)",
        normalized,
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
    ha_are_match = re.search(r"\b(\d{1,3})\s*[\-\.]\s*(\d{1,2})\s*[\-\.]\s*(\d{1,2}(?:\.\d+)?)\b", normalized)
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

    # 1. Survey / Khasra Number (prefer explicit Survey No/Number before generic Survey; skip Office/Superintendent headers)
    survey_number = _extract_field(
        items,
        lines,
        r"Survey\s*(?:Number|No\.?)|Khasra\s*(?:Number|No\.?)|સર્વે\s*નંબર|સર્વે\s*નં\.?|ખસરા|खसरा",
        SURVEY_VALUE,
    )
    if not survey_number:
        survey_number = _extract_field(
            items,
            lines,
            r"\bSurvey\b(?!\s*(?:Office|Superintendent|Department|Records|Card))",
            SURVEY_VALUE,
        )
    if not survey_number:
        for line in lines:
            if "7/12" in line or "8-A" in line or "8A" in line:
                continue
            # Skip full dates like 25/12/2026
            if re.search(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", line):
                continue
            m = re.search(r"\b(\d{1,5}\s*/\s*[A-Za-z0-9\-]{1,6})\b", line)
            if m:
                survey_number = m.group(1)
                break
    survey_number = _normalize_survey_number(survey_number)

    # 2. Owner / Khatedar Name
    owner_name = _clean_owner_name(
        _extract_field(
            items,
            lines,
            r"Owner\s*Name|Occupant\s*/\s*Owner\s*Name|Occupant|Owner|Khatedar|ખાતેદારનું\s*નામ|ખાતેદાર|માલિક|खातेदार",
            LETTERS,
        )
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
        _extract_field(items, lines, r"Village\s*Code|ગામ\s*કોડ|ग्राम\s*कोड", r"[A-Za-z0-9\-]{2,}")
        or _extract_field(items, lines, r"Village(?!\s*Form)|ગામ|ग्राम", r"[A-Za-z0-9\u0900-\u097F\u0A80-\u0AFF\-]{2,}")
        or "AUTO-GIS-01"
    )
    code_match = re.search(r"\b([A-Z]{2,6}(?:-[A-Z]{2,4})?-\d{1,4})\b", village_raw)
    village_code = code_match.group(1) if code_match else village_raw.split("(")[0].strip()[:30]

    # 4. Area Extraction (First check strictly next to Area/Kshetrafal label, then fallback)
    area_sqm: Optional[float] = None
    area_field_val = _extract_field(
        items,
        lines,
        r"Area(?:\s*in\s*Sq\.?m)?|ક્ષેત્રફળ|क्षेत्रफल|Hectare",
        r"\d",
    )
    inline_area_match = re.search(
        rf"(?:{r'Area(?:\s*(?:\(\s*in\s*)?Sq\.?\s*m\s*\)?)?|ક્ષેત્રફળ|क्षेत्रफल|Hectare'})[^:\-\n\d]*[:\-]?\s*(\d{{1,3}}(?:,\d{{3}})*(?:\.\d+)?|\d+(?:\.\d+)?)",
        full_text,
        re.IGNORECASE,
    )
    if area_field_val:
        area_sqm = _parse_area_string(area_field_val)
        # If bare number was right next to "Area in Sq.m", treat directly as sq.m
        if area_sqm is None:
            cleaned_area = re.sub(r"(\d),(\d{3})\b", r"\1\2", area_field_val)
            cleaned_area = re.sub(r"(\d),(\d{3})\b", r"\1\2", cleaned_area)
            bare_num = re.search(r"(\d+(?:\.\d+)?)", cleaned_area)
            if bare_num:
                area_sqm = round(float(bare_num.group(1)), 2)

    if area_sqm is None and inline_area_match:
        area_sqm = round(float(inline_area_match.group(1).replace(",", "")), 2)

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
    if longest > MAX_SIDE:
        scale = MAX_SIDE / longest
        img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    elif longest < MIN_SIDE:
        scale = MIN_SIDE / longest
        img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    # Light autocontrast helps faint beige/grid paper fade toward white while keeping text sharp
    try:
        img = ImageOps.autocontrast(img, cutoff=1)
    except Exception:
        pass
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

    # RapidOCR accepts PIL/numpy; converting to RGB numpy array avoids backend format quirks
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
    elif isinstance(res, tuple) and res[0]:
        for entry in res[0]:
            if len(entry) >= 3:
                box, txt, conf = entry[0], entry[1], entry[2]
                items.append({
                    "text": str(txt),
                    "cx": float(sum(pt[0] for pt in box)) / len(box),
                    "cy": float(sum(pt[1] for pt in box)) / len(box),
                    "has_box": True,
                })
                scores.append(float(conf))
    return items, scores


def _ocr_single_page(img: Image.Image, langs: Optional[str], y_offset: float) -> Tuple[List[Dict[str, Any]], List[float], float]:
    prepared = _prepare_image(img)
    try:
        gc.collect()
        page_items, page_scores = _run_tesseract(prepared, langs) if langs else _run_rapidocr(prepared)
        for it in page_items:
            it["cy"] += y_offset
        return page_items, page_scores, float(prepared.height)
    finally:
        prepared.close()
        del prepared
        gc.collect()


def extract_land_record_fields(file_bytes: bytes, filename: str = "", language_code: str = "gu") -> Dict[str, Any]:
    """Entry point used by routers/records.py."""
    language_code = (language_code or "en").strip().lower()
    if language_code not in TESS_LANGS:
        language_code = "en"

    warnings: List[str] = []
    items: List[Dict[str, Any]] = []
    scores: List[float] = []
    parsed = None

    is_pdf = filename.lower().endswith(".pdf") or file_bytes[:4] == b"%PDF"

    if is_pdf:
        try:
            pdf = pdfium.PdfDocument(file_bytes)
        except Exception as exc:
            raise ValueError(f"Invalid or unreadable PDF file: {exc}") from exc

        try:
            pages = min(len(pdf), MAX_PDF_PAGES)
            native: List[str] = []
            for n in range(pages):
                page = pdf[n]
                textpage = page.get_textpage()
                text = textpage.get_text_range() or ""
                textpage.close()
                page.close()
                native += [ln.strip() for ln in text.splitlines() if ln.strip() not in ("", ":", "-", "|")]

            if len(native) >= 4:
                candidate_items = [{"text": ln, "cx": 0.0, "cy": i * 25.0, "has_box": False} for i, ln in enumerate(native)]
                candidate = parse_land_fields(candidate_items)
                if candidate["survey_number"] and candidate["area_sqm"] is not None:
                    items, parsed, scores = candidate_items, candidate, [0.995]

            # Process PDF pages one at a time to keep RAM usage low on Render Free Tier
            if parsed is None:
                langs = _tesseract_languages(language_code)
                if not langs and language_code != "en":
                    warnings.append(
                        f"OCR language pack for '{language_code}' is not installed on the server, "
                        "so only English text and numbers can be read."
                    )
                y_offset = 0.0
                for n in range(pages):
                    page = pdf[n]
                    try:
                        w, h = page.get_size()
                        scale = min(200 / 72, MAX_SIDE / max(w, h, 1))
                        bitmap = page.render(scale=scale)
                        pil_img = bitmap.to_pil()
                        try:
                            page_items, page_scores, added_h = _ocr_single_page(pil_img, langs, y_offset)
                            items += page_items
                            scores += page_scores
                            y_offset += added_h
                        finally:
                            pil_img.close()
                            del pil_img, bitmap
                    finally:
                        page.close()
                        gc.collect()
                parsed = parse_land_fields(items)
        finally:
            pdf.close()
            gc.collect()
    else:
        try:
            raw_img = Image.open(io.BytesIO(file_bytes))
            raw_img.load()
        except Exception as exc:
            raise ValueError(f"Invalid or unreadable image file: {exc}") from exc

        langs = _tesseract_languages(language_code)
        if not langs and language_code != "en":
            warnings.append(
                f"OCR language pack for '{language_code}' is not installed on the server, "
                "so only English text and numbers can be read."
            )
        try:
            page_items, page_scores, _ = _ocr_single_page(raw_img, langs, 0.0)
            items += page_items
            scores += page_scores
        finally:
            raw_img.close()
            del raw_img
            gc.collect()
        parsed = parse_land_fields(items)

    return {
        "survey_number": parsed["survey_number"],
        "owner_name": parsed["owner_name"],
        "ocr_area_sqm": parsed["area_sqm"],
        "ocr_confidence": round(sum(scores) / len(scores) * 100, 2) if scores else 0.0,
        "extracted_lines": [it["text"] for it in items],
        "warnings": warnings,
    }
