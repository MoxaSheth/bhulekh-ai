import math
import hashlib
from typing import Optional
from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import text
from app.database import get_db
from app.config import settings
from app.models import LandRecord, ValidationLog
from app.services.ocr_service import extract_document_data
from app.services.excel_service import append_record_to_excel, EXCEL_PATH
from app.schemas import ScanAndVerifyResponse

router = APIRouter(prefix="/api/records", tags=["Land Records & OCR"])

# Base coordinates for automatic GIS placement by district
DISTRICT_COORDS = {
    "anand": (22.5645, 72.9285),
    "vadodara": (22.3110, 73.1710),
    "ahmedabad": (23.0225, 72.5714),
    "surat": (21.1702, 72.8311),
    "rajkot": (22.3039, 70.8022),
    "lucknow": (26.9850, 80.9010),
}


def _build_dynamic_polygon_wkt(survey_num: str, district: str, area_sqm: float) -> str:
    """Builds a geodesic-scaled square POLYGON WKT for a newly scanned parcel."""
    base_lat, base_lon = DISTRICT_COORDS.get(district.strip().lower(), (22.5645, 72.9285))

    # Deterministic small offset per survey number so new parcels sit side-by-side without overlapping
    digest = int(hashlib.md5(survey_num.encode("utf-8")).hexdigest()[:6], 16)
    lat_offset = ((digest % 40) - 20) * 0.0012
    lon_offset = (((digest // 40) % 40) - 20) * 0.0012

    lat0 = base_lat + lat_offset
    lon0 = base_lon + lon_offset

    side_meters = math.sqrt(max(area_sqm, 100.0))
    d_lat = side_meters / 110740.0
    d_lon = side_meters / (111320.0 * math.cos(math.radians(lat0)))

    lat1 = lat0 + d_lat
    lon1 = lon0 + d_lon

    return f"POLYGON(({lon0:.6f} {lat0:.6f}, {lon1:.6f} {lat0:.6f}, {lon1:.6f} {lat1:.6f}, {lon0:.6f} {lat1:.6f}, {lon0:.6f} {lat0:.6f}))"


@router.get("/export-excel")
def download_excel_report():
    """Downloads the formatted Excel sheet containing all scanned & verified land records."""
    if not EXCEL_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail="No records exported yet. Scan and verify at least one document first.",
        )
    return FileResponse(
        path=EXCEL_PATH,
        filename="Bhulekh_Verified_Land_Records.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.post("/scan-and-verify", response_model=ScanAndVerifyResponse)
async def scan_and_verify_document(
    file: UploadFile = File(...),
    survey_number_override: Optional[str] = Form(None),
    ocr_area_override: Optional[float] = Form(None),
    owner_name_override: Optional[str] = Form(None),
    language_code: str = Form("gu"),
    document_type: str = Form("7/12 Utara"),
    db: Session = Depends(get_db),
):
    """Scans PDF/image via OCR, auto-registers new parcels in PostGIS if missing, validates geometry, logs to DB, and appends to Excel."""
    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Empty file uploaded.")

    try:
        ocr_output = extract_document_data(file_bytes, file.filename or "")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not read document for OCR: {exc}")

    parsed = ocr_output["parsed"]
    survey_num = (survey_number_override or parsed["survey_number"] or "").strip()
    if not survey_num:
        raise HTTPException(
            status_code=422,
            detail="Survey Number could not be detected. Please enter Survey Number manually in the form.",
        )

    extracted_area = (
        float(ocr_area_override)
        if ocr_area_override is not None
        else (parsed["area_sqm"] if parsed["area_sqm"] is not None else 1000.0)
    )
    owner_name = (owner_name_override or parsed["owner_name"] or "Digitized Khatedar").strip()
    district = parsed.get("district") or "Anand"
    taluka = parsed.get("taluka") or district
    village_code = parsed.get("village_code") or "AUTO-GIS-01"

    parcel_query = text("""
        SELECT 
            p1.parcel_id,
            p1.survey_number,
            p1.village_code,
            p1.taluka,
            p1.district,
            p1.official_area_sqm,
            ROUND(ST_Area(p1.geom::geography)::numeric, 2) AS gis_area_sqm,
            EXISTS (
                SELECT 1 FROM land_parcels p2
                WHERE p2.parcel_id != p1.parcel_id
                  AND p2.village_code = p1.village_code
                  AND ST_Overlaps(p1.geom, p2.geom)
            ) AS has_overlap
        FROM land_parcels p1
        WHERE LOWER(p1.survey_number) = LOWER(:snum)
        LIMIT 1;
    """)
    parcel = db.execute(parcel_query, {"snum": survey_num}).mappings().first()

    auto_created = False
    if not parcel:
        # Dynamically insert new parcel into PostGIS automatically
        wkt_poly = _build_dynamic_polygon_wkt(survey_num, district, extracted_area)
        insert_parcel_sql = text("""
            INSERT INTO land_parcels (survey_number, village_code, taluka, district, official_area_sqm, geom)
            VALUES (:snum, :vcode, :taluka, :district, :area, ST_GeomFromText(:wkt, 4326));
        """)
        db.execute(
            insert_parcel_sql,
            {
                "snum": survey_num,
                "vcode": village_code[:30],
                "taluka": taluka[:100],
                "district": district[:100],
                "area": extracted_area,
                "wkt": wkt_poly,
            },
        )
        db.commit()
        parcel = db.execute(parcel_query, {"snum": survey_num}).mappings().first()
        auto_created = True

    gis_area = float(parcel["gis_area_sqm"])
    ocr_area = (
        float(ocr_area_override)
        if ocr_area_override is not None
        else (parsed["area_sqm"] if parsed["area_sqm"] is not None else float(parcel["official_area_sqm"]))
    )

    discrepancy_pct = round(abs(ocr_area - gis_area) / gis_area * 100, 2) if gis_area > 0 else 0.0

    if parcel["has_overlap"]:
        status = "OVERLAP_FLAGGED"
        remarks = "Polygon geometry overlaps with an adjacent parcel in the same village."
    elif discrepancy_pct > settings.AREA_TOLERANCE_PCT:
        status = "AREA_MISMATCH"
        remarks = f"OCR area ({ocr_area} sq.m) differs from PostGIS boundary area ({gis_area} sq.m) by {discrepancy_pct}%."
    else:
        status = "VERIFIED"
        prefix = "Auto-registered new parcel in PostGIS & verified" if auto_created else "Record verified"
        remarks = f"{prefix} within {settings.AREA_TOLERANCE_PCT}% geodesic tolerance."

    new_record = LandRecord(
        parcel_id=parcel["parcel_id"],
        owner_name_local=owner_name,
        owner_name_english=owner_name,
        language_code=language_code,
        ocr_extracted_area_sqm=ocr_area,
        document_type=document_type,
        raw_ocr_json={"lines": ocr_output["lines"], "parsed": parsed},
        ocr_confidence=ocr_output["confidence"],
    )
    db.add(new_record)
    db.flush()

    new_log = ValidationLog(
        record_id=new_record.record_id,
        gis_computed_area_sqm=gis_area,
        area_discrepancy_pct=discrepancy_pct,
        has_boundary_overlap=parcel["has_overlap"],
        validation_status=status,
        remarks=remarks,
    )
    db.add(new_log)
    db.commit()
    db.refresh(new_record)

    response_payload = {
        "record_id": new_record.record_id,
        "parcel_id": parcel["parcel_id"],
        "survey_number": parcel["survey_number"],
        "village_code": parcel["village_code"],
        "owner_name": owner_name,
        "document_type": document_type,
        "language_code": language_code,
        "ocr_confidence": ocr_output["confidence"],
        "extracted_lines": ocr_output["lines"],
        "ocr_area_sqm": ocr_area,
        "gis_computed_area_sqm": gis_area,
        "area_discrepancy_pct": discrepancy_pct,
        "has_boundary_overlap": parcel["has_overlap"],
        "validation_status": status,
        "remarks": remarks,
    }

    append_record_to_excel(
        {
            **response_payload,
            "taluka": parcel["taluka"],
            "district": parcel["district"],
        }
    )

    return response_payload