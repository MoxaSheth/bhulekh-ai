import io
import re
from typing import Dict, Any, List, Optional, Tuple
from PIL import Image
from rapidocr import RapidOCR
import pypdfium2 as pdfium

ocr_engine = RapidOCR()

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

        inline = re.search(rf"(?:{label_regex})[^:\-\n]*[:\-]\s*(.+)$", txt, re.IGNORECASE)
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

        inline = re.search(rf"(?:{label_regex})[^:\-\n]*[:\-]\s*(.+)$", txt, re.IGNORECASE)
        if inline:
            val = _clean_text(inline.group(1))
            if not _is_noise(val) and (not value_validator or re.search(value_validator, val, re.IGNORECASE)):
                return val

        if pat.search(txt):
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
        r"(\d+(?:\.\d+)?)\s*(sq\.?\s*m|sqm|ચો\.મી|guntha|ગુંઠા|vigha|વીઘા|acre|એકર)",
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
    lines = [it["text"].strip() for it in items if it["text"].strip()]
    full_text = "\n".join(lines)

    # 1. Survey / Khasra Number
    survey_number = _extract_field(
        items,
        lines,
        r"Survey\s*(?:Number|No\.?)?|Khasra\s*(?:Number|No\.?)?|સર્વે\s*નંબર|સર્વે\s*નં\.?|ખસરા|खसरा",
        r"^[0-9A-Za-z]+(?:/[0-9A-Za-z\-]+)?$",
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
            r"[A-Za-z]{2,}",
        )
        or "Unknown Owner"
    )

    # 3. District, Taluka/Tehsil, Village Code
    district = (
        _extract_field(items, lines, r"District|જિલ્લો|जिला", r"[A-Za-z]{2,}")
        or "Anand"
    )
    taluka = (
        _extract_field(items, lines, r"Taluka|Tehsil|Ward|તાલુકો|तहसील", r"[A-Za-z]{2,}")
        or district
    )
    village_raw = (
        _extract_field(items, lines, r"Village|ગામ|ग्राम", r"[A-Za-z0-9\-]{2,}")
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


def extract_document_data(file_bytes: bytes, filename: str = "") -> Dict[str, Any]:
    is_pdf = filename.lower().endswith(".pdf") or file_bytes[:4] == b"%PDF"
    items: List[Dict[str, Any]] = []
    confidences: List[float] = []

    if is_pdf:
        pdf = pdfium.PdfDocument(file_bytes)

        native_lines: List[str] = []
        for page_index in range(len(pdf)):
            textpage = pdf[page_index].get_textpage()
            raw_page_text = textpage.get_text_range() or ""
            for line in raw_page_text.splitlines():
                cleaned = line.strip()
                if cleaned and cleaned not in (":", "-", "|"):
                    native_lines.append(cleaned)

        if len(native_lines) >= 4:
            items = [{"text": ln, "cx": 0.0, "cy": float(i * 25), "has_box": False} for i, ln in enumerate(native_lines)]
            parsed = parse_land_fields(items)
            if parsed["survey_number"] and parsed["area_sqm"] is not None:
                return {
                    "lines": native_lines,
                    "confidence": 99.5,
                    "parsed": parsed,
                }

        images = []
        for page_index in range(len(pdf)):
            bitmap = pdf[page_index].render(scale=300 / 72)
            images.append(bitmap.to_pil().convert("RGB"))
    else:
        images = [Image.open(io.BytesIO(file_bytes)).convert("RGB")]

    y_offset = 0.0
    for img in images:
        res = ocr_engine(img)
        if hasattr(res, "txts") and res.txts:
            boxes = res.boxes if getattr(res, "boxes", None) is not None else []
            scores = res.scores if getattr(res, "scores", None) is not None else []
            for i, txt in enumerate(res.txts):
                conf = float(scores[i]) if i < len(scores) else 0.9
                confidences.append(conf)
                if i < len(boxes) and len(boxes[i]) >= 4:
                    xs = [pt[0] for pt in boxes[i]]
                    ys = [pt[1] for pt in boxes[i]]
                    items.append({
                        "text": str(txt),
                        "cx": sum(xs) / len(xs),
                        "cy": (sum(ys) / len(ys)) + y_offset,
                        "has_box": True,
                    })
                else:
                    items.append({"text": str(txt), "cx": 0.0, "cy": y_offset + i * 30.0, "has_box": False})
        elif isinstance(res, tuple) and res[0]:
            for row in res[0]:
                box, txt, conf = row[0], row[1], row[2]
                confidences.append(float(conf))
                xs = [pt[0] for pt in box]
                ys = [pt[1] for pt in box]
                items.append({
                    "text": str(txt),
                    "cx": sum(xs) / len(xs),
                    "cy": (sum(ys) / len(ys)) + y_offset,
                    "has_box": True,
                })
        y_offset += img.height

    avg_confidence = round((sum(confidences) / len(confidences)) * 100, 2) if confidences else 0.0
    parsed = parse_land_fields(items)

    return {
        "lines": [it["text"] for it in items],
        "confidence": avg_confidence,
        "parsed": parsed,
    }