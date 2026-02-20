# app/api/v1/hazards.py

"""
STPA Hazards CRUD endpoints.
Hazards link to Losses via linked_loss_ids.
"""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional, List

from app.auth import verify_supabase_token
from app.db import get_database

router = APIRouter()


# ============================================================================
# MODELS
# ============================================================================

class CreateHazardRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    linked_loss_ids: Optional[List[str]] = []


class UpdateHazardRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    linked_loss_ids: Optional[List[str]] = None


# ============================================================================
# ENDPOINTS
# ============================================================================

@router.get("/analyses/{project_id}/hazards")
async def list_hazards(
    project_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """List all hazards for a project's STPA analysis with linked loss details."""
    db = await get_database()

    analysis = await db.stpa_analyses.find_one({"project_id": project_id})
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    analysis_id = str(analysis["_id"])

    # Get all losses for this analysis (for populating linked loss names)
    losses_map = {}
    async for loss in db.stpa_losses.find({"analysis_id": analysis_id}):
        losses_map[loss["loss_id"]] = {
            "loss_id": loss["loss_id"],
            "name": loss["name"],
        }

    cursor = db.stpa_hazards.find({"analysis_id": analysis_id}).sort("created_at", 1)
    hazards = []
    async for hazard in cursor:
        # Populate linked losses with names
        linked_losses = []
        for lid in hazard.get("linked_loss_ids", []):
            if lid in losses_map:
                linked_losses.append(losses_map[lid])

        hazards.append(
            {
                "id": str(hazard["_id"]),
                "hazard_id": hazard["hazard_id"],
                "name": hazard["name"],
                "description": hazard.get("description", ""),
                "linked_loss_ids": hazard.get("linked_loss_ids", []),
                "linked_losses": linked_losses,
                "created_by": hazard.get("created_by", ""),
                "updated_by": hazard.get("updated_by", ""),
                "created_at": hazard["created_at"].isoformat(),
                "updated_at": hazard["updated_at"].isoformat(),
            }
        )

    return {"hazards": hazards, "total": len(hazards)}


@router.post("/analyses/{project_id}/hazards", status_code=201)
async def create_hazard(
    project_id: str,
    data: CreateHazardRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Create a new hazard."""
    db = await get_database()

    analysis = await db.stpa_analyses.find_one({"project_id": project_id})
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    analysis_id = str(analysis["_id"])

    count = await db.stpa_hazards.count_documents({"analysis_id": analysis_id})
    hazard_id = f"H-{count + 1}"

    now = datetime.now(timezone.utc)
    doc = {
        "analysis_id": analysis_id,
        "hazard_id": hazard_id,
        "name": data.name,
        "description": data.description or "",
        "linked_loss_ids": data.linked_loss_ids or [],
        "created_by": user["email"],
        "updated_by": user["email"],
        "created_at": now,
        "updated_at": now,
    }

    result = await db.stpa_hazards.insert_one(doc)

    return {
        "hazard": {
            "id": str(result.inserted_id),
            "hazard_id": hazard_id,
            "name": data.name,
            "description": data.description or "",
            "linked_loss_ids": data.linked_loss_ids or [],
            "linked_losses": [],
            "created_by": user["email"],
            "updated_by": user["email"],
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    }


@router.patch("/analyses/{project_id}/hazards/{hazard_id}")
async def update_hazard(
    project_id: str,
    hazard_id: str,
    data: UpdateHazardRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Update a hazard."""
    db = await get_database()

    analysis = await db.stpa_analyses.find_one({"project_id": project_id})
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    updates = {"updated_by": user["email"], "updated_at": datetime.now(timezone.utc)}
    if data.name is not None:
        updates["name"] = data.name
    if data.description is not None:
        updates["description"] = data.description
    if data.linked_loss_ids is not None:
        updates["linked_loss_ids"] = data.linked_loss_ids

    result = await db.stpa_hazards.find_one_and_update(
        {"analysis_id": str(analysis["_id"]), "hazard_id": hazard_id},
        {"$set": updates},
        return_document=True,
    )

    if not result:
        raise HTTPException(status_code=404, detail="Hazard not found")

    return {
        "hazard": {
            "id": str(result["_id"]),
            "hazard_id": result["hazard_id"],
            "name": result["name"],
            "description": result.get("description", ""),
            "linked_loss_ids": result.get("linked_loss_ids", []),
            "linked_losses": [],
            "created_by": result.get("created_by", ""),
            "updated_by": result.get("updated_by", ""),
            "created_at": result["created_at"].isoformat(),
            "updated_at": result["updated_at"].isoformat(),
        }
    }


@router.delete("/analyses/{project_id}/hazards/{hazard_id}")
async def delete_hazard(
    project_id: str,
    hazard_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Delete a hazard. Also removes references from linked constraints."""
    db = await get_database()

    analysis = await db.stpa_analyses.find_one({"project_id": project_id})
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    analysis_id = str(analysis["_id"])

    result = await db.stpa_hazards.delete_one(
        {"analysis_id": analysis_id, "hazard_id": hazard_id}
    )

    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Hazard not found")

    # Remove references from constraints
    await db.stpa_constraints.update_many(
        {"analysis_id": analysis_id},
        {"$pull": {"linked_hazard_ids": hazard_id}},
    )

    return {"message": "Hazard deleted", "hazard_id": hazard_id}
