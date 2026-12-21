"""Concierge service requests (anyone, signed in or not) and venue happy-hour deals.

Concierge: the public "Concierge services" page posts here. A member's request also goes into their concierge chat,
so the team replies from the usual Admin → Concierge inbox; a visitor's request lands in Admin → Concierge requests
with their phone/email. Every request pushes all admins and emails SUPPORT_EMAIL.

Happy hours: venues (owner or admin) add deals with days and times; the Home "Happy Hours" chip lists today's deals.
"""
import os
import re
import uuid
from datetime import datetime, timezone
from html import escape
from typing import Annotated, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from routes.push import notify
from server import current_user, db, maybe_current_user, require_roles

router = APIRouter(prefix="/api")
MaybeUser = Annotated[Optional[dict], Depends(maybe_current_user)]
AdminDep = Annotated[dict, Depends(require_roles("admin"))]
UserDep = Annotated[dict, Depends(current_user)]

SERVICES = {
    "personal": "Personal concierge",
    "reservations": "Reservations (restaurants, clubs, tables)",
    "private_chef": "Private chef",
    "security": "Private security / bodyguard",
    "transport": "Chauffeur, jet or yacht",
    "event": "Plan a party or special event",
    "other": "Something else",
}


def _now():
    return datetime.now(timezone.utc)


# =====================================================================
# Concierge requests
# =====================================================================

class ConciergeRequestIn(BaseModel):
    service: Literal["personal", "reservations", "private_chef", "security", "transport", "event", "other"]
    name: str = Field(min_length=1, max_length=80)
    phone: Optional[str] = Field(default=None, max_length=30)
    email: Optional[str] = Field(default=None, max_length=120)
    city: Optional[str] = Field(default=None, max_length=60)
    date: Optional[str] = Field(default=None, max_length=40)  # free text: "Sat Jan 10, 9pm"
    guests: Optional[int] = Field(default=None, ge=1, le=5000)
    details: str = Field(min_length=5, max_length=1500)


class ConciergeRequestOut(BaseModel):
    id: str
    service: str
    service_label: str
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    city: Optional[str] = None
    date: Optional[str] = None
    guests: Optional[int] = None
    details: str
    user_id: Optional[str] = None
    status: str = "new"  # new | handled
    created_at: datetime


@router.post("/concierge/requests", response_model=ConciergeRequestOut, status_code=201)
async def request_concierge(body: ConciergeRequestIn, user: MaybeUser):
    email = (body.email or (user or {}).get("email") or "").strip().lower() or None
    phone = (body.phone or (user or {}).get("phone") or "").strip() or None
    if not email and not phone:
        raise HTTPException(400, "Add a phone number or email so we can reach you")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(400, "That email doesn't look right")
    # visitors: at most 5 requests per email/phone per day
    if not user:
        since = _now().replace(hour=0, minute=0, second=0, microsecond=0)
        key = {"$or": [{"email": email}] if email else [{"phone": phone}]}
        if await db.concierge_requests.count_documents({**key, "created_at": {"$gte": since}}) >= 5:
            raise HTTPException(429, "We already have your requests — the team will reach out shortly")
    doc = {"id": str(uuid.uuid4()), "service": body.service, "service_label": SERVICES[body.service], "name": body.name.strip(),
           "phone": phone, "email": email, "city": (body.city or "").strip() or None, "date": (body.date or "").strip() or None,
           "guests": body.guests, "details": body.details.strip(), "user_id": (user or {}).get("id"), "status": "new", "created_at": _now()}
    await db.concierge_requests.insert_one(doc)
    summary = (f"{doc['service_label']}" + (f" · {doc['date']}" if doc["date"] else "") + (f" · {doc['guests']} guests" if doc["guests"] else "")
               + (f" · {doc['city']}" if doc["city"] else "") + f"\n{doc['details']}")
    if user:  # members: the request opens/continues their concierge chat
        from routes.features import _alert_team, _post  # noqa: E402

        await _post(user, "member", user["full_name"], f"Concierge request: {summary}")
        await _post(user, "concierge", "Nocturne Concierge",
                    "Thank you, we have your request. Your lifestyle manager will reply here with options and a quote.")
        await _alert_team(user, f"Request: {summary}", email=True)
        return ConciergeRequestOut(**doc)
    admins = [a["id"] async for a in db.users.find({"role": "admin"}, {"id": 1})]
    if admins:
        notify(admins, f"Concierge request · {doc['name']}", summary[:140], "/admin/concierge-requests", key=f"cr-{doc['id']}", kind="concierge")
    to = os.environ.get("SUPPORT_EMAIL", "").strip()
    if to:
        from routes.notify import background  # noqa: E402
        from services.emailer import send_email  # noqa: E402

        html = ("<div style='font-family:Arial,sans-serif;color:#111;padding:24px'><h2>New concierge request (visitor)</h2>"
                f"<p><b>{escape(doc['name'])}</b> · {escape(phone or '')} · {escape(email or '')}</p>"
                f"<p><b>{escape(doc['service_label'])}</b>{' · ' + escape(doc['date']) if doc['date'] else ''}"
                f"{' · ' + str(doc['guests']) + ' guests' if doc['guests'] else ''}{' · ' + escape(doc['city']) if doc['city'] else ''}</p>"
                f"<blockquote style='border-left:3px solid #E5A93C;margin:0;padding:8px 14px'>{escape(doc['details'])}</blockquote>"
                "<p>See all requests in the app: Admin → Concierge requests.</p></div>")
        background(send_email(to=to, subject=f"Nocturne concierge request: {doc['service_label']} — {doc['name']}", html=html))
    return ConciergeRequestOut(**doc)


@router.get("/admin/concierge/requests", response_model=List[ConciergeRequestOut])
async def list_concierge_requests(_: AdminDep, status: Optional[str] = None):
    filt = {"status": status} if status else {}
    return [ConciergeRequestOut(**d) async for d in db.concierge_requests.find(filt, {"_id": 0}).sort("created_at", -1).limit(300)]


@router.put("/admin/concierge/requests/{rid}/handled", response_model=ConciergeRequestOut)
async def mark_handled(rid: str, _: AdminDep):
    d = await db.concierge_requests.find_one_and_update({"id": rid}, {"$set": {"status": "handled", "handled_at": _now()}})
    if not d:
        raise HTTPException(404, "Request not found")
    d.pop("_id", None)
    return ConciergeRequestOut(**{**d, "status": "handled"})


# =====================================================================
# Happy hours
# =====================================================================

TIME = r"^([01]?\d|2[0-3]):[0-5]\d$"


class HappyHourIn(BaseModel):
    title: str = Field(min_length=2, max_length=60)  # "$6 margaritas"
    details: Optional[str] = Field(default=None, max_length=300)
    days: List[int] = Field(min_length=1, max_length=7)  # 0 = Monday … 6 = Sunday
    start: str = Field(pattern=TIME)  # "16:00" venue local time
    end: str = Field(pattern=TIME)


class HappyHourOut(BaseModel):
    id: str
    venue_id: str
    venue_name: str
    venue_image: Optional[str] = None
    city: str = ""
    category: str = ""
    title: str
    details: Optional[str] = None
    days: List[int]
    start: str
    end: str
    from_listing: bool = False  # imported text, not a structured deal


async def _venue_for_edit(vid: str, user: dict) -> dict:
    v = await db.venues.find_one({"id": vid}, {"_id": 0})
    if not v:
        raise HTTPException(404, "Venue not found")
    if user["role"] != "admin" and v.get("owner_id") != user["id"]:
        raise HTTPException(403, "Not your venue")
    return v


def _out(h: dict, v: dict) -> HappyHourOut:
    return HappyHourOut(**h, venue_name=v.get("name", ""), venue_image=v.get("image_url"), city=v.get("city", ""), category=v.get("category", ""))


@router.get("/venues/{vid}/happy-hours", response_model=List[HappyHourOut])
async def venue_happy_hours(vid: str):
    v = await db.venues.find_one({"id": vid}, {"_id": 0})
    if not v:
        raise HTTPException(404, "Venue not found")
    return [_out(h, v) async for h in db.happy_hours.find({"venue_id": vid}, {"_id": 0}).sort("start", 1)]


@router.post("/venues/{vid}/happy-hours", response_model=HappyHourOut, status_code=201)
async def add_happy_hour(vid: str, body: HappyHourIn, user: UserDep):
    v = await _venue_for_edit(vid, user)
    days = sorted({d for d in body.days if 0 <= d <= 6})
    if not days:
        raise HTTPException(400, "Pick at least one day")
    if await db.happy_hours.count_documents({"venue_id": vid}) >= 10:
        raise HTTPException(400, "Up to 10 happy-hour deals per venue")
    doc = {"id": str(uuid.uuid4()), "venue_id": vid, "title": body.title.strip(), "details": (body.details or "").strip() or None,
           "days": days, "start": body.start, "end": body.end, "created_by": user["id"], "created_at": _now()}
    await db.happy_hours.insert_one(doc)
    return _out(doc, v)


@router.delete("/venues/{vid}/happy-hours/{hid}", status_code=204)
async def delete_happy_hour(vid: str, hid: str, user: UserDep):
    await _venue_for_edit(vid, user)
    await db.happy_hours.delete_one({"id": hid, "venue_id": vid})


@router.get("/happy-hours", response_model=List[HappyHourOut])
async def happy_hours(city: Optional[str] = None, day: Optional[int] = None):
    """Deals venues entered (filtered to one weekday when given), then venues whose imported listing has happy-hour text."""
    filt: dict = {}
    if day is not None:
        filt["days"] = day
    deals = [h async for h in db.happy_hours.find(filt, {"_id": 0})]
    vids = list({h["venue_id"] for h in deals})
    vfilt: dict = {"id": {"$in": vids}}
    if city:
        vfilt["city"] = city
    venues = {v["id"]: v async for v in db.venues.find(vfilt, {"_id": 0, "id": 1, "name": 1, "image_url": 1, "city": 1, "category": 1})}
    out = [_out(h, venues[h["venue_id"]]) for h in deals if h["venue_id"] in venues]
    out.sort(key=lambda h: (h.start, h.venue_name))
    lfilt: dict = {"happy_hours": {"$nin": [None, ""]}, "id": {"$nin": vids}}
    if city:
        lfilt["city"] = city
    async for v in db.venues.find(lfilt, {"_id": 0, "id": 1, "name": 1, "image_url": 1, "city": 1, "category": 1, "happy_hours": 1}).limit(100):
        out.append(HappyHourOut(id=f"listing-{v['id']}", venue_id=v["id"], venue_name=v["name"], venue_image=v.get("image_url"),
                                city=v.get("city", ""), category=v.get("category", ""), title="Happy hour", details=v["happy_hours"],
                                days=list(range(7)), start="", end="", from_listing=True))
    return out


async def ensure_hospitality_indexes():
    await db.happy_hours.create_index([("venue_id", 1)], name="hh_venue")
    await db.concierge_requests.create_index([("created_at", -1)], name="cr_time")
