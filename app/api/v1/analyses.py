# app/api/v1/analyses.py

"""
STPA Analysis CRUD endpoints.
One analysis per project. Stores template selection.
"""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional

from app.auth import verify_supabase_token
from app.db import get_database

router = APIRouter()


# ============================================================================
# MODELS
# ============================================================================

class CreateAnalysisRequest(BaseModel):
    project_id: str
    template_type: str  # "sotif" or "ai_ml"


class AnalysisResponse(BaseModel):
    id: str
    project_id: str
    template_type: str
    status: str
    created_at: str
    updated_at: str


# ============================================================================
# ENDPOINTS
# ============================================================================

@router.get("/analyses/{project_id}")
async def get_analysis(
    project_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Get STPA analysis for a project."""
    db = await get_database()
    analysis = await db.stpa_analyses.find_one({"project_id": project_id})

    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    return {
        "analysis": {
            "id": str(analysis["_id"]),
            "project_id": analysis["project_id"],
            "template_type": analysis["template_type"],
            "status": analysis.get("status", "draft"),
            "created_at": analysis["created_at"].isoformat(),
            "updated_at": analysis["updated_at"].isoformat(),
        }
    }


@router.post("/analyses", status_code=201)
async def create_analysis(
    data: CreateAnalysisRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Create a new STPA analysis for a project."""
    db = await get_database()

    # Check if analysis already exists
    existing = await db.stpa_analyses.find_one({"project_id": data.project_id})
    if existing:
        raise HTTPException(
            status_code=409, detail="STPA analysis already exists for this project"
        )

    now = datetime.now(timezone.utc)
    doc = {
        "project_id": data.project_id,
        "template_type": data.template_type,
        "status": "draft",
        "created_by": user["email"],
        "created_at": now,
        "updated_at": now,
    }

    result = await db.stpa_analyses.insert_one(doc)

    return {
        "analysis": {
            "id": str(result.inserted_id),
            "project_id": data.project_id,
            "template_type": data.template_type,
            "status": "draft",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    }
