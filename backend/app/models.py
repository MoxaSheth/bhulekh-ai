from sqlalchemy import Column, Integer, String, Numeric, Boolean, Text, ForeignKey, TIMESTAMP
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func
from geoalchemy2 import Geometry
from app.database import Base


class LandParcel(Base):
    __tablename__ = "land_parcels"

    parcel_id = Column(Integer, primary_key=True, index=True)
    survey_number = Column(String(50), nullable=False)
    village_code = Column(String(30), nullable=False)
    taluka = Column(String(100))
    district = Column(String(100))
    official_area_sqm = Column(Numeric(12, 2), nullable=False)
    geom = Column(Geometry(geometry_type="POLYGON", srid=4326), nullable=False)
    created_at = Column(TIMESTAMP, server_default=func.now())


class LandRecord(Base):
    __tablename__ = "land_records"

    record_id = Column(Integer, primary_key=True, index=True)
    parcel_id = Column(Integer, ForeignKey("land_parcels.parcel_id", ondelete="CASCADE"))
    owner_name = Column(Text)
    owner_name_local = Column(Text, nullable=False)
    owner_name_english = Column(Text)
    language_code = Column(String(10), nullable=False)
    ocr_area_sqm = Column(Numeric(12, 2))
    ocr_extracted_area_sqm = Column(Numeric(12, 2))
    document_type = Column(String(50))
    raw_ocr_json = Column(JSONB)
    ocr_confidence = Column(Numeric(5, 2))
    uploaded_at = Column(TIMESTAMP, server_default=func.now())


class ValidationLog(Base):
    __tablename__ = "validation_logs"

    log_id = Column(Integer, primary_key=True, index=True)
    record_id = Column(Integer, ForeignKey("land_records.record_id", ondelete="CASCADE"))
    gis_computed_area_sqm = Column(Numeric(12, 2))
    area_discrepancy_pct = Column(Numeric(6, 2))
    has_boundary_overlap = Column(Boolean, default=False)
    validation_status = Column(String(30), nullable=False)
    remarks = Column(Text)
    checked_at = Column(TIMESTAMP, server_default=func.now())
