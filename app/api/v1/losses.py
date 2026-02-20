# app/api/v1/losses.py

"""
STPA Losses CRUD endpoints.
"""

import uuid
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

class CreateLossRequest(BaseModel):
    name: str
    description: Optional[str] = ""


class UpdateLossRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None


# ============================================================================
# ENDPOINTS
# ============================================================================

@router.get("/analyses/{project_id}/losses")
async def list_losses(
    project_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """List all losses for a project's STPA analysis."""
    db = await get_database()

    # Get analysis
    analysis = await db.stpa_analyses.find_one({"project_id": project_id})
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    cursor = db.stpa_losses.find({"analysis_id": str(analysis["_id"])}).sort(
        "created_at", 1
    )
    losses = []
    async for loss in cursor:
        losses.append(
            {
                "id": str(loss["_id"]),
                "loss_id": loss["loss_id"],
                "name": loss["name"],
                "description": loss.get("description", ""),
                "created_by": loss.get("created_by", ""),
                "updated_by": loss.get("updated_by", ""),
                "created_at": loss["created_at"].isoformat(),
                "updated_at": loss["updated_at"].isoformat(),
            }
        )

    return {"losses": losses, "total": len(losses)}


@router.post("/analyses/{project_id}/losses", status_code=201)
async def create_loss(
    project_id: str,
    data: CreateLossRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Create a new loss."""
    db = await get_database()

    analysis = await db.stpa_analyses.find_one({"project_id": project_id})
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    analysis_id = str(analysis["_id"])

    # Generate sequential loss_id
    count = await db.stpa_losses.count_documents({"analysis_id": analysis_id})
    loss_id = f"L-{count + 1}"

    now = datetime.now(timezone.utc)
    doc = {
        "analysis_id": analysis_id,
        "loss_id": loss_id,
        "name": data.name,
        "description": data.description or "",
        "created_by": user["email"],
        "updated_by": user["email"],
        "created_at": now,
        "updated_at": now,
    }

    result = await db.stpa_losses.insert_one(doc)

    return {
        "loss": {
            "id": str(result.inserted_id),
            "loss_id": loss_id,
            "name": data.name,
            "description": data.description or "",
            "created_by": user["email"],
            "updated_by": user["email"],
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    }


@router.patch("/analyses/{project_id}/losses/{loss_id}")
async def update_loss(
    project_id: str,
    loss_id: str,
    data: UpdateLossRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Update a loss."""
    db = await get_database()

    analysis = await db.stpa_analyses.find_one({"project_id": project_id})
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    updates = {"updated_by": user["email"], "updated_at": datetime.now(timezone.utc)}
    if data.name is not None:
        updates["name"] = data.name
    if data.description is not None:
        updates["description"] = data.description

    result = await db.stpa_losses.find_one_and_update(
        {"analysis_id": str(analysis["_id"]), "loss_id": loss_id},
        {"$set": updates},
        return_document=True,
    )

    if not result:
        raise HTTPException(status_code=404, detail="Loss not found")

    return {
        "loss": {
            "id": str(result["_id"]),
            "loss_id": result["loss_id"],
            "name": result["name"],
            "description": result.get("description", ""),
            "created_by": result.get("created_by", ""),
            "updated_by": result.get("updated_by", ""),
            "created_at": result["created_at"].isoformat(),
            "updated_at": result["updated_at"].isoformat(),
        }
    }


@router.delete("/analyses/{project_id}/losses/{loss_id}")
async def delete_loss(
    project_id: str,
    loss_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Delete a loss. Also removes references from linked hazards."""
    db = await get_database()

    analysis = await db.stpa_analyses.find_one({"project_id": project_id})
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    analysis_id = str(analysis["_id"])

    result = await db.stpa_losses.delete_one(
        {"analysis_id": analysis_id, "loss_id": loss_id}
    )

    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Loss not found")

    # Remove references from hazards
    await db.stpa_hazards.update_many(
        {"analysis_id": analysis_id},
        {"$pull": {"linked_loss_ids": loss_id}},
    )

    return {"message": "Loss deleted", "loss_id": loss_id}
