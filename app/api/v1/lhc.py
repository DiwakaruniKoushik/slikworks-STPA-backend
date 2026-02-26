# app/api/v1/lhc.py

"""
LHC (Losses, Hazards, Constraints) Excel Import endpoints.
Handles bulk import of LHC data from Excel files.
"""

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from pydantic import BaseModel
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
import logging

from app.auth import verify_supabase_token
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