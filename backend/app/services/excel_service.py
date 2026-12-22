import os
from datetime import datetime
from typing import Dict, Any, Optional
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment

EXCEL_FILE_PATH = os.getenv("EXCEL_FILE_PATH", "land_records_verified.xlsx")

HEADERS = [
    "Record ID",
    "Survey No",
    "Village Code",
    "Owner Name",
    "Document Type",
    "Language",
    "OCR Confidence (%)",
    "Document Area (sq.m)",
    "PostGIS Area (sq.m)",
    "Discrepancy (%)",
    "Overlap Flag",
    "Validation Status",
    "Remarks",
    "Updated At",
]


def _ensure_workbook() -> Workbook:
    if os.path.exists(EXCEL_FILE_PATH):
        wb = load_workbook(EXCEL_FILE_PATH)
        ws = wb.active
        # Ensure headers exist if file is empty
        if ws.max_row == 0 or ws.cell(row=1, column=1).value is None:
            _write_headers(ws)
        return wb

    wb = Workbook()
    ws = wb.active
    ws.title = "Land Records"
    _write_headers(ws)
    return wb


def _write_headers(ws) -> None:
    header_fill = PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for col_idx, title in enumerate(HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[cell.column_letter].width = 18


def upsert_record_to_excel(record: Dict[str, Any]) -> str:
    """
    Matches an existing row by Survey No (and Village Code if present).
    Updates the matched row in-place to avoid duplicates while preserving
    other rows and formatting, or appends a new row if not found.
    """
    wb = _ensure_workbook()
    ws = wb.active

    # Map existing header names to column indices (1-based)
    header_map = {}
    for col_idx in range(1, ws.max_column + 1):
        val = ws.cell(row=1, column=col_idx).value
        if val:
            header_map[str(val).strip()] = col_idx

    # Ensure any missing expected header is appended safely
    for h in HEADERS:
        if h not in header_map:
            new_col = ws.max_column + 1
            ws.cell(row=1, column=new_col, value=h)
            header_map[h] = new_col

    survey_col = header_map.get("Survey No")
    village_col = header_map.get("Village Code")

    target_survey = str(record.get("survey_number", "")).strip().upper()
    target_village = str(record.get("village_code", "")).strip().upper()

    matched_row: Optional[int] = None
    if survey_col and target_survey:
        for row_idx in range(2, ws.max_row + 1):
            row_survey = str(ws.cell(row=row_idx, column=survey_col).value or "").strip().upper()
            row_village = (
                str(ws.cell(row=row_idx, column=village_col).value or "").strip().upper()
                if village_col
                else ""
            )
            if row_survey == target_survey and (not target_village or not row_village or row_village == target_village):
                matched_row = row_idx
                break

    row_idx = matched_row if matched_row is not None else ws.max_row + 1

    values = {
        "Record ID": record.get("record_id", ""),
        "Survey No": record.get("survey_number", ""),
        "Village Code": record.get("village_code", ""),
        "Owner Name": record.get("owner_name", ""),
        "Document Type": record.get("document_type", ""),
        "Language": record.get("language_code", ""),
        "OCR Confidence (%)": record.get("ocr_confidence", 0),
        "Document Area (sq.m)": record.get("ocr_area_sqm", 0),
        "PostGIS Area (sq.m)": record.get("gis_computed_area_sqm", 0),
        "Discrepancy (%)": record.get("area_discrepancy_pct", 0),
        "Overlap Flag": "YES" if record.get("has_boundary_overlap") else "No",
        "Validation Status": record.get("validation_status", "UNVERIFIED"),
        "Remarks": record.get("remarks", ""),
        "Updated At": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
    }

    for col_name, value in values.items():
        col_idx = header_map.get(col_name)
        if col_idx:
            # Preserve existing value if incoming value is empty on an update
            if matched_row is not None and value in ("", None):
                continue
            ws.cell(row=row_idx, column=col_idx, value=value)

    wb.save(EXCEL_FILE_PATH)
    return EXCEL_FILE_PATH


def get_excel_path() -> str:
    if not os.path.exists(EXCEL_FILE_PATH):
        wb = _ensure_workbook()
        wb.save(EXCEL_FILE_PATH)
    return EXCEL_FILE_PATH