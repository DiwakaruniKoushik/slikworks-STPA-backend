# app/api/v1/architecture.py

"""
STPA Architecture endpoints.
- Upload architecture diagram (one-time, no replace)
- AI analysis to extract controllers and their control actions
- Controller-centric: each controller has output control actions
- CRUD for controllers and their control actions
"""

import base64
import json
import uuid
import logging
from datetime import datetime, timezone
from io import BytesIO
from typing import Dict, Any, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.auth import verify_supabase_token
from app.db import get_database
from app.config import settings
from app.utils.webhook_helper import trigger_stpa_update_webhook

logger = logging.getLogger(__name__)

router = APIRouter()


# ============================================================================
# MODELS
# ============================================================================

class ControlActionInput(BaseModel):
    name: str


class ControllerCreate(BaseModel):
    name: str
    control_actions: List[ControlActionInput] = []


class ControllerUpdate(BaseModel):
    name: Optional[str] = None
    control_actions: Optional[List[ControlActionInput]] = None


# ============================================================================
# IMAGE VALIDATION
# ============================================================================

def validate_image(data: bytes) -> str:
    """Validate image and return MIME type."""
    from PIL import Image

    try:
        img = Image.open(BytesIO(data))
        fmt = img.format
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid image file")

    mime_map = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif"}
    mime = mime_map.get(fmt)
    if not mime:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported image format: {fmt}. Use PNG, JPEG, or GIF.",
        )
    return mime


# ============================================================================
# AI ANALYSIS
# ============================================================================

def _detect_components(client, image_base64: str, media_type: str) -> list[str]:
    """Pass 1: Get a flat list of all component names from the diagram."""
    message = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1024,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": media_type, "data": image_base64},
                    },
                    {
                        "type": "text",
                        "text": (
                            "Analyze this diagram and list ALL components/elements you can identify. "
                            "Return ONLY a JSON array of component names (strings), nothing else. "
                            'Example: ["Resistor R1", "Capacitor C1", "Op-Amp U1", "Battery"]'
                        ),
                    },
                ],
            }
        ],
    )
    raw = message.content[0].text.strip()
    print("\n===== STPA ARCH STAGE 1 RAW RESPONSE START =====")
    print(raw)
    print("===== STPA ARCH STAGE 1 RAW RESPONSE END =====\n")
    if raw.startswith("```"):
        lines = [l for l in raw.split("\n") if not l.strip().startswith("```")]
        raw = "\n".join(lines)
    parsed = json.loads(raw)
    print("===== STPA ARCH STAGE 1 PARSED COMPONENTS =====")
    print(parsed)
    print("===== STPA ARCH STAGE 1 COUNT:", len(parsed) if isinstance(parsed, list) else "N/A", "=====\n")
    return parsed


def _get_component_signals(client, image_base64: str, media_type: str, components: list[str]) -> dict:
    """Pass 2: For each component, extract output signals in the final controllers format."""
    components_list = "\n".join(f"- {c}" for c in components)
    message = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=4000,
        temperature=0.1,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": media_type, "data": image_base64},
                    },
                    {
                        "type": "text",
                        "text": (
                            f"This diagram contains the following components:\n{components_list}\n\n"
                            "For EACH component listed above, identify its output signals or output connections. "
                            "Return ONLY valid JSON in EXACTLY this format, no explanation, no markdown:\n"
                            "{\n"
                            '  "controllers": [\n'
                            '    {\n'
                            '      "name": "<component name>",\n'
                            '      "control_actions": [\n'
                            '        { "name": "<output signal name>" }\n'
                            '      ]\n'
                            '    }\n'
                            '  ]\n'
                            "}"
                        ),
                    },
                ],
            }
        ],
    )
    raw = message.content[0].text.strip()
    print("\n===== STPA ARCH STAGE 2 RAW RESPONSE START =====")
    print(raw)
    print("===== STPA ARCH STAGE 2 RAW RESPONSE END =====\n")
    if raw.startswith("```"):
        lines = [l for l in raw.split("\n") if not l.strip().startswith("```")]
        raw = "\n".join(lines)
    parsed = json.loads(raw)
    print("===== STPA ARCH STAGE 2 PARSED RESULT =====")
    print(parsed)
    print("===== STPA ARCH STAGE 2 CONTROLLERS COUNT:",
          len(parsed.get("controllers", [])) if isinstance(parsed, dict) else "N/A",
          "=====\n")
    return parsed


def analyze_with_claude(image_base64: str, mime_type: str) -> Dict[str, Any]:
    """Two-pass Claude analysis: detect components, then extract output signals."""
    import anthropic

    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="Anthropic API key not configured")

    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)

    media_type = mime_type if mime_type in ("image/png", "image/jpeg", "image/gif") else "image/png"
    print(f"\n[ARCH ANALYSIS] mime_type={mime_type}, media_type_used={media_type}, image_b64_len={len(image_base64)}")

    try:
        components = _detect_components(client, image_base64, media_type)
        print("[ARCH ANALYSIS] Stage 1 complete. Components passed to stage 2:")
        print(components)
        result = _get_component_signals(client, image_base64, media_type, components)
        print("[ARCH ANALYSIS] Stage 2 complete. Final result:")
        print(result)
        return result
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse Claude response as JSON: {e}")
        raise HTTPException(status_code=500, detail="AI returned invalid JSON. Please try again.")
    except Exception as e:
        logger.error(f"Claude API error: {e}")
        raise HTTPException(status_code=500, detail=f"AI analysis failed: {str(e)}")

def transform_ai_response(ai_result: Dict) -> List[Dict[str, Any]]:
    """
    Transform Claude's raw response into controller documents for MongoDB.
    Each controller has a unique ID and its control actions have unique IDs.
    """
    controllers = []
    for i, ctrl in enumerate(ai_result.get("controllers", []), 1):
        controller_id = f"CTRL-{i}"
        actions = []
        for j, action in enumerate(ctrl.get("control_actions", []), 1):
            actions.append(
                {
                    "action_id": f"{controller_id}-CA-{j}",
                    "name": action.get("name", "Unknown Action"),
                }
            )
        controllers.append(
            {
                "controller_id": controller_id,
                "name": ctrl.get("name", "Unknown Controller"),
                "control_actions": actions,
            }
        )
    return controllers


# ============================================================================
# DIAGRAM ENDPOINTS
# ============================================================================

@router.post("/analyses/{analysis_id}/architecture/diagram")
async def upload_diagram(
    analysis_id: str,
    file: UploadFile = File(...),
    user: dict = Depends(verify_supabase_token),
):
    """Upload architecture diagram image (one-time only)."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    # Check if diagram already exists — no replacement allowed
    existing = await db.stpa_architecture.find_one(
        {"analysis_id": analysis_id}
    )
    if existing and existing.get("diagram_data"):
        raise HTTPException(
            status_code=409,
            detail="Diagram already uploaded. Replacement is not allowed.",
        )

    image_data = await file.read()
    mime = validate_image(image_data)

    from bson import Binary

    now = datetime.now(timezone.utc)

    if existing:
        await db.stpa_architecture.update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
                    "diagram_data": Binary(image_data),
                    "diagram_mime": mime,
                    "diagram_size": len(image_data),
                    "updated_at": now,
                }
            },
        )
    else:
        await db.stpa_architecture.insert_one(
            {
                "analysis_id": analysis_id,
                "diagram_data": Binary(image_data),
                "diagram_mime": mime,
                "diagram_size": len(image_data),
                "created_at": now,
                "updated_at": now,
            }
        )

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="architecture",
        analysis_id=analysis_id,
    )

    return {
        "message": "Diagram uploaded successfully",
        "mime": mime,
        "size": len(image_data),
    }


@router.get("/analyses/{analysis_id}/architecture/diagram")
async def get_diagram(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Retrieve the architecture diagram image."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    arch = await db.stpa_architecture.find_one(
        {"analysis_id": analysis_id}
    )
    if not arch or not arch.get("diagram_data"):
        raise HTTPException(status_code=404, detail="No diagram found")

    return StreamingResponse(
        BytesIO(arch["diagram_data"]),
        media_type=arch.get("diagram_mime", "image/png"),
    )


# ============================================================================
# AI ANALYSIS ENDPOINT
# ============================================================================

@router.post("/analyses/{analysis_id}/architecture/analyze")
async def analyze_diagram(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Run AI analysis on the uploaded diagram to extract controllers and control actions."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    arch = await db.stpa_architecture.find_one({"analysis_id": analysis_id})
    if not arch or not arch.get("diagram_data"):
        raise HTTPException(status_code=404, detail="No diagram found. Upload first.")

    # Encode image to base64
    image_base64 = base64.b64encode(arch["diagram_data"]).decode("utf-8")
    mime = arch.get("diagram_mime", "image/png")

    # Call Claude
    ai_result = analyze_with_claude(image_base64, mime)

    # Transform response
    controllers = transform_ai_response(ai_result)

    # Store controllers in stpa_controllers collection
    # Clear existing controllers for this analysis first
    await db.stpa_controllers.delete_many({"analysis_id": analysis_id})

    now = datetime.now(timezone.utc)
    if controllers:
        docs = []
        for ctrl in controllers:
            docs.append(
                {
                    "analysis_id": analysis_id,
                    "controller_id": ctrl["controller_id"],
                    "name": ctrl["name"],
                    "control_actions": ctrl["control_actions"],
                    "created_by": user["email"],
                    "updated_by": user["email"],
                    "created_at": now,
                    "updated_at": now,
                }
            )
        await db.stpa_controllers.insert_many(docs)

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="architecture",
        analysis_id=analysis_id,
    )

    return {
        "success": True,
        "message": f"Extracted {len(controllers)} controllers",
        "controllers": controllers,
    }


# ============================================================================
# GET ARCHITECTURE (full data)
# ============================================================================

@router.get("/analyses/{analysis_id}/architecture")
async def get_architecture(
    analysis_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Get full architecture data: diagram info and controllers with control actions."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    arch = await db.stpa_architecture.find_one({"analysis_id": analysis_id})
    has_diagram = bool(arch and arch.get("diagram_data"))

    # Get controllers
    cursor = db.stpa_controllers.find({"analysis_id": analysis_id}).sort("created_at", 1)
    controllers = []
    async for ctrl in cursor:
        controllers.append(
            {
                "controller_id": ctrl["controller_id"],
                "name": ctrl["name"],
                "control_actions": ctrl.get("control_actions", []),
                "created_by": ctrl.get("created_by", ""),
                "updated_by": ctrl.get("updated_by", ""),
                "created_at": ctrl["created_at"].isoformat(),
                "updated_at": ctrl["updated_at"].isoformat(),
            }
        )

    return {
        "has_diagram": has_diagram,
        "controllers": controllers,
        "total_controllers": len(controllers),
    }


# ============================================================================
# CONTROLLER CRUD
# ============================================================================

@router.post("/analyses/{analysis_id}/controllers", status_code=201)
async def create_controller(
    analysis_id: str,
    data: ControllerCreate,
    user: dict = Depends(verify_supabase_token),
):
    """Manually add a controller with its control actions."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    count = await db.stpa_controllers.count_documents({"analysis_id": analysis_id})
    controller_id = f"CTRL-{count + 1}"

    actions = []
    for j, action in enumerate(data.control_actions, 1):
        actions.append(
            {
                "action_id": f"{controller_id}-CA-{j}",
                "name": action.name,
            }
        )

    now = datetime.now(timezone.utc)
    doc = {
        "analysis_id": analysis_id,
        "controller_id": controller_id,
        "name": data.name,
        "control_actions": actions,
        "created_by": user["email"],
        "updated_by": user["email"],
        "created_at": now,
        "updated_at": now,
    }

    await db.stpa_controllers.insert_one(doc)

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="architecture",
        analysis_id=analysis_id,
    )

    return {
        "controller": {
            "controller_id": controller_id,
            "name": doc["name"],
            "control_actions": actions,
            "created_by": doc["created_by"],
            "updated_by": doc["updated_by"],
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    }


@router.patch("/analyses/{analysis_id}/controllers/{controller_id}")
async def update_controller(
    analysis_id: str,
    controller_id: str,
    data: ControllerUpdate,
    user: dict = Depends(verify_supabase_token),
):
    """Update a controller and/or its control actions."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    updates: Dict[str, Any] = {
        "updated_by": user["email"],
        "updated_at": datetime.now(timezone.utc),
    }

    if data.name is not None:
        updates["name"] = data.name

    if data.control_actions is not None:
        actions = []
        for j, action in enumerate(data.control_actions, 1):
            actions.append(
                {
                    "action_id": f"{controller_id}-CA-{j}",
                    "name": action.name,
                }
            )
        updates["control_actions"] = actions

    result = await db.stpa_controllers.find_one_and_update(
        {"analysis_id": analysis_id, "controller_id": controller_id},
        {"$set": updates},
        return_document=True,
    )

    if not result:
        raise HTTPException(status_code=404, detail="Controller not found")

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="architecture",
        analysis_id=analysis_id,
    )

    return {
        "controller": {
            "controller_id": result["controller_id"],
            "name": result["name"],
            "control_actions": result.get("control_actions", []),
            "created_by": result.get("created_by", ""),
            "updated_by": result.get("updated_by", ""),
            "created_at": result["created_at"].isoformat(),
            "updated_at": result["updated_at"].isoformat(),
        }
    }


@router.delete("/analyses/{analysis_id}/controllers/{controller_id}")
async def delete_controller(
    analysis_id: str,
    controller_id: str,
    user: dict = Depends(verify_supabase_token),
):
    """Delete a controller and all its control actions."""
    db = await get_database()

    try:
        analysis = await db.stpa_analyses.find_one({"_id": ObjectId(analysis_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analysis ID")
    if not analysis:
        raise HTTPException(status_code=404, detail="STPA analysis not found")

    result = await db.stpa_controllers.delete_one(
        {"analysis_id": analysis_id, "controller_id": controller_id}
    )

    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Controller not found")

    await trigger_stpa_update_webhook(
        project_id=analysis["project_id"],
        user_email=user["email"],
        update_type="architecture",
        analysis_id=analysis_id,
    )

    return {"message": "Controller deleted", "controller_id": controller_id}
