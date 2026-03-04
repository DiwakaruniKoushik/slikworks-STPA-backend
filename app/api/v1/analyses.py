# app/api/v1/analyses.py

"""
STPA Analysis CRUD endpoints.
Supports multiple analyses per project.
"""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional

from app.auth import verify_supabase_token
from app.db import get_database
from app.utils.webhook_helper import trigger_stpa_update_webhook
from bson import ObjectId

router = APIRouter()


# ============================================================================
# MODELS
# ============================================================================

class CreateAnalysisRequest(BaseModel):
    project_id: str
    name: str = "Untitled STPA Analysis"
    template_type: str  # "sotif" or "ai_ml"


class UpdateAnalysisRequest(BaseModel):
    name: Optional[str] = None


class AnalysisResponse(BaseModel):
    id: str
    project_id: str
    name: str
    template_type: str
    status: str
    created_at: str
    updated_at: str


# ============================================================================
# HELPERS
# ============================================================================

def _format_analysis(analysis: dict) -> dict:
    return {
        "id": str(analysis["_id"]),
        "project_id": analysis["project_id"],
        "name": analysis.get("name", "Untitled STPA Analysis"),
        "template_type": analysis["template_type"],
        "status": analysis.get("status", "draft"),
        "created_at": analysis["created_at"].isoformat(),
        "updated_at": analysis["updated_at"].isoformat(),
    }


# ============================================================================
# ENDPOINTS
# ============================================================================

@router.get("/projects/{project_id}/analyses")
async def list_analyses(
    project_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """List all STPA analyses for a project."""
    db = await get_database()
    cursor = db.stpa_analyses.find({"project_id": project_id}).sort("updated_at", -1)
    analyses = []
    async for analysis in cursor:
        analyses.append(_format_analysis(analysis))
    return {"analyses": analyses, "total": len(analyses)}


@router.get("/analyses/{analysis_id}")
async def get_analysis(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Get a single STPA analysis by its ID."""
    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")

    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    return {"analysis": _format_analysis(analysis)}


@router.post("/projects/{project_id}/analyses", status_code=201)
async def create_analysis(
    project_id: str,
    data: CreateAnalysisRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Create a new STPA analysis for a project."""
    db = await get_database()

    now = datetime.now(timezone.utc)
    doc = {
        "project_id": project_id,
        "name": data.name,
        "template_type": data.template_type,
        "status": "draft",
        "created_by": user["email"],
        "created_at": now,
        "updated_at": now,
    }

    result = await db.stpa_analyses.insert_one(doc)

    analysis_id = str(result.inserted_id)

    # Broadcast creation so other sessions see the new analysis in the list page
    await trigger_stpa_update_webhook(
        project_id=project_id,
        user_email=user["email"],
        update_type="general",
        analysis_id=analysis_id,
    )

    return {
        "analysis": {
            "id": analysis_id,
            "project_id": project_id,
            "name": data.name,
            "template_type": data.template_type,
            "status": "draft",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    }


@router.patch("/analyses/{analysis_id}")
async def update_analysis(
    analysis_id: str,
    data: UpdateAnalysisRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Rename / update an STPA analysis."""
    db = await get_database()

    updates = {"updated_at": datetime.now(timezone.utc)}
    if data.name is not None:
        updates["name"] = data.name

    try:
        result = await db.stpa_analyses.find_one_and_update(
            {"_id": ObjectId(analysis_id)},
            {"$set": updates},
            return_document=True,
        )
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")

    if not result:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    await trigger_stpa_update_webhook(
        project_id=result["project_id"],
        user_email=user["email"],
        update_type="general",
        analysis_id=analysis_id,
    )

    return {"analysis": _format_analysis(result)}


@router.delete("/analyses/{analysis_id}")
async def delete_analysis(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Delete an STPA analysis and all its child data."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")

    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    # Cascade delete all child collections
    await db.stpa_losses.delete_many({"analysis_id": analysis_id})
    await db.stpa_hazards.delete_many({"analysis_id": analysis_id})
    await db.stpa_constraints.delete_many({"analysis_id": analysis_id})
    await db.stpa_guidewords.delete_many({"analysis_id": analysis_id})
    await db.stpa_architecture.delete_many({"analysis_id": analysis_id})
    await db.stpa_controllers.delete_many({"analysis_id": analysis_id})
    await db.stpa_uca_rows.delete_many({"analysis_id": analysis_id})
    await db.stpa_cause_rows.delete_many({"analysis_id": analysis_id})
    await db.stpa_analyses.delete_one({"_id": ObjectId(analysis_id)})

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="general",
        analysis_id=analysis_id,
    )

    return {"message": "Analysis deleted", "analysis_id": analysis_id}
