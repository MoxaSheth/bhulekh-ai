import json
import os
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.services.excel_service import upsert_record_to_excel, get_excel_path

from app.services.ocr_service import extract_land_record_fields

router = APIRouter(prefix="/api/records", tags=["Records"])

ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB


@router.post("/scan-and-verify")
def scan_and_verify(  # plain def: OCR runs in a worker thread and does not freeze the server
    file: UploadFile = File(...),
    document_type: str = Form("7/12 Utara"),
    language_code: str = Form("gu"),
    survey_number_override: Optional[str] = Form(None),
    ocr_area_override: Optional[float] = Form(None),
    owner_name_override: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    filename = file.filename or "upload.jpg"
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format '{ext}'. Allowed: PDF, JPG, PNG, WEBP.",
        )

    file_bytes = file.file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="File exceeds 15 MB limit.")

    # 1. Run OCR (manual overrides still work if OCR fails)
    ocr_data = {}
    try:
        ocr_data = extract_land_record_fields(file_bytes, filename, language_code)
    except Exception as exc:
        if not survey_number_override:
            raise HTTPException(status_code=500, detail=f"OCR processing failed: {exc}")
        ocr_data = {"warnings": [f"OCR failed: {exc}"]}

    extracted_lines = ocr_data.get("extracted_lines", [])
    warnings = ocr_data.get("warnings", [])

    survey_number = (survey_number_override or ocr_data.get("survey_number") or "").strip()
    if not survey_number:
        preview = " | ".join(extracted_lines[:6]) or "no text"
        raise HTTPException(
            status_code=422,
            detail=" ".join(
                ["Could not detect Survey Number. Enter it in the Survey No. box and retry.",
                 f"OCR read: {preview[:200]}", *warnings]
            ),
        )

    owner_name = (owner_name_override or ocr_data.get("owner_name") or "Unknown").strip()[:255]
    area = ocr_area_override if ocr_area_override and ocr_area_override > 0 else ocr_data.get("ocr_area_sqm")
    ocr_area_sqm = float(area) if area and 0 < float(area) < 1e9 else 0.0
    ocr_confidence = float(ocr_data.get("ocr_confidence") or 0.0)

    # 2. Look up matching parcel in PostGIS
    parcel_row = db.execute(
        text("""
            SELECT
                p.parcel_id,
                p.survey_number,
                p.village_code,
                p.official_area_sqm,
                ROUND(ST_Area(p.geom::geography)::numeric, 2) AS gis_area_sqm,
                EXISTS (
                    SELECT 1
                    FROM land_parcels p2
                    WHERE p2.parcel_id <> p.parcel_id
                      AND p2.village_code = p.village_code
                      AND ST_Overlaps(p.geom, p2.geom)
                ) AS has_overlap
            FROM land_parcels p
            WHERE UPPER(TRIM(p.survey_number)) = UPPER(:survey_no)
            LIMIT 1
        """),
        {"survey_no": survey_number},
    ).mappings().first()

    if parcel_row:
        parcel_id = parcel_row["parcel_id"]
        village_code = parcel_row["village_code"]
        gis_area_sqm = float(parcel_row["gis_area_sqm"] or 0.0)
        has_overlap = bool(parcel_row["has_overlap"])
    else:
        parcel_id = None
        village_code = "UNKNOWN"
        gis_area_sqm = 0.0
        has_overlap = False

    # 3. Compute discrepancy & validation status
    if gis_area_sqm > 0 and ocr_area_sqm > 0:
        area_diff_pct = min(round(abs(ocr_area_sqm - gis_area_sqm) / gis_area_sqm * 100.0, 2), 9999.99)
    else:
        area_diff_pct = 0.0

    if not parcel_row:
        validation_status = "UNVERIFIED"
        remarks = f"Survey No. '{survey_number}' not found in PostGIS land_parcels table."
    elif has_overlap:
        validation_status = "OVERLAP_FLAGGED"
        remarks = "PostGIS detected boundary overlap with an adjacent parcel."
    elif ocr_area_sqm <= 0:
        validation_status = "NEEDS_REVIEW"
        remarks = "Area could not be read from the document. Type it in and click Re-Verify."
    elif area_diff_pct > settings.AREA_TOLERANCE_PCT:
        validation_status = "AREA_MISMATCH"
        remarks = f"Document area differs from PostGIS geodesic area by {area_diff_pct}% (>{settings.AREA_TOLERANCE_PCT}% threshold)."
    else:
        validation_status = "VERIFIED"
        remarks = "Document area matches PostGIS parcel boundary within tolerance."

    if warnings:
        remarks += " " + " ".join(warnings)

    # 4. Save record and validation log (unknown surveys are saved with parcel_id = NULL)
    record_id = db.execute(
        text("""
            INSERT INTO land_records (
                parcel_id, document_type, language_code,
                owner_name, owner_name_local, owner_name_english,
                ocr_area_sqm, ocr_extracted_area_sqm, ocr_confidence, raw_ocr_json
            )
            VALUES (
                :parcel_id, :document_type, :language_code,
                :owner_name, :owner_name, :owner_name,
                :area, :area, :confidence, CAST(:raw AS JSONB)
            )
            RETURNING record_id
        """),
        {
            "parcel_id": parcel_id,
            "document_type": document_type[:50],
            "language_code": language_code[:10],
            "owner_name": owner_name,
            "area": ocr_area_sqm or None,
            "confidence": ocr_confidence,
            "raw": json.dumps({"lines": extracted_lines}),
        },
    ).scalar()

    db.execute(
        text("""
            INSERT INTO validation_logs (
                record_id, gis_computed_area_sqm, area_discrepancy_pct,
                has_boundary_overlap, validation_status, remarks
            )
            VALUES (:record_id, :gis_area, :diff_pct, :overlap, :status, :remarks)
        """),
        {
            "record_id": record_id,
            "gis_area": gis_area_sqm,
            "diff_pct": area_diff_pct,
            "overlap": has_overlap,
            "status": validation_status,
            "remarks": remarks,
        },
    )
    db.commit()

    response_payload = {
        "record_id": record_id,
        "survey_number": survey_number,
        "village_code": village_code,
        "owner_name": owner_name,
        "document_type": document_type,
        "language_code": language_code,
        "ocr_confidence": round(ocr_confidence, 2),
        "ocr_area_sqm": round(ocr_area_sqm, 2),
        "gis_computed_area_sqm": round(gis_area_sqm, 2),
        "area_discrepancy_pct": area_diff_pct,
        "has_boundary_overlap": has_overlap,
        "validation_status": validation_status,
        "remarks": remarks,
        "extracted_lines": extracted_lines,
    }

    # 5. Upsert into Excel file (no duplicates)
    try:
        upsert_record_to_excel(response_payload)
    except Exception as exc:
        response_payload["remarks"] += f" (Excel sync warning: {exc})"

    return response_payload


@router.get("/export-excel")
def export_excel():
    path = get_excel_path()
    return FileResponse(
        path=path,
        filename="bhulekh_verified_records.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )