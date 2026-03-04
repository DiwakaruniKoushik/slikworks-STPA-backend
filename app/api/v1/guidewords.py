"""
STPA Guidewords CRUD endpoints.
"""

from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import verify_supabase_token
from app.db import get_database
from app.utils.webhook_helper import trigger_stpa_update_webhook

router = APIRouter()


class CreateGuidewordRequest(BaseModel):
    name: str


class UpdateGuidewordRequest(BaseModel):
    name: Optional[str] = None


@router.get("/analyses/{analysis_id}/guidewords")
async def list_guidewords(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """List all guidewords for a project's STPA analysis."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    cursor = db.stpa_guidewords.find({"analysis_id": analysis_id}).sort(
        "created_at", 1
    )
    guidewords = []
    async for guideword in cursor:
        guidewords.append(
            {
                "id": str(guideword["_id"]),
                "guideword_id": guideword["guideword_id"],
                "name": guideword["name"],
                "created_by": guideword.get("created_by", ""),
                "updated_by": guideword.get("updated_by", ""),
                "created_at": guideword["created_at"].isoformat(),
                "updated_at": guideword["updated_at"].isoformat(),
            }
        )

    return {"guidewords": guidewords, "total": len(guidewords)}


@router.post("/analyses/{analysis_id}/guidewords", status_code=201)
async def create_guideword(
    analysis_id: str,
    data: CreateGuidewordRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Create a new guideword."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    count = await db.stpa_guidewords.count_documents({"analysis_id": analysis_id})
    guideword_id = f"GW-{count + 1}"

    now = datetime.now(timezone.utc)
    doc = {
        "analysis_id": analysis_id,
        "guideword_id": guideword_id,
        "name": data.name,
        "created_by": user["email"],
        "updated_by": user["email"],
        "created_at": now,
        "updated_at": now,
    }

    result = await db.stpa_guidewords.insert_one(doc)

    # Guidewords are part of the LHC “universe” for collaboration purposes
    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="lhc",
        analysis_id=analysis_id,
    )

    return {
        "guideword": {
            "id": str(result.inserted_id),
            "guideword_id": guideword_id,
            "name": data.name,
            "created_by": user["email"],
            "updated_by": user["email"],
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    }


@router.patch("/analyses/{analysis_id}/guidewords/{guideword_id}")
async def update_guideword(
    analysis_id: str,
    guideword_id: str,
    data: UpdateGuidewordRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Update a guideword."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    now = datetime.now(timezone.utc)
    updates = {"updated_by": user["email"], "updated_at": now}
    if data.name is not None:
        updates["name"] = data.name

    result = await db.stpa_guidewords.find_one_and_update(
        {"analysis_id": analysis_id, "guideword_id": guideword_id},
        {"$set": updates},
        return_document=True,
    )

    if not result:
        raise HTTPException(status_code=404, detail="Guideword not found")

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="lhc",
        analysis_id=analysis_id,
    )

    return {
        "guideword": {
            "id": str(result["_id"]),
            "guideword_id": result["guideword_id"],
            "name": result["name"],
            "created_by": result.get("created_by", ""),
            "updated_by": result.get("updated_by", ""),
            "created_at": result["created_at"].isoformat(),
            "updated_at": result["updated_at"].isoformat(),
        }
    }


@router.delete("/analyses/{analysis_id}/guidewords/{guideword_id}")
async def delete_guideword(
    analysis_id: str,
    guideword_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Delete a guideword."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    result = await db.stpa_guidewords.delete_one(
        {"analysis_id": analysis_id, "guideword_id": guideword_id}
    )

    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Guideword not found")

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="lhc",
        analysis_id=analysis_id,
    )

    return {"message": "Guideword deleted", "guideword_id": guideword_id}
