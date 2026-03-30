# app/api/v1/cause.py

"""
STPA Causal Analysis endpoints.

- GET   /cause           – fetch all cause rows for a project
- POST  /cause/analyze   – run Claude analysis (severity + triggering conditions)
- PATCH /cause/{tc_id}   – update a single cause row (recommended_actions, etc.)
- DELETE /cause/{tc_id}  – delete a single triggering condition row
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import anthropic
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import verify_supabase_token
from app.config import settings
from app.db import get_database
from app.utils.webhook_helper import trigger_stpa_update_webhook

logger = logging.getLogger(__name__)
router = APIRouter()

# ============================================================================
# CONSTANTS
# ============================================================================

SEVERITY_LEVELS = ["Fatality", "Major Injuries", "Minor Injuries", "Negligible"]
LIKELIHOOD_LEVELS = ["Very likely", "Likely", "Moderate", "Unlikely", "Very unlikely"]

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

CONCURRENCY_LIMIT = 4
MAX_RETRIES = 3

# AI/ML failure taxonomy — 13 items across 3 groups
AI_ML_TAXONOMY = [
    {"group": "Pretraining data", "limitation_type": "Noise in training data"},
    {"group": "Pretraining data", "limitation_type": "Training Data Format Inconsistency"},
    {"group": "Pretraining data", "limitation_type": "Raw data volume"},
    {"group": "Pretraining data", "limitation_type": "Labeled data error"},
    {"group": "Pretraining data", "limitation_type": "Pre-training processing algorithms"},
    {"group": "Training data", "limitation_type": "Overtraining (Overfitting)"},
    {"group": "Training data", "limitation_type": "Undertraining (Underfitting)"},
    {"group": "Training data", "limitation_type": "Distribution Shift"},
    {"group": "Training data", "limitation_type": "Scalable Oversight"},
    {"group": "AI/ML model", "limitation_type": "False Positive"},
    {"group": "AI/ML model", "limitation_type": "False Negative"},
    {"group": "AI/ML model", "limitation_type": "Bias"},
    {"group": "AI/ML model", "limitation_type": "Variance"},
]

# ============================================================================
# MODELS
# ============================================================================


class CauseRowUpdateRequest(BaseModel):
    recommended_actions: Optional[str] = None
    severity_level: Optional[str] = None
    severity_rationale: Optional[str] = None
    likelihood_level: Optional[str] = None
    likelihood_rationale: Optional[str] = None
    tc_description: Optional[str] = None
    comments: Optional[List[Dict[str, Any]]] = None
    ai_ml_group: Optional[str] = None
    ai_ml_limitation_type: Optional[str] = None


class CauseRowCreateRequest(BaseModel):
    generated_uca_id: str
    tc_description: Optional[str] = ""
    severity_level: Optional[str] = ""
    severity_rationale: Optional[str] = ""
    likelihood_level: Optional[str] = ""
    likelihood_rationale: Optional[str] = ""
    recommended_actions: Optional[str] = ""
    ai_ml_group: Optional[str] = ""
    ai_ml_limitation_type: Optional[str] = ""


class AdditionalCauseAnalyzeRequest(BaseModel):
    generated_uca_id: str
    count: int  # 1..4
    description: Optional[str] = ""
    # AI/ML taxonomy fields — when set, generate TCs for a specific group/limitation
    ai_ml_group: Optional[str] = ""
    ai_ml_limitation_type: Optional[str] = ""


# ============================================================================
# HELPERS
# ============================================================================


def _to_slug(label: str) -> str:
    """Convert display label to snake_case slug for storage."""
    return label.strip().lower().replace(" ", "_")


def _compute_risk_score(severity_slug: str, likelihood_slug: str) -> Optional[int]:
    s = SEVERITY_SCORE_MAP.get(severity_slug)
    l = LIKELIHOOD_SCORE_MAP.get(likelihood_slug)
    if s is None or l is None:
        return None
    return s * l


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
# CLAUDE CALL INFRASTRUCTURE
# ============================================================================


SYSTEM_PROMPT = """You are a senior safety engineer performing a formal STPA (Systems-Theoretic Process Analysis) causal analysis.

Rules:
- Respond ONLY with valid JSON. No markdown, no code blocks, no explanation text.
- You MUST only use the severity or likelihood levels explicitly provided in the prompt. Never invent new levels.
- Be precise, technical, and concise."""


async def _call_claude_with_retry(
    client: anthropic.AsyncAnthropic,
    prompt: str,
    max_retries: int = MAX_RETRIES,
) -> Optional[Dict[str, Any]]:
    """Call Claude with retry + exponential backoff. Returns parsed JSON or None."""
    for attempt in range(max_retries):
        try:
            print(
                f"[CAUSE][CLAUDE] attempt={attempt + 1}/{max_retries} prompt_chars={len(prompt)}"
            )
            message = await client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=10000,
                temperature=0.1,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
            )

            raw = message.content[0].text.strip()
            print(
                f"[CAUSE][CLAUDE] attempt={attempt + 1} raw_response_chars={len(raw)}"
            )
            if raw.startswith("```"):
                lines = raw.split("\n")
                lines = [l for l in lines if not l.strip().startswith("```")]
                raw = "\n".join(lines)

            parsed = json.loads(raw)
            parsed_type = type(parsed).__name__
            print(
                f"[CAUSE][CLAUDE] attempt={attempt + 1} json_parse_success type={parsed_type}"
            )
            return parsed

        except json.JSONDecodeError as e:
            print(
                f"[CAUSE][CLAUDE] attempt={attempt + 1} json_parse_failed error={str(e)}"
            )
            if attempt < max_retries - 1:
                wait = 15 * (2 ** attempt)
                print(
                    f"[CAUSE][CLAUDE] attempt={attempt + 1} retrying_in_seconds={wait}"
                )
                await asyncio.sleep(wait)
                continue
            print("[CAUSE][CLAUDE] json_parse_failed_after_all_retries")
            return None

        except Exception as e:
            print(
                f"[CAUSE][CLAUDE] attempt={attempt + 1} request_failed error={str(e)}"
            )
            if attempt < max_retries - 1:
                wait = 15 * (2 ** attempt)
                print(
                    f"[CAUSE][CLAUDE] attempt={attempt + 1} retrying_in_seconds={wait}"
                )
                await asyncio.sleep(wait)
                continue
            print(
                f"[CAUSE][CLAUDE] request_failed_after_all_retries error={str(e)}"
            )
            return None

    return None


# ============================================================================
# PROMPT BUILDERS
# ============================================================================


def _build_severity_prompt(hazards: List[Dict]) -> str:
    hazards_json = json.dumps(hazards, indent=2)
    levels_str = ", ".join(SEVERITY_LEVELS)
    return f"""Analyze the following hazards and assign a severity level to each one.

Available severity levels (you MUST pick exactly one of these for each hazard): {levels_str}

Hazards:
{hazards_json}

Return a JSON array with one object per hazard:
[
  {{
    "hazard_id": "<hazard_id from input>",
    "severity_level": "<one of: {levels_str}>",
    "severity_rationale": "<one sentence explaining why>"
  }}
]"""


TEMPLATE_TC_INSTRUCTIONS = {
    "sotif": """Triggering conditions MUST focus on SOTIF-related causes:
1. Environmental or scene characteristics (weather, lighting, occlusion, road geometry)
2. ODD boundary proximity or exceedance (speed limits, geographic/environmental edge cases)
3. Reasonably foreseeable misuse by drivers or operators""",
}

TEMPLATE_TC_DEFAULT = """Triggering conditions may arise from:
1. Environmental or scene characteristics
2. ODD boundary proximity or exceedance
3. Reasonably foreseeable misuse"""


def _build_tc_prompt(
    uca_data: Dict,
    template_type: str = "",
    requested_count: Optional[int] = None,
    user_hint: str = "",
    existing_tcs: Optional[List[Dict]] = None,
) -> str:
    levels_str = ", ".join(LIKELIHOOD_LEVELS)
    count_str = f"exactly {requested_count}" if requested_count else "3 to 4"
    tc_instructions = TEMPLATE_TC_INSTRUCTIONS.get(
        template_type.replace("-", "_"),
        TEMPLATE_TC_DEFAULT,
    )

    existing_section = ""
    if existing_tcs:
        descs = json.dumps(
            [{"tc_id": tc.get("tc_id", ""), "tc_description": tc.get("tc_description", "")} for tc in existing_tcs],
            indent=2,
        )
        existing_section = f"""
The following triggering conditions have ALREADY been generated for this UCA.
You MUST NOT repeat or rephrase any of them. Generate only NEW and DIFFERENT conditions.
Existing triggering conditions:
{descs}
"""

    hint_section = ""
    if user_hint:
        hint_section = f"""
The user has provided additional context to guide your analysis:
"{user_hint}"
Focus your new triggering conditions in the direction indicated by this hint.
"""

    return f"""Analyze the following Unsafe Control Action and generate {count_str} triggering conditions.
Given an identified uncontrollable action, a triggering condition is usually an external circumstance that activates a system performance limitation and can lead to a hazardous scenario in the absence of a malfunction.

{tc_instructions}
{existing_section}{hint_section}
UCA ID: {uca_data["generated_uca_id"]}
UCA Description: {uca_data["generated_uca"]}
Context: {uca_data["context"]}
Associated Hazard: {uca_data["hazard_name"]}

Available likelihood levels (you MUST pick exactly one of these for each triggering condition): {levels_str}

Return JSON in this exact format:
{{
  "uca_id": "{uca_data["generated_uca_id"]}",
  "triggering_conditions": [
    {{
      "tc_id": "TC-01",
      "tc_description": "<max 10 words describing why the UCA occurred>",
      "likelihood_level": "<one of: {levels_str}>",
      "likelihood_rationale": "<one sentence>"
    }}
  ]
}}"""


def _build_ai_ml_tc_prompt(uca_data: Dict) -> str:
    """
    Build the AI/ML taxonomy-based prompt.
    Claude evaluates all 13 taxonomy items and generates 0–2 TCs per item.
    """
    levels_str = ", ".join(LIKELIHOOD_LEVELS)
    taxonomy_json = json.dumps(AI_ML_TAXONOMY, indent=2)

    return f"""You are a senior safety engineer performing STPA causal analysis for an AI/ML system.

Analyze the following Unsafe Control Action (UCA) against each item in the AI/ML failure taxonomy below.
For EACH of the 13 taxonomy items, determine whether that specific limitation/insufficiency could be a triggering condition for this UCA.
Generate 0, 1, or 2 triggering conditions per taxonomy item (0 if not applicable, maximum 2 if relevant).

UCA ID: {uca_data["generated_uca_id"]}
UCA Description: {uca_data["generated_uca"]}
Context: {uca_data["context"]}
Associated Hazard: {uca_data["hazard_name"]}

AI/ML Failure Taxonomy (you MUST use exactly these group and limitation_type values):
{taxonomy_json}

Available likelihood levels (you MUST pick exactly one for each triggering condition): {levels_str}

Rules:
- Return ONLY valid JSON. No markdown, no explanation text.
- Your output MUST contain exactly 13 entries in taxonomy_analysis — one per taxonomy item, in the same order.
- For items where the limitation is not applicable, return an empty triggering_conditions array.
- tc_description: max 12 words, concise statement of why the UCA could occur due to this limitation.

Return JSON in this exact format:
{{
  "uca_id": "{uca_data["generated_uca_id"]}",
  "taxonomy_analysis": [
    {{
      "group": "<group from taxonomy>",
      "limitation_type": "<limitation_type from taxonomy>",
      "triggering_conditions": [
        {{
          "tc_description": "<max 12 words>",
          "likelihood_level": "<one of: {levels_str}>",
          "likelihood_rationale": "<one sentence>"
        }}
      ]
    }}
  ]
}}"""


def _build_ai_ml_additional_tc_prompt(
    uca_data: Dict,
    group: str,
    limitation_type: str,
    count: int,
    existing_tcs: Optional[List[Dict]] = None,
    user_hint: str = "",
) -> str:
    """
    Focused prompt for AI/ML additional TCs targeting a specific taxonomy item.
    """
    levels_str = ", ".join(LIKELIHOOD_LEVELS)
    count_str = f"exactly {count}"

    existing_section = ""
    if existing_tcs:
        descs = json.dumps(
            [{"tc_description": tc.get("tc_description", "")} for tc in existing_tcs],
            indent=2,
        )
        existing_section = f"""
The following triggering conditions have ALREADY been generated for this UCA and taxonomy item.
You MUST NOT repeat or rephrase any of them. Generate only NEW and DIFFERENT conditions.
Existing triggering conditions:
{descs}
"""

    hint_section = ""
    if user_hint:
        hint_section = f"""
The user has provided additional context to guide your analysis:
"{user_hint}"
Focus your new triggering conditions in the direction indicated by this hint.
"""

    return f"""You are a senior safety engineer performing STPA causal analysis for an AI/ML system.

Analyze the following Unsafe Control Action (UCA) specifically through the lens of this AI/ML failure taxonomy item:

  Group: {group}
  Limitation / Insufficiency: {limitation_type}

Generate {count_str} triggering condition(s) that describe how this specific limitation could contribute to the UCA.
{existing_section}{hint_section}
UCA ID: {uca_data["generated_uca_id"]}
UCA Description: {uca_data["generated_uca"]}
Context: {uca_data["context"]}
Associated Hazard: {uca_data["hazard_name"]}

Available likelihood levels (you MUST pick exactly one for each): {levels_str}

Rules:
- Return ONLY valid JSON. No markdown, no explanation text.
- tc_description: max 12 words, must directly reference the limitation above.

Return JSON in this exact format:
{{
  "triggering_conditions": [
    {{
      "tc_description": "<max 12 words>",
      "likelihood_level": "<one of: {levels_str}>",
      "likelihood_rationale": "<one sentence>"
    }}
  ]
}}"""


# ============================================================================
# GET  –  fetch cause rows
# ============================================================================


@router.get("/analyses/{analysis_id}/cause")
async def get_cause_rows(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Return all persisted cause rows for a project."""
    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    cursor = db.stpa_cause_rows.find({"analysis_id": analysis_id}).sort("created_at", 1)
    rows: List[Dict[str, Any]] = []
    async for doc in cursor:
        rows.append({
            "tc_id": doc["tc_id"],
            "generated_uca_id": doc.get("generated_uca_id", ""),
            "uca_description": doc.get("uca_description", ""),
            "context": doc.get("context", ""),
            "hazard_id": doc.get("hazard_id", ""),
            "hazard_name": doc.get("hazard_name", ""),
            "controller_name": doc.get("controller_name", ""),
            "tc_description": doc.get("tc_description", ""),
            "severity_level": doc.get("severity_level", ""),
            "severity_rationale": doc.get("severity_rationale", ""),
            "likelihood_level": doc.get("likelihood_level", ""),
            "likelihood_rationale": doc.get("likelihood_rationale", ""),
            "risk_score": doc.get("risk_score"),
            "risk_band": doc.get("risk_band", ""),
            "recommended_actions": doc.get("recommended_actions", ""),
            "comments": doc.get("comments", []),
            "ai_ml_group": doc.get("ai_ml_group", ""),
            "ai_ml_limitation_type": doc.get("ai_ml_limitation_type", ""),
        })

    return {"rows": rows, "total": len(rows)}


# ============================================================================
# POST  –  Claude analysis
# ============================================================================


@router.post("/analyses/{analysis_id}/cause/analyze")
async def analyze_cause(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """
    Run causal analysis on completed UCAs that don't yet have cause rows.

    1. Gather analyzed UCA rows (those with generated_uca_id).
    2. Filter to only UCAs without existing cause rows (incremental).
    3. Call 1: Hazard severity (single call, all hazards).
    4. Call 2: Triggering conditions per UCA (concurrent, limit 4).
    5. Merge & persist results.
    """
    print(f"[CAUSE] analyze_start analysis_id={analysis_id}")
    if not settings.ANTHROPIC_API_KEY:
        print("[CAUSE] anthropic_api_key_missing")
        raise HTTPException(status_code=500, detail="Anthropic API key not configured")

    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")
    print(f"[CAUSE] analysis_id={analysis_id}")

    # --- 1. Gather analyzed UCA rows ---
    uca_cursor = db.stpa_uca_rows.find({
        "analysis_id": analysis_id,
        "generated_uca_id": {"$exists": True, "$ne": ""},
    })
    all_uca_rows: List[Dict[str, Any]] = []
    async for doc in uca_cursor:
        all_uca_rows.append(doc)
    print(f"[CAUSE] analyzed_uca_rows_found={len(all_uca_rows)}")

    if not all_uca_rows:
        print("[CAUSE] no_analyzed_uca_rows")
        raise HTTPException(
            status_code=400,
            detail="No analyzed UCA rows found. Run UCA analysis first.",
        )

    # --- 2. Filter out UCAs that already have cause rows ---
    existing_uca_ids_list = await db.stpa_cause_rows.distinct(
        "generated_uca_id", {"analysis_id": analysis_id}
    )
    existing_uca_ids = set(existing_uca_ids_list)
    print(f"[CAUSE] existing_generated_uca_ids_with_cause_rows={len(existing_uca_ids)}")

    candidate_rows = [
        row for row in all_uca_rows
        if row.get("generated_uca_id", "") not in existing_uca_ids
    ]
    print(f"[CAUSE] candidate_uca_rows_to_process={len(candidate_rows)}")

    if not candidate_rows:
        print("[CAUSE] no_new_uca_candidates returning_existing_rows")
        existing_rows: List[Dict[str, Any]] = []
        existing_cursor = db.stpa_cause_rows.find({"analysis_id": analysis_id}).sort("created_at", 1)
        async for doc in existing_cursor:
            existing_rows.append({
                "tc_id": doc.get("tc_id", ""),
                "generated_uca_id": doc.get("generated_uca_id", ""),
                "uca_description": doc.get("uca_description", ""),
                "context": doc.get("context", ""),
                "hazard_id": doc.get("hazard_id", ""),
                "hazard_name": doc.get("hazard_name", ""),
                "controller_name": doc.get("controller_name", ""),
                "tc_description": doc.get("tc_description", ""),
                "severity_level": doc.get("severity_level", ""),
                "severity_rationale": doc.get("severity_rationale", ""),
                "likelihood_level": doc.get("likelihood_level", ""),
                "likelihood_rationale": doc.get("likelihood_rationale", ""),
                "risk_score": doc.get("risk_score"),
                "risk_band": doc.get("risk_band", ""),
                "recommended_actions": doc.get("recommended_actions", ""),
                "comments": doc.get("comments", []),
            })

        return {
            "success": True,
            "message": "All analyzed UCAs already have cause rows. Returning existing rows.",
            "analyzed_count": 0,
            "total_rows": len(existing_rows),
            "skipped_ucas": [],
            "rows": existing_rows,
        }

    # Resolve controller names
    ctrl_cursor = db.stpa_controllers.find({"analysis_id": analysis_id})
    ctrl_name_map: Dict[str, str] = {}
    async for ctrl in ctrl_cursor:
        ctrl_name_map[ctrl["controller_id"]] = ctrl["name"]
    print(f"[CAUSE] controllers_loaded={len(ctrl_name_map)}")

    # --- 3. Build UCA data ---
    uca_data_list: List[Dict[str, Any]] = []
    hazard_ids_needed = set()
    for doc in candidate_rows:
        uca_id_parts = doc["uca_id"].split("__")
        controller_id = uca_id_parts[0] if len(uca_id_parts) > 0 else ""

        entry = {
            "uca_id": doc["uca_id"],
            "generated_uca_id": doc["generated_uca_id"],
            "generated_uca": doc.get("generated_uca", ""),
            "context": doc.get("context", ""),
            "hazard_id": doc.get("mapped_hazard_id", ""),
            "hazard_name": doc.get("mapped_hazard_name", ""),
            "controller_name": ctrl_name_map.get(controller_id, ""),
        }
        uca_data_list.append(entry)
        if entry["hazard_id"]:
            hazard_ids_needed.add(entry["hazard_id"])
    print(
        f"[CAUSE] uca_data_prepared={len(uca_data_list)} unique_hazard_ids_in_candidates={len(hazard_ids_needed)}"
    )

    # --- 4. Fetch hazards for severity analysis ---
    hazards_cursor = db.stpa_hazards.find({"analysis_id": analysis_id}).sort("created_at", 1)
    all_hazards: List[Dict] = []
    async for h in hazards_cursor:
        all_hazards.append({
            "hazard_id": h["hazard_id"],
            "name": h["name"],
            "description": h.get("description", ""),
        })
    print(f"[CAUSE] hazards_loaded={len(all_hazards)}")

    if not all_hazards:
        print("[CAUSE] no_hazards_found")
        raise HTTPException(
            status_code=400,
            detail="No hazards found. Please add hazards in the LHC tab first.",
        )

    # --- 5. Create Claude client ---
    client = anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY)
    print("[CAUSE] anthropic_client_initialized")

    # --- 6. Call 1: Hazard severity (single call) ---
    severity_prompt = _build_severity_prompt(all_hazards)
    severity_task = _call_claude_with_retry(client, severity_prompt)
    print("[CAUSE] severity_task_created")

    # --- 7. Call 2: TC per UCA (concurrent with semaphore) ---
    semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)

    template_type = analysis.get("template_type", "sotif")
    is_ai_ml = template_type in ("ai_ml", "ai-ml")

    async def _analyze_one_uca(uca_entry: Dict) -> Optional[Dict]:
        async with semaphore:
            print(f"[CAUSE][UCA] start generated_uca_id={uca_entry['generated_uca_id']}")
            if is_ai_ml:
                prompt = _build_ai_ml_tc_prompt(uca_entry)
            else:
                prompt = _build_tc_prompt(uca_entry, template_type=template_type)
            result = await _call_claude_with_retry(client, prompt)
            if result is None:
                print(f"[CAUSE][UCA] failed generated_uca_id={uca_entry['generated_uca_id']}")
            else:
                print(f"[CAUSE][UCA] success generated_uca_id={uca_entry['generated_uca_id']}")
            return result

    tc_tasks = [_analyze_one_uca(entry) for entry in uca_data_list]

    # Run severity + all TC calls in parallel
    all_results = await asyncio.gather(severity_task, *tc_tasks, return_exceptions=True)
    print(f"[CAUSE] gather_complete total_results={len(all_results)}")

    severity_result = all_results[0]
    tc_results = all_results[1:]

    # --- 8. Parse severity results ---
    severity_map: Dict[str, Dict[str, str]] = {}
    if isinstance(severity_result, dict) or isinstance(severity_result, list):
        severity_list = severity_result if isinstance(severity_result, list) else severity_result
        if isinstance(severity_list, dict):
            severity_list = severity_list.get("results", severity_list)
            if isinstance(severity_list, dict):
                severity_list = [severity_list]

        if isinstance(severity_list, list):
            for entry in severity_list:
                if isinstance(entry, dict) and "hazard_id" in entry:
                    severity_map[entry["hazard_id"]] = {
                        "severity_level": _to_slug(entry.get("severity_level", "")),
                        "severity_rationale": entry.get("severity_rationale", ""),
                    }
        print(f"[CAUSE] severity_map_size={len(severity_map)}")
    else:
        print(
            f"[CAUSE] severity_analysis_unexpected_type type={type(severity_result).__name__}"
        )

    # --- 9. Persist rows ---
    now = datetime.now(timezone.utc)
    persisted_rows: List[Dict[str, Any]] = []
    skipped_ucas: List[str] = []

    for i, uca_entry in enumerate(uca_data_list):
        tc_result = tc_results[i]
        print(f"[CAUSE][UCA] processing_result generated_uca_id={uca_entry['generated_uca_id']}")

        if isinstance(tc_result, Exception) or tc_result is None:
            skipped_ucas.append(uca_entry["generated_uca_id"])
            print(
                f"[CAUSE][UCA] skipped generated_uca_id={uca_entry['generated_uca_id']} reason=tc_analysis_failed"
            )
            continue

        hazard_id = uca_entry["hazard_id"]
        sev_data = severity_map.get(hazard_id, {})
        severity_level = sev_data.get("severity_level", "")
        severity_rationale = sev_data.get("severity_rationale", "")

        # Build a flat list of (tc_dict, ai_ml_group, ai_ml_limitation_type)
        flat_tcs: List[tuple] = []

        if is_ai_ml and isinstance(tc_result, dict):
            taxonomy_analysis = tc_result.get("taxonomy_analysis", [])
            for tax_item in taxonomy_analysis:
                if not isinstance(tax_item, dict):
                    continue
                group = tax_item.get("group", "")
                limitation_type = tax_item.get("limitation_type", "")
                item_tcs = tax_item.get("triggering_conditions", [])
                if not isinstance(item_tcs, list):
                    continue
                # Cap at 2 per taxonomy item
                for tc in item_tcs[:2]:
                    if isinstance(tc, dict):
                        flat_tcs.append((tc, group, limitation_type))
        else:
            tcs = []
            if isinstance(tc_result, dict):
                tcs = tc_result.get("triggering_conditions", [])
            if not isinstance(tcs, list) or len(tcs) == 0:
                skipped_ucas.append(uca_entry["generated_uca_id"])
                print(
                    f"[CAUSE][UCA] skipped generated_uca_id={uca_entry['generated_uca_id']} reason=no_triggering_conditions"
                )
                continue
            for tc in tcs:
                if isinstance(tc, dict):
                    flat_tcs.append((tc, "", ""))

        if not flat_tcs:
            skipped_ucas.append(uca_entry["generated_uca_id"])
            print(
                f"[CAUSE][UCA] skipped generated_uca_id={uca_entry['generated_uca_id']} reason=no_triggering_conditions"
            )
            continue

        print(
            f"[CAUSE][UCA] generated_uca_id={uca_entry['generated_uca_id']} triggering_conditions_count={len(flat_tcs)}"
        )

        for idx, (tc, ai_ml_group, ai_ml_limitation_type) in enumerate(flat_tcs):
            tc_seq = tc.get("tc_id") or f"TC-{str(idx + 1).zfill(2)}"
            tc_id = f"{uca_entry['generated_uca_id']}__{tc_seq}"

            likelihood_level = _to_slug(tc.get("likelihood_level", ""))
            likelihood_rationale = tc.get("likelihood_rationale", "")
            tc_description = tc.get("tc_description", "")

            risk_score = _compute_risk_score(severity_level, likelihood_level)
            risk_band = _compute_risk_band(risk_score) if risk_score is not None else ""

            row_doc = {
                "analysis_id": analysis_id,
                "tc_id": tc_id,
                "generated_uca_id": uca_entry["generated_uca_id"],
                "uca_description": uca_entry["generated_uca"],
                "context": uca_entry["context"],
                "hazard_id": hazard_id,
                "hazard_name": uca_entry["hazard_name"],
                "controller_name": uca_entry["controller_name"],
                "tc_description": tc_description,
                "severity_level": severity_level,
                "severity_rationale": severity_rationale,
                "likelihood_level": likelihood_level,
                "likelihood_rationale": likelihood_rationale,
                "risk_score": risk_score,
                "risk_band": risk_band,
                "recommended_actions": "",
                "comments": [],
                "ai_ml_group": ai_ml_group,
                "ai_ml_limitation_type": ai_ml_limitation_type,
                "created_by": user["email"],
                "created_at": now,
                "updated_at": now,
            }

            await db.stpa_cause_rows.update_one(
                {"analysis_id": analysis_id, "tc_id": tc_id},
                {"$set": row_doc},
                upsert=True,
            )
            print(
                f"[CAUSE][DB] upserted tc_id={tc_id} severity={severity_level} likelihood={likelihood_level} risk_score={risk_score}"
            )

            persisted_rows.append({
                "tc_id": tc_id,
                "generated_uca_id": uca_entry["generated_uca_id"],
                "uca_description": uca_entry["generated_uca"],
                "context": uca_entry["context"],
                "hazard_id": hazard_id,
                "hazard_name": uca_entry["hazard_name"],
                "controller_name": uca_entry["controller_name"],
                "tc_description": tc_description,
                "severity_level": severity_level,
                "severity_rationale": severity_rationale,
                "likelihood_level": likelihood_level,
                "likelihood_rationale": likelihood_rationale,
                "risk_score": risk_score,
                "risk_band": risk_band,
                "recommended_actions": "",
                "comments": [],
                "ai_ml_group": ai_ml_group,
                "ai_ml_limitation_type": ai_ml_limitation_type,
            })

    print(
        f"[CAUSE] analyze_complete analyzed_ucas={len(uca_data_list) - len(skipped_ucas)} skipped_ucas={len(skipped_ucas)} persisted_rows={len(persisted_rows)}"
    )

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="cause",
        analysis_id=analysis_id,
    )

    return {
        "success": True,
        "message": f"Analyzed {len(uca_data_list) - len(skipped_ucas)} UCAs, generated {len(persisted_rows)} triggering condition rows",
        "analyzed_count": len(uca_data_list) - len(skipped_ucas),
        "total_rows": len(persisted_rows),
        "skipped_ucas": skipped_ucas,
        "rows": persisted_rows,
    }


# ============================================================================
# POST  –  analyze additional TCs for a single UCA
# (Must be defined BEFORE the PATCH /{tc_id} route so FastAPI matches the
#  literal path before the parameterized one.)
# ============================================================================


def _next_tc_sequence(existing_tc_ids: List[str]) -> int:
    """Return next TC sequence number based on max existing."""
    max_seq = 0
    for tc_id in existing_tc_ids:
        parts = tc_id.rsplit("__TC-", 1)
        if len(parts) == 2:
            try:
                seq = int(parts[1])
                if seq > max_seq:
                    max_seq = seq
            except ValueError:
                pass
    return max_seq + 1


@router.post("/analyses/{analysis_id}/cause/analyze/additional")
async def analyze_additional_cause(
    analysis_id: str,
    data: AdditionalCauseAnalyzeRequest,
    user: dict = Depends(verify_supabase_token),
):
    """
    Generate additional triggering conditions for a single UCA that already
    has at least one cause row. Sends existing TCs into the prompt so Claude
    avoids duplicates.
    """
    if data.count < 1 or data.count > 4:
        raise HTTPException(status_code=422, detail="count must be between 1 and 4")
    if data.description and len(data.description) > 200:
        raise HTTPException(status_code=422, detail="description must be 200 characters or fewer")

    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="Anthropic API key not configured")

    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    template_type = analysis.get("template_type", "sotif")

    uca_row = await db.stpa_uca_rows.find_one({
        "analysis_id": analysis_id,
        "generated_uca_id": data.generated_uca_id,
    })
    if not uca_row:
        raise HTTPException(status_code=404, detail=f"UCA {data.generated_uca_id} not found")

    existing_cursor = db.stpa_cause_rows.find({
        "analysis_id": analysis_id,
        "generated_uca_id": data.generated_uca_id,
    }).sort("created_at", 1)
    existing_rows: List[Dict[str, Any]] = []
    async for doc in existing_cursor:
        existing_rows.append(doc)

    if len(existing_rows) == 0:
        raise HTTPException(
            status_code=400,
            detail="This UCA has no existing cause rows. Run the initial Perform Analysis first.",
        )

    # Resolve controller name
    uca_id_parts = uca_row.get("uca_id", "").split("__")
    controller_id = uca_id_parts[0] if uca_id_parts else ""
    ctrl = await db.stpa_controllers.find_one({
        "analysis_id": analysis_id,
        "controller_id": controller_id,
    })

    uca_data = {
        "generated_uca_id": data.generated_uca_id,
        "generated_uca": uca_row.get("generated_uca", ""),
        "context": uca_row.get("context", ""),
        "hazard_name": uca_row.get("mapped_hazard_name", ""),
        "hazard_id": uca_row.get("mapped_hazard_id", ""),
    }

    is_ai_ml_additional = template_type in ("ai_ml", "ai-ml") and bool(data.ai_ml_group and data.ai_ml_limitation_type)

    # For AI/ML focused additional analysis, only pass existing TCs for the same taxonomy item
    if is_ai_ml_additional:
        existing_tc_summaries = [
            {"tc_description": r.get("tc_description", "")}
            for r in existing_rows
            if r.get("ai_ml_group") == data.ai_ml_group
            and r.get("ai_ml_limitation_type") == data.ai_ml_limitation_type
        ]
    else:
        existing_tc_summaries = [
            {"tc_id": r.get("tc_id", ""), "tc_description": r.get("tc_description", "")}
            for r in existing_rows
        ]

    if is_ai_ml_additional:
        prompt = _build_ai_ml_additional_tc_prompt(
            uca_data,
            group=data.ai_ml_group,
            limitation_type=data.ai_ml_limitation_type,
            count=data.count,
            existing_tcs=existing_tc_summaries or None,
            user_hint=data.description or "",
        )
    else:
        prompt = _build_tc_prompt(
            uca_data,
            template_type=template_type,
            requested_count=data.count,
            user_hint=data.description or "",
            existing_tcs=existing_tc_summaries,
        )

    client = anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY)
    tc_result = await _call_claude_with_retry(client, prompt)

    if tc_result is None:
        raise HTTPException(status_code=500, detail="AI analysis failed after retries. Please try again.")

    tcs = tc_result.get("triggering_conditions", []) if isinstance(tc_result, dict) else []
    if not isinstance(tcs, list) or len(tcs) == 0:
        raise HTTPException(status_code=500, detail="AI returned no triggering conditions. Please try again.")

    # Severity from existing rows (reuse the same hazard severity)
    severity_level = existing_rows[0].get("severity_level", "")
    severity_rationale = existing_rows[0].get("severity_rationale", "")

    existing_tc_ids = [r.get("tc_id", "") for r in existing_rows]
    next_seq = _next_tc_sequence(existing_tc_ids)

    now = datetime.now(timezone.utc)
    persisted_rows: List[Dict[str, Any]] = []

    for i, tc in enumerate(tcs):
        if not isinstance(tc, dict):
            continue

        seq_num = next_seq + i
        tc_id = f"{data.generated_uca_id}__TC-{str(seq_num).zfill(2)}"

        likelihood_level = _to_slug(tc.get("likelihood_level", ""))
        likelihood_rationale = tc.get("likelihood_rationale", "")
        tc_description = tc.get("tc_description", "")

        risk_score = _compute_risk_score(severity_level, likelihood_level)
        risk_band = _compute_risk_band(risk_score) if risk_score is not None else ""

        row_doc = {
            "analysis_id": analysis_id,
            "tc_id": tc_id,
            "generated_uca_id": data.generated_uca_id,
            "uca_description": uca_row.get("generated_uca", ""),
            "context": uca_row.get("context", ""),
            "hazard_id": uca_data["hazard_id"],
            "hazard_name": uca_data["hazard_name"],
            "controller_name": ctrl["name"] if ctrl else "",
            "tc_description": tc_description,
            "severity_level": severity_level,
            "severity_rationale": severity_rationale,
            "likelihood_level": likelihood_level,
            "likelihood_rationale": likelihood_rationale,
            "risk_score": risk_score,
            "risk_band": risk_band,
            "recommended_actions": "",
            "comments": [],
            "ai_ml_group": data.ai_ml_group if is_ai_ml_additional else tc.get("ai_ml_group", ""),
            "ai_ml_limitation_type": data.ai_ml_limitation_type if is_ai_ml_additional else tc.get("ai_ml_limitation_type", ""),
            "created_by": user["email"],
            "created_at": now,
            "updated_at": now,
        }

        await db.stpa_cause_rows.update_one(
            {"analysis_id": analysis_id, "tc_id": tc_id},
            {"$set": row_doc},
            upsert=True,
        )

        persisted_rows.append({
            "tc_id": tc_id,
            "generated_uca_id": data.generated_uca_id,
            "uca_description": uca_row.get("generated_uca", ""),
            "context": uca_row.get("context", ""),
            "hazard_id": uca_data["hazard_id"],
            "hazard_name": uca_data["hazard_name"],
            "controller_name": ctrl["name"] if ctrl else "",
            "tc_description": tc_description,
            "severity_level": severity_level,
            "severity_rationale": severity_rationale,
            "likelihood_level": likelihood_level,
            "likelihood_rationale": likelihood_rationale,
            "risk_score": risk_score,
            "risk_band": risk_band,
            "recommended_actions": "",
            "comments": [],
            "ai_ml_group": data.ai_ml_group if is_ai_ml_additional else tc.get("ai_ml_group", ""),
            "ai_ml_limitation_type": data.ai_ml_limitation_type if is_ai_ml_additional else tc.get("ai_ml_limitation_type", ""),
        })

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="cause",
        analysis_id=analysis_id,
    )

    return {
        "success": True,
        "message": f"Generated {len(persisted_rows)} additional triggering condition(s) for {data.generated_uca_id}",
        "new_rows": persisted_rows,
        "total_new": len(persisted_rows),
    }


# ============================================================================
# POST  –  manually add a triggering condition
# (Must be defined BEFORE the PATCH /{tc_id} route so FastAPI matches the
#  literal "/cause/row" path before the parameterized "/cause/{tc_id}" path.)
# ============================================================================


@router.post("/analyses/{analysis_id}/cause/row")
async def create_cause_row(
    analysis_id: str,
    data: CauseRowCreateRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Manually add a triggering condition row for a given UCA."""
    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    uca_row = await db.stpa_uca_rows.find_one({
        "analysis_id": analysis_id,
        "generated_uca_id": data.generated_uca_id,
    })
    if not uca_row:
        raise HTTPException(status_code=404, detail=f"UCA {data.generated_uca_id} not found")

    existing_tc_ids: List[str] = []
    async for doc in db.stpa_cause_rows.find(
        {"analysis_id": analysis_id, "generated_uca_id": data.generated_uca_id},
        {"tc_id": 1},
    ):
        existing_tc_ids.append(doc.get("tc_id", ""))
    next_seq = _next_tc_sequence(existing_tc_ids)
    tc_id = f"{data.generated_uca_id}__TC-{str(next_seq).zfill(2)}"

    uca_id_parts = uca_row.get("uca_id", "").split("__")
    controller_id = uca_id_parts[0] if uca_id_parts else ""
    ctrl = await db.stpa_controllers.find_one({
        "analysis_id": analysis_id,
        "controller_id": controller_id,
    })

    sev_slug = _to_slug(data.severity_level) if data.severity_level else ""
    lik_slug = _to_slug(data.likelihood_level) if data.likelihood_level else ""
    risk_score = _compute_risk_score(sev_slug, lik_slug) if sev_slug and lik_slug else None
    risk_band = _compute_risk_band(risk_score) if risk_score is not None else ""

    now = datetime.now(timezone.utc)
    row_doc = {
        "analysis_id": analysis_id,
        "tc_id": tc_id,
        "generated_uca_id": data.generated_uca_id,
        "uca_description": uca_row.get("generated_uca", ""),
        "context": uca_row.get("context", ""),
        "hazard_id": uca_row.get("mapped_hazard_id", ""),
        "hazard_name": uca_row.get("mapped_hazard_name", ""),
        "controller_name": ctrl["name"] if ctrl else "",
        "tc_description": data.tc_description or "",
        "severity_level": sev_slug,
        "severity_rationale": data.severity_rationale or "",
        "likelihood_level": lik_slug,
        "likelihood_rationale": data.likelihood_rationale or "",
        "risk_score": risk_score,
        "risk_band": risk_band,
        "recommended_actions": data.recommended_actions or "",
        "comments": [],
        "ai_ml_group": data.ai_ml_group or "",
        "ai_ml_limitation_type": data.ai_ml_limitation_type or "",
        "created_by": user["email"],
        "created_at": now,
        "updated_at": now,
    }

    await db.stpa_cause_rows.insert_one(row_doc)

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="cause",
        analysis_id=analysis_id,
    )

    row_doc.pop("_id", None)
    return row_doc


# ============================================================================
# PATCH  –  update a single cause row
# ============================================================================


@router.patch("/analyses/{analysis_id}/cause/{tc_id}")
async def update_cause_row(
    analysis_id: str,
    tc_id: str,
    data: CauseRowUpdateRequest,
    user: dict = Depends(verify_supabase_token),
):
    """Update editable fields for a single cause row."""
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

    if data.recommended_actions is not None:
        set_fields["recommended_actions"] = data.recommended_actions
    if data.severity_level is not None:
        set_fields["severity_level"] = data.severity_level
    if data.severity_rationale is not None:
        set_fields["severity_rationale"] = data.severity_rationale
    if data.likelihood_level is not None:
        set_fields["likelihood_level"] = data.likelihood_level
    if data.likelihood_rationale is not None:
        set_fields["likelihood_rationale"] = data.likelihood_rationale
    if data.tc_description is not None:
        set_fields["tc_description"] = data.tc_description
    if data.comments is not None:
        set_fields["comments"] = data.comments
    if data.ai_ml_group is not None:
        set_fields["ai_ml_group"] = data.ai_ml_group
    if data.ai_ml_limitation_type is not None:
        set_fields["ai_ml_limitation_type"] = data.ai_ml_limitation_type

    sev = data.severity_level or None
    lik = data.likelihood_level or None
    if sev or lik:
        existing = await db.stpa_cause_rows.find_one(
            {"analysis_id": analysis_id, "tc_id": tc_id}
        )
        if existing:
            final_sev = sev or existing.get("severity_level", "")
            final_lik = lik or existing.get("likelihood_level", "")
            risk_score = _compute_risk_score(final_sev, final_lik)
            if risk_score is not None:
                set_fields["risk_score"] = risk_score
                set_fields["risk_band"] = _compute_risk_band(risk_score)

    result = await db.stpa_cause_rows.update_one(
        {"analysis_id": analysis_id, "tc_id": tc_id},
        {"$set": set_fields},
    )

    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Cause row not found")

    return {"tc_id": tc_id, "updated_at": now.isoformat(), **{k: v for k, v in set_fields.items() if k not in ("updated_by", "updated_at")}}


@router.delete("/analyses/{analysis_id}/cause/{tc_id}")
async def delete_cause_row(
    analysis_id: str,
    tc_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Delete one triggering condition row."""
    db = await get_database()
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    result = await db.stpa_cause_rows.delete_one(
        {"analysis_id": analysis_id, "tc_id": tc_id}
    )
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Cause row not found")

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="cause",
        analysis_id=analysis_id,
    )

    return {"message": "Cause row deleted", "tc_id": tc_id}
