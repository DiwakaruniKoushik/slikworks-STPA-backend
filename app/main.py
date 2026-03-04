# app/main.py

"""
STPA Backend - FastAPI Application
"""

from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.db import connect_to_mongo, close_mongo_connection, get_database
from app.api.v1 import (
    analyses,
    losses,
    hazards,
    constraints,
    guidewords,
    architecture,
    uca,
    lhc,
    cause,
    data,
)


async def ensure_indexes():
    """Create MongoDB indexes for all collections."""
    db = await get_database()
    # Analyses (multiple per project)
    await db.stpa_analyses.create_index("project_id")
    # Architecture
    await db.stpa_architecture.create_index("analysis_id", unique=True)
    # Controllers
    await db.stpa_controllers.create_index([("analysis_id", 1), ("controller_id", 1)], unique=True)
    await db.stpa_controllers.create_index("analysis_id")
    # UCA rows
    await db.stpa_uca_rows.create_index([("analysis_id", 1), ("uca_id", 1)], unique=True)
    await db.stpa_uca_rows.create_index("analysis_id")
    # Cause rows
    await db.stpa_cause_rows.create_index([("analysis_id", 1), ("tc_id", 1)], unique=True)
    await db.stpa_cause_rows.create_index("analysis_id")
    await db.stpa_cause_rows.create_index([("analysis_id", 1), ("generated_uca_id", 1)])
    # Guidewords
    await db.stpa_guidewords.create_index([("analysis_id", 1), ("guideword_id", 1)], unique=True)
    await db.stpa_guidewords.create_index("analysis_id")
    print("  MongoDB indexes ensured")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    await connect_to_mongo()
    await ensure_indexes()
    yield
    await close_mongo_connection()


app = FastAPI(
    title="STPA Backend API",
    description="FastAPI + MongoDB backend for STPA Analysis",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routes
app.include_router(analyses.router, prefix="/api/v1/stpa", tags=["analyses"])
app.include_router(losses.router, prefix="/api/v1/stpa", tags=["losses"])
app.include_router(hazards.router, prefix="/api/v1/stpa", tags=["hazards"])
app.include_router(constraints.router, prefix="/api/v1/stpa", tags=["constraints"])
app.include_router(guidewords.router, prefix="/api/v1/stpa", tags=["guidewords"])
app.include_router(architecture.router, prefix="/api/v1/stpa", tags=["architecture"])
app.include_router(uca.router, prefix="/api/v1/stpa", tags=["uca"])
app.include_router(lhc.router, prefix="/api/v1/stpa", tags=["lhc"])
app.include_router(cause.router, prefix="/api/v1/stpa", tags=["cause"])
app.include_router(data.router, prefix="/api/v1/stpa", tags=["data"])


@app.get("/health")
async def health_check():
    return {"status": "healthy", "service": "stpa-backend"}
