"""
Webhook helper for real-time collaboration.
Triggers WebSocket broadcasts via the collaboration backend.
"""

import logging
import httpx
from typing import Literal, Optional

from app.config import settings

logger = logging.getLogger(__name__)


async def trigger_stpa_update_webhook(
    project_id: str,
    user_email: str,
    update_type: Literal[
        "lhc",
        "architecture",
        "uca",
        "cause",
        "general",
    ],
    analysis_id: Optional[str] = None,
):
    if not settings.COLLABORATION_BACKEND_URL:
        logger.warning("COLLABORATION_BACKEND_URL not configured, skipping webhook")
        return

    try:
        webhook_url = f"{settings.COLLABORATION_BACKEND_URL}/api/v1/webhooks/stpa-updated"

        payload = {
            "projectId": project_id,
            "updatedBy": user_email,
            "updateType": update_type,
            "analysisId": analysis_id,
        }

        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(webhook_url, json=payload)
            if response.status_code == 200:
                logger.info(
                    f"Triggered STPA webhook: project={project_id}, type={update_type}"
                )
            else:
                logger.warning(
                    f"Webhook call failed with status {response.status_code}: {response.text}"
                )

    except httpx.ConnectError as e:
        logger.error(f"Cannot connect to collaboration backend: {e}")
    except httpx.TimeoutException:
        logger.error(f"Webhook timeout for project {project_id}")
    except Exception as e:
        logger.error(f"Failed to trigger STPA webhook: {e}")
