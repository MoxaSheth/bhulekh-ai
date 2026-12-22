import os
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.excel_service import upsert_record_to_excel, get_excel_path

# Adjust import name if your ocr_service uses a different function name
try:
    from app.services.ocr_service import extract_land_record_fields
except ImportError:
    extract_land_record_fields = None

router = APIRouter(prefix="/api/records", tags=["Records"])

ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB


@router.post("/scan-and-verify")
async def scan_and_verify(
    file: UploadFile = File(...),
    document_type: str = Form("7/12 Utara"),
    language_code: str = Form("gu"),
    survey_number_override: Optional[str] = Form(None),
    ocr_area_override: Optional[float] = Form(None),
    db: Session = Depends(get_db),
):
    filename = file.filename or "upload.jpg"
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format '{ext}'. Allowed: PDF, JPG, PNG, WEBP.",
        )

    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="File exceeds 15 MB limit.")

    # 1. Run OCR extraction (with safe fallback if overrides are provided)
    extracted_lines = []
    ocr_data = {
        "survey_number": None,
        "owner_name": "Unknown",
        "ocr_area_sqm": 0.0,
        "ocr_confidence": 0.0,
        "extracted_lines": [],
    }

    if extract_land_record_fields is not None:
        try:
            ocr_result = extract_land_record_fields(
                file_bytes=file_bytes,
                filename=filename,
                language_code=language_code,
            )
            if isinstance(ocr_result, dict):
                ocr_data.update(ocr_result)
                extracted_lines = ocr_data.get("extracted_lines", [])
        except Exception as exc:
            # Do not crash if user supplied manual overrides
            if not survey_number_override and ocr_area_override is None:
                raise HTTPException(
                    status_code=500,
                    detail=f"OCR processing failed: {exc}",
                )

    survey_number = (survey_number_override or ocr_data.get("survey_number") or "").strip()
    if not survey_number:
        raise HTTPException(
            status_code=422,
            detail="Could not detect Survey Number from document. Please enter Survey No. override and retry.",
        )

    owner_name = (ocr_data.get("owner_name") or "Unknown").strip()
    ocr_area_sqm = float(
        ocr_area_override if ocr_area_override is not None else (ocr_data.get("ocr_area_sqm") or 0.0)
    )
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
                      AND ST_Overlaps(p.geom, p2.geom)
                ) AS has_overlap
            FROM land_parcels p
            WHERE UPPER(p.survey_number) = UPPER(:survey_no)
            LIMIT 1
        """),
        {"survey_no": survey_number},
    ).mappings().first()

    if parcel_row:
        parcel_id = parcel_row["parcel_id"]
        village_code = parcel_row["village_code"]
        gis_area_sqm = float(parcel_row["gis_area_sqm"] or 0.0)
        has_overlap = bool(parcel_row["has_overlap"])
        if ocr_area_sqm <= 0:
            ocr_area_sqm = float(parcel_row["official_area_sqm"] or gis_area_sqm)
    else:
        parcel_id = None
        village_code = "UNKNOWN"
        gis_area_sqm = 0.0
        has_overlap = False

    # 3. Compute discrepancy & validation status
    if gis_area_sqm > 0 and ocr_area_sqm > 0:
        area_diff_pct = round(abs(ocr_area_sqm - gis_area_sqm) / gis_area_sqm * 100.0, 2)
    else:
        area_diff_pct = 0.0

    if not parcel_row:
        validation_status = "UNVERIFIED"
        remarks = f"Survey No. '{survey_number}' not found in PostGIS land_parcels table."
    elif has_overlap:
        validation_status = "OVERLAP_FLAGGED"
        remarks = "PostGIS detected boundary overlap with an adjacent parcel."
    elif area_diff_pct > 5.0:
        validation_status = "AREA_MISMATCH"
        remarks = f"Document area differs from PostGIS geodesic area by {area_diff_pct}% (>5% threshold)."
    else:
        validation_status = "VERIFIED"
        remarks = "Document area matches PostGIS parcel boundary within tolerance."

    # 4. Save record and validation log into PostgreSQL
    record_id = None
    if parcel_id is not None:
        rec_row = db.execute(
            text("""
                INSERT INTO land_records (
                    parcel_id, document_type, owner_name, ocr_area_sqm, ocr_confidence
                )
                VALUES (
                    :parcel_id, :document_type, :owner_name, :ocr_area_sqm, :ocr_confidence
                )
                RETURNING record_id
            """),
            {
                "parcel_id": parcel_id,
                "document_type": document_type,
                "owner_name": owner_name,
                "ocr_area_sqm": ocr_area_sqm,
                "ocr_confidence": ocr_confidence,
            },
        ).mappings().first()
        record_id = rec_row["record_id"] if rec_row else None

        if record_id is not None:
            db.execute(
                text("""
                    INSERT INTO validation_logs (
                        record_id, gis_computed_area_sqm, area_discrepancy_pct,
                        has_boundary_overlap, validation_status, remarks
                    )
                    VALUES (
                        :record_id, :gis_area, :diff_pct,
                        :overlap, :status, :remarks
                    )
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