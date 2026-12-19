"""Venue owners edit published events; door staff keep private recognition notes on guests."""
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from routes.features import HostDep, _own_event
from routes.hostlive import _live_access
from routes.push import notify
import uuid

from server import PLATFORM_FEE_PCT, EventOut, current_user, db

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]


def _utc(d: Optional[datetime]) -> Optional[datetime]:
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


class EventUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=2000)
    price: Optional[float] = Field(default=None, ge=0, le=10000)
    image_url: Optional[str] = Field(default=None, max_length=600)
    date: Optional[datetime] = None
    doors_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    clear_ends: bool = False
    tags: Optional[List[str]] = Field(default=None, max_length=12)
    capacity: Optional[int] = Field(default=None, ge=1, le=10000)


@router.put("/host/events/{eid}", response_model=EventOut)
async def edit_event(eid: str, body: EventUpdate, user: HostDep):
    ev = await _own_event(eid, user)
    upd = body.model_dump(exclude_none=True, exclude={"clear_ends"})
    if "title" in upd:
        upd["title"] = upd["title"].strip()
        if not upd["title"]:
            raise HTTPException(400, "Title is required")
    if "image_url" in upd and not upd["image_url"].startswith("https://"):
        raise HTTPException(400, "Image must be an https link")
    if "capacity" in upd and upd["capacity"] < ev.get("tickets_sold", 0):
        raise HTTPException(400, f"Capacity can't be below the {ev.get('tickets_sold', 0)} tickets already sold")
    start = _utc(upd.get("date") or ev["date"])
    if "date" in upd and start < datetime.now(timezone.utc):
        raise HTTPException(400, "Start time must be in the future")
    shift = start - _utc(ev["date"])  # moving only the start carries doors/end along
    old_doors, old_ends = _utc(ev.get("doors_at")), _utc(ev.get("ends_at"))
    doors = _utc(upd["doors_at"]) if "doors_at" in upd else (old_doors + shift if old_doors else None)
    ends = None if body.clear_ends else (_utc(upd["ends_at"]) if "ends_at" in upd else (old_ends + shift if old_ends else None))
    if doors and not (start - timedelta(hours=6) <= doors <= start):
        raise HTTPException(400, "Doors must open before the start time (within 6 hours)")
    if ends and not (start < ends <= start + timedelta(hours=24)):
        raise HTTPException(400, "End time must be after the start time (within 24 hours)")
    upd.update(doors_at=doors, ends_at=ends, updated_at=datetime.now(timezone.utc))
    await db.events.update_one({"id": eid}, {"$set": upd})
    moved = "date" in upd and _utc(ev["date"]) != start
    if moved:  # tell ticket holders the new time
        holders = [t["user_id"] async for t in db.tickets.find({"event_id": eid, "status": {"$nin": ["cancelled", "refunded"]}}, {"_id": 0, "user_id": 1})]
        when = start.strftime("%a %b %d, %H:%M UTC")
        notify(holders, "Event time changed 🕘", f"{upd.get('title', ev['title'])} now starts {when}", f"/event/{eid}",
               key=f"moved-{eid}-{start.isoformat()}", kind="event_night")
    doc = await db.events.find_one({"id": eid}, {"_id": 0})
    return EventOut(**doc)


class NoteIn(BaseModel):
    note: str = Field(max_length=300)


@router.put("/host/events/{eid}/guests/{tid}/note")
async def save_note(eid: str, tid: str, body: NoteIn, user: UserDep):
    """Private note on a guest for this venue (owners, admins, door staff on shift). Guests never see it."""
    ev, _ = await _live_access(eid, user)
    t = await db.tickets.find_one({"id": tid, "event_id": eid}, {"_id": 0, "user_id": 1})
    if not t:
        raise HTTPException(404, "Ticket not found")
    note = body.note.strip()
    await db.guest_notes.update_one(
        {"venue_id": ev["venue_id"], "user_id": t["user_id"]},
        {"$set": {"note": note, "by": user["id"], "by_name": user.get("full_name"), "updated_at": datetime.now(timezone.utc)}},
        upsert=True)
    return {"note": note}


async def notes_for(venue_id: Optional[str], user_ids: list) -> dict:
    if not venue_id or not user_ids:
        return {}
    return {n["user_id"]: n.get("note") or None
            async for n in db.guest_notes.find({"venue_id": venue_id, "user_id": {"$in": user_ids}}, {"_id": 0})}


# ---------- Duplicate an event (weekly parties) ----------

class DuplicateIn(BaseModel):
    date: Optional[datetime] = None  # new start; default = same weekday & time, next future week


@router.post("/host/events/{eid}/duplicate", response_model=EventOut, status_code=201)
async def duplicate_event(eid: str, user: HostDep, body: Optional[DuplicateIn] = None):
    from routes.business import require_business  # noqa: E402

    require_business(user)
    ev = await _own_event(eid, user)
    old = _utc(ev["date"])
    now = datetime.now(timezone.utc)
    start = _utc(body.date) if body and body.date else None
    if start is None:
        start = old + timedelta(days=7)
        while start <= now:
            start += timedelta(days=7)
    if start <= now:
        raise HTTPException(400, "The new date must be in the future")
    return await _copy(ev, start, user)


async def _copy(ev: dict, start: datetime, user: dict, series: Optional[str] = None) -> EventOut:
    old, now = _utc(ev["date"]), datetime.now(timezone.utc)
    eid = ev["id"]
    shift = start - old
    keep = ("title", "venue_id", "venue_name", "city", "price", "image_url", "description", "tags", "min_level", "capacity",
            "approval_required", "plus_one_limit", "guest_list_visible", "tables", "has_tables", "plan_rank", "fee_pct")
    doc = {k: ev[k] for k in keep if k in ev}
    v = await db.venues.find_one({"id": ev["venue_id"]}, {"_id": 0, "plan_rank": 1, "fee_pct": 1}) or {}
    doc.update(plan_rank=v.get("plan_rank"), fee_pct=v.get("fee_pct", PLATFORM_FEE_PCT))  # current business plan of the venue
    doc.update(id=str(uuid.uuid4()), date=start, tickets_sold=0, created_by=user["id"], created_at=now, copied_from=eid, series_id=series,
               doors_at=_utc(ev["doors_at"]) + shift if ev.get("doors_at") else None,
               ends_at=_utc(ev["ends_at"]) + shift if ev.get("ends_at") else None)
    await db.events.insert_one(doc)
    doc.pop("_id", None)
    return EventOut(**doc)


class RepeatIn(BaseModel):
    weeks: int = Field(ge=1, le=8)


@router.post("/host/events/{eid}/repeat")
async def repeat_weekly(eid: str, body: RepeatIn, user: HostDep):
    """Weekly party: post the same event on the same weekday & time for the next N weeks (skips weeks already posted)."""
    from routes.business import require_business  # noqa: E402

    require_business(user)
    ev = await _own_event(eid, user)
    series = ev.get("series_id") or ev["id"]
    if not ev.get("series_id"):
        await db.events.update_one({"id": eid}, {"$set": {"series_id": series}})
    now, start = datetime.now(timezone.utc), _utc(ev["date"])
    while start <= now:
        start += timedelta(days=7)
    if start == _utc(ev["date"]):
        start += timedelta(days=7)
    made, skipped = [], 0
    from routes.social import alert_followers  # noqa: E402

    for _ in range(body.weeks):
        # that night is taken if this party (any copy, even with a moved time) is already on within ±6 h
        if await db.events.find_one({"venue_id": ev["venue_id"], "$or": [{"series_id": series}, {"copied_from": ev["id"]}, {"title": ev["title"]}],
                                     "date": {"$gte": start - timedelta(hours=6), "$lte": start + timedelta(hours=6)}}, {"_id": 1}):
            skipped += 1
        else:
            made.append(await _copy(ev, start, user, series))
        start += timedelta(days=7)
    if made:
        alert_followers(made[0].model_dump(), weeks=len(made))
    return {"created": len(made), "skipped": skipped, "events": made}


class SeriesUpdate(BaseModel):
    price: Optional[float] = Field(default=None, ge=0, le=10000)
    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=2000)
    image_url: Optional[str] = Field(default=None, max_length=600)
    shift_minutes: int = Field(default=0, ge=-10080, le=10080)  # up to a week either way  # move every upcoming week's doors/start/end


@router.put("/host/events/{eid}/series")
async def edit_series(eid: str, body: SeriesUpdate, user: HostDep):
    """Apply price/details/time changes to every other upcoming week of this event's series (this one is saved via PUT /host/events/{eid})."""
    ev = await _own_event(eid, user)
    if not ev.get("series_id"):
        raise HTTPException(400, "This event isn't part of a weekly series")
    if body.image_url is not None and not body.image_url.startswith("https://"):
        raise HTTPException(400, "Image must be an https link")
    now = datetime.now(timezone.utc)
    fields = body.model_dump(exclude_none=True, exclude={"shift_minutes"})
    if "title" in fields:
        fields["title"] = fields["title"].strip()
    shift = timedelta(minutes=body.shift_minutes)
    updated, holders = 0, []
    async for e in db.events.find({"series_id": ev["series_id"], "venue_id": ev["venue_id"], "id": {"$ne": eid}, "date": {"$gt": now}}, {"_id": 0}):
        upd = dict(fields, updated_at=now)
        if shift and _utc(e["date"]) + shift > now:  # a week that would land in the past keeps its time
            upd["date"] = _utc(e["date"]) + shift
            for k in ("doors_at", "ends_at"):
                if e.get(k):
                    upd[k] = _utc(e[k]) + shift
            holders += [t["user_id"] async for t in db.tickets.find({"event_id": e["id"], "status": {"$nin": ["cancelled", "refunded"]}},
                                                                    {"_id": 0, "user_id": 1})]
        await db.events.update_one({"id": e["id"]}, {"$set": upd})
        updated += 1
    if holders:
        mins = abs(body.shift_minutes)
        notify(list(set(holders)), "Party time changed 🕘", f"{fields.get('title', ev['title'])} now starts {mins} min {'later' if shift > timedelta(0) else 'earlier'}",
               f"/event/{eid}", key=f"series-{ev['series_id']}-{now.timestamp():.0f}", kind="event_night")
    return {"updated": updated}


# ---------- Public reviews + owner replies ----------

class ReplyIn(BaseModel):
    reply: str = Field(max_length=500)


def _reply(text: str) -> Optional[dict]:
    text = text.strip()
    return {"text": text, "at": datetime.now(timezone.utc)} if text else None


@router.get("/venues/{vid}/guest-reviews")
async def guest_reviews(vid: str):
    """Public: guests' post-night ratings for a venue (first names only) with the owner's reply."""
    rows = await db.feedback.find({"venue_id": vid}, {"_id": 0}).sort("created_at", -1).to_list(30)
    agg = await db.feedback.aggregate([{"$match": {"venue_id": vid}},
                                       {"$group": {"_id": None, "avg": {"$avg": "$rating"}, "n": {"$sum": 1}}}]).to_list(1)
    return {"average": round(agg[0]["avg"], 1) if agg else None, "count": agg[0]["n"] if agg else 0,
            "reviews": [{"id": r["ticket_id"], "rating": r["rating"], "comment": r.get("comment"), "event_title": r.get("event_title", ""),
                         "name": (r.get("user_name") or "Guest").split(" ")[0], "created_at": r["created_at"], "reply": r.get("reply")}
                        for r in rows]}


async def _owns_venue(vid: Optional[str], user: dict) -> bool:
    if user["role"] == "admin":
        return True
    return bool(vid and await db.venues.find_one({"id": vid, "owner_id": user["id"]}, {"_id": 1}))


@router.put("/host/feedback/{ticket_id}/reply")
async def reply_feedback(ticket_id: str, body: ReplyIn, user: HostDep):
    fb = await db.feedback.find_one({"ticket_id": ticket_id}, {"_id": 0, "venue_id": 1, "user_id": 1})
    if not fb or not await _owns_venue(fb.get("venue_id"), user):
        raise HTTPException(404, "Review not found")
    reply = _reply(body.reply)
    await db.feedback.update_one({"ticket_id": ticket_id}, {"$set": {"reply": reply}})
    if reply and fb.get("user_id"):
        notify([fb["user_id"]], "The venue replied to your review", reply["text"][:80], f"/venue/{fb['venue_id']}",
               key=f"fbr-{ticket_id}", kind="updates")
    return {"reply": reply}


@router.put("/security/reviews/{rid}/reply")
async def reply_security_review(rid: str, body: ReplyIn, user: HostDep):
    rv = await db.security_reviews.find_one({"id": rid}, {"_id": 0})
    if not rv or not await _owns_venue(rv.get("provider_id"), user):
        raise HTTPException(404, "Review not found")
    reply = _reply(body.reply)
    await db.security_reviews.update_one({"id": rid}, {"$set": {"reply": reply}})
    await db.security_requests.update_one({"id": rv["request_id"]}, {"$set": {"review.reply": reply}})
    if reply:
        notify([rv["user_id"]], "The provider replied to your review", reply["text"][:80], f"/venue/{rv['provider_id']}",
               key=f"secrr-{rid}", kind="updates")
    return {"reply": reply}


async def visits_for(venue_id: Optional[str], user_ids: list, exclude_event: str) -> dict:
    """user_id -> (visits, last visit) = check-ins at this venue's other events."""
    if not venue_id or not user_ids:
        return {}
    eids = {e["id"]: e["date"] async for e in db.events.find({"venue_id": venue_id, "id": {"$ne": exclude_event}}, {"_id": 0, "id": 1, "date": 1})}
    out: dict = {}
    seen: set = set()  # one visit per night, even with several tickets
    async for t in db.tickets.find({"event_id": {"$in": list(eids)}, "user_id": {"$in": user_ids}, "checked_in": True},
                                   {"_id": 0, "user_id": 1, "event_id": 1, "checked_in_at": 1}):
        if (t["user_id"], t["event_id"]) in seen:
            continue
        seen.add((t["user_id"], t["event_id"]))
        when = _utc(t.get("checked_in_at") or eids[t["event_id"]])
        n, last = out.get(t["user_id"], (0, None))
        out[t["user_id"]] = (n + 1, max(last, when) if last else when)
    return out


async def spend_for(venue_id: Optional[str], user_ids: list) -> dict:
    """user_id -> {total: tickets + tables paid at this venue, table: most-booked table}."""
    if not venue_id or not user_ids:
        return {}
    eids = [e["id"] async for e in db.events.find({"venue_id": venue_id}, {"_id": 0, "id": 1})]
    out: dict = {u: {"total": 0.0, "table": None} for u in user_ids}
    async for r in db.tickets.aggregate([{"$match": {"event_id": {"$in": eids}, "user_id": {"$in": user_ids}, "status": {"$nin": ["cancelled", "refunded"]}}},
                                         {"$group": {"_id": "$user_id", "s": {"$sum": "$total_paid"}}}]):
        out[r["_id"]]["total"] += r["s"] or 0
    counts: dict = {}
    async for b in db.table_bookings.find({"event_id": {"$in": eids}, "user_id": {"$in": user_ids}, "status": "confirmed"},
                                          {"_id": 0, "user_id": 1, "total": 1, "table_id": 1, "section": 1}):
        out[b["user_id"]]["total"] += b.get("total") or 0
        k = (b["user_id"], f"{b['table_id']} · {b.get('section', '')}".strip(" ·"))
        counts[k] = counts.get(k, 0) + 1
    for (uid, name), n in sorted(counts.items(), key=lambda x: -x[1]):
        if out[uid]["table"] is None:
            out[uid]["table"] = f"{name} ({n}×)" if n > 1 else name
    for v in out.values():
        v["total"] = round(v["total"], 2)
    return out
