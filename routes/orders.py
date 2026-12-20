"""Cancel an order (ticket, table, reservation) by the venue's own cancellation rule.

Each venue sets `cancel_hours` (how long before the night a member may still cancel for money back; 0 = right up to
the start, None = no refunds) and `cancel_refund_to` ("card" or "credit"). Default: 24 hours, back to the card.
After the deadline a member can still cancel to free the spot, without money back.

Two ways in: the signed-in app (GET/POST /api/orders/{kind}/{id}/cancel) and the "Cancel order" button in the
confirmation email, which opens a signed page (/api/orders/cancel?t=...) so no sign-in is needed from the inbox.
"""
import hashlib
import hmac
import logging
import uuid
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Annotated, Literal, Optional

import stripe
from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from server import JWT_SECRET, PUBLIC_API_URL, current_user, db

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]
log = logging.getLogger("orders")
Kind = Literal["ticket", "table", "reservation"]
COLLECTION = {"ticket": "tickets", "table": "table_bookings", "reservation": "reservations"}
DEFAULT_CANCEL_HOURS = 24
DONE = ("cancelled", "refunded")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ---------- signed email links ----------

def cancel_token(kind: str, rid: str) -> str:
    sig = hmac.new(JWT_SECRET.encode(), f"cancel:{kind}:{rid}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"{kind}.{rid}.{sig}"


def _read_token(t: str) -> tuple[str, str]:
    try:
        kind, rid, sig = t.split(".")
    except ValueError:
        raise HTTPException(400, "Invalid link")
    if kind not in COLLECTION or not hmac.compare_digest(cancel_token(kind, rid).split(".")[2], sig):
        raise HTTPException(400, "Invalid link")
    return kind, rid


def cancel_url(kind: str, rid: str) -> Optional[str]:
    return f"{PUBLIC_API_URL}/api/orders/cancel?t={cancel_token(kind, rid)}" if PUBLIC_API_URL else None


# ---------- the rule ----------

class CancelQuote(BaseModel):
    kind: str
    id: str
    title: str
    when: datetime
    can_cancel: bool
    reason: Optional[str] = None
    refund_amount: float = 0.0  # back to the card
    credit_back: float = 0.0  # back as Nocturne credit
    deadline: Optional[datetime] = None
    policy: str


async def _load(kind: str, rid: str) -> tuple[dict, dict, Optional[dict]]:
    rec = await db[COLLECTION[kind]].find_one({"id": rid}, {"_id": 0})
    if not rec:
        raise HTTPException(404, "Order not found")
    if kind == "reservation":
        venue = await db.venues.find_one({"id": rec.get("venue_id")}, {"_id": 0})
    else:
        ev = await db.events.find_one({"id": rec.get("event_id")}, {"_id": 0, "venue_id": 1})
        venue = await db.venues.find_one({"id": (ev or {}).get("venue_id")}, {"_id": 0}) if ev else None
    tx = await db.payment_transactions.find_one({"result_id": rid, "kind": kind}, {"_id": 0})
    return rec, venue or {}, tx


def _when(kind: str, rec: dict) -> datetime:
    return _aware(rec["date"] if kind == "reservation" else rec["event_date"])


def _title(kind: str, rec: dict) -> str:
    if kind == "ticket":
        return f"{rec.get('quantity', 1)} × ticket · {rec.get('event_title', '')}"
    if kind == "table":
        return f"Table {rec.get('table_id', '')} · {rec.get('event_title', '')}"
    return f"{str(rec.get('service_type', 'Reservation')).capitalize()} · {rec.get('venue_name', '')}"


def policy_text(venue: dict) -> str:
    hours = venue.get("cancel_hours", DEFAULT_CANCEL_HOURS)
    to = "Nocturne credit" if venue.get("cancel_refund_to") == "credit" else "your card"
    if hours is None:
        return "This venue doesn't give refunds. You can still cancel to free your spot."
    if hours == 0:
        return f"Full refund to {to} if you cancel before the start time."
    return f"Full refund to {to} if you cancel at least {hours} hours before. After that you can cancel without a refund."


def quote(kind: str, rec: dict, venue: dict, tx: Optional[dict]) -> CancelQuote:
    when = _when(kind, rec)
    base = dict(kind=kind, id=rec["id"], title=_title(kind, rec), when=when, policy=policy_text(venue))
    if rec.get("status") in DONE:
        return CancelQuote(**base, can_cancel=False, reason="This order is already cancelled.")
    if kind == "ticket" and rec.get("checked_in"):
        return CancelQuote(**base, can_cancel=False, reason="This ticket was already used at the door.")
    if when <= _now():
        return CancelQuote(**base, can_cancel=False, reason="The night has already started.")
    hours = venue.get("cancel_hours", DEFAULT_CANCEL_HOURS)
    deadline = None if hours is None else when - timedelta(hours=hours)
    refundable = deadline is not None and _now() < deadline
    card = round(float((tx or {}).get("amount") or 0), 2) if refundable else 0.0
    credit = round(float(rec.get("credit_used") or (tx or {}).get("credit_used") or 0), 2) if refundable else 0.0
    if refundable and venue.get("cancel_refund_to") == "credit":
        credit, card = round(credit + card, 2), 0.0
    return CancelQuote(**base, can_cancel=True, refund_amount=card, credit_back=credit, deadline=deadline)


async def _stripe_refund(tx: dict, amount: float) -> bool:
    from services.stripe_core import OWN_KEY, call, g, retrieve_session  # noqa: E402

    if not OWN_KEY or not tx.get("session_id") or str(tx["session_id"]).startswith("credit"):
        return False
    try:
        session = await retrieve_session(tx["session_id"])
        pi = g(session, "payment_intent")
        if not pi:
            return False
        await call(stripe.Refund.create, payment_intent=pi if isinstance(pi, str) else g(pi, "id"),
                   amount=round(amount * 100), metadata={"order": tx.get("result_id", ""), "reason": "member_cancelled"})
        return True
    except Exception:
        log.exception("Stripe refund failed for %s", tx.get("session_id"))
        return False


async def do_cancel(kind: str, rid: str, by_user_id: str) -> CancelQuote:
    rec, venue, tx = await _load(kind, rid)
    if rec["user_id"] != by_user_id:
        raise HTTPException(403, "This isn't your order")
    q = quote(kind, rec, venue, tx)
    if not q.can_cancel:
        raise HTTPException(400, q.reason or "This order can't be cancelled")
    # claim it first so a double tap can't refund twice
    claimed = await db[COLLECTION[kind]].update_one({"id": rid, "status": {"$nin": list(DONE)}},
                                                    {"$set": {"status": "cancelled", "cancelled_at": _now()}})
    if not claimed.modified_count:
        raise HTTPException(400, "This order is already cancelled")
    refunded_money = q.refund_amount + q.credit_back > 0
    if kind == "ticket":
        await db.events.update_one({"id": rec["event_id"]}, {"$inc": {"tickets_sold": -int(rec.get("quantity", 1))}})
        if refunded_money and rec.get("promoter_id") and rec.get("promoter_earning"):
            await db.users.update_one({"id": rec["promoter_id"]}, {"$inc": {"wallet_balance": -rec["promoter_earning"]}})
        from routes.sales import release_tier, reverse_kickback  # noqa: E402

        await release_tier(rec)
        if refunded_money:
            await reverse_kickback(rec)
    # the venue is no longer owed its share of a refunded order
    if refunded_money:
        owed = await db.venue_payables.find_one({"record_id": rid, "status": "owed", "amount": {"$gt": 0}}, {"_id": 0})
        if owed:
            await db.venue_payables.insert_one({**owed, "id": str(uuid.uuid4()), "amount": -owed["amount"],
                                                "source": f"{owed['source']}_cancelled", "created_at": _now()})
    if q.credit_back > 0:
        await db.users.update_one({"id": rec["user_id"]}, {"$inc": {"credit_balance": q.credit_back}})
    card_note = ""
    if q.refund_amount > 0 and tx:
        if await _stripe_refund(tx, q.refund_amount):
            await db[COLLECTION[kind]].update_one({"id": rid}, {"$set": {"status": "refunded", "refunded": q.refund_amount}})
        else:  # admin finishes it by hand (Payments dashboard)
            await db.payment_transactions.update_one({"id": tx["id"]}, {"$set": {"needs_refund": True}})
            card_note = " (being processed by our team)"
    await _after_cancel(kind, rec, venue, q, card_note)
    return q


async def _after_cancel(kind: str, rec: dict, venue: dict, q: CancelQuote, card_note: str) -> None:
    from routes.notify import _wrap, background  # noqa: E402
    from routes.push import notify as push  # noqa: E402
    from services.emailer import send_email  # noqa: E402

    hosts = [venue.get("owner_id")]
    if kind != "reservation":
        ev = await db.events.find_one({"id": rec.get("event_id")}, {"_id": 0, "created_by": 1})
        hosts.append((ev or {}).get("created_by"))
    push([h for h in hosts if h], "Booking cancelled", f"{q.title} was cancelled by the guest", "/host", key=f"cxl-{rec['id']}")
    user = await db.users.find_one({"id": rec["user_id"]}, {"_id": 0, "email": 1, "full_name": 1})
    if not user or not user.get("email"):
        return
    money = []
    if q.refund_amount > 0:
        money.append(f"${q.refund_amount:,.2f} back to your card{card_note}. Banks usually show it within 5–10 days.")
    if q.credit_back > 0:
        money.append(f"${q.credit_back:,.2f} back as Nocturne credit, ready for your next booking.")
    money_html = "".join(f"<p>{escape(m)}</p>" for m in money) or "<p>No refund applies under the venue's cancellation rule.</p>"
    body = (f"<p>Hi {escape(user['full_name'].split(' ')[0])}, your order is cancelled.</p>"
            f"<p><strong>{escape(q.title)}</strong></p>{money_html}")
    background(send_email(to=user["email"], subject=f"Cancelled: {q.title}", html=_wrap("Order cancelled", body)))


# ---------- in the app ----------

@router.get("/orders/{kind}/{rid}/cancel", response_model=CancelQuote)
async def cancel_quote(kind: Kind, rid: str, user: UserDep):
    rec, venue, tx = await _load(kind, rid)
    if rec["user_id"] != user["id"]:
        raise HTTPException(403, "This isn't your order")
    return quote(kind, rec, venue, tx)


@router.post("/orders/{kind}/{rid}/cancel", response_model=CancelQuote)
async def cancel_order(kind: Kind, rid: str, user: UserDep):
    return await do_cancel(kind, rid, user["id"])


# ---------- from the email (signed link, no sign-in) ----------

def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)} · Nocturne</title></head>"
        "<body style='margin:0;background:#09090B;color:#F4F4F5;font-family:-apple-system,Segoe UI,Arial,sans-serif'>"
        "<div style='max-width:460px;margin:0 auto;padding:40px 24px'>"
        "<div style='color:#E5A93C;font-weight:800;letter-spacing:2px;font-size:13px'>NOCTURNE</div>"
        f"<h1 style='font-size:26px;margin:12px 0 20px'>{escape(title)}</h1>{body}</div></body></html>")


@router.get("/orders/cancel", response_class=HTMLResponse, include_in_schema=False)
async def cancel_page(t: str):
    kind, rid = _read_token(t)
    rec, venue, tx = await _load(kind, rid)
    q = quote(kind, rec, venue, tx)
    when = q.when.strftime("%a %b %d, %Y · %I:%M %p UTC")
    info = (f"<p style='font-size:17px;margin:0 0 4px'><strong>{escape(q.title)}</strong></p>"
            f"<p style='color:#A1A1AA;margin:0 0 18px'>{escape(when)}</p>"
            f"<p style='color:#A1A1AA;font-size:14px'>{escape(q.policy)}</p>")
    if not q.can_cancel:
        return _page("Can't cancel this order", info + f"<p>{escape(q.reason or '')}</p>")
    back = []
    if q.refund_amount:
        back.append(f"${q.refund_amount:,.2f} to your card")
    if q.credit_back:
        back.append(f"${q.credit_back:,.2f} as Nocturne credit")
    outcome = ("You'll get back " + " and ".join(back) + ".") if back else "No refund applies any more, but your spot will be freed."
    form = (f"<p style='font-size:16px'>{escape(outcome)}</p>"
            f"<form method='post' action='/api/orders/cancel'><input type='hidden' name='t' value='{escape(t)}'>"
            "<button style='width:100%;padding:16px;border:0;border-radius:28px;background:#E5A93C;color:#111;font-size:16px;"
            "font-weight:800;margin-top:12px;cursor:pointer'>Confirm cancellation</button></form>"
            "<p style='color:#71717A;font-size:13px;margin-top:16px'>Changed your mind? Just close this page — nothing is cancelled until you confirm.</p>")
    return _page("Cancel this order?", info + form)


@router.post("/orders/cancel", response_class=HTMLResponse, include_in_schema=False)
async def cancel_page_confirm(t: str = Form(...)):
    kind, rid = _read_token(t)
    rec = await db[COLLECTION[kind]].find_one({"id": rid}, {"_id": 0, "user_id": 1})
    if not rec:
        raise HTTPException(404, "Order not found")
    try:
        q = await do_cancel(kind, rid, rec["user_id"])
    except HTTPException as e:
        return _page("Can't cancel this order", f"<p>{escape(str(e.detail))}</p>")
    back = []
    if q.refund_amount:
        back.append(f"${q.refund_amount:,.2f} is on its way back to your card (5–10 days).")
    if q.credit_back:
        back.append(f"${q.credit_back:,.2f} is back in your Nocturne credit.")
    return _page("Order cancelled", f"<p><strong>{escape(q.title)}</strong></p>"
                 + "".join(f"<p>{escape(b)}</p>" for b in back) + "<p>We've emailed you a confirmation.</p>")
