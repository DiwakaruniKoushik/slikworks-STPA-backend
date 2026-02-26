# app/api/v1/uca.py

"""
STPA UCA (Unsafe Control Actions) endpoints.

- GET   full UCA matrix (controller × control_action × 4 guidewords)
- PATCH a single UCA row (update context, uca_text, hazard)
- POST  /uca/analyze  – send context-filled rows to Claude for UCA generation
"""

import json
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import verify_supabase_token
from app.db import get_database
from app.config import settings
from app.utils.webhook_helper import trigger_stpa_update_webhook

logger = logging.getLogger(__name__)

router = APIRouter()

# ============================================================================
# CONSTANTS
# ============================================================================

GUIDEWORDS: List[str] = [
    "provided",
    "not provided",
    "provided too late/early",
    "provided for too long",
]

# ============================================================================
# MODELS
# ============================================================================


class UCAUpdateRequest(BaseModel):
    """Body for PATCH – editable fields."""
    context: Optional[str] = None
    generated_uca: Optional[str] = None
    mapped_hazard_id: Optional[str] = None
    comments: Optional[List[Dict[str, Any]]] = None


# ============================================================================
# HELPERS
# ============================================================================


def _make_uca_id(controller_id: str, action_id: str, guideword: str) -> str:
    """Deterministic composite key for a UCA row."""
    gw_slug = guideword.replace(" ", "_").replace("/", "_")
    return f"{controller_id}__{action_id}__{gw_slug}"


def _guideword_slug(guideword: str) -> str:
    return guideword.replace(" ", "_").replace("/", "_")


def _guideword_from_uca_id(uca_id: str, allowed_guidewords: List[str]) -> str:
    parts = uca_id.split("__")
    gw_slug = parts[2] if len(parts) > 2 else ""

    for gw in allowed_guidewords:
        if _guideword_slug(gw) == gw_slug:
            return gw

    # Fallback for legacy rows
    return gw_slug.replace("_", " ").replace("  ", " / ", 1)


async def _get_effective_guidewords(db, analysis_id: str) -> List[str]:
    guidewords: List[str] = []
    cursor = db.stpa_guidewords.find({"analysis_id": analysis_id}).sort("created_at", 1)
    async for row in cursor:
        name = (row.get("name") or "").strip()
        if name:
            guidewords.append(name)
    return guidewords if guidewords else GUIDEWORDS


# ============================================================================
# GET  –  full matrix
# ============================================================================


@router.get("/analyses/{analysis_id}/uca")
async def get_uca_matrix(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """
    Return the full UCA matrix for a project.

    The matrix = every (controller, control_action, guideword) combination.
    Persisted values (context, generated_uca, hazard) are merged in.
    """
    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")
    effective_guidewords = await _get_effective_guidewords(db, analysis_id)

    # Check architecture / controllers prerequisites
    arch = await db.stpa_architecture.find_one({"analysis_id": analysis_id})
    has_diagram = bool(arch and arch.get("diagram_data"))

    controllers_cursor = db.stpa_controllers.find(
        {"analysis_id": analysis_id}
    ).sort("created_at", 1)
    controllers: List[Dict[str, Any]] = []
    async for ctrl in controllers_cursor:
        controllers.append(ctrl)

    # Unblock UCA once at least one controller/component exists, even if
    # control actions are not populated yet (manual architecture flow).
    has_controllers = len(controllers) > 0

    if not has_diagram or not has_controllers:
        return {
            "has_diagram": has_diagram,
            "has_controllers": has_controllers,
            "rows": [],
            "total": 0,
        }

    # Load persisted row data
    persisted_cursor = db.stpa_uca_rows.find({"analysis_id": analysis_id})
    persisted_map: Dict[str, Dict[str, Any]] = {}
    async for doc in persisted_cursor:
        persisted_map[doc["uca_id"]] = {
            "context": doc.get("context", ""),
            "generated_uca_id": doc.get("generated_uca_id", ""),
            "generated_uca": doc.get("generated_uca", ""),
            "mapped_hazard_id": doc.get("mapped_hazard_id", ""),
            "mapped_hazard_name": doc.get("mapped_hazard_name", ""),
            "comments": doc.get("comments", []),
        }

    # Build the matrix
    rows: List[Dict[str, Any]] = []
    for ctrl in controllers:
        for action in ctrl.get("control_actions", []):
            for gw in effective_guidewords:
                uca_id = _make_uca_id(
                    ctrl["controller_id"], action["action_id"], gw
                )
                saved = persisted_map.get(uca_id, {})
                rows.append(
                    {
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
                    }
                )

    return {
        "has_diagram": True,
        "has_controllers": True,
        "rows": rows,
        "total": len(rows),
    }


# ============================================================================
# PATCH  –  update a single row
# ============================================================================


@router.patch("/analyses/{analysis_id}/uca/{uca_id}")
async def update_uca_row(
    analysis_id: str,
    uca_id: str,
    data: UCAUpdateRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Update editable fields for a single UCA row (upsert)."""
    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    now = datetime.now(timezone.utc)

    set_fields: Dict[str, Any] = {
        "updated_by": user["email"],
        "updated_at": now,
    }
    if data.context is not None:
        set_fields["context"] = data.context
    if data.generated_uca is not None:
        set_fields["generated_uca"] = data.generated_uca
    if data.mapped_hazard_id is not None:
        set_fields["mapped_hazard_id"] = data.mapped_hazard_id
        # Resolve hazard name from LHC hazards
        hazard_doc = await db.stpa_hazards.find_one(
            {"analysis_id": analysis_id, "hazard_id": data.mapped_hazard_id}
        )
        set_fields["mapped_hazard_name"] = hazard_doc["name"] if hazard_doc else ""

    if data.comments is not None:
        set_fields["comments"] = data.comments

    await db.stpa_uca_rows.update_one(
        {"analysis_id": analysis_id, "uca_id": uca_id},
        {
            "$set": set_fields,
            "$setOnInsert": {
                "analysis_id": analysis_id,
                "uca_id": uca_id,
                "guideword": _guideword_from_uca_id(uca_id, await _get_effective_guidewords(db, analysis_id)),
                "created_by": user["email"],
                "created_at": now,
            },
        },
        upsert=True,
    )

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="uca",
        analysis_id=analysis_id,
    )

    return {
        "uca_id": uca_id,
        "updated_at": now.isoformat(),
        **{k: v for k, v in set_fields.items() if k not in ("updated_by", "updated_at")},
    }


# ============================================================================
# POST  –  Claude analysis
# ============================================================================


def _build_uca_prompt(rows_payload: List[Dict], hazards_payload: List[Dict]) -> str:
    """Build the prompt sent to Claude for UCA + hazard mapping."""
    return f"""You are a safety analyst performing STPA (Systems-Theoretic Process Analysis).

You are given a list of candidate rows. Each row has a controller/component, a control action, a guideword, and a context description.

You are also given a catalog of known hazards from the system's hazard analysis.

For EACH candidate row, you must:
1. Generate an Unsafe Control Action (UCA) statement. The UCA is a concise sentence describing the unsafe behavior, incorporating the controller, control action, guideword, and context.
2. Map the UCA to the single most relevant hazard from the hazard catalog. Use the hazard_id from the catalog. If nothing fits well, use the first hazard in the catalog.

Rules:
- Return ONLY valid JSON with no explanation, no markdown, no code fences.
- The output array MUST have the same length and order as the input rows.

Input rows:
{json.dumps(rows_payload, indent=2)}

Hazard catalog:
{json.dumps(hazards_payload, indent=2)}

Return the result in this exact format:
{{
  "results": [
    {{
      "uca_id": "<the uca_id from the input row>",
      "uca": "<generated UCA statement>",
      "hazard_id": "<hazard_id from catalog>"
    }}
  ]
}}"""


def _call_claude(prompt: str) -> Dict[str, Any]:
    """Call Claude and return parsed JSON."""
    import anthropic

    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="Anthropic API key not configured")

    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)

    try:
        message = client.messages.create(
            model="claude-sonnet-4-5-20250929",
            max_tokens=8000,
            temperature=0.1,
            messages=[
                {"role": "user", "content": [{"type": "text", "text": prompt}]}
            ],
        )

        raw_text = message.content[0].text

        # Clean markdown fences if present
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.split("\n")
            lines = [l for l in lines if not l.strip().startswith("```")]
            cleaned = "\n".join(lines)

        return json.loads(cleaned)

    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse Claude UCA response: {e}")
        raise HTTPException(status_code=500, detail="AI returned invalid JSON. Please try again.")
    except Exception as e:
        logger.error(f"Claude API error during UCA analysis: {e}")
        raise HTTPException(status_code=500, detail=f"AI analysis failed: {str(e)}")


@router.post("/analyses/{analysis_id}/uca/analyze")
async def analyze_uca(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """
    Run AI analysis on UCA rows that have context but no generated UCA yet.

    Steps:
    1. Gather rows with context present AND generated_uca empty.
    2. Fetch hazard catalog from LHC.
    3. Send to Claude.
    4. Persist results and return updated rows.
    """
    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    # 1. Get all persisted UCA rows with context
    all_rows_cursor = db.stpa_uca_rows.find({"analysis_id": analysis_id})
    candidate_rows: List[Dict[str, Any]] = []
    async for doc in all_rows_cursor:
        context = doc.get("context", "").strip()
        generated = doc.get("generated_uca", "").strip()
        if context and not generated:
            candidate_rows.append(doc)
    effective_guidewords = await _get_effective_guidewords(db, analysis_id)


    if not candidate_rows:
        raise HTTPException(
            status_code=400,
            detail="No rows with context available for analysis (all rows either have no context or are already analyzed).",
        )

    # We also need controller/action names for the prompt — rebuild from matrix
    controllers_cursor = db.stpa_controllers.find({"analysis_id": analysis_id})
    ctrl_map: Dict[str, str] = {}
    action_map: Dict[str, str] = {}
    async for ctrl in controllers_cursor:
        ctrl_map[ctrl["controller_id"]] = ctrl["name"]
        for action in ctrl.get("control_actions", []):
            action_map[action["action_id"]] = action["name"]

    # Build rows payload for Claude
    rows_payload: List[Dict] = []
    for doc in candidate_rows:
        uca_id = doc["uca_id"]
        parts = uca_id.split("__")
        controller_id = parts[0] if len(parts) > 0 else ""
        action_id = parts[1] if len(parts) > 1 else ""
        guideword = doc.get("guideword") or _guideword_from_uca_id(uca_id, effective_guidewords)

        rows_payload.append({
            "uca_id": uca_id,
            "controller": ctrl_map.get(controller_id, controller_id),
            "control_action": action_map.get(action_id, action_id),
            "guideword": guideword,
            "context": doc.get("context", ""),
        })

    # 2. Fetch hazard catalog
    hazards_cursor = db.stpa_hazards.find({"analysis_id": analysis_id}).sort("created_at", 1)
    hazards_list: List[Dict] = []
    async for h in hazards_cursor:
        hazards_list.append({
            "hazard_id": h["hazard_id"],
            "name": h["name"],
            "description": h.get("description", ""),
        })

    if not hazards_list:
        raise HTTPException(
            status_code=400,
            detail="No hazards found in LHC tab. Please add hazards before running UCA analysis.",
        )

    # 3. Call Claude
    prompt = _build_uca_prompt(rows_payload, hazards_list)
    ai_result = _call_claude(prompt)

    results = ai_result.get("results", [])

    # Build hazard lookup
    hazard_lookup: Dict[str, str] = {h["hazard_id"]: h["name"] for h in hazards_list}
    fallback_hazard_id = hazards_list[0]["hazard_id"]
    fallback_hazard_name = hazards_list[0]["name"]

    # 4. Assign UCA IDs and persist
    # Find current max UCA number
    max_uca_num = 0
    existing_cursor = db.stpa_uca_rows.find(
        {"analysis_id": analysis_id, "generated_uca_id": {"$exists": True, "$ne": ""}}
    )
    async for doc in existing_cursor:
        uid = doc.get("generated_uca_id", "")
        if uid.startswith("UCA-"):
            try:
                num = int(uid.split("-")[1])
                if num > max_uca_num:
                    max_uca_num = num
            except (ValueError, IndexError):
                pass

    now = datetime.now(timezone.utc)
    updated_rows: List[Dict[str, Any]] = []
    uca_counter = max_uca_num

    # Index AI results by uca_id for easy lookup
    ai_map: Dict[str, Dict] = {}
    for r in results:
        ai_map[r.get("uca_id", "")] = r

    for doc in candidate_rows:
        uca_id = doc["uca_id"]
        ai_row = ai_map.get(uca_id, {})

        uca_counter += 1
        generated_uca_id = f"UCA-{uca_counter}"
        generated_uca = ai_row.get("uca", "")
        hazard_id = ai_row.get("hazard_id", "")

        # Validate hazard mapping — fallback if invalid
        if hazard_id not in hazard_lookup:
            hazard_id = fallback_hazard_id

        hazard_name = hazard_lookup.get(hazard_id, fallback_hazard_name)

        await db.stpa_uca_rows.update_one(
            {"analysis_id": analysis_id, "uca_id": uca_id},
            {
                "$set": {
                    "generated_uca_id": generated_uca_id,
                    "generated_uca": generated_uca,
                    "mapped_hazard_id": hazard_id,
                    "mapped_hazard_name": hazard_name,
                    "analysis_generated_at": now,
                    "updated_by": user["email"],
                    "updated_at": now,
                }
            },
        )

        updated_rows.append({
            "uca_id": uca_id,
            "generated_uca_id": generated_uca_id,
            "generated_uca": generated_uca,
            "mapped_hazard_id": hazard_id,
            "mapped_hazard_name": hazard_name,
        })

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="uca",
        analysis_id=analysis_id,
    )

    return {
        "success": True,
        "message": f"Analyzed {len(updated_rows)} UCA rows",
        "analyzed_count": len(updated_rows),
        "rows": updated_rows,
    }
