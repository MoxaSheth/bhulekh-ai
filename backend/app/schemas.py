from pydantic import BaseModel
from typing import Optional, List


class SpatialValidationResponse(BaseModel):
    parcel_id: int
    survey_number: str
    ocr_area_sqm: float
    gis_computed_area_sqm: float
    area_discrepancy_pct: float
    has_boundary_overlap: bool
    validation_status: str


class ScanAndVerifyResponse(BaseModel):
    record_id: int
    parcel_id: Optional[int] = None
    survey_number: str
    village_code: str
    owner_name: str
    document_type: str
    language_code: str
    ocr_confidence: float
    extracted_lines: List[str]
    ocr_area_sqm: float
    gis_computed_area_sqm: float
    area_discrepancy_pct: float
    has_boundary_overlap: bool
    validation_status: str
    remarks: str
