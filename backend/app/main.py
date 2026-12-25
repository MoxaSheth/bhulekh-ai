import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text

from app.database import engine, run_startup_migrations
from app.routers import parcels, records

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        run_startup_migrations()
        logger.info("Startup schema verification completed.")
    except Exception as exc:
        logger.error("Startup migration failed (app will keep running): %s", exc)
    yield


app = FastAPI(
    title="Bhulekh AI - Land Record Digitization & Spatial Validation API",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": "Invalid request parameters.", "errors": exc.errors()},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception):
    logger.exception("Unhandled server error: %s", exc)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error: {exc}"},
    )


app.include_router(parcels.router)
app.include_router(records.router)

FRONTEND_INDEX = Path(__file__).resolve().parents[2] / "frontend" / "index.html"


@app.get("/", include_in_schema=False)
def serve_home():
    return FileResponse(FRONTEND_INDEX)


@app.get("/health")
def health_check():
    try:
        with engine.connect() as conn:
            postgis_ver = conn.execute(text("SELECT PostGIS_Version();")).scalar()
        return {"status": "ok", "postgis_version": postgis_ver}
    except Exception as exc:
        logger.error("Health check failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"status": "error", "detail": f"Database/PostGIS check failed: {exc}"},
        )
