# app/api/v1/analyses.py

"""
STPA Analysis CRUD endpoints.
Supports multiple analyses per project.
"""

import asyncio
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import verify_supabase_token
from app.db import get_database
from app.utils.webhook_helper import trigger_stpa_update_webhook
from app.api.v1.uca import _get_effective_guidewords, _make_uca_id, GUIDEWORDS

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


# ============================================================================
# SNAPSHOT — single-request full data fetch for real-time collaboration refresh
# ============================================================================

@router.get("/analyses/{analysis_id}/snapshot")
async def get_analysis_snapshot(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """
    Return all STPA data for an analysis in a single response.

    Mirrors the HAZOP pattern where getHAZOP() returns everything at once.
    Used by the frontend on every WebSocket collaboration event so one HTTP
    request replaces the previous 4+ parallel requests.
    """
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    # ── fetch all collections in parallel ───────────────────────────────────
    (
        losses_docs,
        hazards_docs,
        constraints_docs,
        guidewords_docs,
        arch_doc,
        controllers_docs,
        uca_rows_docs,
        cause_rows_docs,
    ) = await asyncio.gather(
        db.stpa_losses.find({"analysis_id": analysis_id}).sort("created_at", 1).to_list(None),
        db.stpa_hazards.find({"analysis_id": analysis_id}).sort("created_at", 1).to_list(None),
        db.stpa_constraints.find({"analysis_id": analysis_id}).sort("created_at", 1).to_list(None),
        db.stpa_guidewords.find({"analysis_id": analysis_id}).sort("created_at", 1).to_list(None),
        db.stpa_architecture.find_one({"analysis_id": analysis_id}),
        db.stpa_controllers.find({"analysis_id": analysis_id}).sort("created_at", 1).to_list(None),
        db.stpa_uca_rows.find({"analysis_id": analysis_id}).to_list(None),
        db.stpa_cause_rows.find({"analysis_id": analysis_id}).sort("created_at", 1).to_list(None),
    )

    # ── shape losses ────────────────────────────────────────────────────────
    losses = [
        {
            "id": str(d["_id"]),
            "loss_id": d["loss_id"],
            "name": d["name"],
            "description": d.get("description", ""),
            "created_by": d.get("created_by", ""),
            "updated_by": d.get("updated_by", ""),
            "created_at": d["created_at"].isoformat(),
            "updated_at": d["updated_at"].isoformat(),
        }
        for d in losses_docs
    ]

    # ── shape hazards ───────────────────────────────────────────────────────
    loss_map = {d["loss_id"]: d["name"] for d in losses_docs}
    hazards = [
        {
            "id": str(d["_id"]),
            "hazard_id": d["hazard_id"],
            "name": d["name"],
            "description": d.get("description", ""),
            "linked_loss_ids": d.get("linked_loss_ids", []),
            "linked_losses": [
                {"loss_id": lid, "name": loss_map.get(lid, "")}
                for lid in d.get("linked_loss_ids", [])
            ],
            "created_by": d.get("created_by", ""),
            "updated_by": d.get("updated_by", ""),
            "created_at": d["created_at"].isoformat(),
            "updated_at": d["updated_at"].isoformat(),
        }
        for d in hazards_docs
    ]

    # ── shape constraints ───────────────────────────────────────────────────
    hazard_map = {d["hazard_id"]: d["name"] for d in hazards_docs}
    constraints = [
        {
            "id": str(d["_id"]),
            "constraint_id": d["constraint_id"],
            "name": d["name"],
            "description": d.get("description", ""),
            "linked_hazard_ids": d.get("linked_hazard_ids", []),
            "linked_hazards": [
                {"hazard_id": hid, "name": hazard_map.get(hid, "")}
                for hid in d.get("linked_hazard_ids", [])
            ],
            "created_by": d.get("created_by", ""),
            "updated_by": d.get("updated_by", ""),
            "created_at": d["created_at"].isoformat(),
            "updated_at": d["updated_at"].isoformat(),
        }
        for d in constraints_docs
    ]

    # ── shape guidewords ────────────────────────────────────────────────────
    guidewords = [
        {
            "id": str(d["_id"]),
            "guideword_id": d["guideword_id"],
            "name": d["name"],
            "created_by": d.get("created_by", ""),
            "updated_by": d.get("updated_by", ""),
            "created_at": d["created_at"].isoformat(),
            "updated_at": d["updated_at"].isoformat(),
        }
        for d in guidewords_docs
    ]

    # ── shape architecture ──────────────────────────────────────────────────
    has_diagram = bool(arch_doc and arch_doc.get("diagram_data"))
    controllers = [
        {
            "controller_id": c["controller_id"],
            "name": c["name"],
            "control_actions": c.get("control_actions", []),
            "created_by": c.get("created_by", ""),
            "updated_by": c.get("updated_by", ""),
            "created_at": c["created_at"].isoformat(),
            "updated_at": c["updated_at"].isoformat(),
        }
        for c in controllers_docs
    ]

    # ── shape UCA rows (rebuild full matrix like getUcaMatrix) ─────────────
    has_controllers = len(controllers_docs) > 0
    effective_guidewords = await _get_effective_guidewords(db, analysis_id)

    persisted_map: Dict[str, Dict[str, Any]] = {}
    for doc in uca_rows_docs:
        persisted_map[doc["uca_id"]] = {
            "context": doc.get("context", ""),
            "generated_uca_id": doc.get("generated_uca_id", ""),
            "generated_uca": doc.get("generated_uca", ""),
            "mapped_hazard_id": doc.get("mapped_hazard_id", ""),
            "mapped_hazard_name": doc.get("mapped_hazard_name", ""),
            "comments": doc.get("comments", []),
        }

    uca_rows: List[Dict[str, Any]] = []
    if has_diagram and has_controllers:
        for ctrl in controllers_docs:
            for action in ctrl.get("control_actions", []):
                for gw in effective_guidewords:
                    uca_id = _make_uca_id(
                        ctrl["controller_id"], action["action_id"], gw
                    )
                    saved = persisted_map.get(uca_id, {})
                    uca_rows.append({
                        "uca_id": uca_id,
                        "controller_id": ctrl["controller_id"],
                        "controller_name": ctrl["name"],
                        "action_id": action["action_id"],
                        "action_name": action["name"],
                        "guideword": gw,
                        "context": saved.get("context", ""),
                        "generated_uca_id": saved.get("generated_uca_id", ""),
                        "generated_uca": saved.get("generated_uca", ""),
                        "mapped_hazard_id": saved.get("mapped_hazard_id", ""),
                        "mapped_hazard_name": saved.get("mapped_hazard_name", ""),
                        "comments": saved.get("comments", []),
                    })

    # ── shape cause rows ────────────────────────────────────────────────────
    cause_rows = [
        {
            "tc_id": d["tc_id"],
            "generated_uca_id": d.get("generated_uca_id", ""),
            "uca_description": d.get("uca_description", ""),
            "context": d.get("context", ""),
            "hazard_id": d.get("hazard_id", ""),
            "hazard_name": d.get("hazard_name", ""),
            "controller_name": d.get("controller_name", ""),
            "tc_description": d.get("tc_description", ""),
            "recommended_actions": d.get("recommended_actions", ""),
            "severity_level": d.get("severity_level", ""),
            "severity_rationale": d.get("severity_rationale", ""),
            "likelihood_level": d.get("likelihood_level", ""),
            "likelihood_rationale": d.get("likelihood_rationale", ""),
            "risk_score": d.get("risk_score"),
            "risk_band": d.get("risk_band", ""),
            "comments": d.get("comments", []),
            "updated_by": d.get("updated_by", ""),
            "updated_at": d["updated_at"].isoformat() if d.get("updated_at") else "",
        }
        for d in cause_rows_docs
    ]

    return {
        "analysis": _format_analysis(analysis),
        "losses": losses,
        "hazards": hazards,
        "constraints": constraints,
        "guidewords": guidewords,
        "architecture": {
            "has_diagram": has_diagram,
            "controllers": controllers,
            "total_controllers": len(controllers),
        },
        "uca": {
            "has_diagram": has_diagram,
            "has_controllers": has_controllers,
            "rows": uca_rows,
            "total": len(uca_rows),
        },
        "cause": {
            "rows": cause_rows,
            "total": len(cause_rows),
        },
    }
