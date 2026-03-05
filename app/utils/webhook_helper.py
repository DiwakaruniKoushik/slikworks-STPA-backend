"""
Webhook helper for real-time collaboration.
Triggers WebSocket broadcasts via the collaboration backend.

Fire-and-forget: the webhook is dispatched as a background asyncio task so it
never blocks the API response that the user is waiting for.
"""

import asyncio
import logging
import httpx
from typing import Literal, Optional

from app.config import settings

logger = logging.getLogger(__name__)


async def _send_webhook(project_id: str, user_email: str, update_type: str, analysis_id: Optional[str]):
    """Internal coroutine that actually POSTs to the collaboration backend."""
    if not settings.COLLABORATION_BACKEND_URL:
        logger.warning("COLLABORATION_BACKEND_URL not configured, skipping webhook")
        return

    webhook_url = f"{settings.COLLABORATION_BACKEND_URL}/api/v1/webhooks/stpa-updated"
    payload = {
        "projectId": project_id,
        "updatedBy": user_email,
        "updateType": update_type,
        "analysisId": analysis_id,
    }

    try:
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


async def trigger_stpa_update_webhook(
    project_id: str,
    user_email: str,
    update_type: Literal["lhc", "architecture", "uca", "cause", "general"],
    analysis_id: Optional[str] = None,
):
    """
    Schedule a webhook POST as a fire-and-forget background task and return
    immediately — the API response is never held up waiting for the webhook.

    All existing `await trigger_stpa_update_webhook(...)` call sites continue
    to work unchanged.
    """
    try:
        task = asyncio.create_task(
            _send_webhook(project_id, user_email, update_type, analysis_id)
        )
        task.add_done_callback(
            lambda t: logger.error(f"Webhook background task failed: {t.exception()}")
            if not t.cancelled() and t.exception()
            else None
        )
    except RuntimeError:
        logger.warning("No running event loop — webhook skipped")
