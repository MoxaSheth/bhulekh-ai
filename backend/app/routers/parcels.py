from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text
from app.database import get_db
from app.config import settings
from app.schemas import SpatialValidationResponse

router = APIRouter(prefix="/api/parcels", tags=["Parcels"])


@router.get("/")
def list_parcels_geojson(db: Session = Depends(get_db)):
    """Returns all parcels with latest validation status as a GeoJSON FeatureCollection."""
    query = text("""
        SELECT 
            p.parcel_id,
            p.survey_number,
            p.village_code,
            p.taluka,
            p.district,
            p.official_area_sqm,
            ROUND(ST_Area(p.geom::geography)::numeric, 2) AS gis_area_sqm,
            ST_AsGeoJSON(p.geom)::json AS geometry,
            COALESCE(
                (
                    SELECT vl.validation_status
                    FROM validation_logs vl
                    JOIN land_records lr ON lr.record_id = vl.record_id
                    WHERE lr.parcel_id = p.parcel_id
                    ORDER BY vl.checked_at DESC, vl.log_id DESC
                    LIMIT 1
                ),
                'UNVERIFIED'
            ) AS latest_status
        FROM land_parcels p
        ORDER BY p.parcel_id;
    """)
    rows = db.execute(query).mappings().all()

    features = [
        {
            "type": "Feature",
            "geometry": row["geometry"],
            "properties": {
                "parcel_id": row["parcel_id"],
                "survey_number": row["survey_number"],
                "village_code": row["village_code"],
                "taluka": row["taluka"],
                "district": row["district"],
                "official_area_sqm": float(row["official_area_sqm"] or 0.0),
                "gis_area_sqm": float(row["gis_area_sqm"] or 0.0),
                "latest_status": row["latest_status"],
            },
        }
        for row in rows
    ]
    return {"type": "FeatureCollection", "features": features}


@router.post("/{parcel_id}/validate-spatial", response_model=SpatialValidationResponse)
def validate_parcel_geometry(parcel_id: int, ocr_area_sqm: float, db: Session = Depends(get_db)):
    """Cross-checks OCR extracted area against PostGIS polygon area and checks neighbor overlaps."""
    query = text("""
        SELECT 
            p1.parcel_id,
            p1.survey_number,
            p1.official_area_sqm,
            ROUND(ST_Area(p1.geom::geography)::numeric, 2) AS gis_area_sqm,
            EXISTS (
                SELECT 1 FROM land_parcels p2
                WHERE p2.parcel_id != p1.parcel_id
                  AND p2.village_code = p1.village_code
                  AND ST_Overlaps(p1.geom, p2.geom)
            ) AS has_overlap
        FROM land_parcels p1
        WHERE p1.parcel_id = :pid;
    """)
    result = db.execute(query, {"pid": parcel_id}).mappings().first()

    if not result:
        raise HTTPException(status_code=404, detail="Parcel not found")

    gis_area = float(result["gis_area_sqm"])
    discrepancy_pct = round(abs(ocr_area_sqm - gis_area) / gis_area * 100, 2) if gis_area > 0 else 0.0

    if result["has_overlap"]:
        status = "OVERLAP_FLAGGED"
    elif discrepancy_pct > settings.AREA_TOLERANCE_PCT:
        status = "AREA_MISMATCH"
    else:
        status = "VERIFIED"

    return {
        "parcel_id": result["parcel_id"],
        "survey_number": result["survey_number"],
        "ocr_area_sqm": ocr_area_sqm,
        "gis_computed_area_sqm": gis_area,
        "area_discrepancy_pct": discrepancy_pct,
        "has_boundary_overlap": result["has_overlap"],
        "validation_status": status,
    }
