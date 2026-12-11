from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy import text
from app.database import engine
from app.routers import parcels, records

app = FastAPI(title="Bhulekh AI - Land Record Digitization & Spatial Validation API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(parcels.router)
app.include_router(records.router)

FRONTEND_INDEX = Path(__file__).resolve().parents[2] / "frontend" / "index.html"


@app.get("/", include_in_schema=False)
def serve_home():
    return FileResponse(FRONTEND_INDEX)


@app.get("/health")
def health_check():
    with engine.connect() as conn:
        postgis_ver = conn.execute(text("SELECT PostGIS_Version();")).scalar()
    return {"status": "ok", "postgis_version": postgis_ver}
