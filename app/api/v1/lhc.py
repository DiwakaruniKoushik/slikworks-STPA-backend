# app/api/v1/lhc.py

"""
LHC (Losses, Hazards, Constraints) Import endpoints.
Handles bulk import of LHC data from Excel files and images (AI vision).
"""

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Query
from pydantic import BaseModel
from typing import List, Dict, Any, Optional, Literal
from datetime import datetime, timezone
from enum import Enum
import base64
import json
import logging

from app.auth import verify_supabase_token
from app.config import settings
from app.db import get_database
from app.services.excel_service import ExcelService, LHCImportData, ExcelParseResult
from app.utils.webhook_helper import trigger_stpa_update_webhook

router = APIRouter()
logger = logging.getLogger(__name__)


# ============================================================================
# MODELS
# ============================================================================

class LHCImportPreviewRequest(BaseModel):
    project_id: str

class LHCImportPreviewResponse(BaseModel):
    losses_count: int = 0
    hazards_count: int = 0
    constraints_count: int = 0
    guidewords_count: int = 0
    errors: List[str] = []
    warnings: List[str] = []
    duplicate_losses: List[str] = []
    duplicate_hazards: List[str] = []
    duplicate_constraints: List[str] = []
    duplicate_guidewords: List[str] = []

class LHCImportRequest(BaseModel):
    project_id: str
    import_losses: bool = True
    import_hazards: bool = True
    import_constraints: bool = True
    import_guidewords: bool = True

class LHCImportResponse(BaseModel):
    losses_added: int = 0
    hazards_added: int = 0
    constraints_added: int = 0
    guidewords_added: int = 0
    losses_skipped: int = 0
    hazards_skipped: int = 0
    constraints_skipped: int = 0
    guidewords_skipped: int = 0
    errors: List[str] = []


class LHCCategory(str, Enum):
    losses = "losses"
    hazards = "hazards"
    constraints = "constraints"
    guidewords = "guidewords"


class LHCImageItem(BaseModel):
    temp_id: str = ""
    name: str
    description: str = ""
    is_duplicate: bool = False


class LHCImagePreviewResponse(BaseModel):
    category: str
    items: List[LHCImageItem] = []
    errors: List[str] = []


class LHCImageImportItem(BaseModel):
    name: str
    description: str = ""


class LHCImageImportRequest(BaseModel):
    category: LHCCategory
    items: List[LHCImageImportItem]


class LHCImageImportResponse(BaseModel):
    category: str
    created: int = 0
    skipped_duplicates: int = 0
    errors: List[str] = []


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

async def _get_existing_names(db, analysis_id: str) -> Dict[str, List[str]]:
    """Get existing names for each LHC type to check for duplicates"""
    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    # Get existing names
    losses = await db.stpa_losses.find({"analysis_id": analysis_id}).to_list(None)
    hazards = await db.stpa_hazards.find({"analysis_id": analysis_id}).to_list(None)
    constraints = await db.stpa_constraints.find({"analysis_id": analysis_id}).to_list(None)
    guidewords = await db.stpa_guidewords.find({"analysis_id": analysis_id}).to_list(None)

    return {
        "losses": [loss["name"] for loss in losses],
        "hazards": [hazard["name"] for hazard in hazards],
        "constraints": [constraint["name"] for constraint in constraints],
        "guidewords": [guideword["name"] for guideword in guidewords],
    }

async def _generate_next_id(
    db, analysis_id: str, collection_name: str, id_field: str, prefix: str
) -> str:
    """Generate next sequential ID (e.g., L-1, H-1, SC-1)"""
    docs = await db[collection_name].find({"analysis_id": analysis_id}).to_list(None)
    max_num = 0

    for doc in docs:
        current_id = doc.get(id_field, "")
        if not isinstance(current_id, str):
            continue
        try:
            num = int(current_id.split("-")[-1])
            max_num = max(max_num, num)
        except (IndexError, ValueError):
            continue

    return f"{prefix}-{max_num + 1}"


# ============================================================================
# ENDPOINTS
# ============================================================================

@router.post("/analyses/{analysis_id}/lhc/preview")
async def preview_lhc_import(
    analysis_id: str,
    file: UploadFile = File(...),
    user: dict = Depends(verify_supabase_token),
):
    """
    Preview LHC Excel import - parse file and show what would be imported
    """
    if not file.filename.endswith('.xlsx'):
        raise HTTPException(status_code=400, detail="Only .xlsx files are supported")

    try:
        # Read file content
        content = await file.read()

        # Parse Excel
        parse_result = ExcelService.parse_excel_file(content)

        if parse_result.errors:
            return LHCImportPreviewResponse(
                errors=parse_result.errors,
                warnings=parse_result.warnings
            )

        # Get existing names for duplicate checking
        db = await get_database()
        existing_names = await _get_existing_names(db, analysis_id)

        # Validate for conflicts
        validation_errors, validation_warnings = ExcelService.validate_import_data(
            parse_result.data, existing_names
        )

        # Count duplicates
        duplicate_losses = []
        duplicate_hazards = []
        duplicate_constraints = []
        duplicate_guidewords = []

        for item in parse_result.data.losses:
            if item["name"] in existing_names["losses"]:
                duplicate_losses.append(item["name"])

        for item in parse_result.data.hazards:
            if item["name"] in existing_names["hazards"]:
                duplicate_hazards.append(item["name"])

        for item in parse_result.data.constraints:
            if item["name"] in existing_names["constraints"]:
                duplicate_constraints.append(item["name"])

        for item in parse_result.data.guidewords:
            if item["name"] in existing_names["guidewords"]:
                duplicate_guidewords.append(item["name"])

        return LHCImportPreviewResponse(
            losses_count=len(parse_result.data.losses),
            hazards_count=len(parse_result.data.hazards),
            constraints_count=len(parse_result.data.constraints),
            guidewords_count=len(parse_result.data.guidewords),
            errors=parse_result.errors + validation_errors,
            warnings=parse_result.warnings + validation_warnings,
            duplicate_losses=duplicate_losses,
            duplicate_hazards=duplicate_hazards,
            duplicate_constraints=duplicate_constraints,
            duplicate_guidewords=duplicate_guidewords,
        )

    except Exception as e:
        logger.error(f"Preview error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to preview import: {str(e)}")


@router.post("/analyses/{analysis_id}/lhc/import")
async def import_lhc_data(
    analysis_id: str,
    file: UploadFile = File(...),
    import_losses: bool = Form(True),
    import_hazards: bool = Form(True),
    import_constraints: bool = Form(True),
    import_guidewords: bool = Form(True),
    user: dict = Depends(verify_supabase_token),
):
    """
    Import LHC data from Excel file
    """
    if not file.filename.endswith('.xlsx'):
        raise HTTPException(status_code=400, detail="Only .xlsx files are supported")

    try:
        # Read file content
        content = await file.read()

        # Parse Excel
        parse_result = ExcelService.parse_excel_file(content)

        if parse_result.errors:
            return LHCImportResponse(errors=parse_result.errors)

        # Get database and analysis
        db = await get_database()
        try:
            analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid analysis ID")
        if not analysis:
            raise HTTPException(status_code=404, detail="STPA analysis not found")

        user_email = user.get("email", "unknown")

        # Track results
        results = {
            "losses_added": 0,
            "hazards_added": 0,
            "constraints_added": 0,
            "losses_skipped": 0,
            "hazards_skipped": 0,
            "constraints_skipped": 0,
            "guidewords_added": 0,
            "guidewords_skipped": 0,
            "errors": []
        }

        # Convert string form values to boolean
        import_losses_bool = str(import_losses).lower() == 'true'
        import_hazards_bool = str(import_hazards).lower() == 'true'
        import_constraints_bool = str(import_constraints).lower() == 'true'
        import_guidewords_bool = str(import_guidewords).lower() == 'true'

        # Import losses
        if import_losses_bool and parse_result.data.losses:
            await _import_items(
                db, analysis_id, user_email, "stpa_losses", "loss_id", "L",
                parse_result.data.losses, results, "losses"
            )

        # Import hazards
        if import_hazards_bool and parse_result.data.hazards:
            await _import_items(
                db, analysis_id, user_email, "stpa_hazards", "hazard_id", "H",
                parse_result.data.hazards, results, "hazards"
            )

        # Import constraints
        if import_constraints_bool and parse_result.data.constraints:
            await _import_items(
                db, analysis_id, user_email, "stpa_constraints", "constraint_id", "SC",
                parse_result.data.constraints, results, "constraints"
            )

        # Import guidewords
        if import_guidewords_bool and parse_result.data.guidewords:
            await _import_items(
                db, analysis_id, user_email, "stpa_guidewords", "guideword_id", "GW",
                parse_result.data.guidewords, results, "guidewords"
            )

        await trigger_stpa_update_webhook(
            project_id=analysis["project_id"],
            user_email=user_email,
            update_type="lhc",
            analysis_id=analysis_id,
        )

        return LHCImportResponse(**results)

    except Exception as e:
        logger.error(f"Import error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to import data: {str(e)}")


async def _import_items(db, analysis_id: str, user_email: str, collection: str,
                       id_field: str, id_prefix: str, items: List[Dict[str, Any]],
                       results: Dict[str, Any], item_type: str):
    """Helper to import items of a specific type"""

    # Get existing names to check for duplicates
    existing_docs = await db[collection].find({"analysis_id": analysis_id}).to_list(None)
    existing_names = {doc["name"] for doc in existing_docs}

    for item in items:
        if item["name"] in existing_names:
            results[f"{item_type}_skipped"] += 1
            continue

        try:
            # Generate next ID
            next_id = await _generate_next_id(
                db, analysis_id, collection, id_field, id_prefix
            )

            # Create document
            doc = {
                "analysis_id": analysis_id,
                id_field: next_id,
                "name": item["name"],
                "created_by": user_email,
                "updated_by": user_email,
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc)
            }

            if collection != "stpa_guidewords":
                doc["description"] = item.get("description", "")

            # Add type-specific fields
            if collection == "stpa_hazards":
                doc["linked_loss_ids"] = []
            elif collection == "stpa_constraints":
                doc["linked_hazard_ids"] = []

            await db[collection].insert_one(doc)
            results[f"{item_type}_added"] += 1

        except Exception as e:
            results["errors"].append(f"Failed to import {item_type} '{item['name']}': {str(e)}")


# ============================================================================
# IMAGE (AI) IMPORT – HELPERS
# ============================================================================

ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}

LHC_IMAGE_PROMPTS: Dict[str, str] = {
    "losses": (
        "The image is a screenshot of a table (likely from a spreadsheet). "
        "It contains rows describing **losses** in a Systems-Theoretic Process Analysis (STPA). "
        "A loss is an undesired outcome or negative consequence at the system level "
        "(e.g. 'Loss of human life', 'Equipment damage'). "
        "Extract every non-header row. For each row return the loss name and, if present, its description. "
        "Return ONLY a JSON array: [{\"name\": \"...\", \"description\": \"...\"}]. "
        "If there is no description column, set description to an empty string. "
        "Do not include any markdown, explanation, or extra text—just the raw JSON array."
    ),
    "hazards": (
        "The image is a screenshot of a table (likely from a spreadsheet). "
        "It contains rows describing **hazards** in a Systems-Theoretic Process Analysis (STPA). "
        "A hazard is a system state or set of conditions that, together with a worst-case "
        "environment, leads to a loss (e.g. 'Vehicle exceeds safe speed', 'Uncontrolled release of energy'). "
        "Extract every non-header row. For each row return the hazard name and, if present, its description. "
        "Return ONLY a JSON array: [{\"name\": \"...\", \"description\": \"...\"}]. "
        "If there is no description column, set description to an empty string. "
        "Do not include any markdown, explanation, or extra text—just the raw JSON array."
    ),
    "constraints": (
        "The image is a screenshot of a table (likely from a spreadsheet). "
        "It contains rows describing **safety constraints** in a Systems-Theoretic Process Analysis (STPA). "
        "A safety constraint is a condition or requirement that must be satisfied to prevent a hazard "
        "(e.g. 'Vehicle must maintain safe following distance'). "
        "Extract every non-header row. For each row return the constraint name and, if present, its description. "
        "Return ONLY a JSON array: [{\"name\": \"...\", \"description\": \"...\"}]. "
        "If there is no description column, set description to an empty string. "
        "Do not include any markdown, explanation, or extra text—just the raw JSON array."
    ),
    "guidewords": (
        "The image is a screenshot of a table (likely from a spreadsheet). "
        "It contains rows describing **guidewords** for a Systems-Theoretic Process Analysis (STPA). "
        "A guideword is a keyword used to systematically explore unsafe control actions "
        "(e.g. 'Not provided', 'Provided too early', 'Stopped too soon'). "
        "Extract every non-header row. For each row return only the guideword name. "
        "Return ONLY a JSON array: [{\"name\": \"...\", \"description\": \"\"}]. "
        "Do not include any markdown, explanation, or extra text—just the raw JSON array."
    ),
}


def _extract_lhc_from_image(
    category: str, image_base64: str, media_type: str
) -> List[Dict[str, str]]:
    """Call Claude Haiku vision to extract LHC items from a table screenshot."""
    import anthropic

    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="Anthropic API key not configured")

    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
    prompt_text = LHC_IMAGE_PROMPTS[category]

    safe_media = media_type if media_type in ALLOWED_IMAGE_TYPES else "image/png"
    logger.info(f"[LHC IMAGE] category={category}, model={settings.LHC_IMAGE_MODEL}, media_type={safe_media}")

    try:
        message = client.messages.create(
            model=settings.LHC_IMAGE_MODEL,
            max_tokens=4096,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": safe_media,
                            "data": image_base64,
                        },
                    },
                    {"type": "text", "text": prompt_text},
                ],
            }],
        )
    except Exception as e:
        logger.error(f"[LHC IMAGE] Anthropic API error: {e}")
        raise HTTPException(status_code=500, detail=f"AI analysis failed: {str(e)}")

    raw_text = message.content[0].text.strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    try:
        items = json.loads(raw_text)
    except json.JSONDecodeError as e:
        logger.error(f"[LHC IMAGE] Failed to parse AI response as JSON: {e}\nRaw: {raw_text[:500]}")
        raise HTTPException(
            status_code=500,
            detail="AI returned invalid JSON. Please try again with a clearer image.",
        )

    if not isinstance(items, list):
        raise HTTPException(status_code=500, detail="AI returned unexpected format.")

    cleaned: List[Dict[str, str]] = []
    for item in items:
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        cleaned.append({
            "name": name,
            "description": str(item.get("description", "")).strip(),
        })

    logger.info(f"[LHC IMAGE] Extracted {len(cleaned)} {category} items")
    return cleaned


# ============================================================================
# IMAGE (AI) IMPORT – ENDPOINTS
# ============================================================================

@router.post("/analyses/{analysis_id}/lhc/image/preview")
async def preview_lhc_image_import(
    analysis_id: str,
    category: LHCCategory = Form(...),
    file: UploadFile = File(...),
    user: dict = Depends(verify_supabase_token),
):
    """
    Upload an image of a table (e.g. Excel screenshot) and use Claude Haiku
    to extract LHC items for preview before import.
    """
    content_type = file.content_type or ""
    if content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported image type '{content_type}'. Use PNG, JPEG, GIF, or WEBP.",
        )

    try:
        image_bytes = await file.read()
        if len(image_bytes) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Image too large (max 10 MB).")

        image_b64 = base64.b64encode(image_bytes).decode("utf-8")
        extracted = _extract_lhc_from_image(category.value, image_b64, content_type)

        if not extracted:
            return LHCImagePreviewResponse(
                category=category.value,
                items=[],
                errors=[f"No {category.value} could be detected in this image."],
            )

        db = await get_database()
        existing_names = await _get_existing_names(db, analysis_id)
        existing_set = {n.lower() for n in existing_names.get(category.value, [])}

        items: List[LHCImageItem] = []
        for idx, item in enumerate(extracted):
            items.append(LHCImageItem(
                temp_id=f"img-{idx + 1}",
                name=item["name"],
                description=item["description"],
                is_duplicate=item["name"].lower() in existing_set,
            ))

        return LHCImagePreviewResponse(category=category.value, items=items)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[LHC IMAGE PREVIEW] Error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Image preview failed: {str(e)}")


@router.post("/analyses/{analysis_id}/lhc/image/import")
async def import_lhc_from_image(
    analysis_id: str,
    body: LHCImageImportRequest,
    user: dict = Depends(verify_supabase_token),
):
    """
    Import previously AI-extracted LHC items into the analysis.
    Accepts a JSON body with category and list of {name, description} items.
    """
    category = body.category.value
    items = body.items

    if not items:
        raise HTTPException(status_code=400, detail="No items provided")

    CATEGORY_CONFIG: Dict[str, Dict[str, str]] = {
        "losses": {"collection": "stpa_losses", "id_field": "loss_id", "prefix": "L"},
        "hazards": {"collection": "stpa_hazards", "id_field": "hazard_id", "prefix": "H"},
        "constraints": {"collection": "stpa_constraints", "id_field": "constraint_id", "prefix": "SC"},
        "guidewords": {"collection": "stpa_guidewords", "id_field": "guideword_id", "prefix": "GW"},
    }

    cfg = CATEGORY_CONFIG[category]
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    user_email = user.get("email", "unknown")

    existing_docs = await db[cfg["collection"]].find({"analysis_id": analysis_id}).to_list(None)
    existing_names_lower = {doc["name"].lower() for doc in existing_docs}

    created = 0
    skipped = 0
    errors: List[str] = []

    for item in items:
        name = item.name.strip()
        if not name:
            continue

        if name.lower() in existing_names_lower:
            skipped += 1
            continue

        try:
            next_id = await _generate_next_id(
                db, analysis_id, cfg["collection"], cfg["id_field"], cfg["prefix"]
            )
            doc: Dict[str, Any] = {
                "analysis_id": analysis_id,
                cfg["id_field"]: next_id,
                "name": name,
                "created_by": user_email,
                "updated_by": user_email,
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            }

            if category != "guidewords":
                doc["description"] = item.description.strip()

            if category == "hazards":
                doc["linked_loss_ids"] = []
            elif category == "constraints":
                doc["linked_hazard_ids"] = []

            await db[cfg["collection"]].insert_one(doc)
            existing_names_lower.add(name.lower())
            created += 1
        except Exception as e:
            errors.append(f"Failed to create '{name}': {str(e)}")

    if created > 0:
        await trigger_stpa_update_webhook(
            project_id=analysis["project_id"],
            user_email=user_email,
            update_type="lhc",
            analysis_id=analysis_id,
        )

    return LHCImageImportResponse(
        category=category,
        created=created,
        skipped_duplicates=skipped,
        errors=errors,
    )