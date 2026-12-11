from pathlib import Path
from datetime import datetime
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

EXCEL_PATH = Path(__file__).resolve().parents[2] / "exports" / "bhulekh_verified_records.xlsx"

HEADERS = [
    "Record ID",
    "Timestamp",
    "Survey Number",
    "Village Code",
    "Taluka",
    "District",
    "Owner Name",
    "Document Type",
    "Language",
    "OCR Confidence (%)",
    "Document Area (Sq.m)",
    "PostGIS Area (Sq.m)",
    "Discrepancy (%)",
    "Boundary Overlap",
    "Validation Status",
    "Remarks",
]


def append_record_to_excel(row_data: dict) -> Path:
    EXCEL_PATH.parent.mkdir(parents=True, exist_ok=True)

    if EXCEL_PATH.exists():
        wb = load_workbook(EXCEL_PATH)
        ws = wb.active
    else:
        wb = Workbook()
        ws = wb.active
        ws.title = "Verified Land Records"

        # Styled Header Row
        header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True, size=11)
        thin_border = Border(
            left=Side(style="thin", color="CBD5E1"),
            right=Side(style="thin", color="CBD5E1"),
            top=Side(style="thin", color="CBD5E1"),
            bottom=Side(style="thin", color="CBD5E1"),
        )

        ws.append(HEADERS)
        ws.row_dimensions[1].height = 26
        for col_idx in range(1, len(HEADERS) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = thin_border

        ws.freeze_panes = "A2"

    new_row = [
        row_data["record_id"],
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        row_data["survey_number"],
        row_data["village_code"],
        row_data.get("taluka") or "-",
        row_data.get("district") or "-",
        row_data["owner_name"],
        row_data["document_type"],
        row_data["language_code"].upper(),
        row_data["ocr_confidence"],
        row_data["ocr_area_sqm"],
        row_data["gis_computed_area_sqm"],
        row_data["area_discrepancy_pct"],
        "YES" if row_data["has_boundary_overlap"] else "NO",
        row_data["validation_status"],
        row_data["remarks"],
    ]
    ws.append(new_row)

    # Format the newly added row
    row_num = ws.max_row
    thin_border = Border(
        left=Side(style="thin", color="E2E8F0"),
        right=Side(style="thin", color="E2E8F0"),
        top=Side(style="thin", color="E2E8F0"),
        bottom=Side(style="thin", color="E2E8F0"),
    )
    status = row_data["validation_status"]
    status_fill = PatternFill(
        start_color="DCFCE7" if status == "VERIFIED" else "FFE4E6",
        end_color="DCFCE7" if status == "VERIFIED" else "FFE4E6",
        fill_type="solid",
    )
    status_font = Font(color="065F46" if status == "VERIFIED" else "9F1239", bold=True)

    for col_idx in range(1, len(HEADERS) + 1):
        cell = ws.cell(row=row_num, column=col_idx)
        cell.border = thin_border
        cell.alignment = Alignment(vertical="center")
        if col_idx in (10, 11, 12, 13):
            cell.number_format = "0.00"
        if col_idx == 15:
            cell.fill = status_fill
            cell.font = status_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

    # Auto-fit column widths
    for col in ws.columns:
        max_len = max(len(str(cell.value or "")) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 5, 42)

    wb.save(EXCEL_PATH)
    return EXCEL_PATH