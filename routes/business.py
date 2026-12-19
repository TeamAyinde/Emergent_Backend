"""Business plans for venue owners / hosts (Standard, Premium, VIP/Supreme, Chains & Luxury):
monthly Stripe subscriptions with a 7-day free trial, early-bird pricing for the first 100 businesses,
venue limits, placement, badges and lower booking fees per plan."""
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal, Optional

import stripe
from fastapi import APIRouter, Depends, HTTPException

from server import PLATFORM_FEE_PCT, current_user, db
from services.stripe_core import OWN_KEY, call, g

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]
log = logging.getLogger("business")

PlanKey = Literal["standard", "premium", "vip", "chain"]
PLANS = {
    "standard": {"name": "Standard", "price": 99.0, "venues": 1, "rank": 0, "fee": 0.15, "badge": None,
                 "perks": ["1 venue listing", "Unlimited events, tickets & tables", "Guest list, door check-in & promoters",
                           "Payouts & basic insights"]},
    "premium": {"name": "Premium", "price": 299.0, "venues": 3, "rank": 1, "fee": 0.12, "badge": None,
                "perks": ["Up to 3 venues", "Featured placement above Standard", "Full insights, digests & follower tools",
                          "Lower booking fee (12% vs 15%)"]},
    "vip": {"name": "VIP / Supreme", "price": 499.0, "venues": None, "rank": 2, "fee": 0.10, "badge": "Verified Elite",
            "perks": ["Unlimited venues", "Top placement in search & discovery", "'Verified Elite' badge",
                      "Lowest booking fee (10%)", "Priority concierge support"]},
    "chain": {"name": "Chains & Luxury", "price": 999.0, "venues": None, "rank": 3, "fee": 0.08, "badge": "Luxe Collection",
              "perks": ["For chains, luxury & concierge brands", "Unlimited venues & locations", "Highest placement everywhere",
                        "'Luxe Collection' badge", "Booking fee 8%", "Dedicated account manager"]},
}
TRIAL_DAYS = 7
EARLY_SPOTS = 100
EARLY_FIRST = 0.30  # first 3 billed months
EARLY_LIFE = 0.20  # every month after, for as long as they stay
EARLY_FIRST_MONTHS = 3
ACTIVE = ("trialing", "active", "past_due")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def business_active(user: dict) -> bool:
    return user.get("role") == "admin" or bool(user.get("biz_comp")) or user.get("biz_status") in ACTIVE


async def early_spots_left() -> int:
    return max(0, EARLY_SPOTS - await db.users.count_documents({"biz_early": True}))


@router.get("/business/plans")
async def plans(user: UserDep):
    left = await early_spots_left()
    return {
        "plans": [{"key": k, **{x: p[x] for x in ("name", "price", "venues", "perks", "badge")},
                   "early_price": round(p["price"] * (1 - EARLY_FIRST), 2), "early_life_price": round(p["price"] * (1 - EARLY_LIFE), 2)}
                  for k, p in PLANS.items()],
        "trial_days": TRIAL_DAYS, "early_spots_left": left, "early_first_months": EARLY_FIRST_MONTHS,
        "me": {"active": business_active(user), "plan": user.get("biz_plan"), "status": user.get("biz_status"),
               "comp": bool(user.get("biz_comp")), "early": bool(user.get("biz_early")), "trial_available": not user.get("biz_trial_used"),
               "renews_at": user.get("biz_paid_until"), "venue_limit": PLANS[user["biz_plan"]]["venues"] if user.get("biz_plan") else None},
    }


def require_business(user: dict) -> None:
    if user.get("role") == "venue_owner" and not business_active(user):
        raise HTTPException(402, "Pick a business plan to keep hosting on Nocturne — 7 days free")


async def check_venue_limit(user: dict) -> None:
    require_business(user)
    if user.get("role") != "venue_owner" or user.get("biz_comp"):
        return
    limit = PLANS[user["biz_plan"]]["venues"]
    if limit is not None and await db.venues.count_documents({"owner_id": user["id"]}) >= limit:
        raise HTTPException(402, f"Your {PLANS[user['biz_plan']]['name']} plan includes {limit} venue{'s' if limit > 1 else ''} — upgrade to add more")


# ---------- Checkout (called from routes.payments) ----------

async def quote_business(plan: str, user: dict) -> dict:
    if user["role"] != "venue_owner":
        raise HTTPException(400, "Business plans are for venue, restaurant and shop owners")
    if plan not in PLANS:
        raise HTTPException(400, "Unknown plan")
    if user.get("biz_plan") == plan and user.get("biz_status") in ACTIVE:
        raise HTTPException(400, "You're already on this plan")
    p = PLANS[plan]
    early = bool(user.get("biz_early")) or await early_spots_left() > 0
    trial = not user.get("biz_trial_used")
    first = round(p["price"] * (1 - EARLY_FIRST), 2) if early else p["price"]
    label = f"Nocturne {p['name']} for business · " + (f"{TRIAL_DAYS} days free, then " if trial else "") + \
        (f"${first:.0f}/mo for 3 months, then ${p['price'] * (1 - EARLY_LIFE):.0f}/mo (early-bird)" if early else f"${p['price']:.0f}/month")
    return {"total": 0.0 if trial else first, "label": label, "venue_id": None, "no_credit": True, "subscription": True,
            "payload": {"plan": plan, "early": early, "trial": trial}, "business": True}


async def _coupon(key: str, pct: float, duration: str, months: Optional[int] = None) -> str:
    """Idempotent Stripe coupon (own key only — the test proxy has no coupons)."""
    try:
        await call(stripe.Coupon.retrieve, key)
    except Exception:
        args = {"id": key, "percent_off": round(pct * 100), "duration": duration, "name": "Nocturne early-bird"}
        if months:
            args["duration_in_months"] = months
        await call(stripe.Coupon.create, **args)
    return key


async def business_subscription_params(user: dict, payload: dict) -> dict:
    p = PLANS[payload["plan"]]
    price = p["price"]
    discounts = None
    if payload.get("early"):
        if OWN_KEY:
            discounts = [{"coupon": await _coupon("NOCT_EARLY30_3M", EARLY_FIRST, "repeating", EARLY_FIRST_MONTHS)}]
        else:
            price = round(price * (1 - EARLY_FIRST), 2)  # test mode: intro early-bird rate (no coupon support)
    sub_data: dict = {"metadata": {"user_id": user["id"], "biz_plan": payload["plan"]}}
    # A working card is required up front; if it is missing when the trial ends, cancel instead of
    # leaving an unpaid subscription. Stripe charges the card automatically when the trial ends.
    sub_data["trial_settings"] = {"end_behavior": {"missing_payment_method": "cancel"}}
    if payload.get("trial"):
        sub_data["trial_period_days"] = TRIAL_DAYS
    params = {
        "mode": "subscription", "payment_method_collection": "always", "subscription_data": sub_data,
        "line_items": [{"price_data": {"currency": "usd", "unit_amount": round(price * 100), "recurring": {"interval": "month"},
                                       "product_data": {"name": f"Nocturne {p['name']} business plan"}}, "quantity": 1}],
    }
    if discounts:
        params["discounts"] = discounts
    if user.get("stripe_customer_id"):
        params["customer"] = user["stripe_customer_id"]
    else:
        params["customer_email"] = user["email"]
    return params


async def activate_business(tx: dict, session_id: str) -> str:
    user = await db.users.find_one({"id": tx["user_id"]}, {"_id": 0})
    session = await call(stripe.checkout.Session.retrieve, session_id, expand=["subscription"])
    sub = g(session, "subscription")
    sub_id = g(sub, "id")
    old = user.get("biz_sub_id")
    if old and old != sub_id:  # plan change: end the previous plan
        try:
            await call(stripe.Subscription.cancel, old)
        except Exception:
            log.exception("Could not cancel replaced business subscription %s", old)
    plan, now = tx["payload"]["plan"], _now()
    status = g(sub, "status") or "active"
    period_end = g(sub, "current_period_end") or g(sub, "trial_end")
    upd = {"biz_plan": plan, "biz_status": status if status in ACTIVE else "active", "biz_sub_id": sub_id, "biz_since": now,
           "stripe_customer_id": g(session, "customer") or user.get("stripe_customer_id"), "biz_trial_used": True,
           "biz_paid_until": datetime.fromtimestamp(period_end, timezone.utc) if isinstance(period_end, (int, float)) else now + timedelta(days=30)}
    if tx["payload"].get("early") and not user.get("biz_early"):
        upd.update({"biz_early": True, "biz_early_phase": "first" if OWN_KEY else "life", "biz_early_since": now})
    await db.users.update_one({"id": user["id"]}, {"$set": upd})
    await apply_owner_plan(user["id"], plan)
    rid = str(uuid.uuid4())
    await db.business_payments.insert_one({"id": rid, "user_id": user["id"], "plan": plan, "amount": tx["amount"],
                                           "session_id": session_id, "subscription_id": sub_id, "created_at": now})
    _HIDDEN.clear()
    return rid


async def apply_owner_plan(uid: str, plan: Optional[str]) -> None:
    """Placement rank, badge and booking fee on every venue and event the owner has."""
    p = PLANS.get(plan) if plan else None
    fields = {"plan_rank": p["rank"] if p else -1, "plan_badge": p["badge"] if p else None,
              "fee_pct": p["fee"] if p else PLATFORM_FEE_PCT}
    vids = [v["id"] async for v in db.venues.find({"owner_id": uid}, {"_id": 0, "id": 1})]
    await db.venues.update_many({"owner_id": uid}, {"$set": fields})
    if vids:
        await db.events.update_many({"venue_id": {"$in": vids}}, {"$set": {"plan_rank": fields["plan_rank"], "fee_pct": fields["fee_pct"]}})


async def sync_business_subscription(sub_id: str) -> bool:
    """Webhook: keep the plan's status (renewed, past due, cancelled) in step with Stripe."""
    user = await db.users.find_one({"biz_sub_id": sub_id}, {"_id": 0})
    if not user:
        return False
    if not OWN_KEY:
        return True
    sub = await call(stripe.Subscription.retrieve, sub_id)
    status = g(sub, "status")
    pe = g(sub, "current_period_end")
    await db.users.update_one({"id": user["id"]}, {"$set": {
        "biz_status": status, "biz_cancel_at_period_end": bool(g(sub, "cancel_at_period_end")),
        **({"biz_paid_until": datetime.fromtimestamp(pe, timezone.utc)} if pe else {})}})
    if status not in ACTIVE:
        await apply_owner_plan(user["id"], None)
    _HIDDEN.clear()
    return True


async def roll_early_discounts(now: Optional[datetime] = None) -> int:
    """After the trial + 3 months at 30% off, move early-bird businesses to 20% off for life."""
    if not OWN_KEY:
        return 0
    now = now or _now()
    n = 0
    cutoff = now - timedelta(days=TRIAL_DAYS + 30 * EARLY_FIRST_MONTHS)
    async for u in db.users.find({"biz_early_phase": "first", "biz_early_since": {"$lte": cutoff}, "biz_sub_id": {"$ne": None}}, {"_id": 0}):
        try:
            coupon = await _coupon("NOCT_EARLY20_LIFE", EARLY_LIFE, "forever")
            await call(stripe.Subscription.modify, u["biz_sub_id"], discounts=[{"coupon": coupon}])
            await db.users.update_one({"id": u["id"]}, {"$set": {"biz_early_phase": "life"}})
            n += 1
        except Exception:
            log.exception("Could not move %s to the lifetime early-bird rate", u["id"])
    return n


@router.post("/business/cancel")
async def cancel_plan(user: UserDep):
    if not user.get("biz_sub_id"):
        raise HTTPException(400, "No business plan to cancel")
    if not OWN_KEY:
        raise HTTPException(400, "Plan changes are handled by Nocturne support in test mode")
    await call(stripe.Subscription.modify, user["biz_sub_id"], cancel_at_period_end=True)
    await db.users.update_one({"id": user["id"]}, {"$set": {"biz_cancel_at_period_end": True}})
    return {"ok": True}


# ---------- Public listings only show businesses with a plan ----------

_HIDDEN: dict = {}


async def hidden_venue_ids() -> set:
    """Venues whose owner has no active plan (cached 60s). Curated listings without an owner always show."""
    if _HIDDEN.get("at", 0) > time.time() - 60:
        return _HIDDEN["ids"]
    owners = await db.venues.distinct("owner_id", {"owner_id": {"$nin": [None, ""]}})
    inactive = [u["id"] async for u in db.users.find(
        {"id": {"$in": owners}, "role": "venue_owner", "biz_comp": {"$ne": True}, "biz_status": {"$nin": list(ACTIVE)}}, {"_id": 0, "id": 1})]
    # a claimed listing stays visible as a basic page even before its owner picks a plan (they just can't post events)
    ids = set(await db.venues.distinct("id", {"owner_id": {"$in": inactive}, "listing": {"$ne": True}})) if inactive else set()
    _HIDDEN.update(at=time.time(), ids=ids)
    return ids


@router.post("/admin/business/{uid}/comp")
async def comp_business(uid: str, user: UserDep, on: bool = True):
    """Admin: give a partner business free hosting (e.g. launch partners)."""
    if user["role"] != "admin":
        raise HTTPException(403, "Admins only")
    r = await db.users.update_one({"id": uid, "role": "venue_owner"}, {"$set": {"biz_comp": on}})
    if not r.matched_count:
        raise HTTPException(404, "Business owner not found")
    await apply_owner_plan(uid, "vip" if on else None)
    _HIDDEN.clear()
    return {"ok": True, "comp": on}
