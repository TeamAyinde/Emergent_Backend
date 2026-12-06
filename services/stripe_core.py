"""Stripe client setup shared by payments + billing. Requires STRIPE_API_KEY (sk_live_… / sk_test_…)."""
import asyncio
import logging
import os
from datetime import datetime, timezone

import certifi
import stripe

from server import db

_raw = (os.environ.get("STRIPE_API_KEY") or "").strip()
OWN_KEY = _raw.startswith(("sk_", "rk_"))
if not OWN_KEY:
    logging.getLogger(__name__).error("STRIPE_API_KEY is missing or invalid — payments will fail until it is set")
stripe.api_key = _raw
stripe.ca_bundle_path = certifi.where()
# Optional: set STRIPE_WEBHOOK_SECRET (whsec_...) to verify webhook signatures
WEBHOOK_SECRET = (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()

WEBHOOK_EVENTS = [
    "checkout.session.completed", "checkout.session.expired",
    "customer.subscription.updated", "customer.subscription.deleted",
    "invoice.paid", "invoice.payment_failed", "account.updated",
]


async def call(fn, *args, **kwargs):
    """Stripe's SDK is blocking — run it off the event loop."""
    return await asyncio.to_thread(fn, *args, **kwargs)


def g(obj, key, default=None):
    try:
        val = obj[key]
    except (KeyError, TypeError, AttributeError):
        return default
    return default if val is None else val


def ts(value) -> datetime | None:
    return datetime.fromtimestamp(value, tz=timezone.utc) if value else None


def session_paid(s) -> bool:
    return g(s, "status") == "complete" and g(s, "payment_status") in ("paid", "no_payment_required")


async def _ensure_webhook(origin: str) -> None:
    """With the owner's own key, register our webhook endpoint in their Stripe account (once per URL)."""
    url = f"{origin}/api/webhook/stripe"
    if not url.startswith("https://") or "localhost" in url:
        return
    if await db.settings.find_one({"_id": "stripe_webhook", "url": url}):
        return
    try:
        existing = await call(stripe.WebhookEndpoint.list, limit=100)
        if not any(g(e, "url") == url for e in existing.data):
            await call(stripe.WebhookEndpoint.create, url=url, enabled_events=WEBHOOK_EVENTS)
        await db.settings.update_one({"_id": "stripe_webhook"}, {"$set": {"url": url}}, upsert=True)
    except Exception:
        pass  # status polling still confirms payments


async def create_session(origin: str, **params):
    params.setdefault("metadata", {})
    if OWN_KEY and not WEBHOOK_SECRET:  # with a secret set, the webhook is managed in the Stripe dashboard
        await _ensure_webhook(origin)
    return await call(stripe.checkout.Session.create, **params)


async def retrieve_session(session_id: str):
    return await call(stripe.checkout.Session.retrieve, session_id)
