"""Inbound webhooks: Google (Calendar push, Workspace Events via Pub/Sub) and Twilio voice
callbacks (phone dial-in transcriber).

``router`` is mounted by ``app.main.create_app`` (Agent 1).
"""

from __future__ import annotations

from app.webhooks.routes import parse_pubsub_envelope, router
from app.webhooks.twilio import router as twilio_router

router.include_router(twilio_router)

__all__ = ["parse_pubsub_envelope", "router"]
