"""Sections, profiles, venue business info, ladies' free guest list + promoter commissions, RSVP/invites, security quotes."""
import uuid
from datetime import datetime, timezone
from html import escape
from typing import Annotated, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pymongo.errors import DuplicateKeyError
from pydantic import BaseModel, EmailStr, Field, HttpUrl

from routes.features import HostDep, _own_event
from routes.push import notify
from server import current_user, db, require_roles

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]

SECTIONS = ["Afterhours", "Afterparties", "Bars & Lounges", "Ladies Free Guest List", "Special Events", "Private Security"]
LADIES_TAG = "Ladies Free Guest List"
VENUE_TYPES = ["Nightclub", "Club", "Lounge", "Bar", "Sports Bar", "Rooftop", "Restaurant", "Hotel"]
DEFAULT_LADIES_FEE = 10.0  # venue pays the promoter per lady checked in
TABLE_COMMISSION = 0.10  # promoter share of table/bottle minimum spend


@router.get("/sections")
async def sections():
    return SECTIONS


# ---------- Member profiles ----------

class ProfileIn(BaseModel):
    bio: Optional[str] = Field(default=None, max_length=500)
    photo_url: Optional[HttpUrl] = None
    gallery: Optional[List[HttpUrl]] = Field(default=None, max_length=6)
    instagram: Optional[str] = Field(default=None, max_length=40)
    phone: Optional[str] = Field(default=None, max_length=30)
    city: Optional[str] = Field(default=None, max_length=60)
    ladies: Optional[bool] = None  # self-declared; door staff check ID
    nearby_cities: Optional[List[str]] = Field(default=None, max_length=20)  # birthday perks from neighbouring areas (5 kept after dedupe)
    birthday: Optional[str] = Field(default=None, pattern=r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$|^$")  # "MM-DD"; "" clears


class PublicProfile(BaseModel):
    id: str
    full_name: str
    role: str
    level: str
    bio: Optional[str] = None
    photo_url: Optional[str] = None
    gallery: List[str] = []
    instagram: Optional[str] = None
    city: Optional[str] = None
    ladies: bool = False
    badges: List[dict] = []  # promoters: monthly top-3 finishes
    birthday: Optional[str] = None  # only returned to the member themself
    nearby_cities: Optional[List[str]] = None  # only returned to the member themself


def _profile(u: dict) -> PublicProfile:
    from server import user_level  # noqa: E402

    return PublicProfile(id=u["id"], full_name=u.get("full_name") or "Member", role=u["role"], level=user_level(u),
                         bio=u.get("bio"), photo_url=u.get("photo_url"), gallery=u.get("gallery") or [],
                         instagram=u.get("instagram"), city=u.get("city"), ladies=bool(u.get("ladies")))


async def _with_badges(u: dict) -> PublicProfile:
    p = _profile(u)
    if u["role"] == "promoter":
        from routes.growth import promoter_badges  # noqa: E402

        p.badges = await promoter_badges(u["id"])
    return p


@router.get("/me/profile", response_model=PublicProfile)
async def my_profile(user: UserDep):
    p = await _with_badges(user)
    p.birthday = user.get("birthday")
    p.nearby_cities = user.get("nearby_cities") or []
    return p


@router.put("/me/profile", response_model=PublicProfile)
async def update_profile(body: ProfileIn, user: UserDep):
    upd = {k: (str(v) if k == "photo_url" else [str(x) for x in v] if k == "gallery" else v)
           for k, v in body.model_dump(exclude_none=True).items()}
    if "nearby_cities" in upd:
        seen, cities = set(), []
        for c in (c.strip()[:60] for c in upd["nearby_cities"]):
            if c and c.lower() not in seen:
                seen.add(c.lower())
                cities.append(c)
        if len(cities) > 5:
            raise HTTPException(400, "Pick up to 5 nearby cities")
        upd["nearby_cities"] = cities
    if upd.get("birthday"):
        try:
            datetime(2024, *(int(x) for x in upd["birthday"].split("-")))  # leap year: 02-29 allowed, 02-31 not
        except ValueError:
            raise HTTPException(422, "That birthday isn't a real date")
    if upd.get("birthday") == "":
        upd.pop("birthday")
        await db.users.update_one({"id": user["id"]}, {"$unset": {"birthday": ""}})
        user = {k: v for k, v in user.items() if k != "birthday"}
    if upd:
        await db.users.update_one({"id": user["id"]}, {"$set": upd})
    p = _profile({**user, **upd})
    p.birthday = {**user, **upd}.get("birthday") or None
    p.nearby_cities = {**user, **upd}.get("nearby_cities") or []
    return p


@router.get("/users/{uid}/profile", response_model=PublicProfile)
async def public_profile(uid: str, _: UserDep):
    u = await db.users.find_one({"id": uid}, {"_id": 0, "password_hash": 0})
    if not u:
        raise HTTPException(404, "Member not found")
    return await _with_badges(u)


# ---------- Venue business info ----------

class VenueInfoIn(BaseModel):
    zip: Optional[str] = Field(default=None, max_length=12)
    state: Optional[str] = Field(default=None, max_length=40)
    country: Optional[str] = Field(default=None, max_length=60)
    city: Optional[str] = Field(default=None, min_length=2, max_length=60)
    description: Optional[str] = Field(default=None, max_length=1500)
    category: Optional[str] = None
    image_url: Optional[HttpUrl] = None
    gallery: Optional[List[HttpUrl]] = Field(default=None, max_length=6)
    address: Optional[str] = Field(default=None, max_length=200)
    website: Optional[HttpUrl] = None
    phone: Optional[str] = Field(default=None, max_length=30)
    email: Optional[EmailStr] = None
    contact_phones: Optional[List[str]] = Field(default=None, max_length=4)
    promotions: Optional[str] = Field(default=None, max_length=500)
    happy_hours: Optional[str] = Field(default=None, max_length=200)
    birthday_perk: Optional[str] = Field(default=None, max_length=120)
    welcome_message: Optional[str] = Field(default=None, max_length=200)  # pushed to each new follower
    welcome_perk: Optional[Literal["drink", "entry", ""]] = None  # free offer sent with the welcome ("" = none)
    health_grade: Optional[Literal["A", "B", "C", ""]] = None  # restaurants: posted health inspection grade
    cuisine: Optional[str] = Field(default=None, max_length=60)
    ladies_fee: Optional[float] = Field(default=None, ge=10, le=500)
    table_commission_pct: Optional[float] = Field(default=None, ge=10, le=20)  # promoter share of tables/bottles
    cancel_hours: Optional[int] = Field(default=None, ge=-1, le=168)  # -1 = no refunds
    cancel_refund_to: Optional[Literal["card", "credit"]] = None


@router.put("/host/venues/{vid}/info")
async def update_venue_info(vid: str, body: VenueInfoIn, user: HostDep):
    v = await db.venues.find_one({"id": vid}, {"_id": 0, "owner_id": 1})
    if not v or (user["role"] != "admin" and v.get("owner_id") != user["id"]):
        raise HTTPException(403, "Not your venue")
    upd = body.model_dump(exclude_none=True)
    cur = await db.venues.find_one({"id": vid}, {"_id": 0, "category": 1})
    if "category" in upd and upd["category"] != (cur or {}).get("category") and upd["category"] not in SECTIONS + VENUE_TYPES:
        raise HTTPException(400, "Unknown category")
    for k in ("image_url", "website"):
        if k in upd:
            upd[k] = str(upd[k])
    if "gallery" in upd:
        upd["gallery"] = [str(x) for x in upd["gallery"]]
    if upd.get("health_grade") and user["role"] == "admin":
        upd["grade_verified"] = True  # an admin setting the grade has checked it
    elif upd.get("health_grade"):
        prev = await db.venues.find_one({"id": vid}, {"_id": 0, "health_grade": 1, "grade_verified": 1})
        if prev.get("health_grade") != upd["health_grade"] or prev.get("grade_verified") is False:
            # owner-posted grades wait for an admin check before the Restaurants board
            upd.update({"grade_verified": False, "grade_submitted_at": datetime.now(timezone.utc)})
    if upd.get("cancel_hours") == -1:
        upd["cancel_hours"] = None  # stored as "no refunds"
    if upd:
        await db.venues.update_one({"id": vid}, {"$set": upd})
    return await db.venues.find_one({"id": vid}, {"_id": 0})


# ---------- Ladies' free guest list & promoter commissions ----------

def ladies_free(event: dict, user: dict) -> bool:
    return bool(user.get("ladies")) and LADIES_TAG in (event.get("tags") or [])


async def _credit_promoter(promoter_id: str, venue_id: Optional[str], amount: float, kind: str, ref: str, label: str) -> None:
    """Promoter earns `amount`; it is deducted from what Nocturne owes the venue (venue pays the promoter)."""
    if not promoter_id or amount <= 0:
        return
    if await db.promoter_ledger.find_one({"ref": ref, "kind": kind}, {"_id": 1}):
        return  # never pay twice
    now = datetime.now(timezone.utc)
    await db.promoter_ledger.insert_one({"id": str(uuid.uuid4()), "promoter_id": promoter_id, "venue_id": venue_id,
                                         "kind": kind, "amount": round(amount, 2), "ref": ref, "created_at": now})
    await db.users.update_one({"id": promoter_id}, {"$inc": {"wallet_balance": round(amount, 2)}})
    if venue_id:
        await db.venue_payables.insert_one({"id": str(uuid.uuid4()), "venue_id": venue_id, "venue_name": "", "amount": -round(amount, 2),
                                            "source": f"promoter_{kind}", "record_id": ref, "status": "owed", "created_at": now})
    notify([promoter_id], "You earned 💸", f"+${amount:,.2f} · {label}", "/(tabs)/promote", key=f"earn-{kind}-{ref}", kind="sales")


async def on_checkin(ticket: dict, by: dict) -> None:
    """Background after a check-in: pay the promoter the venue's ladies fee for a free ladies' guest.
    Only a door check by the venue (owner, admin or door staff on shift) counts — never the promoter themself."""
    if not ticket.get("promoter_id") or by["id"] == ticket["promoter_id"]:
        return
    if not ticket.get("ladies_free"):  # any woman a promoter brings counts, not only the free ladies' list
        guest = await db.users.find_one({"id": ticket["user_id"]}, {"_id": 0, "ladies": 1, "membership_tier": 1})
        if not ((guest or {}).get("ladies") or (guest or {}).get("membership_tier") == "free_girl"):
            return
    ev = await db.events.find_one({"id": ticket["event_id"]}, {"_id": 0, "venue_id": 1, "title": 1})
    venue = await db.venues.find_one({"id": (ev or {}).get("venue_id")}, {"_id": 0, "ladies_fee": 1, "owner_id": 1}) if ev else None
    if by["role"] != "admin" and (venue or {}).get("owner_id") != by["id"]:
        from routes.staff import is_door_staff  # noqa: E402

        if not await is_door_staff((ev or {}).get("venue_id"), by["id"], ticket["event_id"]):
            return
    fee = (venue or {}).get("ladies_fee") or DEFAULT_LADIES_FEE
    await _credit_promoter(ticket["promoter_id"], (ev or {}).get("venue_id"), fee, "ladies", ticket["id"],
                           f"lady checked in at {(ev or {}).get('title', 'your event')}")


async def on_table_booked(booking: dict, event: dict) -> None:
    """A table/bottle booking by a guest who came through a promoter's link earns that promoter 10%."""
    t = await db.tickets.find_one({"event_id": event["id"], "user_id": booking["user_id"], "promoter_id": {"$ne": None}},
                                  {"_id": 0, "promoter_id": 1})
    if t:
        venue = await db.venues.find_one({"id": event.get("venue_id")}, {"_id": 0, "table_commission_pct": 1}) or {}
        pct = (venue.get("table_commission_pct") or TABLE_COMMISSION * 100) / 100
        await _credit_promoter(t["promoter_id"], event.get("venue_id"), booking.get("min_spend", 0) * pct, "table",
                               booking["id"], f"{pct:.0%} of table {booking.get('table_id', '')} at {event['title']}")


class Tally(BaseModel):
    ladies_checked_in: int
    ladies_earnings: float
    tickets_sold: int
    ticket_earnings: float
    tables_booked: int
    table_earnings: float
    total: float


@router.get("/promoter/tally", response_model=Tally)
async def promoter_tally(user: UserDep):
    if user["role"] not in ("promoter", "admin"):
        raise HTTPException(403, "Promoters only")
    led = {r["_id"]: r async for r in db.promoter_ledger.aggregate([
        {"$match": {"promoter_id": user["id"]}}, {"$group": {"_id": "$kind", "n": {"$sum": 1}, "amt": {"$sum": "$amount"}}}])}
    tk = await db.tickets.aggregate([{"$match": {"promoter_id": user["id"]}},
                                     {"$group": {"_id": None, "q": {"$sum": "$quantity"}, "e": {"$sum": "$promoter_earning"}}}]).to_list(1)
    t = tk[0] if tk else {"q": 0, "e": 0}
    la, tb = led.get("ladies", {"n": 0, "amt": 0}), led.get("table", {"n": 0, "amt": 0})
    return Tally(ladies_checked_in=la["n"], ladies_earnings=round(la["amt"], 2), tickets_sold=t["q"], ticket_earnings=round(t["e"] or 0, 2),
                 tables_booked=tb["n"], table_earnings=round(tb["amt"], 2), total=round(la["amt"] + tb["amt"] + (t["e"] or 0), 2))


# ---------- RSVP & invites (Partiful-style) ----------

class RsvpIn(BaseModel):
    status: Literal["going", "maybe", "no"]


@router.post("/events/{eid}/rsvp")
async def rsvp(eid: str, body: RsvpIn, user: UserDep):
    if not await db.events.find_one({"id": eid}, {"_id": 1}):
        raise HTTPException(404, "Event not found")
    await db.rsvps.update_one({"event_id": eid, "user_id": user["id"]},
                              {"$set": {"status": body.status, "name": user.get("full_name") or "Guest", "updated_at": datetime.now(timezone.utc)}},
                              upsert=True)
    return await rsvp_summary(eid, user)


@router.get("/events/{eid}/rsvps")
async def rsvp_summary(eid: str, user: UserDep):
    rows = await db.rsvps.find({"event_id": eid}, {"_id": 0}).to_list(2000)
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in ("going", "maybe", "no")}
    mine = next((r["status"] for r in rows if r["user_id"] == user["id"]), None)
    going = [{"user_id": r["user_id"], "name": r["name"]} for r in rows if r["status"] == "going"][:30]
    return {"counts": counts, "mine": mine, "going": going}


class InviteIn(BaseModel):
    emails: List[EmailStr] = Field(min_length=1, max_length=50)
    note: Optional[str] = Field(default=None, max_length=300)


@router.post("/events/{eid}/invite")
async def email_invites(eid: str, body: InviteIn, user: UserDep):
    """Any member can invite friends by email; hosts can invite their whole list (50 per send)."""
    from services.emailer import send_email  # noqa: E402

    ev = await db.events.find_one({"id": eid}, {"_id": 0})
    if not ev:
        raise HTTPException(404, "Event not found")
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sent = await db.invites.count_documents({"by": user["id"], "day": day})
    if sent + len(set(e.lower() for e in body.emails)) > 100:
        raise HTTPException(429, "Daily invite limit reached (100). Share the link instead — it's free and unlimited.")
    import asyncio  # noqa: E402
    import os  # noqa: E402

    origin = ((await db.settings.find_one({"_id": "public_origin"})) or {}).get("url", "") or os.environ.get("PUBLIC_API_URL", "")
    link = f"{origin.rstrip('/')}/api/invite/{eid}" if origin.startswith("https://") else ""
    if link and user.get("referral_code"):
        link += f"?code={user['referral_code']}"
    note = f"<p style='font-style:italic'>“{escape(body.note)}”</p>" if body.note else ""
    btn = f"<p><a href='{link}' style='display:inline-block;padding:12px 20px;background:#d4af37;color:#111;border-radius:999px;text-decoration:none;font-weight:bold'>View & RSVP</a></p>" if link else ""
    html = (f"<div style='font-family:Arial,sans-serif;padding:24px'><h2>{escape(user.get('full_name') or 'A friend')} invited you</h2>"
            f"<p><strong>{escape(ev['title'])}</strong> · {escape(ev.get('venue_name', ''))} · {ev['date']:%a %b %d, %I:%M %p}</p>{note}{btn}"
            "<p style='color:#888;font-size:12px'>Download Nocturne to RSVP and get on the list.</p></div>")
    unique = list(dict.fromkeys(str(x).lower() for x in body.emails))
    # send now (not in the background) so the guest is told the truth if email isn't going out
    results = await asyncio.gather(*(send_email(to=e, subject=f"You're invited: {ev['title']}", html=html) for e in unique),
                                   return_exceptions=True)
    ok = [e for e, r in zip(unique, results) if not isinstance(r, Exception)]
    failed = [e for e, r in zip(unique, results) if isinstance(r, Exception)]
    for e in ok:
        await db.invites.insert_one({"event_id": eid, "by": user["id"], "email": e, "day": day, "created_at": datetime.now(timezone.utc)})
    if not ok:
        raise HTTPException(502, "We couldn't send the email right now. Share the link instead (it works everywhere), and we'll fix email.")
    return {"sent": len(ok), "failed": failed}


@router.post("/admin/email-test")
async def email_test(user: Annotated[dict, Depends(require_roles("admin"))]):
    """Admin: send a test email to yourself and see the exact reason if it fails."""
    from services.emailer import EMAIL_FROM, send_email  # noqa: E402

    try:
        await send_email(to=user["email"], subject="Nocturne email test ✓",
                         html="<div style='font-family:Arial,sans-serif;padding:24px'><h2>Email works ✓</h2><p>Invites, bookings and blasts will reach guests.</p></div>")
    except RuntimeError as e:
        return {"ok": False, "to": user["email"], "from": EMAIL_FROM or "(not set)", "reason": getattr(e, "provider_reason", str(e))}
    return {"ok": True, "to": user["email"], "from": EMAIL_FROM}


@router.get("/invite/{eid}", response_class=HTMLResponse)
async def invite_page(eid: str, code: Optional[str] = None, src: Optional[str] = None):
    """Public share page (link previews in WhatsApp/iMessage). `code` = promoter/kickback code, `src` = host tracking
    link; both are carried into the app. Private events show only the title, venue and date."""
    import os  # noqa: E402
    from urllib.parse import urlencode  # noqa: E402
    from server import APP_SCHEME  # noqa: E402

    ev = await db.events.find_one({"id": eid}, {"_id": 0})
    if not ev:
        raise HTTPException(404, "Event not found")
    t, img = escape(ev["title"]), escape(ev.get("image_url", ""))
    private = bool(ev.get("password_hash"))
    going = await db.rsvps.count_documents({"event_id": eid, "status": "going"})
    code_clean = "".join(ch for ch in (code or "").upper() if ch.isalnum())[:16]
    src_clean = "".join(ch for ch in (src or "").lower() if ch.isalnum())[:20]
    if code_clean:  # promoter link stats: count opens per code + event
        try:
            await db.promoter_links.update_one({"code": code_clean, "event_id": eid},
                                               {"$inc": {"opens": 1}, "$set": {"last_open": datetime.now(timezone.utc)}}, upsert=True)
        except DuplicateKeyError:  # two first-opens raced: count this one on the row the other created
            await db.promoter_links.update_one({"code": code_clean, "event_id": eid}, {"$inc": {"opens": 1}})
    if src_clean:  # host tracking link (Instagram, flyers…)
        await db.track_links.update_one({"code": src_clean, "event_id": eid}, {"$inc": {"clicks": 1}})
    q = urlencode({k: v for k, v in (("code", code_clean), ("src", src_clean)) if v})
    app_link = f"{APP_SCHEME}://event/{escape(eid)}" + (f"?{q}" if q else "")
    web = os.environ.get("WEB_APP_URL", "https://emergentapp.netlify.app").rstrip("/")
    web_link = f"{escape(web)}/event/{escape(eid)}" + (f"?{q}" if q else "")
    details = ("<p>🔒 Private event — you'll need the password from the host.</p>" if private else
               f"<p>{going} going · from ${ev.get('price', 0):,.0f}</p><p>{escape(ev.get('description', ''))}</p>")
    btn = "display:inline-block;padding:14px 22px;border-radius:999px;font-weight:bold;text-decoration:none;margin:4px 8px 4px 0"
    return HTMLResponse(
        f"<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'><title>{t}</title>"
        f"<meta property='og:title' content='{t}'><meta property='og:image' content='{img}'>"
        f"<meta property='og:description' content='{escape(ev.get('venue_name', ''))} · {ev['date']:%a %b %d}'></head>"
        "<body style='margin:0;background:#0b0b0d;color:#eee;font-family:Arial,sans-serif'>"
        f"<img src='{img}' style='width:100%;max-height:320px;object-fit:cover'><div style='padding:20px'><h1 style='color:#d4af37'>{t}</h1>"
        f"<p>{escape(ev.get('venue_name', ''))} · {escape(ev.get('city', ''))}<br>{ev['date']:%A %B %d, %I:%M %p}</p>"
        + details
        + (f"<p>Code <strong style='color:#d4af37'>{escape(code_clean)}</strong> is applied when you open the event.</p>" if code_clean else "")
        + f"<p><a href='{app_link}' style='{btn};background:#d4af37;color:#1a0a00'>Open in the app</a>"
        f"<a href='{web_link}' style='{btn};border:1px solid #d4af37;color:#d4af37'>Get tickets on the web</a></p>"
        "</div></body></html>")


# ---------- Private security quotes ----------

class SecurityIn(BaseModel):
    provider_id: str  # a venue listed under "Private Security"
    date: datetime
    location: str = Field(min_length=3, max_length=200)
    guards: int = Field(ge=1, le=50)
    armed: bool = False
    hours: int = Field(default=4, ge=1, le=24)
    notes: Optional[str] = Field(default=None, max_length=800)


class QuoteIn(BaseModel):
    price: float = Field(gt=0, le=100000)
    message: Optional[str] = Field(default=None, max_length=800)


@router.post("/security/requests", status_code=201)
async def request_security(body: SecurityIn, user: UserDep):
    p = await db.venues.find_one({"id": body.provider_id, "category": "Private Security"}, {"_id": 0})
    if not p:
        raise HTTPException(404, "Security provider not found")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "provider_name": p["name"], "owner_id": p.get("owner_id"),
           "user_id": user["id"], "user_name": user.get("full_name"), "user_email": user["email"], "user_phone": user.get("phone"),
           "status": "requested", "quote": None, "created_at": datetime.now(timezone.utc)}
    await db.security_requests.insert_one(doc)
    doc.pop("_id", None)
    notify([p.get("owner_id")], "New security request 🛡️", f"{body.guards} {'armed' if body.armed else 'unarmed'} guard(s) · {body.location}",
           "/security", key=f"sec-{doc['id']}", kind="updates")
    return doc


@router.get("/security/requests")
async def list_security(user: UserDep):
    """Clients see their requests; providers (venue owners) see requests sent to them."""
    filt = {"$or": [{"user_id": user["id"]}, {"owner_id": user["id"]}]} if user["role"] != "admin" else {}
    return await db.security_requests.find(filt, {"_id": 0}).sort("created_at", -1).to_list(100)


@router.put("/security/requests/{rid}/quote")
async def quote_security(rid: str, body: QuoteIn, user: HostDep):
    r = await db.security_requests.find_one({"id": rid}, {"_id": 0})
    if not r or (user["role"] != "admin" and r.get("owner_id") != user["id"]):
        raise HTTPException(404, "Request not found")
    res = await db.security_requests.update_one({"id": rid, "status": {"$in": ["requested", "quoted"]}},
                                                {"$set": {"status": "quoted", "quote": body.model_dump()}})
    if not res.modified_count:
        raise HTTPException(400, "This quote was already accepted — it can't be changed")
    notify([r["user_id"]], "Your security quote is ready", f"{r['provider_name']}: ${body.price:,.2f}", "/security", key=f"secq-{rid}", kind="updates")
    return {**r, "status": "quoted", "quote": body.model_dump()}


@router.put("/security/requests/{rid}/accept")
async def accept_security(rid: str, user: UserDep):
    r = await db.security_requests.find_one({"id": rid, "user_id": user["id"], "status": "quoted"}, {"_id": 0})
    if not r:
        raise HTTPException(404, "No quote to accept")
    await db.security_requests.update_one({"id": rid}, {"$set": {"status": "accepted"}})
    notify([r.get("owner_id")], "Quote accepted ✅", f"{r['user_name']} accepted ${r['quote']['price']:,.2f} for {r['location']}", "/security",
           key=f"seca-{rid}", kind="updates")
    return {**r, "status": "accepted"}


DEPOSIT_PCT = 0.25  # client pays 25% of the accepted quote in the app
PLATFORM_CUT = 0.10  # Nocturne keeps 10% of each security payment; the rest is owed to the provider


@router.put("/security/requests/{rid}/complete")
async def complete_security(rid: str, user: HostDep):
    """Provider marks the job done; the client is asked to pay the remaining balance in the app."""
    r = await db.security_requests.find_one({"id": rid}, {"_id": 0})
    if not r or (user["role"] != "admin" and r.get("owner_id") != user["id"]):
        raise HTTPException(404, "Request not found")
    res = await db.security_requests.update_one({"id": rid, "status": "deposit_paid"},
                                                {"$set": {"status": "completed", "completed_at": datetime.now(timezone.utc)}})
    if not res.modified_count:
        raise HTTPException(400, "Only jobs with a paid deposit can be marked done")
    bal = _balance(r)
    notify([r["user_id"]], "Job complete — balance due", f"{r['provider_name']}: ${bal:,.2f} left to pay", "/security",
           key=f"secc-{rid}", kind="updates")
    return {**r, "status": "completed", "balance_due": bal}


def _balance(r: dict) -> float:
    return max(0.5, round(r["quote"]["price"] - ((r.get("deposit") or {}).get("amount") or 0), 2))


async def quote_security_deposit(rid: str, user: dict) -> dict:
    """Deposit once the quote is accepted; the balance once the provider marks the job done."""
    r = await db.security_requests.find_one({"id": rid, "user_id": user["id"]}, {"_id": 0})
    if not r:
        raise HTTPException(404, "Request not found")
    if r["status"] == "completed":
        return {"total": _balance(r), "label": f"Security balance · {r['provider_name']}", "venue_id": r["provider_id"],
                "payload": {"request_id": rid, "stage": "balance"}, "no_credit": True}
    if r["status"] in ("deposit_paid", "paid"):
        raise HTTPException(400, "Nothing to pay right now" if r["status"] == "paid" else "Deposit already paid — the balance is due once the job is done")
    if r["status"] != "accepted":
        raise HTTPException(400, "Accept the quote before paying the deposit")
    deposit = max(0.5, round(r["quote"]["price"] * DEPOSIT_PCT, 2))
    return {"total": deposit, "label": f"Security deposit · {r['provider_name']}", "venue_id": r["provider_id"],
            "payload": {"request_id": rid, "stage": "deposit"}, "no_credit": True}


async def pay_security_deposit(tx: dict, payment_session: Optional[str]) -> str:
    from server import record_venue_share  # noqa: E402

    rid = tx["payload"]["request_id"]
    balance = tx["payload"].get("stage") == "balance"
    paid = {"amount": tx["amount"], "session_id": payment_session, "paid_at": datetime.now(timezone.utc)}
    res = await db.security_requests.update_one(
        {"id": rid, "status": "completed" if balance else "accepted"},
        {"$set": {"status": "paid", "balance": paid} if balance else {"status": "deposit_paid", "deposit": paid}})
    if res.modified_count:
        r = await db.security_requests.find_one({"id": rid}, {"_id": 0})
        await record_venue_share(r["provider_id"], round(tx["amount"] * (1 - PLATFORM_CUT), 2), "security",
                                 f"{rid}:balance" if balance else rid)
        notify([r.get("owner_id")], "Balance paid 💳" if balance else "Deposit paid 💳",
               f"{r['user_name']} paid ${tx['amount']:,.2f} for {r['location']}", "/security",
               key=f"sec{'b' if balance else 'd'}-{rid}", kind="sales")
    return rid


class ReviewIn(BaseModel):
    stars: int = Field(ge=1, le=5)
    comment: Optional[str] = Field(default=None, max_length=500)


@router.post("/security/requests/{rid}/review", status_code=201)
async def review_security(rid: str, body: ReviewIn, user: UserDep):
    """Clients rate a provider once, after paying in full."""
    r = await db.security_requests.find_one({"id": rid, "user_id": user["id"]}, {"_id": 0})
    if not r:
        raise HTTPException(404, "Request not found")
    if r["status"] != "paid":
        raise HTTPException(400, "You can rate the provider once the job is paid in full")
    review = {"stars": body.stars, "comment": (body.comment or "").strip() or None, "created_at": datetime.now(timezone.utc)}
    res = await db.security_requests.update_one({"id": rid, "review": None}, {"$set": {"review": review}})  # null matches missing
    if not res.modified_count:
        raise HTTPException(400, "You already rated this job")
    await db.security_reviews.insert_one({"id": str(uuid.uuid4()), "request_id": rid, "provider_id": r["provider_id"],
                                          "user_id": user["id"], "name": (user.get("full_name") or "Client").split(" ")[0], **review})
    notify([r.get("owner_id")], f"New {body.stars}★ review", (body.comment or "")[:80] or f"{r['user_name']} rated your service",
           f"/venue/{r['provider_id']}", key=f"secr-{rid}", kind="updates")
    return {**r, "review": review}


@router.get("/venues/{vid}/reviews")
async def provider_reviews(vid: str):
    rows = await db.security_reviews.find({"provider_id": vid}, {"_id": 0, "user_id": 0, "request_id": 0}).sort("created_at", -1).to_list(50)
    agg = await db.security_reviews.aggregate([{"$match": {"provider_id": vid}},
                                               {"$group": {"_id": None, "avg": {"$avg": "$stars"}, "n": {"$sum": 1}}}]).to_list(1)
    return {"average": round(agg[0]["avg"], 1) if agg else None, "count": agg[0]["n"] if agg else 0, "reviews": rows}


# ---------- Printable event flyer (promoter QR) ----------

@router.get("/flyer/{eid}", response_class=HTMLResponse)
async def flyer(eid: str, request: Request, code: Optional[str] = None, style: str = "poster"):
    """Print-ready flyer: cover, title, venue, doors/start/end, price and a QR to the share page (with the promoter code)."""
    import base64
    import io

    import qrcode

    from routes.alerts import VENUE_TZ  # noqa: E402

    ev = await db.events.find_one({"id": eid}, {"_id": 0})
    if not ev:
        raise HTTPException(404, "Event not found")
    code_clean = "".join(ch for ch in (code or "").upper() if ch.isalnum())[:16]
    style = style if style in ("poster", "minimal", "story") else "poster"
    page = "1080px 1920px" if style == "story" else "letter"
    base = str(request.base_url).rstrip("/").replace("http://", "https://", 1)
    proto = request.headers.get("x-forwarded-proto")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        base = f"{proto or 'https'}://{host}"
    link = f"{base}/api/invite/{eid}" + (f"?code={code_clean}" if code_clean else "")
    buf = io.BytesIO()
    qrcode.make(link, box_size=10, border=2).save(buf, format="PNG")
    qr = base64.b64encode(buf.getvalue()).decode()

    def local(d):
        if not d:
            return None
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(VENUE_TZ)

    start, doors, ends = local(ev["date"]), local(ev.get("doors_at")), local(ev.get("ends_at"))
    fmt = lambda d: d.strftime("%I:%M %p").lstrip("0")  # noqa: E731
    times = " · ".join(x for x in [f"Doors {fmt(doors)}" if doors else "", f"Starts {fmt(start)}",
                                   f"Ends {fmt(ends)}" if ends else ""] if x)
    t, img = escape(ev["title"]), escape(ev.get("image_url", ""))
    price = "Free" if not ev.get("price") else f"From ${ev['price']:,.0f}"
    tags = " · ".join(escape(x) for x in (ev.get("tags") or [])[:4])
    code_line = (f"<div class='code'>Promoter code <b>{escape(code_clean)}</b></div>" if code_clean else "")
    return HTMLResponse(f"""<!doctype html><html><head><meta charset='utf-8'>
<meta name='viewport' content='{"width=1080" if style == "story" else "width=device-width,initial-scale=1"}'><title>{t} · Flyer</title>
<style>
@page {{ size: {page}; margin: 0; }}
* {{ box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
body {{ margin: 0; background: #222; font-family: Georgia, 'Times New Roman', serif; }}
.sheet {{ width: 8.5in; min-height: 11in; margin: 0 auto; background: #0b0b0d; color: #f3efe6; display: flex; flex-direction: column; }}
.cover {{ height: 5.4in; background: #111; position: relative; overflow: hidden; }}
.cover img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
.cover:after {{ content: ''; position: absolute; inset: 0; background: linear-gradient(180deg, rgba(11,11,13,0) 45%, #0b0b0d 100%); }}
.body {{ padding: 0.35in 0.6in 0.5in; flex: 1; display: flex; flex-direction: column; gap: 0.12in; }}
.brand {{ letter-spacing: 0.35em; color: #d4af37; font-size: 13px; font-family: Arial, sans-serif; }}
h1 {{ margin: 0; font-size: 46px; line-height: 1.05; color: #fff; }}
.venue {{ font-size: 20px; color: #d4af37; }}
.when {{ font-size: 22px; font-family: Arial, sans-serif; font-weight: bold; }}
.times {{ font-size: 16px; font-family: Arial, sans-serif; color: #cfc8b8; }}
.tags {{ font-size: 13px; font-family: Arial, sans-serif; color: #9a9384; letter-spacing: 0.08em; text-transform: uppercase; }}
.foot {{ margin-top: auto; display: flex; align-items: center; gap: 0.35in; border-top: 1px solid #3a3426; padding-top: 0.25in; }}
.qr {{ background: #fff; padding: 10px; border-radius: 10px; }}
.qr img {{ width: 1.9in; height: 1.9in; display: block; }}
.cta {{ font-family: Arial, sans-serif; font-size: 16px; color: #cfc8b8; }}
.cta b {{ display: block; font-size: 24px; color: #fff; margin-bottom: 6px; }}
.price {{ display: inline-block; margin-top: 10px; padding: 6px 14px; border: 1px solid #d4af37; color: #d4af37; border-radius: 999px; }}
.code {{ margin-top: 10px; color: #d4af37; }}
.print {{ position: fixed; right: 16px; bottom: 16px; padding: 14px 22px; border: 0; border-radius: 999px; background: #d4af37; color: #1a0a00;
  font: bold 16px Arial, sans-serif; cursor: pointer; }}
@media print {{ body {{ background: #0b0b0d; }} .print {{ display: none; }} }}
/* minimal: light, quiet */
body.minimal {{ background: #ddd; font-family: Helvetica, Arial, sans-serif; }}
.minimal .sheet {{ background: #fff; color: #111; }}
.minimal .cover {{ height: 4.2in; margin: 0.6in 0.6in 0; border-radius: 6px; }}
.minimal .cover:after {{ display: none; }}
.minimal h1 {{ color: #111; font-family: Helvetica, Arial, sans-serif; font-weight: 300; font-size: 40px; }}
.minimal .brand, .minimal .venue, .minimal .code {{ color: #555; }}
.minimal .times, .minimal .cta {{ color: #444; }}
.minimal .cta b {{ color: #111; }}
.minimal .foot {{ border-top-color: #ddd; }}
.minimal .price {{ border-color: #111; color: #111; }}
.minimal .qr {{ border: 1px solid #ddd; }}
@media print {{ body.minimal {{ background: #fff; }} }}
/* story: 9:16 for Instagram / WhatsApp status */
.story .sheet {{ width: 1080px; min-height: 1920px; }}
.story .cover {{ height: 1000px; }}
.story .body {{ padding: 40px 72px 72px; gap: 18px; }}
.story h1 {{ font-size: 96px; }}
.story .brand {{ font-size: 26px; }}
.story .venue {{ font-size: 40px; }}
.story .when {{ font-size: 44px; }}
.story .times {{ font-size: 32px; }}
.story .tags {{ font-size: 24px; }}
.story .qr img {{ width: 300px; height: 300px; }}
.story .cta {{ font-size: 28px; }}
.story .cta b {{ font-size: 44px; }}
/* poster: bold title */
.poster h1 {{ font-size: 60px; text-transform: uppercase; letter-spacing: 0.02em; }}
</style></head><body class='{style}'>
<div class='sheet'>
  <div class='cover'>{f"<img alt='' src='{img}'>" if img else ''}</div>
  <div class='body'>
    <div class='brand'>NOCTURNE PRESENTS</div>
    <h1>{t}</h1>
    <div class='venue'>{escape(ev.get('venue_name', ''))}{(' · ' + escape(ev.get('city', ''))) if ev.get('city') else ''}</div>
    <div class='when'>{start.strftime('%A, %B %d').replace(' 0', ' ')}</div>
    <div class='times'>{times}</div>
    {f"<div class='tags'>{tags}</div>" if tags else ''}
    <div class='foot'>
      <div class='qr'><img alt='Scan for tickets' src='data:image/png;base64,{qr}'></div>
      <div class='cta'><b>Scan for tickets &amp; guest list</b>Opens the event in the Nocturne app.
        <div><span class='price'>{price}</span></div>{code_line}</div>
    </div>
  </div>
</div>
<button class='print' onclick='window.print()'>Print / Save as PDF</button>
</body></html>""")
