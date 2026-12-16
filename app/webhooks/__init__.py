"""Inbound Google webhooks (Calendar push, Workspace Events via Pub/Sub).

``router`` is mounted by ``app.main.create_app`` (Agent 1).
"""

from __future__ import annotations

from app.webhooks.routes import parse_pubsub_envelope, router

__all__ = ["parse_pubsub_envelope", "router"]
