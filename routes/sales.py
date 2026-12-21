"""Selling tools for hosts (the Posh-style set):

- Ticket types: early bird / general / VIP / at the door, each with its own price, quantity and sales end.
  A type can open only once the one above sells out or ends (auto-rollover).
- Discount codes: % or $ off per ticket, for one event or every event of the host, with use limits and expiry.
- Kickback: guests with a ticket share their link and earn a % of every ticket sold through it (as Nocturne credit).
- Tracking links: one link + QR per channel (Instagram, flyers, DJ…) with clicks, tickets and revenue per link.
- Private events: hidden from feeds, the page needs a password.
- Comp list: the host adds free guests by name/email.
- Attendee export (CSV) for Mailchimp, Excel, etc.
- Blasts: message everyone who came to your venue's past events (push + email to those who opted in).
- Event chat: a group chat for ticket holders and the host.
"""
import csv
import io
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from routes.features import HostDep, _event, _own_event
from routes.push import notify
from server import (
    EventOut, current_user, db, issue_ticket, maybe_current_user, password_hash, tier_states,
)

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]
MaybeUser = Annotated[Optional[dict], Depends(maybe_current_user)]
DONE = ("cancelled", "refunded")
MAX_KICKBACK = 30.0
BLAST_GAP = timedelta(hours=12)


def _now():
    return datetime.now(timezone.utc)


def _aware(d: Optional[datetime]) -> Optional[datetime]:
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


async def _host_ids_for(ev: dict) -> set:
    v = await db.venues.find_one({"id": ev.get("venue_id")}, {"_id": 0, "owner_id": 1})
    return {x for x in ((v or {}).get("owner_id"), ev.get("created_by")) if x}


async def _is_host(ev: dict, user: Optional[dict]) -> bool:
    return bool(user) and (user["role"] == "admin" or user["id"] in await _host_ids_for(ev))


# =====================================================================
# Ticket types (tiers)
# =====================================================================

class TierIn(BaseModel):
    id: Optional[str] = None
    name: str = Field(min_length=1, max_length=40)
    price: float = Field(ge=0, le=10000)
    quantity: Optional[int] = Field(default=None, ge=1, le=10000)  # None = until the event sells out
    ends_at: Optional[datetime] = None  # sales stop at this time (e.g. early bird ends Friday)
    after_previous: bool = False  # opens only when the tier above sells out or ends
    hidden: bool = False


class TiersIn(BaseModel):
    tiers: List[TierIn] = Field(default_factory=list, max_length=10)


def _sync_price(tiers: list, fallback: float) -> float:
    """`price` on the event = the cheapest type on sale now (shown as "From $X")."""
    live = [t["price"] for t in tier_states({"tiers": tiers}) if t["on_sale"]]
    if live:
        return min(live)
    visible = [t["price"] for t in tiers if not t.get("hidden")]
    return visible[-1] if visible else fallback


class HostTier(BaseModel):
    id: str
    name: str
    price: float
    quantity: Optional[int] = None
    sold: int = 0
    ends_at: Optional[datetime] = None
    after_previous: bool = False
    hidden: bool = False
    on_sale: bool = False
    note: str = ""


@router.get("/host/events/{eid}/tiers", response_model=List[HostTier])
async def get_tiers(eid: str, user: HostDep):
    ev = await _own_event(eid, user)
    return [HostTier(**t) for t in tier_states(ev)]


@router.put("/host/events/{eid}/tiers", response_model=EventOut)
async def set_tiers(eid: str, body: TiersIn, user: HostDep):
    ev = await _own_event(eid, user)
    old = {t["id"]: t for t in ev.get("tiers") or []}
    tiers = []
    for i, t in enumerate(body.tiers):
        tid = t.id if t.id in old else str(uuid.uuid4())
        sold = old.get(tid, {}).get("sold", 0)
        if t.quantity is not None and t.quantity < sold:
            raise HTTPException(400, f"{t.name}: {sold} already sold — quantity can't be lower")
        tiers.append({"id": tid, "name": t.name.strip(), "price": round(t.price, 2), "quantity": t.quantity,
                      "ends_at": _aware(t.ends_at), "after_previous": t.after_previous and i > 0, "hidden": t.hidden,
                      "sold": sold, "order": i})
    for tid, t in old.items():  # a type that already sold can be hidden, not deleted
        if t.get("sold") and tid not in {x["id"] for x in tiers}:
            raise HTTPException(400, f"{t['name']} already sold tickets — hide it instead of deleting")
    await db.events.update_one({"id": eid}, {"$set": {"tiers": tiers, "price": _sync_price(tiers, ev["price"])}})
    return EventOut(**await db.events.find_one({"id": eid}, {"_id": 0}))


def pick_tier(ev: dict, tier_id: Optional[str]) -> Optional[dict]:
    """The ticket type the guest chose (or the first one on sale). None when the event has no types."""
    states = tier_states(ev)
    if not states:
        return None
    if tier_id:
        t = next((x for x in states if x["id"] == tier_id and not x.get("hidden")), None)
        if not t:
            raise HTTPException(404, "That ticket type isn't available")
        if not t["on_sale"]:
            raise HTTPException(409, f"{t['name']}: {t['note'] or 'not on sale'}")
        return t
    t = next((x for x in states if x["on_sale"]), None)
    if not t:
        raise HTTPException(409, "No tickets on sale right now")
    return t


# =====================================================================
# Discount codes
# =====================================================================

class PromoIn(BaseModel):
    code: str = Field(min_length=3, max_length=20)
    kind: Literal["pct", "amount"] = "pct"
    value: float = Field(gt=0, le=10000)
    event_id: Optional[str] = None  # None = every event you host
    max_uses: Optional[int] = Field(default=None, ge=1, le=100000)
    expires_at: Optional[datetime] = None


class PromoOut(BaseModel):
    id: str
    code: str
    kind: str
    value: float
    event_id: Optional[str] = None
    event_title: Optional[str] = None
    max_uses: Optional[int] = None
    uses: int = 0
    tickets: int = 0
    expires_at: Optional[datetime] = None
    active: bool = True


def _clean_code(c: str) -> str:
    c = re.sub(r"[^A-Z0-9_-]", "", (c or "").upper())
    return c[:20]


@router.get("/host/promo-codes", response_model=List[PromoOut])
async def list_promos(user: HostDep, event_id: Optional[str] = None):
    filt: dict = {} if user["role"] == "admin" else {"owner_id": user["id"]}
    if event_id:
        filt["$or"] = [{"event_id": event_id}, {"event_id": None}]
    return [PromoOut(**p) async for p in db.promo_codes.find(filt, {"_id": 0}).sort("created_at", -1).limit(300)]


@router.post("/host/promo-codes", response_model=PromoOut, status_code=201)
async def create_promo(body: PromoIn, user: HostDep):
    code = _clean_code(body.code)
    if len(code) < 3:
        raise HTTPException(400, "Use 3–20 letters or numbers")
    if body.kind == "pct" and body.value > 100:
        raise HTTPException(400, "A % discount can't be over 100")
    title = None
    if body.event_id:
        title = (await _own_event(body.event_id, user))["title"]
    if await db.promo_codes.find_one({"owner_id": user["id"], "code": code, "active": True}, {"_id": 1}):
        raise HTTPException(409, f"You already have a code {code}")
    doc = {"id": str(uuid.uuid4()), "owner_id": user["id"], "code": code, "kind": body.kind, "value": round(body.value, 2),
           "event_id": body.event_id, "event_title": title, "max_uses": body.max_uses, "uses": 0, "tickets": 0,
           "expires_at": _aware(body.expires_at), "active": True, "created_at": _now()}
    await db.promo_codes.insert_one(doc)
    return PromoOut(**doc)


@router.delete("/host/promo-codes/{pid}", status_code=204)
async def end_promo(pid: str, user: HostDep):
    filt = {"id": pid} if user["role"] == "admin" else {"id": pid, "owner_id": user["id"]}
    if not (await db.promo_codes.update_one(filt, {"$set": {"active": False}})).matched_count:
        raise HTTPException(404, "Code not found")


async def find_promo(ev: dict, code: Optional[str]) -> Optional[dict]:
    code = _clean_code(code or "")
    if not code:
        return None
    owners = list(await _host_ids_for(ev))
    p = await db.promo_codes.find_one({"code": code, "active": True, "owner_id": {"$in": owners},
                                       "$or": [{"event_id": ev["id"]}, {"event_id": None}]}, {"_id": 0})
    if not p:
        raise HTTPException(404, "That discount code isn't valid for this event")
    exp = _aware(p.get("expires_at"))
    if exp and exp <= _now():
        raise HTTPException(410, "That discount code has expired")
    if p.get("max_uses") is not None and p.get("uses", 0) >= p["max_uses"]:
        raise HTTPException(410, "That discount code has been used up")
    return p


def apply_promo(unit: float, p: Optional[dict]) -> float:
    if not p:
        return unit
    off = unit * p["value"] / 100 if p["kind"] == "pct" else p["value"]
    return round(max(0.0, unit - off), 2)


# =====================================================================
# Putting a purchase together (used by join + Stripe checkout)
# =====================================================================

class SaleExtras(BaseModel):
    tier_id: Optional[str] = None
    tier_name: Optional[str] = None
    unit_price: Optional[float] = None  # per ticket after the discount code, before member discounts
    promo_id: Optional[str] = None
    promo_code: Optional[str] = None
    link_code: Optional[str] = None
    host_updates: bool = False  # guest opted in to texts/emails from this venue


async def prepare_purchase(ev: dict, user: dict, tier_id: Optional[str], promo_code: Optional[str],
                           link_code: Optional[str], password: Optional[str], host_updates: bool = False,
                           check_password: bool = True) -> tuple[dict, SaleExtras]:
    """(event priced for this guest, what to record on the ticket). Raises a clear error when something's off."""
    from server import can_see_private  # noqa: E402

    if check_password and not await can_see_private(ev, user, password):
        raise HTTPException(403, "This is a private event — enter the password")
    tier = pick_tier(ev, tier_id)
    unit = tier["price"] if tier else ev["price"]
    promo = await find_promo(ev, promo_code)
    unit = apply_promo(unit, promo)
    link = None
    if link_code:
        link = await db.track_links.find_one({"code": link_code.strip().lower(), "event_id": ev["id"]}, {"_id": 0, "code": 1})
    extras = SaleExtras(tier_id=tier and tier["id"], tier_name=tier and tier["name"], unit_price=unit,
                        promo_id=promo and promo["id"], promo_code=promo and promo["code"],
                        link_code=link and link["code"], host_updates=host_updates)
    return {**ev, "price": unit}, extras


def priced_event(ev: dict, extras: Optional[dict]) -> dict:
    """Same price the guest was quoted (stored in the checkout payload)."""
    if extras and extras.get("unit_price") is not None:
        return {**ev, "price": extras["unit_price"]}
    return ev


async def finalize_ticket(ticket_id: str, ev: dict, user: dict, qty: int, extras: Optional[dict], referrer_code: Optional[str]) -> None:
    """After a ticket is issued: count the type, the code and the link, pay the kickback, save the opt-in."""
    extras = extras or {}
    upd = {k: extras.get(k) for k in ("tier_id", "tier_name", "promo_code", "link_code") if extras.get(k)}
    if extras.get("tier_id"):
        await db.events.update_one({"id": ev["id"], "tiers.id": extras["tier_id"]}, {"$inc": {"tiers.$.sold": qty}})
        fresh = await db.events.find_one({"id": ev["id"]}, {"_id": 0, "tiers": 1, "price": 1})
        await db.events.update_one({"id": ev["id"]}, {"$set": {"price": _sync_price(fresh.get("tiers") or [], fresh["price"])}})
    if extras.get("promo_id"):
        await db.promo_codes.update_one({"id": extras["promo_id"]}, {"$inc": {"uses": 1, "tickets": qty}})
    if extras.get("link_code"):
        await db.track_links.update_one({"code": extras["link_code"]}, {"$inc": {"orders": 1, "tickets": qty}})
    t = await db.tickets.find_one({"id": ticket_id}, {"_id": 0})
    if extras.get("link_code") and t:
        await db.track_links.update_one({"code": extras["link_code"]}, {"$inc": {"revenue": round(t.get("venue_share", 0), 2)}})
    # Kickback: a guest who has a ticket shared their link
    if referrer_code and t and not t.get("promoter_id") and ev.get("kickback_pct"):
        ref = await db.users.find_one({"referral_code": referrer_code.strip().upper()}, {"_id": 0, "id": 1, "full_name": 1})
        has_ticket = ref and await db.tickets.find_one(
            {"event_id": ev["id"], "user_id": ref["id"], "status": {"$nin": list(DONE)}}, {"_id": 1})
        if ref and ref["id"] != user["id"] and has_ticket:
            earn = round(t.get("venue_share", 0) * ev["kickback_pct"] / 100, 2)
            upd.update(kickback_user_id=ref["id"], kickback_earning=earn)
            if earn > 0:
                await db.users.update_one({"id": ref["id"]}, {"$inc": {"credit_balance": earn}})
                # the host pays the kickback out of their share
                await db.venue_payables.insert_one({
                    "id": str(uuid.uuid4()), "venue_id": ev.get("venue_id"), "venue_name": ev.get("venue_name", ""),
                    "amount": -earn, "source": "kickback", "record_id": ticket_id, "status": "owed", "created_at": _now()})
            notify([ref["id"]], "Kickback earned 💸",
                   f"{(user.get('full_name') or 'A friend').split(' ')[0]} got {qty} ticket{'s' if qty > 1 else ''} for {ev['title']}"
                   + (f" · +${earn:,.2f} credit" if earn > 0 else ""), f"/event/{ev['id']}", key=f"kick-{ticket_id}", kind="sales")
    if upd:
        await db.tickets.update_one({"id": ticket_id}, {"$set": upd})
    if extras.get("host_updates") and ev.get("venue_id"):
        await db.host_contacts.update_one(
            {"venue_id": ev["venue_id"], "user_id": user["id"]},
            {"$set": {"email_ok": True, "sms_ok": bool(user.get("phone")), "phone": user.get("phone"), "updated_at": _now()},
             "$setOnInsert": {"created_at": _now()}}, upsert=True)


async def reverse_kickback(ticket: dict) -> None:
    """Order cancelled with money back: take the kickback back and give it back to the host."""
    if not ticket.get("kickback_user_id") or not ticket.get("kickback_earning"):
        return
    await db.users.update_one({"id": ticket["kickback_user_id"]}, {"$inc": {"credit_balance": -ticket["kickback_earning"]}})
    neg = await db.venue_payables.find_one({"record_id": ticket["id"], "source": "kickback"}, {"_id": 0})
    if neg:
        await db.venue_payables.insert_one({**neg, "id": str(uuid.uuid4()), "amount": -neg["amount"],
                                            "source": "kickback_cancelled", "created_at": _now()})


async def release_tier(ticket: dict) -> None:
    if ticket.get("tier_id"):
        await db.events.update_one({"id": ticket["event_id"], "tiers.id": ticket["tier_id"]},
                                   {"$inc": {"tiers.$.sold": -int(ticket.get("quantity", 1))}})


# ---------- public: price preview, unlock ----------

class QuoteIn(BaseModel):
    tier_id: Optional[str] = None
    promo_code: Optional[str] = Field(default=None, max_length=20)
    quantity: int = Field(default=1, ge=1, le=8)
    password: Optional[str] = Field(default=None, max_length=60)


class QuoteOut(BaseModel):
    tier_id: Optional[str] = None
    tier_name: Optional[str] = None
    list_price: float  # per ticket before the code
    unit_price: float  # per ticket after the code
    promo_code: Optional[str] = None
    promo_label: Optional[str] = None


@router.post("/events/{eid}/price", response_model=QuoteOut)
async def price_preview(eid: str, body: QuoteIn, user: MaybeUser):
    """What a ticket costs with this type and discount code (member discounts and fees are added at checkout)."""
    ev = await _event(eid)
    from server import can_see_private  # noqa: E402

    if not await can_see_private(ev, user, body.password):
        raise HTTPException(403, "This is a private event — enter the password")
    tier = pick_tier(ev, body.tier_id)
    listp = tier["price"] if tier else ev["price"]
    promo = await find_promo(ev, body.promo_code)
    label = None
    if promo:
        label = f"{promo['code']}: {promo['value']:g}% off" if promo["kind"] == "pct" else f"{promo['code']}: ${promo['value']:,.2f} off each ticket"
    return QuoteOut(tier_id=tier and tier["id"], tier_name=tier and tier["name"], list_price=listp,
                    unit_price=apply_promo(listp, promo), promo_code=promo and promo["code"], promo_label=label)


class UnlockIn(BaseModel):
    password: str = Field(min_length=1, max_length=60)


@router.post("/events/{eid}/unlock")
async def unlock(eid: str, body: UnlockIn):
    ev = await _event(eid)
    if not ev.get("password_hash"):
        return {"ok": True}
    # slow down guessing: 10 wrong tries per event per 10 minutes
    since = _now() - timedelta(minutes=10)
    if await db.unlock_fails.count_documents({"event_id": eid, "at": {"$gte": since}}) >= 10:
        raise HTTPException(429, "Too many tries — wait a few minutes")
    if password_hash(eid, body.password) != ev["password_hash"]:
        await db.unlock_fails.insert_one({"event_id": eid, "at": _now()})
        raise HTTPException(403, "Wrong password")
    return {"ok": True}


# =====================================================================
# Host settings: kickback %, private password
# =====================================================================

class SalesSettingsIn(BaseModel):
    kickback_pct: Optional[float] = Field(default=None, ge=0, le=MAX_KICKBACK)  # 0 turns it off
    password: Optional[str] = Field(default=None, max_length=60)  # "" makes the event public again


class SalesSettingsOut(BaseModel):
    kickback_pct: float = 0
    private: bool = False


@router.get("/host/events/{eid}/sales-settings", response_model=SalesSettingsOut)
async def get_sales_settings(eid: str, user: HostDep):
    ev = await _own_event(eid, user)
    return SalesSettingsOut(kickback_pct=ev.get("kickback_pct") or 0, private=bool(ev.get("password_hash")))


@router.put("/host/events/{eid}/sales-settings", response_model=SalesSettingsOut)
async def put_sales_settings(eid: str, body: SalesSettingsIn, user: HostDep):
    ev = await _own_event(eid, user)
    upd: dict = {}
    if body.kickback_pct is not None:
        upd["kickback_pct"] = round(body.kickback_pct, 1) or None
    if body.password is not None:
        pw = body.password.strip()
        if pw and len(pw) < 4:
            raise HTTPException(400, "Use at least 4 characters for the password")
        upd["password_hash"] = password_hash(eid, pw) if pw else None
    if upd:
        await db.events.update_one({"id": eid}, {"$set": upd})
    ev = {**ev, **upd}
    return SalesSettingsOut(kickback_pct=ev.get("kickback_pct") or 0, private=bool(ev.get("password_hash")))


# =====================================================================
# Kickback for guests
# =====================================================================

class KickbackOut(BaseModel):
    active: bool
    pct: float = 0
    code: Optional[str] = None  # put in the link as ?code=
    can_share: bool = False  # needs a ticket for this event
    tickets_sold: int = 0
    earned: float = 0


@router.get("/events/{eid}/kickback", response_model=KickbackOut)
async def my_kickback(eid: str, user: UserDep):
    ev = await _event(eid)
    pct = ev.get("kickback_pct") or 0
    if not pct:
        return KickbackOut(active=False)
    has = await db.tickets.find_one({"event_id": eid, "user_id": user["id"], "status": {"$nin": list(DONE)}}, {"_id": 1})
    sold, earned = 0, 0.0
    async for t in db.tickets.find({"event_id": eid, "kickback_user_id": user["id"], "status": {"$nin": list(DONE)}},
                                   {"_id": 0, "quantity": 1, "kickback_earning": 1}):
        sold += t.get("quantity", 1)
        earned += t.get("kickback_earning", 0)
    return KickbackOut(active=True, pct=pct, code=user["referral_code"], can_share=bool(has), tickets_sold=sold, earned=round(earned, 2))


# =====================================================================
# Tracking links
# =====================================================================

class LinkIn(BaseModel):
    label: str = Field(min_length=1, max_length=40)


class LinkOut(BaseModel):
    id: str
    code: str
    label: str
    clicks: int = 0
    orders: int = 0
    tickets: int = 0
    revenue: float = 0
    created_at: datetime


@router.get("/host/events/{eid}/links", response_model=List[LinkOut])
async def list_links(eid: str, user: HostDep):
    await _own_event(eid, user)
    return [LinkOut(**x) async for x in db.track_links.find({"event_id": eid}, {"_id": 0}).sort("created_at", 1)]


@router.post("/host/events/{eid}/links", response_model=LinkOut, status_code=201)
async def create_link(eid: str, body: LinkIn, user: HostDep):
    await _own_event(eid, user)
    if await db.track_links.count_documents({"event_id": eid}) >= 30:
        raise HTTPException(400, "Up to 30 links per event")
    doc = {"id": str(uuid.uuid4()), "event_id": eid, "code": secrets.token_urlsafe(5).lower().replace("_", "x").replace("-", "y"),
           "label": body.label.strip(), "clicks": 0, "orders": 0, "tickets": 0, "revenue": 0.0, "created_by": user["id"], "created_at": _now()}
    await db.track_links.insert_one(doc)
    return LinkOut(**doc)


@router.delete("/host/events/{eid}/links/{lid}", status_code=204)
async def delete_link(eid: str, lid: str, user: HostDep):
    await _own_event(eid, user)
    await db.track_links.delete_one({"id": lid, "event_id": eid})


@router.post("/links/{code}/click", status_code=204)
async def link_click(code: str):
    await db.track_links.update_one({"code": code.strip().lower()[:20]}, {"$inc": {"clicks": 1}})


# =====================================================================
# Comp list (free guests the host adds)
# =====================================================================

class CompIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    email: Optional[str] = Field(default=None, max_length=120)
    quantity: int = Field(default=1, ge=1, le=10)
    note: Optional[str] = Field(default=None, max_length=120)


class CompOut(BaseModel):
    id: str
    name: str
    email: Optional[str] = None
    quantity: int
    note: Optional[str] = None
    ticket_id: Optional[str] = None  # set when the guest has a Nocturne account (their QR works at the door)
    checked_in: bool = False
    created_at: datetime


@router.get("/host/events/{eid}/comps", response_model=List[CompOut])
async def list_comps(eid: str, user: HostDep):
    await _own_event(eid, user)
    return [CompOut(**c) async for c in db.event_comps.find({"event_id": eid}, {"_id": 0}).sort("created_at", 1)]


@router.post("/host/events/{eid}/comps", response_model=CompOut, status_code=201)
async def add_comp(eid: str, body: CompIn, user: HostDep):
    ev = await _own_event(eid, user)
    email = (body.email or "").strip().lower() or None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(400, "That email doesn't look right")
    ticket_id = None
    guest = await db.users.find_one({"email": email}, {"_id": 0}) if email else None
    if guest and not await db.tickets.find_one({"event_id": eid, "user_id": guest["id"], "status": {"$nin": list(DONE)}}, {"_id": 1}):
        t = await issue_ticket({**ev, "price": 0.0}, guest, body.quantity, None, override=True, credit_used=0.0)
        await db.tickets.update_one({"id": t.id}, {"$set": {"comp": True, "tier_name": "Comp"}})
        ticket_id = t.id
        notify([guest["id"]], "You're on the list 🎟", f"{ev['title']} · {body.quantity} free spot{'s' if body.quantity > 1 else ''}",
               f"/ticket/{t.id}", key=f"comp-{t.id}", kind="bookings")
    doc = {"id": str(uuid.uuid4()), "event_id": eid, "name": body.name.strip(), "email": email, "quantity": body.quantity,
           "note": (body.note or "").strip() or None, "ticket_id": ticket_id, "checked_in": False, "created_by": user["id"], "created_at": _now()}
    await db.event_comps.insert_one(doc)
    if email and not guest:
        from routes.notify import _wrap, background  # noqa: E402
        from services.emailer import send_email  # noqa: E402

        when = _aware(ev["date"]).strftime("%a %b %d · %I:%M %p UTC")
        background(send_email(to=email, subject=f"You're on the list: {ev['title']}", html=_wrap(
            f"You're on the list for {ev['title']}",
            f"<p>{ev['venue_name']} added you as a guest ({body.quantity} spot{'s' if body.quantity > 1 else ''}).</p>"
            f"<p><b>{when}</b></p><p>Give your name at the door. Get the Nocturne app to see the event and future parties.</p>")))
    return CompOut(**doc)


@router.put("/host/events/{eid}/comps/{cid}/checkin", response_model=CompOut)
async def checkin_comp(eid: str, cid: str, user: HostDep):
    await _own_event(eid, user)
    c = await db.event_comps.find_one({"id": cid, "event_id": eid}, {"_id": 0})
    if not c:
        raise HTTPException(404, "Guest not found")
    await db.event_comps.update_one({"id": cid}, {"$set": {"checked_in": not c["checked_in"], "checked_in_at": _now()}})
    c["checked_in"] = not c["checked_in"]
    return CompOut(**c)


@router.delete("/host/events/{eid}/comps/{cid}", status_code=204)
async def remove_comp(eid: str, cid: str, user: HostDep):
    await _own_event(eid, user)
    c = await db.event_comps.find_one({"id": cid, "event_id": eid}, {"_id": 0})
    if not c:
        raise HTTPException(404, "Guest not found")
    if c.get("ticket_id"):
        t = await db.tickets.find_one_and_update({"id": c["ticket_id"], "status": {"$nin": list(DONE)}},
                                                 {"$set": {"status": "cancelled", "cancelled_at": _now()}})
        if t:
            await db.events.update_one({"id": eid}, {"$inc": {"tickets_sold": -int(t.get("quantity", 1))}})
    await db.event_comps.delete_one({"id": cid})


# =====================================================================
# Attendee export (CSV)
# =====================================================================

@router.get("/host/events/{eid}/attendees.csv", response_class=PlainTextResponse)
async def export_attendees(eid: str, user: HostDep):
    ev = await _own_event(eid, user)
    tickets = [t async for t in db.tickets.find({"event_id": eid}, {"_id": 0}).sort("created_at", 1)]
    uids = list({t["user_id"] for t in tickets} | {t.get("kickback_user_id") for t in tickets if t.get("kickback_user_id")})
    users = {u["id"]: u async for u in db.users.find({"id": {"$in": uids}}, {"_id": 0, "id": 1, "full_name": 1, "email": 1, "phone": 1})}
    optin = {c["user_id"]: c async for c in db.host_contacts.find({"venue_id": ev.get("venue_id"), "user_id": {"$in": uids}}, {"_id": 0})}
    links = {x["code"]: x["label"] async for x in db.track_links.find({"event_id": eid}, {"_id": 0, "code": 1, "label": 1})}
    promoters = {u["id"]: u["full_name"] async for u in db.users.find(
        {"id": {"$in": list({t.get("promoter_id") for t in tickets if t.get("promoter_id")})}}, {"_id": 0, "id": 1, "full_name": 1})}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Name", "Email", "Phone", "Tickets", "Ticket type", "Paid", "Discount code", "Source link", "Referred by",
                "Checked in", "Status", "Email/SMS opt-in", "Bought at"])
    for t in tickets:
        u = users.get(t["user_id"], {})
        ref = promoters.get(t.get("promoter_id")) or users.get(t.get("kickback_user_id"), {}).get("full_name", "")
        o = optin.get(t["user_id"])
        w.writerow([u.get("full_name", ""), u.get("email", ""), u.get("phone") or "", t.get("quantity", 1),
                    t.get("tier_name") or ("Comp" if t.get("comp") else "General"), f"{(t.get('total_paid') or 0) + (t.get('credit_used') or 0):.2f}",
                    t.get("promo_code") or "", links.get(t.get("link_code"), ""), ref, "yes" if t.get("checked_in") else "no",
                    t.get("status") or "active", "yes" if o else "no", _aware(t["created_at"]).strftime("%Y-%m-%d %H:%M")])
    async for c in db.event_comps.find({"event_id": eid, "ticket_id": None}, {"_id": 0}):
        w.writerow([c["name"], c.get("email") or "", "", c["quantity"], "Comp", "0.00", "", "", "", "yes" if c.get("checked_in") else "no",
                    "active", "no", _aware(c["created_at"]).strftime("%Y-%m-%d %H:%M")])
    return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{re.sub(r"[^A-Za-z0-9]+", "-", ev["title"])[:40]}-guests.csv"'})


# =====================================================================
# Blasts to past attendees
# =====================================================================

class BlastIn(BaseModel):
    venue_id: str
    title: str = Field(min_length=1, max_length=60)
    message: str = Field(min_length=1, max_length=300)
    event_id: Optional[str] = None  # the upcoming event the message links to
    only_event_id: Optional[str] = None  # send only to guests of this one event


class AudienceOut(BaseModel):
    people: int  # get the push
    email_opt_in: int  # also get the email
    sms_opt_in: int  # texts (coming soon)
    last_sent_at: Optional[datetime] = None
    next_allowed_at: Optional[datetime] = None


async def _own_venue(vid: str, user: dict) -> dict:
    v = await db.venues.find_one({"id": vid}, {"_id": 0})
    if not v:
        raise HTTPException(404, "Venue not found")
    if user["role"] != "admin" and v.get("owner_id") != user["id"]:
        raise HTTPException(403, "Not your venue")
    return v


async def _audience(vid: str, only_event_id: Optional[str]) -> tuple[list, list, int]:
    if only_event_id:
        eids = [only_event_id]
    else:
        eids = [e["id"] async for e in db.events.find({"venue_id": vid, "date": {"$lt": _now()}}, {"_id": 0, "id": 1})]
    people = list({t["user_id"] async for t in db.tickets.find({"event_id": {"$in": eids}, "status": {"$nin": list(DONE)}}, {"_id": 0, "user_id": 1})})
    contacts = [c async for c in db.host_contacts.find({"venue_id": vid}, {"_id": 0})]
    emails = [c["user_id"] for c in contacts if c.get("email_ok")]
    return people, emails, sum(1 for c in contacts if c.get("sms_ok"))


@router.get("/host/blasts/audience", response_model=AudienceOut)
async def blast_audience(venue_id: str, user: HostDep, only_event_id: Optional[str] = None):
    await _own_venue(venue_id, user)
    people, emails, sms = await _audience(venue_id, only_event_id)
    last = await db.blasts.find_one({"venue_id": venue_id}, {"_id": 0, "created_at": 1}, sort=[("created_at", -1)])
    at = _aware(last["created_at"]) if last else None
    return AudienceOut(people=len(people), email_opt_in=len(emails), sms_opt_in=sms, last_sent_at=at,
                       next_allowed_at=at + BLAST_GAP if at and at + BLAST_GAP > _now() else None)


@router.post("/host/blasts", response_model=AudienceOut, status_code=201)
async def send_blast(body: BlastIn, user: HostDep):
    v = await _own_venue(body.venue_id, user)
    last = await db.blasts.find_one({"venue_id": v["id"]}, {"_id": 0, "created_at": 1}, sort=[("created_at", -1)])
    if last and _aware(last["created_at"]) + BLAST_GAP > _now():
        raise HTTPException(429, "One blast every 12 hours, so guests don't tune out")
    if body.only_event_id:
        ev = await _event(body.only_event_id)
        if ev.get("venue_id") != v["id"]:
            raise HTTPException(400, "That event isn't at this venue")
    people, emails, sms = await _audience(v["id"], body.only_event_id)
    if not people and not emails:
        raise HTTPException(400, "No past guests yet — blasts reach people who came to your events")
    url = f"/event/{body.event_id}" if body.event_id else f"/venue/{v['id']}"
    bid = str(uuid.uuid4())
    for i in range(0, len(people), 100):  # push goes out 100 at a time
        notify(people[i:i + 100], f"{v['name']}: {body.title}", body.message, url, key=f"blast-{bid}-{i}", kind="updates", email=False)
    if emails:
        from routes.notify import _wrap, background  # noqa: E402
        from services.emailer import send_email  # noqa: E402
        from html import escape  # noqa: E402

        async for u in db.users.find({"id": {"$in": emails}, "email": {"$ne": None}}, {"_id": 0, "email": 1}):
            background(send_email(to=u["email"], subject=f"{v['name']}: {body.title}", html=_wrap(
                escape(body.title), f"<p>{escape(body.message)}</p><p style='font-size:12px;color:#888'>You get this because you asked "
                f"{escape(v['name'])} for updates when you booked. Turn it off in the app: Profile → Email settings.</p>")))
    await db.blasts.insert_one({"id": bid, "venue_id": v["id"], "sent_by": user["id"], "title": body.title, "message": body.message,
                                "event_id": body.event_id, "only_event_id": body.only_event_id, "push_to": len(people),
                                "email_to": len(emails), "created_at": _now()})
    return AudienceOut(people=len(people), email_opt_in=len(emails), sms_opt_in=sms, last_sent_at=_now(), next_allowed_at=_now() + BLAST_GAP)


# =====================================================================
# Event chat (ticket holders + host)
# =====================================================================

class ChatIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)


class ChatMsg(BaseModel):
    id: str
    user_id: str
    name: str
    host: bool = False
    text: str
    created_at: datetime


class ChatOut(BaseModel):
    can_post: bool
    is_host: bool
    messages: List[ChatMsg]


async def _chat_access(ev: dict, user: dict) -> tuple[bool, bool]:
    """(can read and post, is host)."""
    host = await _is_host(ev, user)
    if host:
        return True, True
    has = await db.tickets.find_one({"event_id": ev["id"], "user_id": user["id"], "status": {"$nin": list(DONE)}}, {"_id": 1})
    return bool(has), False


@router.get("/events/{eid}/chat", response_model=ChatOut)
async def read_chat(eid: str, user: UserDep, after: Optional[datetime] = None):
    ev = await _event(eid)
    ok, host = await _chat_access(ev, user)
    if not ok:
        return ChatOut(can_post=False, is_host=False, messages=[])
    filt: dict = {"event_id": eid, "deleted": {"$ne": True}}
    if after:
        filt["created_at"] = {"$gt": _aware(after)}
    msgs = [m async for m in db.event_chat.find(filt, {"_id": 0}).sort("created_at", -1).limit(200)]
    return ChatOut(can_post=True, is_host=host, messages=[ChatMsg(**m) for m in reversed(msgs)])


@router.post("/events/{eid}/chat", response_model=ChatMsg, status_code=201)
async def post_chat(eid: str, body: ChatIn, user: UserDep):
    ev = await _event(eid)
    ok, host = await _chat_access(ev, user)
    if not ok:
        raise HTTPException(403, "The chat is for guests with a ticket")
    if _aware(ev.get("ends_at") or ev["date"]) + timedelta(days=2) < _now():
        raise HTTPException(400, "This chat closed after the event")
    if await db.event_chat.count_documents({"event_id": eid, "user_id": user["id"], "created_at": {"$gte": _now() - timedelta(minutes=1)}}) >= 8:
        raise HTTPException(429, "Slow down a little")
    doc = {"id": str(uuid.uuid4()), "event_id": eid, "user_id": user["id"],
           "name": user["full_name"] if host else (user.get("full_name") or "Guest").split(" ")[0],
           "host": host, "text": body.text.strip(), "created_at": _now()}
    await db.event_chat.insert_one(doc)
    return ChatMsg(**doc)


@router.delete("/events/{eid}/chat/{mid}", status_code=204)
async def delete_chat(eid: str, mid: str, user: UserDep):
    ev = await _event(eid)
    m = await db.event_chat.find_one({"id": mid, "event_id": eid}, {"_id": 0})
    if not m:
        raise HTTPException(404, "Message not found")
    if m["user_id"] != user["id"] and not await _is_host(ev, user):
        raise HTTPException(403, "You can only remove your own messages")
    await db.event_chat.update_one({"id": mid}, {"$set": {"deleted": True}})


async def ensure_sales_indexes():
    await db.promo_codes.create_index([("owner_id", 1), ("code", 1)], name="owner_code")
    await db.track_links.create_index("code", unique=True, name="link_code")
    await db.event_chat.create_index([("event_id", 1), ("created_at", -1)], name="chat_time")
    await db.host_contacts.create_index([("venue_id", 1), ("user_id", 1)], unique=True, name="venue_contact")
    await db.event_comps.create_index("event_id", name="comp_event")
