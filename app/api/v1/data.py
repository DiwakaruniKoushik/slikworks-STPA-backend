# app/api/v1/data.py

"""
Unified STPA data PATCH endpoint.

Accepts a partial payload of changed entities across all STPA sub-sections
and fans out to individual collection updates. Fires a single webhook at the end.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import verify_supabase_token
from app.db import get_database
from app.utils.webhook_helper import trigger_stpa_update_webhook

logger = logging.getLogger(__name__)

router = APIRouter()


# ============================================================================
# REQUEST MODELS
# ============================================================================


class LossPatch(BaseModel):
    loss_id: str
    name: Optional[str] = None
    description: Optional[str] = None


class HazardPatch(BaseModel):
    hazard_id: str
    name: Optional[str] = None
    description: Optional[str] = None
    linked_loss_ids: Optional[List[str]] = None


class ConstraintPatch(BaseModel):
    constraint_id: str
    name: Optional[str] = None
    description: Optional[str] = None
    linked_hazard_ids: Optional[List[str]] = None


class GuidewordPatch(BaseModel):
    guideword_id: str
    name: Optional[str] = None


class UcaRowPatch(BaseModel):
    uca_id: str
    context: Optional[str] = None
    generated_uca: Optional[str] = None
    mapped_hazard_id: Optional[str] = None
    comments: Optional[List[Dict[str, Any]]] = None


class CauseRowPatch(BaseModel):
    tc_id: str
    recommended_actions: Optional[str] = None
    severity_level: Optional[str] = None
    severity_rationale: Optional[str] = None
    likelihood_level: Optional[str] = None
    likelihood_rationale: Optional[str] = None
    tc_description: Optional[str] = None
    comments: Optional[List[Dict[str, Any]]] = None


class StpaDataUpdate(BaseModel):
    losses: Optional[List[LossPatch]] = None
    hazards: Optional[List[HazardPatch]] = None
    constraints: Optional[List[ConstraintPatch]] = None
    guidewords: Optional[List[GuidewordPatch]] = None
    uca_rows: Optional[List[UcaRowPatch]] = None
    cause_rows: Optional[List[CauseRowPatch]] = None


# ============================================================================
# HELPERS (cause risk scoring, reused from cause.py)
# ============================================================================

SEVERITY_SCORE_MAP: Dict[str, int] = {
    "fatality": 4,
    "major_injuries": 3,
    "minor_injuries": 2,
    "negligible": 1,
}

LIKELIHOOD_SCORE_MAP: Dict[str, int] = {
    "very_likely": 5,
    "likely": 4,
    "moderate": 3,
    "unlikely": 2,
    "very_unlikely": 1,
}


def _compute_risk_score(severity_slug: str, likelihood_slug: str) -> Optional[int]:
    s = SEVERITY_SCORE_MAP.get(severity_slug)
    li = LIKELIHOOD_SCORE_MAP.get(likelihood_slug)
    if s is None or li is None:
        return None
    return s * li


def _compute_risk_band(score: int) -> str:
    if score >= 18:
        return "Extreme"
    if score >= 15:
        return "Very High"
    if score >= 11:
        return "High"
    if score >= 7:
        return "Medium"
    if score >= 4:
        return "Low"
    return "Very Low"


# ============================================================================
# ENDPOINT
# ============================================================================


@router.patch("/analyses/{analysis_id}/data")
async def update_stpa_data(
    analysis_id: str,
    data: StpaDataUpdate,
    user: dict = Depends(verify_supabase_token),
):
    """
    Unified PATCH endpoint for STPA data updates.

    Accepts any subset of: losses, hazards, constraints, guidewords, uca_rows, cause_rows.
    Each field is a list of partial entity patches keyed by their respective ID field.

    Fans out to individual MongoDB updates and fires a single webhook.
    """
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    now = datetime.now(timezone.utc)
    update_types = set()
    total_updates = 0

    if data.losses:
        update_types.add("lhc")
        for patch in data.losses:
            fields: Dict[str, Any] = {
                "updated_by": user["email"],
                "updated_at": now,
            }
            if patch.name is not None:
                fields["name"] = patch.name
            if patch.description is not None:
                fields["description"] = patch.description
            if len(fields) > 2:
                await db.stpa_losses.update_one(
                    {"analysis_id": analysis_id, "loss_id": patch.loss_id},
                    {"$set": fields},
                )
                total_updates += 1

    if data.hazards:
        update_types.add("lhc")
        for patch in data.hazards:
            fields = {
                "updated_by": user["email"],
                "updated_at": now,
            }
            if patch.name is not None:
                fields["name"] = patch.name
            if patch.description is not None:
                fields["description"] = patch.description
            if patch.linked_loss_ids is not None:
                fields["linked_loss_ids"] = patch.linked_loss_ids
            if len(fields) > 2:
                await db.stpa_hazards.update_one(
                    {"analysis_id": analysis_id, "hazard_id": patch.hazard_id},
                    {"$set": fields},
                )
                total_updates += 1

    if data.constraints:
        update_types.add("lhc")
        for patch in data.constraints:
            fields = {
                "updated_by": user["email"],
                "updated_at": now,
            }
            if patch.name is not None:
                fields["name"] = patch.name
            if patch.description is not None:
                fields["description"] = patch.description
            if patch.linked_hazard_ids is not None:
                fields["linked_hazard_ids"] = patch.linked_hazard_ids
            if len(fields) > 2:
                await db.stpa_constraints.update_one(
                    {"analysis_id": analysis_id, "constraint_id": patch.constraint_id},
                    {"$set": fields},
                )
                total_updates += 1

    if data.guidewords:
        update_types.add("lhc")
        for patch in data.guidewords:
            fields = {
                "updated_by": user["email"],
                "updated_at": now,
            }
            if patch.name is not None:
                fields["name"] = patch.name
            if len(fields) > 2:
                await db.stpa_guidewords.update_one(
                    {"analysis_id": analysis_id, "guideword_id": patch.guideword_id},
                    {"$set": fields},
                )
                total_updates += 1

    if data.uca_rows:
        update_types.add("uca")
        for patch in data.uca_rows:
            fields = {
                "updated_by": user["email"],
                "updated_at": now,
            }
            if patch.context is not None:
                fields["context"] = patch.context
            if patch.generated_uca is not None:
                fields["generated_uca"] = patch.generated_uca
            if patch.mapped_hazard_id is not None:
                fields["mapped_hazard_id"] = patch.mapped_hazard_id
                hazard_doc = await db.stpa_hazards.find_one(
                    {"analysis_id": analysis_id, "hazard_id": patch.mapped_hazard_id}
                )
                fields["mapped_hazard_name"] = hazard_doc["name"] if hazard_doc else ""
            if patch.comments is not None:
                fields["comments"] = patch.comments

            if len(fields) > 2:
                await db.stpa_uca_rows.update_one(
                    {"analysis_id": analysis_id, "uca_id": patch.uca_id},
                    {
                        "$set": fields,
                        "$setOnInsert": {
                            "analysis_id": analysis_id,
                            "uca_id": patch.uca_id,
                            "created_by": user["email"],
                            "created_at": now,
                        },
                    },
                    upsert=True,
                )
                total_updates += 1

    if data.cause_rows:
        update_types.add("cause")
        for patch in data.cause_rows:
            fields = {
                "updated_by": user["email"],
                "updated_at": now,
            }
            if patch.recommended_actions is not None:
                fields["recommended_actions"] = patch.recommended_actions
            if patch.severity_level is not None:
                fields["severity_level"] = patch.severity_level
            if patch.severity_rationale is not None:
                fields["severity_rationale"] = patch.severity_rationale
            if patch.likelihood_level is not None:
                fields["likelihood_level"] = patch.likelihood_level
            if patch.likelihood_rationale is not None:
                fields["likelihood_rationale"] = patch.likelihood_rationale
            if patch.tc_description is not None:
                fields["tc_description"] = patch.tc_description
            if patch.comments is not None:
                fields["comments"] = patch.comments

            if patch.severity_level is not None or patch.likelihood_level is not None:
                existing = await db.stpa_cause_rows.find_one(
                    {"analysis_id": analysis_id, "tc_id": patch.tc_id}
                )
                if existing:
                    final_sev = patch.severity_level or existing.get("severity_level", "")
                    final_lik = patch.likelihood_level or existing.get("likelihood_level", "")
                    risk_score = _compute_risk_score(final_sev, final_lik)
                    if risk_score is not None:
                        fields["risk_score"] = risk_score
                        fields["risk_band"] = _compute_risk_band(risk_score)

            if len(fields) > 2:
                await db.stpa_cause_rows.update_one(
                    {"analysis_id": analysis_id, "tc_id": patch.tc_id},
                    {"$set": fields},
                )
                total_updates += 1

    if total_updates == 0:
        return {"message": "No updates to apply", "updated_count": 0}

    for ut in update_types:
        await trigger_stpa_update_webhook(
            project_id=analysis["project_id"],
            user_email=user["email"],
            update_type=ut,
            analysis_id=analysis_id,
        )

    logger.info(
        f"Unified update for STPA {analysis_id}: "
        f"{total_updates} entities across {list(update_types)}"
    )

    return {
        "message": f"Updated {total_updates} entities",
        "updated_count": total_updates,
        "update_types": list(update_types),
    }
