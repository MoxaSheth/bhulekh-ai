import logging
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, declarative_base
from app.config import settings

logger = logging.getLogger(__name__)

db_url = settings.DATABASE_URL
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+psycopg://", 1)
elif db_url.startswith("postgresql+psycopg2://"):
    db_url = db_url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
elif db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)

engine = create_engine(db_url, pool_pre_ping=True, pool_recycle=300)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

MIGRATION_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS land_parcels (
        parcel_id SERIAL PRIMARY KEY,
        survey_number VARCHAR(50) NOT NULL,
        village_code VARCHAR(30) NOT NULL,
        taluka VARCHAR(100),
        district VARCHAR(100),
        official_area_sqm NUMERIC(12, 2) NOT NULL DEFAULT 0,
        geom geometry(Polygon, 4326) NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "ALTER TABLE land_parcels ADD COLUMN IF NOT EXISTS survey_number VARCHAR(50)",
    "ALTER TABLE land_parcels ADD COLUMN IF NOT EXISTS village_code VARCHAR(30)",
    "ALTER TABLE land_parcels ADD COLUMN IF NOT EXISTS taluka VARCHAR(100)",
    "ALTER TABLE land_parcels ADD COLUMN IF NOT EXISTS district VARCHAR(100)",
    "ALTER TABLE land_parcels ADD COLUMN IF NOT EXISTS official_area_sqm NUMERIC(12, 2) DEFAULT 0",
    "ALTER TABLE land_parcels ADD COLUMN IF NOT EXISTS geom geometry(Polygon, 4326)",
    "ALTER TABLE land_parcels ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
    """
    CREATE TABLE IF NOT EXISTS land_records (
        record_id SERIAL PRIMARY KEY,
        parcel_id INTEGER REFERENCES land_parcels(parcel_id) ON DELETE CASCADE,
        document_type VARCHAR(50),
        language_code VARCHAR(10) DEFAULT 'en',
        owner_name TEXT,
        owner_name_local TEXT,
        owner_name_english TEXT,
        ocr_area_sqm NUMERIC(12, 2),
        ocr_extracted_area_sqm NUMERIC(12, 2),
        ocr_confidence NUMERIC(5, 2),
        raw_ocr_json JSONB,
        uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS parcel_id INTEGER",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS document_type VARCHAR(50)",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS language_code VARCHAR(10) DEFAULT 'en'",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS owner_name TEXT",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS owner_name_local TEXT",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS owner_name_english TEXT",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS ocr_area_sqm NUMERIC(12, 2)",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS ocr_extracted_area_sqm NUMERIC(12, 2)",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS ocr_confidence NUMERIC(5, 2)",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS raw_ocr_json JSONB",
    "ALTER TABLE land_records ADD COLUMN IF NOT EXISTS uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
    """
    CREATE TABLE IF NOT EXISTS validation_logs (
        log_id SERIAL PRIMARY KEY,
        record_id INTEGER REFERENCES land_records(record_id) ON DELETE CASCADE,
        gis_computed_area_sqm NUMERIC(12, 2),
        area_discrepancy_pct NUMERIC(6, 2),
        has_boundary_overlap BOOLEAN DEFAULT FALSE,
        validation_status VARCHAR(30) NOT NULL DEFAULT 'UNVERIFIED',
        remarks TEXT,
        checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "ALTER TABLE validation_logs ADD COLUMN IF NOT EXISTS record_id INTEGER",
    "ALTER TABLE validation_logs ADD COLUMN IF NOT EXISTS gis_computed_area_sqm NUMERIC(12, 2)",
    "ALTER TABLE validation_logs ADD COLUMN IF NOT EXISTS area_discrepancy_pct NUMERIC(6, 2)",
    "ALTER TABLE validation_logs ADD COLUMN IF NOT EXISTS has_boundary_overlap BOOLEAN DEFAULT FALSE",
    "ALTER TABLE validation_logs ADD COLUMN IF NOT EXISTS validation_status VARCHAR(30) DEFAULT 'UNVERIFIED'",
    "ALTER TABLE validation_logs ADD COLUMN IF NOT EXISTS remarks TEXT",
    "ALTER TABLE validation_logs ADD COLUMN IF NOT EXISTS checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
]


def run_startup_migrations() -> None:
    """Ensures PostGIS and all required tables/columns exist safely without dropping data."""
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
    except Exception as exc:
        logger.warning("Skipping CREATE EXTENSION postgis (may already exist or lack privileges): %s", exc)

    with engine.begin() as conn:
        for stmt in MIGRATION_STATEMENTS:
            conn.execute(text(stmt))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()