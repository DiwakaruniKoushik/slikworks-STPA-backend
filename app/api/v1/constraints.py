# app/api/v1/constraints.py

"""
STPA Constraints CRUD endpoints.
Constraints link to Hazards via linked_hazard_ids.
"""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional, List
from bson import ObjectId

from app.auth import verify_supabase_token
from app.db import get_database
from app.utils.webhook_helper import trigger_stpa_update_webhook

router = APIRouter()


# ============================================================================
# MODELS
# ============================================================================

class CreateConstraintRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    linked_hazard_ids: Optional[List[str]] = []


class UpdateConstraintRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    linked_hazard_ids: Optional[List[str]] = None


# ============================================================================
# ENDPOINTS
# ============================================================================

@router.get("/analyses/{analysis_id}/constraints")
async def list_constraints(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """List all constraints for a project's STPA analysis with linked hazard details."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    # Get all hazards for populating linked hazard names
    hazards_map = {}
    async for hazard in db.stpa_hazards.find({"analysis_id": analysis_id}):
        hazards_map[hazard["hazard_id"]] = {
            "hazard_id": hazard["hazard_id"],
            "name": hazard["name"],
        }

    cursor = db.stpa_constraints.find({"analysis_id": analysis_id}).sort(
        "created_at", 1
    )
    constraints = []
    async for constraint in cursor:
        linked_hazards = []
        for hid in constraint.get("linked_hazard_ids", []):
            if hid in hazards_map:
                linked_hazards.append(hazards_map[hid])

        constraints.append(
            {
                "id": str(constraint["_id"]),
                "constraint_id": constraint["constraint_id"],
                "name": constraint["name"],
                "description": constraint.get("description", ""),
                "linked_hazard_ids": constraint.get("linked_hazard_ids", []),
                "linked_hazards": linked_hazards,
                "created_by": constraint.get("created_by", ""),
                "updated_by": constraint.get("updated_by", ""),
                "created_at": constraint["created_at"].isoformat(),
                "updated_at": constraint["updated_at"].isoformat(),
            }
        )

    return {"constraints": constraints, "total": len(constraints)}


@router.post("/analyses/{analysis_id}/constraints", status_code=201)
async def create_constraint(
    analysis_id: str,
    data: CreateConstraintRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Create a new constraint."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    count = await db.stpa_constraints.count_documents({"analysis_id": analysis_id})
    constraint_id = f"SC-{count + 1}"

    now = datetime.now(timezone.utc)
    doc = {
        "analysis_id": analysis_id,
        "constraint_id": constraint_id,
        "name": data.name,
        "description": data.description or "",
        "linked_hazard_ids": data.linked_hazard_ids or [],
        "created_by": user["email"],
        "updated_by": user["email"],
        "created_at": now,
        "updated_at": now,
    }

    result = await db.stpa_constraints.insert_one(doc)

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="lhc",
        analysis_id=analysis_id,
    )

    return {
        "constraint": {
            "id": str(result.inserted_id),
            "constraint_id": constraint_id,
            "name": data.name,
            "description": data.description or "",
            "linked_hazard_ids": data.linked_hazard_ids or [],
            "linked_hazards": [],
            "created_by": user["email"],
            "updated_by": user["email"],
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    }


@router.patch("/analyses/{analysis_id}/constraints/{constraint_id}")
async def update_constraint(
    analysis_id: str,
    constraint_id: str,
    data: UpdateConstraintRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Update a constraint."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    updates = {"updated_by": user["email"], "updated_at": datetime.now(timezone.utc)}
    if data.name is not None:
        updates["name"] = data.name
    if data.description is not None:
        updates["description"] = data.description
    if data.linked_hazard_ids is not None:
        updates["linked_hazard_ids"] = data.linked_hazard_ids

    result = await db.stpa_constraints.find_one_and_update(
        {"analysis_id": analysis_id, "constraint_id": constraint_id},
        {"$set": updates},
        return_document=True,
    )

    if not result:
        raise HTTPException(status_code=404, detail="Constraint not found")

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="lhc",
        analysis_id=analysis_id,
    )

    return {
        "constraint": {
            "id": str(result["_id"]),
            "constraint_id": result["constraint_id"],
            "name": result["name"],
            "description": result.get("description", ""),
            "linked_hazard_ids": result.get("linked_hazard_ids", []),
            "linked_hazards": [],
            "created_by": result.get("created_by", ""),
            "updated_by": result.get("updated_by", ""),
            "created_at": result["created_at"].isoformat(),
            "updated_at": result["updated_at"].isoformat(),
        }
    }


@router.delete("/analyses/{analysis_id}/constraints/{constraint_id}")
async def delete_constraint(
    analysis_id: str,
    constraint_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Delete a constraint."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    result = await db.stpa_constraints.delete_one(
        {"analysis_id": analysis_id, "constraint_id": constraint_id}
    )

    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Constraint not found")

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="lhc",
        analysis_id=analysis_id,
    )

    return {"message": "Constraint deleted", "constraint_id": constraint_id}
