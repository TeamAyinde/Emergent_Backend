"""Venue follows (new-party alerts), promoter lookup by code (badges on event pages), birthday perks."""
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator
from pymongo.errors import DuplicateKeyError

from routes.hostlive import _live_access
from routes.push import notify
from fastapi.security import HTTPAuthorizationCredentials

from server import current_user, db, security

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]


# ---------- Follow a venue ----------

async def _follow_state(vid: str, uid: str) -> dict:
    return {"following": bool(await db.venue_follows.find_one({"venue_id": vid, "user_id": uid}, {"_id": 1})),
            "followers": await db.venue_follows.count_documents({"venue_id": vid})}


@router.get("/venues/{vid}/follow")
async def follow_state(vid: str, user: UserDep):
    return await _follow_state(vid, user["id"])


@router.post("/venues/{vid}/follow")
async def follow(vid: str, user: UserDep):
    if not await db.venues.find_one({"id": vid}, {"_id": 1}):
        raise HTTPException(404, "Venue not found")
    try:
        res = await db.venue_follows.update_one({"venue_id": vid, "user_id": user["id"]},
                                                {"$setOnInsert": {"created_at": datetime.now(timezone.utc)}}, upsert=True)
    except DuplicateKeyError:
        res = None  # a second tap raced the first; already following
    if res is not None and res.upserted_id is not None:
        await _welcome(vid, user)
    return await _follow_state(vid, user["id"])


WELCOME_DEFAULT = "Thanks for following! You'll be the first to hear about our parties."


async def _welcome(vid: str, user: dict) -> None:
    """Instant welcome from the venue on a member's first-ever follow (re-follows aren't welcomed again)."""
    try:
        await db.venue_welcomes.insert_one({"venue_id": vid, "user_id": user["id"], "created_at": datetime.now(timezone.utc)})
    except DuplicateKeyError:
        return
    v = await db.venues.find_one({"id": vid}, {"_id": 0, "name": 1, "welcome_message": 1, "welcome_perk": 1}) or {}
    msg = (v.get("welcome_message") or "").strip() or WELCOME_DEFAULT
    perk, link = v.get("welcome_perk"), f"/venue/{vid}"
    if perk in REWARD_TEXT:
        now = datetime.now(timezone.utc)
        try:
            res = await db.regular_rewards.update_one(
                {"venue_id": vid, "user_id": user["id"], "used": False},
                {"$setOnInsert": {"perk": perk, "event_id": None, "by": None, "created_at": now, "kind": "welcome",
                                  "expires_at": now + timedelta(days=REWARD_DAYS), "note": msg[:140]}}, upsert=True)
        except DuplicateKeyError:
            res = None
        if res is not None and res.upserted_id is not None:
            msg += f" 🎁 Your welcome gift: {REWARD_TEXT[perk]} on your first visit."
            link = "/wallet"
    notify([user["id"]], f"Welcome to {v.get('name', 'the venue')} 👋", msg, link, key=f"welcome-{vid}-{user['id']}", kind="updates")


@router.delete("/venues/{vid}/follow")
async def unfollow(vid: str, user: UserDep):
    await db.venue_follows.delete_one({"venue_id": vid, "user_id": user["id"]})  # the member's own follow row
    return await _follow_state(vid, user["id"])


@router.get("/me/following")
async def my_following(user: UserDep):
    return {"venue_ids": [f["venue_id"] async for f in db.venue_follows.find({"user_id": user["id"]}, {"_id": 0, "venue_id": 1})]}


def alert_followers(ev: dict, weeks: int = 0) -> None:
    """Push followers when a venue posts a new party (one alert for a whole weekly series)."""
    from routes.notify import background  # noqa: E402

    when = ev["date"].strftime("%a %b %d") if isinstance(ev.get("date"), datetime) else ""
    extra = f" · every week for {weeks} weeks" if weeks else ""

    async def run():
        ids = [f["user_id"] async for f in db.venue_follows.find({"venue_id": ev["venue_id"]}, {"_id": 0, "user_id": 1})
               if f["user_id"] != ev.get("created_by")]
        for i in range(0, len(ids), 100):  # push sends at most 100 per call
            notify(ids[i:i + 100], f"New at {ev.get('venue_name', 'a venue you follow')} 🎉", f"{ev['title']} · {when}{extra}",
                   f"/event/{ev['id']}", key=f"follow-{ev['id']}-{i}", kind="updates")

    background(run())


# ---------- Promoter badge by code ----------

@router.get("/promoters/by-code/{code}")
async def promoter_by_code(code: str, _: UserDep):
    from routes.growth import promoter_badges  # noqa: E402

    u = await db.users.find_one({"referral_code": code.strip().upper(), "role": "promoter"},
                                {"_id": 0, "id": 1, "full_name": 1, "photo_url": 1})
    if not u:
        raise HTTPException(404, "No promoter with that code")
    return {"user_id": u["id"], "name": (u.get("full_name") or "Promoter").split(" ")[0], "photo_url": u.get("photo_url"),
            "badges": await promoter_badges(u["id"])}


# ---------- Birthday perks ----------

class PerkIn(BaseModel):
    perk: Literal["bottle", "entry"]
    note: Optional[str] = None


PERK_TEXT = {"bottle": "a free bottle", "entry": "free entry"}


@router.put("/host/events/{eid}/guests/{tid}/birthday-perk")
async def birthday_perk(eid: str, tid: str, body: PerkIn, user: UserDep):
    """Owners/admins offer a birthday guest a free bottle or entry; the guest gets a push and sees it on their ticket."""
    ev, staff_only = await _live_access(eid, user)
    if staff_only:
        raise HTTPException(403, "Only the venue can offer perks")
    t = await db.tickets.find_one({"id": tid, "event_id": eid}, {"_id": 0, "user_id": 1, "birthday_perk": 1})
    if not t:
        raise HTTPException(404, "Ticket not found")
    if t.get("birthday_perk"):
        raise HTTPException(400, "A birthday perk was already offered")
    perk = {"perk": body.perk, "note": (body.note or "").strip()[:140] or None, "by": user["id"], "at": datetime.now(timezone.utc)}
    await db.tickets.update_one({"id": tid}, {"$set": {"birthday_perk": perk}})
    notify([t["user_id"]], "Happy birthday! 🎂", f"{ev.get('venue_name', 'The venue')} is giving you {PERK_TEXT[body.perk]} at {ev['title']}",
           f"/ticket/{tid}", key=f"bday-{tid}", kind="updates")
    return {"birthday_perk": perk}


def birthday_near(birthday: Optional[str], when: datetime, days: int = 3) -> bool:
    """`birthday` is "MM-DD"; true when it falls within ±days of the event night (any year)."""
    if not birthday:
        return False
    try:
        m, d = (int(x) for x in birthday.split("-"))
    except ValueError:
        return False
    from routes.alerts import VENUE_TZ  # noqa: E402

    # the party's local night (an after-midnight start belongs to the night before), compared by calendar day
    night = ((when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(VENUE_TZ) - timedelta(hours=6)).date()
    for y in (night.year - 1, night.year, night.year + 1):
        try:
            b = datetime(y, m, d).date()
        except ValueError:  # Feb 29 in a non-leap year
            b = datetime(y, 3, 1).date()
        if abs((b - night).days) <= days:
            return True
    return False


# ---------- Morning birthday list for hosts ----------

BDAY_FROM_HOUR = 9  # local morning


async def send_birthday_reminders(now: Optional[datetime] = None) -> int:
    """Each morning, hosts of tonight's parties get the list of ticket holders celebrating a birthday (push + email)."""
    from html import escape

    from routes.alerts import VENUE_TZ  # noqa: E402
    from routes.engage import wants  # noqa: E402
    from routes.features import host_ids  # noqa: E402
    from routes.notify import background  # noqa: E402
    from services.emailer import send_email  # noqa: E402

    now = now or datetime.now(timezone.utc)
    local = now.astimezone(VENUE_TZ)
    if local.hour < BDAY_FROM_HOUR:
        return 0
    sent = 0
    async for ev in db.events.find({"date": {"$gte": now, "$lte": now + timedelta(hours=22)}, "bday_sent": {"$ne": True}}, {"_id": 0}):
        start = ev["date"] if ev["date"].tzinfo else ev["date"].replace(tzinfo=timezone.utc)
        night = (start.astimezone(VENUE_TZ) - timedelta(hours=6)).date()  # an after-midnight start belongs to the night before
        if night != local.date():
            continue
        if not (await db.events.update_one({"id": ev["id"], "bday_sent": {"$ne": True}}, {"$set": {"bday_sent": True}})).modified_count:
            continue
        tickets = await db.tickets.find({"event_id": ev["id"], "status": {"$nin": ["cancelled", "refunded"]}},
                                        {"_id": 0, "user_id": 1}).to_list(None)
        uids = list({t["user_id"] for t in tickets})
        guests = [u async for u in db.users.find({"id": {"$in": uids}, "birthday": {"$exists": True}}, {"_id": 0, "full_name": 1, "birthday": 1})
                  if birthday_near(u.get("birthday"), start)]
        if not guests:
            continue
        hosts = [h for h in await host_ids(ev) if h]
        names = ", ".join(g["full_name"].split(" ")[0] for g in guests[:5]) + (f" +{len(guests) - 5}" if len(guests) > 5 else "")
        notify(hosts, f"🎂 {len(guests)} birthday{'s' if len(guests) > 1 else ''} tonight", f"{ev['title']}: {names}",
               f"/host/live/{ev['id']}", key=f"bday-list-{ev['id']}", kind="updates")
        rows = "".join(f"<li>{escape(g['full_name'])} · {escape(g['birthday'])}</li>" for g in guests)
        html = (f"<div style='font-family:Arial,sans-serif;color:#111;padding:24px'><h2>Birthdays at {escape(ev['title'])} tonight 🎂</h2>"
                f"<ul>{rows}</ul><p>Open the door screen in Nocturne and tap a guest to offer a free bottle or free entry.</p></div>")
        async for u in db.users.find({"id": {"$in": hosts}}, {"_id": 0}):
            if u.get("email") and wants(u, "summary"):
                background(send_email(to=u["email"], subject=f"🎂 {len(guests)} birthday{'s' if len(guests) > 1 else ''} tonight · {ev['title']}", html=html))
        sent += 1
    return sent


# ---------- Weekly-party regulars ----------

@router.get("/host/events/{eid}/regulars")
async def regulars(eid: str, user: UserDep):
    """Guests who come most often to this weekly party (same series, or same title at this venue)."""
    from routes.features import _own_event  # noqa: E402
    from routes.venueops import vip_ids  # noqa: E402

    ev = await _own_event(eid, user)
    match = {"venue_id": ev["venue_id"], "$or": [{"title": ev["title"]}] + ([{"series_id": ev["series_id"]}] if ev.get("series_id") else [])}
    eids = {e["id"]: e["date"] async for e in db.events.find(match, {"_id": 0, "id": 1, "date": 1})}
    nights: dict = {}
    async for t in db.tickets.find({"event_id": {"$in": list(eids)}, "checked_in": True}, {"_id": 0, "user_id": 1, "event_id": 1}):
        nights.setdefault(t["user_id"], set()).add(t["event_id"])
    top = sorted(nights.items(), key=lambda kv: (-len(kv[1]), -max(eids[e].timestamp() for e in kv[1])))[:20]
    uids = [u for u, _ in top]
    users = {u["id"]: u async for u in db.users.find({"id": {"$in": uids}}, {"_id": 0, "id": 1, "full_name": 1, "photo_url": 1})}
    vips = await vip_ids(ev["venue_id"], uids)
    held = sum(1 for d in eids.values() if (d if d.tzinfo else d.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc))
    return {"venue_id": ev["venue_id"], "weeks": held, "regulars": [
        {"user_id": u, "name": users.get(u, {}).get("full_name", "Guest"), "photo_url": users.get(u, {}).get("photo_url"),
         "nights": len(n), "last": max(eids[e] for e in n), "vip": u in vips} for u, n in top]}


# ---------- Birthday week banner ----------

@router.get("/me/birthday-week")
async def birthday_week(user: UserDep):
    """When the member's birthday is within the next 7 days (or 3 days ago): venues near them with a birthday perk."""
    b = user.get("birthday")
    if not b:
        return {"active": False, "days_until": None, "venues": []}
    today = datetime.now(timezone.utc).date()
    m, d = (int(x) for x in b.split("-"))
    best = None
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            day = datetime(y, m, d).date()
        except ValueError:
            day = datetime(y, 3, 1).date()
        diff = (day - today).days
        if -3 <= diff <= 7 and (best is None or abs(diff) < abs(best)):
            best = diff
    if best is None:
        return {"active": False, "days_until": None, "venues": []}
    import re

    q = {"birthday_perk": {"$nin": [None, ""]}}
    cities = [c for c in [(user.get("city") or "").strip(), *(user.get("nearby_cities") or [])] if c]
    near = {"$or": [{"city": {"$regex": f"^{re.escape(c)}$", "$options": "i"}} for c in cities]}
    rows = await db.venues.find({**q, **near} if cities else q,
                                {"_id": 0, "id": 1, "name": 1, "city": 1, "image_url": 1, "birthday_perk": 1}).to_list(10)
    if not rows and cities:
        rows = await db.venues.find(q, {"_id": 0, "id": 1, "name": 1, "city": 1, "image_url": 1, "birthday_perk": 1}).to_list(10)
    return {"active": True, "days_until": best, "venues": rows}


# ---------- Promoter link stats ----------

@router.get("/promoter/link-stats")
async def link_stats(user: UserDep):
    if user["role"] not in ("promoter", "admin"):
        raise HTTPException(403, "Promoters only")
    code = user.get("referral_code") or ""
    opens = {r["event_id"]: r async for r in db.promoter_links.find({"code": code}, {"_id": 0})}
    sales: dict = {}
    async for r in db.tickets.aggregate([{"$match": {"promoter_id": user["id"]}},
                                         {"$group": {"_id": "$event_id", "buyers": {"$addToSet": "$user_id"}, "q": {"$sum": "$quantity"},
                                                     "e": {"$sum": "$promoter_earning"}}}]):
        sales[r["_id"]] = r
    eids = list(set(opens) | set(sales))
    evs = {e["id"]: e async for e in db.events.find({"id": {"$in": eids}}, {"_id": 0, "id": 1, "title": 1, "date": 1})}
    rows = []
    for eid in eids:
        o, s = opens.get(eid, {}), sales.get(eid, {})
        n_open, n_buy = o.get("opens", 0), len(s.get("buyers", []))
        rows.append({"event_id": eid, "title": evs.get(eid, {}).get("title", "Event"), "date": evs.get(eid, {}).get("date"),
                     "opens": n_open, "buyers": n_buy, "tickets": s.get("q", 0), "earnings": round(s.get("e", 0) or 0, 2),
                     "conversion": min(100, round(n_buy * 100 / n_open)) if n_open else None})
    rows.sort(key=lambda r: (r["date"] is None, r["date"]), reverse=True)
    return {"code": code, "total_opens": sum(r["opens"] for r in rows), "total_buyers": sum(r["buyers"] for r in rows), "events": rows[:30]}


# ---------- Regulars rewards ----------

class RewardIn(BaseModel):
    perk: Literal["entry", "drink"]
    top: int = 5
    note: Optional[str] = None  # short personal thank-you shown to the guest (max 140 after trimming)

    @field_validator("note")
    @classmethod
    def _trim(cls, v: Optional[str]) -> Optional[str]:
        v = (v or "").strip()
        if len(v) > 140:
            raise ValueError("Keep the note to 140 characters")
        return v or None


REWARD_TEXT = {"entry": "free entry", "drink": "a free drink"}
REWARD_DAYS = 60  # unused regulars rewards expire after this
REMIND_DAYS = 3


def _live_reward(now: datetime) -> dict:
    """Unused and not expired (rewards from before expiry existed count from created_at)."""
    return {"used": False, "$or": [{"expires_at": {"$gt": now}},
                                   {"expires_at": {"$exists": False}, "created_at": {"$gt": now - timedelta(days=REWARD_DAYS)}}]}


@router.post("/host/events/{eid}/regulars/reward")
async def reward_regulars(eid: str, body: RewardIn, user: UserDep):
    """One tap: send the top N regulars of this weekly party a free entry or drink for their next visit."""
    if not 1 <= body.top <= 20:
        raise HTTPException(422, "Pick 1-20 regulars")
    data = await regulars(eid, user)
    now = datetime.now(timezone.utc)
    sent, skipped = [], 0
    note = (body.note or "").strip() or None
    # rewards that ran out unused are closed first, so they don't block a fresh one (one open reward per guest per venue)
    await db.regular_rewards.update_many(
        {"venue_id": data["venue_id"], "used": False, "$or": [{"expires_at": {"$lte": now}},
                                                              {"expires_at": {"$exists": False}, "created_at": {"$lte": now - timedelta(days=REWARD_DAYS)}}]},
        {"$set": {"used": True, "expired": True}})
    for r in data["regulars"][: body.top]:
        try:
            res = await db.regular_rewards.update_one(
                {"venue_id": data["venue_id"], "user_id": r["user_id"], "used": False},
                {"$setOnInsert": {"perk": body.perk, "event_id": eid, "by": user["id"], "created_at": now,
                                  "expires_at": now + timedelta(days=REWARD_DAYS), "note": note}}, upsert=True)
        except DuplicateKeyError:
            res = None
        if res is None or res.upserted_id is None:
            skipped += 1  # already holds an unused reward here
            continue
        sent.append(r["user_id"])
    ev = await db.events.find_one({"id": eid}, {"_id": 0, "venue_name": 1, "title": 1})
    if sent:
        notify(sent, "A thank-you from your regular spot 🥂",
               f"{ev.get('venue_name', 'The venue')} is giving you {REWARD_TEXT[body.perk]} on your next visit (valid {REWARD_DAYS} days)"
               + (f" — “{note}”" if note else ""),
               f"/event/{eid}", key=f"reward-{eid}-{now.timestamp():.0f}", kind="updates")
    return {"sent": len(sent), "skipped": skipped}


@router.post("/host/events/{eid}/guests/{tid}/reward-used")
async def use_reward(eid: str, tid: str, user: UserDep):
    ev, _ = await _live_access(eid, user)
    t = await db.tickets.find_one({"id": tid, "event_id": eid}, {"_id": 0, "user_id": 1})
    if not t:
        raise HTTPException(404, "Ticket not found")
    res = await db.regular_rewards.update_one({"venue_id": ev["venue_id"], "user_id": t["user_id"], **_live_reward(datetime.now(timezone.utc))},
                                              {"$set": {"used": True, "used_at": datetime.now(timezone.utc), "used_event": eid}})
    if not res.modified_count:
        raise HTTPException(400, "No reward to redeem")
    return {"ok": True}


async def rewards_for(venue_id: Optional[str], user_ids: list) -> dict:
    if not venue_id or not user_ids:
        return {}
    return {r["user_id"]: r["perk"] async for r in db.regular_rewards.find({"venue_id": venue_id, "user_id": {"$in": user_ids}, **_live_reward(datetime.now(timezone.utc))}, {"_id": 0})}


# ---------- Venue updates feed ----------

class UpdateIn(BaseModel):
    text: str = Field(min_length=1, max_length=280)
    image_url: Optional[str] = Field(default=None, max_length=600)
    publish_at: Optional[datetime] = None  # schedule for later (up to 30 days ahead)
    event_id: Optional[str] = None  # set when posted from a party suggestion


def _update_out(u: dict, venue: dict, me: Optional[str] = None) -> dict:
    likers = u.get("likes") or []
    replies = [r for r in (u.get("replies") or []) if not r.get("deleted")]
    return {"id": u["id"], "venue_id": u["venue_id"], "venue_name": venue.get("name", ""), "venue_image": venue.get("image_url"),
            "text": u["text"], "image_url": u.get("image_url"), "created_at": u["created_at"],
            "likes": len(likers), "liked": bool(me and me in likers), "reply_count": len(replies),
            "replies": [{"id": r["id"], "name": r["name"], "text": r["text"], "created_at": r["created_at"], "mine": r["user_id"] == me}
                        for r in replies[-20:]]}


async def maybe_user(credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)]) -> Optional[dict]:
    try:
        return await current_user(credentials)
    except HTTPException:
        return None

MaybeUser = Annotated[Optional[dict], Depends(maybe_user)]


@router.post("/host/venues/{vid}/updates", status_code=201)
async def post_update(vid: str, body: UpdateIn, user: UserDep):
    v = await db.venues.find_one({"id": vid}, {"_id": 0})
    if not v or (user["role"] != "admin" and v.get("owner_id") != user["id"]):
        raise HTTPException(403, "Not your venue")
    if body.image_url and not body.image_url.startswith("https://"):
        raise HTTPException(400, "Image must be an https link")
    now = datetime.now(timezone.utc)
    when = body.publish_at and (body.publish_at if body.publish_at.tzinfo else body.publish_at.replace(tzinfo=timezone.utc))
    if when and body.event_id and when <= now:
        when = None  # a party-post suggestion whose afternoon slot just passed: post it now
    if when and not (now < when <= now + timedelta(days=30)):
        raise HTTPException(400, "Schedule it between now and 30 days ahead")
    # created_at = when it goes live, so feeds sort and filter by publish time
    doc = {"id": str(uuid.uuid4()), "venue_id": vid, "text": body.text.strip(), "image_url": body.image_url or None,
           "by": user["id"], "deleted": False, "created_at": when or now, "scheduled": bool(when)}
    if body.event_id:
        if not await db.events.find_one({"id": body.event_id, "venue_id": vid}, {"_id": 1}):
            raise HTTPException(400, "That party isn't at this venue")
        doc["event_id"] = body.event_id
    await db.venue_updates.insert_one(doc)
    return _update_out(doc, v)


@router.delete("/host/venues/{vid}/updates/{uid}")
async def delete_update(vid: str, uid: str, user: UserDep):
    v = await db.venues.find_one({"id": vid}, {"_id": 0, "owner_id": 1})
    if not v or (user["role"] != "admin" and v.get("owner_id") != user["id"]):
        raise HTTPException(403, "Not your venue")
    res = await db.venue_updates.update_one({"id": uid, "venue_id": vid}, {"$set": {"deleted": True}})  # soft delete
    if not res.matched_count:
        raise HTTPException(404, "Update not found")
    return {"ok": True}


async def _updates(match: dict, limit: int, me: Optional[str] = None) -> list:
    rows = await db.venue_updates.find({**match, "deleted": False, "created_at": {"$lte": datetime.now(timezone.utc)}},
                                       {"_id": 0}).sort("created_at", -1).to_list(limit)
    venues = {v["id"]: v async for v in db.venues.find({"id": {"$in": list({r["venue_id"] for r in rows})}}, {"_id": 0, "id": 1, "name": 1, "image_url": 1})}
    return [_update_out(r, venues.get(r["venue_id"], {}), me) for r in rows]


@router.get("/host/venues/{vid}/updates/scheduled")
async def scheduled_updates(vid: str, user: UserDep):
    v = await db.venues.find_one({"id": vid}, {"_id": 0})
    if not v or (user["role"] != "admin" and v.get("owner_id") != user["id"]):
        raise HTTPException(403, "Not your venue")
    rows = await db.venue_updates.find({"venue_id": vid, "deleted": False, "created_at": {"$gt": datetime.now(timezone.utc)}},
                                       {"_id": 0}).sort("created_at", 1).to_list(20)
    return [{**_update_out(r, v), "publish_label": _vlabel(r["created_at"])} for r in rows]


def _vlabel(d: datetime) -> str:
    from routes.alerts import VENUE_TZ  # noqa: E402

    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(VENUE_TZ).strftime("%a, %b %-d, %-I:%M %p")


@router.get("/host/venues/{vid}/schedule-slots")
async def schedule_slots(vid: str, user: UserDep):
    """Posting time choices in the venue's own time: now, in 3 hours, or 3 PM on each of the next 6 days."""
    from routes.alerts import VENUE_TZ  # noqa: E402

    v = await db.venues.find_one({"id": vid}, {"_id": 0, "owner_id": 1})
    if not v or (user["role"] != "admin" and v.get("owner_id") != user["id"]):
        raise HTTPException(403, "Not your venue")
    now = datetime.now(timezone.utc)
    local = now.astimezone(VENUE_TZ)
    out = [{"key": "now", "label": "Now", "at": None, "full": None}]
    in3 = now + timedelta(hours=3)
    out.append({"key": "3h", "label": "In 3 hrs", "at": in3, "full": _vlabel(in3)})
    for i in range(1, 7):
        d = (local + timedelta(days=i)).replace(hour=15, minute=0, second=0, microsecond=0)
        out.append({"key": f"d{i}", "label": f"{'Tomorrow' if i == 1 else d.strftime('%a')} 3 PM", "at": d.astimezone(timezone.utc), "full": _vlabel(d)})
    return out


@router.get("/venues/{vid}/updates")
async def venue_updates(vid: str, me: MaybeUser):
    return await _updates({"venue_id": vid}, 10, me["id"] if me else None)


@router.get("/me/following/updates")
async def following_updates(user: UserDep):
    vids = [f["venue_id"] async for f in db.venue_follows.find({"user_id": user["id"]}, {"_id": 0, "venue_id": 1})]
    return await _updates({"venue_id": {"$in": vids}}, 30, user["id"]) if vids else []


@router.post("/venue-updates/{uid}/like")
async def like_update(uid: str, user: UserDep):
    res = await db.venue_updates.update_one({"id": uid, "deleted": False, "created_at": {"$lte": datetime.now(timezone.utc)}},
                                            {"$addToSet": {"likes": user["id"]}})
    if not res.matched_count:
        raise HTTPException(404, "Update not found")
    return await _one_update(uid, user["id"])


@router.delete("/venue-updates/{uid}/like")
async def unlike_update(uid: str, user: UserDep):
    res = await db.venue_updates.update_one({"id": uid, "deleted": False}, {"$pull": {"likes": user["id"]}})
    if not res.matched_count:
        raise HTTPException(404, "Update not found")
    return await _one_update(uid, user["id"])


class ReplyIn(BaseModel):
    text: str = Field(min_length=1, max_length=280)


@router.post("/venue-updates/{uid}/replies", status_code=201)
async def reply_update(uid: str, body: ReplyIn, user: UserDep):
    u = await db.venue_updates.find_one({"id": uid, "deleted": False, "created_at": {"$lte": datetime.now(timezone.utc)}},
                                        {"_id": 0, "venue_id": 1, "by": 1, "text": 1})
    if not u:
        raise HTTPException(404, "Update not found")
    reply = {"id": str(uuid.uuid4()), "user_id": user["id"], "name": (user.get("full_name") or "Guest").split(" ")[0],
             "text": body.text.strip(), "created_at": datetime.now(timezone.utc)}
    await db.venue_updates.update_one({"id": uid}, {"$push": {"replies": reply}})
    v = await db.venues.find_one({"id": u["venue_id"]}, {"_id": 0, "owner_id": 1})
    if v and v.get("owner_id") and v.get("owner_id") != user["id"]:
        notify([v.get("owner_id")], f"{reply['name']} replied to your update", reply["text"][:80], f"/venue/{u['venue_id']}",
               key=f"upr-{reply['id']}", kind="updates")
    return await _one_update(uid, user["id"])


@router.delete("/venue-updates/{uid}/replies/{rid}")
async def delete_reply(uid: str, rid: str, user: UserDep):
    """Authors (or the venue owner / admin) can hide a reply."""
    u = await db.venue_updates.find_one({"id": uid, "deleted": False}, {"_id": 0, "venue_id": 1, "replies": 1})
    r = next((x for x in (u or {}).get("replies") or [] if x["id"] == rid), None)
    if not r:
        raise HTTPException(404, "Reply not found")
    v = await db.venues.find_one({"id": u["venue_id"]}, {"_id": 0, "owner_id": 1})
    if user["id"] != r["user_id"] and user["role"] != "admin" and (v or {}).get("owner_id") != user["id"]:
        raise HTTPException(403, "Not your reply")
    await db.venue_updates.update_one({"id": uid, "replies.id": rid}, {"$set": {"replies.$.deleted": True}})  # soft delete
    return await _one_update(uid, user["id"])


async def _one_update(uid: str, me: str) -> dict:
    u = await db.venue_updates.find_one({"id": uid, "deleted": False}, {"_id": 0})
    if not u:
        raise HTTPException(404, "Update not found")
    v = await db.venues.find_one({"id": u["venue_id"]}, {"_id": 0, "name": 1, "image_url": 1}) or {}
    return _update_out(u, v, me)


# ---------- Rewards wallet ----------

@router.get("/me/wallet")
async def my_wallet(user: UserDep):
    """Unused regulars rewards + birthday perks offered on the member's upcoming tickets."""
    now = datetime.now(timezone.utc)
    rewards = await db.regular_rewards.find({"user_id": user["id"], **_live_reward(now)}, {"_id": 0}).sort("created_at", -1).to_list(50)
    perks = await db.tickets.find({"user_id": user["id"], "birthday_perk": {"$ne": None}, "status": {"$nin": ["cancelled", "refunded"]}}, {"_id": 0, "id": 1, "event_id": 1, "birthday_perk": 1}).to_list(50)
    eids = list({p["event_id"] for p in perks})
    evs = {e["id"]: e async for e in db.events.find({"id": {"$in": eids}}, {"_id": 0, "id": 1, "title": 1, "date": 1, "venue_id": 1, "venue_name": 1})}
    vids = list({r["venue_id"] for r in rewards})
    venues = {v["id"]: v async for v in db.venues.find({"id": {"$in": vids}}, {"_id": 0, "id": 1, "name": 1, "image_url": 1})}
    utc = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
    out = [{"kind": "regular", "id": (r.get("event_id") or r.get("kind") or "") + r["venue_id"], "venue_id": r["venue_id"],
            "venue_name": venues.get(r["venue_id"], {}).get("name", "Venue"), "perk": r["perk"],
            "title": f"Free {r['perk']} on your next visit", "created_at": r["created_at"], "ticket_id": None, "note": r.get("note"), "source": r.get("kind") or "regulars",
            "expires_at": r.get("expires_at") or r["created_at"] + timedelta(days=REWARD_DAYS)} for r in rewards]
    for p in perks:
        e = evs.get(p["event_id"])
        if not e or utc(e["date"]) < now - timedelta(hours=12):
            continue  # that night is over
        perk = p["birthday_perk"]["perk"]
        out.append({"kind": "birthday", "id": p["id"], "venue_id": e["venue_id"], "venue_name": e.get("venue_name", ""), "perk": perk,
                    "title": f"Birthday {'bottle' if perk == 'bottle' else 'free entry'} · {e['title']}", "created_at": p["birthday_perk"]["at"],
                    "ticket_id": p["id"], "date": e["date"]})
    return out


@router.get("/host/updates/insights")
async def updates_insights(user: UserDep):
    """This month's best-performing updates across the host's venues (likes + replies)."""
    if user["role"] not in ("venue_owner", "admin"):
        raise HTTPException(403, "Hosts only")
    from routes.alerts import VENUE_TZ  # noqa: E402

    local = datetime.now(timezone.utc).astimezone(VENUE_TZ)  # the venue's calendar month
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    vq = {} if user["role"] == "admin" else {"owner_id": user["id"]}
    venues = {v["id"]: v async for v in db.venues.find(vq, {"_id": 0, "id": 1, "name": 1, "image_url": 1})}
    rows = await db.venue_updates.find({"venue_id": {"$in": list(venues)}, "deleted": False,
                                        "created_at": {"$gte": start, "$lte": datetime.now(timezone.utc)}},
                                       {"_id": 0}).to_list(None)
    outs = [_update_out(r, venues[r["venue_id"]]) for r in rows]
    for o in outs:
        o["score"] = o["likes"] + 2 * o["reply_count"]
    outs.sort(key=lambda o: o["created_at"], reverse=True)  # ties: newest first
    outs.sort(key=lambda o: -o["score"])
    return {"month": local.strftime("%B %Y"), "posts": len(outs), "likes": sum(o["likes"] for o in outs),
            "replies": sum(o["reply_count"] for o in outs), "top": [{k: o[k] for k in ("id", "venue_id", "venue_name", "text", "image_url", "created_at",
                                                                                       "likes", "reply_count", "score")} for o in outs[:5]]}


# ---------- Reward expiry reminders ----------

async def send_reward_reminders(now: Optional[datetime] = None) -> int:
    """Push members once, ~3 days before an unused regulars reward expires."""
    now = now or datetime.now(timezone.utc)
    soon = now + timedelta(days=REMIND_DAYS)
    n = 0
    q = {**_live_reward(now), "expiry_reminded": {"$ne": True}}
    q["$or"] = [{"expires_at": {"$gt": now, "$lte": soon}},
                {"expires_at": {"$exists": False}, "created_at": {"$gt": now - timedelta(days=REWARD_DAYS), "$lte": soon - timedelta(days=REWARD_DAYS)}}]
    async for r in db.regular_rewards.find(q, {"_id": 0}):
        if not (await db.regular_rewards.update_one({"venue_id": r["venue_id"], "user_id": r["user_id"], "used": False, "expiry_reminded": {"$ne": True}},
                                                    {"$set": {"expiry_reminded": True}})).modified_count:
            continue
        v = await db.venues.find_one({"id": r["venue_id"]}, {"_id": 0, "name": 1}) or {}
        exp = r.get("expires_at") or r["created_at"] + timedelta(days=REWARD_DAYS)
        exp = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
        days = max(1, round((exp - now).total_seconds() / 86400))
        notify([r["user_id"]], "Your reward is about to expire ⏳", f"Your {REWARD_TEXT[r['perk']]} at {v.get('name', 'the venue')} expires in {days} day{'s' if days > 1 else ''}",
               "/wallet", key=f"rexp-{r['venue_id']}-{r['user_id']}", kind="updates")
        n += 1
    return n


# ---------- Monday host digest ----------

async def _digest(vq: dict, now: datetime) -> Optional[dict]:
    """Last 7 days for the venues matching vq: followers gained, top update, best-selling night."""
    since = now - timedelta(days=7)
    venues = {v["id"]: v async for v in db.venues.find(vq, {"_id": 0, "id": 1, "name": 1, "image_url": 1})}
    if not venues:
        return None
    vids = list(venues)
    gained = await db.venue_follows.count_documents({"venue_id": {"$in": vids}, "created_at": {"$gte": since}})
    total = await db.venue_follows.count_documents({"venue_id": {"$in": vids}})
    ups = [_update_out(u, venues[u["venue_id"]]) for u in await db.venue_updates.find(
        {"venue_id": {"$in": vids}, "deleted": False, "created_at": {"$gte": since, "$lte": now}}, {"_id": 0}).to_list(None)]
    top = max(ups, key=lambda o: (o["likes"] + 2 * o["reply_count"], o["created_at"]), default=None)
    best = await db.events.find({"venue_id": {"$in": vids}, "date": {"$gte": since, "$lte": now}, "tickets_sold": {"$gt": 0}},
                                {"_id": 0, "id": 1, "title": 1, "date": 1, "tickets_sold": 1, "venue_name": 1}).sort("tickets_sold", -1).to_list(1)
    return {"venues": [v["name"] for v in venues.values()], "since": since, "followers_gained": gained, "followers_total": total,
            "updates_posted": len(ups),
            "top_update": {k: top[k] for k in ("id", "venue_id", "venue_name", "text", "likes", "reply_count", "created_at")} if top else None,
            "best_night": best[0] if best else None}


@router.get("/host/digest")
async def host_digest(user: UserDep):
    """The Monday digest, live in Host Studio (rolling last 7 days)."""
    if user["role"] not in ("venue_owner", "admin"):
        raise HTTPException(403, "Hosts only")
    return await _digest({} if user["role"] == "admin" else {"owner_id": user["id"]}, datetime.now(timezone.utc))


async def send_host_digest(now: Optional[datetime] = None) -> int:
    """Mondays from 9am venue time: email each host followers gained, top update and best-selling night of the last 7 days."""
    from html import escape

    from routes.alerts import VENUE_TZ  # noqa: E402
    from routes.engage import wants  # noqa: E402
    from routes.notify import background  # noqa: E402
    from services.emailer import send_email  # noqa: E402

    now = now or datetime.now(timezone.utc)
    local = now.astimezone(VENUE_TZ)
    if local.weekday() != 0 or local.hour < 9:
        return 0
    week = local.strftime("%G-W%V")
    sent = 0
    async for host in db.users.find({"role": {"$in": ["venue_owner", "admin"]}, "host_digest_week": {"$ne": week}}, {"_id": 0}):
        if not (await db.users.update_one({"id": host["id"], "host_digest_week": {"$ne": week}}, {"$set": {"host_digest_week": week}})).modified_count:
            continue
        if not host.get("email") or not wants(host, "summary"):
            continue
        d = await _digest({"owner_id": host["id"]}, now)
        if not d:
            continue
        venues, gained, total, top, b = d["venues"], d["followers_gained"], d["followers_total"], d["top_update"], d["best_night"]
        rows = [f"<li><b>{gained}</b> new follower{'s' if gained != 1 else ''} ({total} total)</li>"]
        rows.append(f"<li>Top update: “{escape(top['text'][:120])}” · ♥ {top['likes']} · 💬 {top['reply_count']}</li>" if top
                    else "<li>No updates posted this week — a quick post before your next party keeps followers excited.</li>")
        rows.append(f"<li>Best-selling night: <b>{escape(b['title'])}</b> · {b.get('tickets_sold', 0)} tickets</li>" if b
                    else "<li>No tickets sold last week.</li>")
        html = (f"<div style='font-family:Arial,sans-serif;color:#111;padding:24px'><h2>Your week at {escape(', '.join(venues))}</h2>"
                f"<ul style='line-height:1.7'>{''.join(rows)}</ul><p>Open Host Studio in Nocturne for the full picture.</p>"
                "<p style='font-size:12px;color:#888'>Turn this off under Profile → Notifications → Night summaries.</p></div>")
        background(send_email(to=host["email"], subject=f"Your Nocturne week: +{gained} followers", html=html))
        sent += 1
    return sent


# ---------- Post before the party ----------

def _suggest_text(ev: dict, lead: str = "Tomorrow night") -> str:
    from routes.alerts import VENUE_TZ  # noqa: E402

    start = ev["date"] if ev["date"].tzinfo else ev["date"].replace(tzinfo=timezone.utc)
    doors = ev.get("doors_at")
    doors = doors and (doors if doors.tzinfo else doors.replace(tzinfo=timezone.utc))
    t = lambda d: d.astimezone(VENUE_TZ).strftime("%-I:%M %p").replace(":00", "")  # noqa: E731
    price = f"Tickets from ${ev['price']:.0f}" if ev.get("price") else "Free entry"
    when = f"doors {t(doors)}" if doors else f"starts {t(start)}"
    left = max(0, (ev.get("capacity") or 0) - (ev.get("tickets_sold") or 0))
    hurry = f" Only {left} spots left!" if 0 < left <= 25 else ""
    return f"{lead}: {ev['title']} 🎉 {when}. {price} — grab yours in the app.{hurry}"[:280]


@router.get("/host/update-suggestions")
async def update_suggestions(user: UserDep):
    """Ready-made 'tomorrow night' posts for parties in the next 7 days that don't have one yet,
    timed for 3 PM venue time the day before (or now, if that's already passed)."""
    if user["role"] not in ("venue_owner", "admin"):
        raise HTTPException(403, "Hosts only")
    vq = {} if user["role"] == "admin" else {"owner_id": user["id"]}
    venues = {v["id"]: v async for v in db.venues.find(vq, {"_id": 0, "id": 1, "auto_party_posts": 1})}
    out = await _suggestions(list(venues), datetime.now(timezone.utc))
    for s in out:
        s["auto"] = bool(venues[s["venue_id"]].get("auto_party_posts"))
    return out


async def _suggestions(vids: list, now: datetime) -> list:
    from routes.alerts import VENUE_TZ  # noqa: E402

    evs = await db.events.find({"venue_id": {"$in": vids}, "date": {"$gt": now, "$lte": now + timedelta(days=7)},
                                "status": {"$nin": ["cancelled", "draft"]}}, {"_id": 0}).sort("date", 1).to_list(20)
    done = {u["event_id"] async for u in db.venue_updates.find({"event_id": {"$in": [e["id"] for e in evs]}, "deleted": False}, {"_id": 0, "event_id": 1})}
    out = []
    for e in evs:
        if e["id"] in done:
            continue
        start = e["date"] if e["date"].tzinfo else e["date"].replace(tzinfo=timezone.utc)
        local = start.astimezone(VENUE_TZ)
        post = (local - timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        later = post > now + timedelta(minutes=5)
        today = local.date() == now.astimezone(VENUE_TZ).date()
        night = local.hour >= 17 or local.hour < 5
        lead = ("Tomorrow night" if night else "Tomorrow") if later or not today else ("Tonight" if night else "Today")
        out.append({"event_id": e["id"], "venue_id": e["venue_id"], "title": e["title"], "date": start,
                    "text": _suggest_text(e, lead), "publish_at": post if later else None,
                    "publish_label": post.astimezone(VENUE_TZ).strftime("%a %-I %p") if later else None,
                    "image_url": e.get("image_url") if (e.get("image_url") or "").startswith("https://") else None})
    return out


class AutoIn(BaseModel):
    on: bool


@router.put("/host/venues/{vid}/auto-posts")
async def set_auto_posts(vid: str, body: AutoIn, user: UserDep):
    """One switch: post the ready-made update automatically at 3 PM venue time the day before every party."""
    v = await db.venues.find_one({"id": vid}, {"_id": 0, "owner_id": 1})
    if not v or (user["role"] != "admin" and v.get("owner_id") != user["id"]):
        raise HTTPException(403, "Not your venue")
    await db.venues.update_one({"id": vid}, {"$set": {"auto_party_posts": body.on}})
    return {"venue_id": vid, "auto_party_posts": body.on}


async def send_auto_party_posts(now: Optional[datetime] = None) -> int:
    """For venues with auto posts on: once a party's afternoon-before slot arrives, post its suggestion (cover photo included)."""
    now = now or datetime.now(timezone.utc)
    venues = {v["id"]: v async for v in db.venues.find({"auto_party_posts": True}, {"_id": 0, "id": 1, "owner_id": 1})}
    if not venues:
        return 0
    n = 0
    for s in await _suggestions(list(venues), now):
        if s["publish_at"] is not None:
            continue  # its slot hasn't arrived yet
        # one post per party, even if two loops overlap
        if await db.venue_updates.find_one({"event_id": s["event_id"], "deleted": False}, {"_id": 1}):
            continue
        try:
            await db.venue_updates.insert_one({"id": str(uuid.uuid4()), "venue_id": s["venue_id"], "text": s["text"], "image_url": s["image_url"],
                                               "by": venues[s["venue_id"]].get("owner_id"), "deleted": False, "created_at": now,
                                               "scheduled": False, "event_id": s["event_id"], "auto": True})
        except DuplicateKeyError:
            continue  # an overlapping run already auto-posted this party
        n += 1
    return n


# ---------- Party post performance ----------

@router.get("/host/party-post-stats")
async def party_post_stats(user: UserDep):
    """For each live party post (last 60 days): tickets bought for that party after the post went out, and how many by followers."""
    if user["role"] not in ("venue_owner", "admin"):
        raise HTTPException(403, "Hosts only")
    now = datetime.now(timezone.utc)
    vq = {} if user["role"] == "admin" else {"owner_id": user["id"]}
    vids = [v["id"] async for v in db.venues.find(vq, {"_id": 0, "id": 1})]
    ups = await db.venue_updates.find({"venue_id": {"$in": vids}, "deleted": False, "event_id": {"$exists": True},
                                       "created_at": {"$gte": now - timedelta(days=60), "$lte": now}}, {"_id": 0}).sort("created_at", -1).to_list(20)
    evs = {e["id"]: e async for e in db.events.find({"id": {"$in": [u["event_id"] for u in ups]}},
                                                    {"_id": 0, "id": 1, "title": 1, "date": 1, "tickets_sold": 1})}
    utc = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
    fans_by: dict = {}
    async for f in db.venue_follows.find({"venue_id": {"$in": list({u["venue_id"] for u in ups})}}, {"_id": 0, "venue_id": 1, "user_id": 1}):
        fans_by.setdefault(f["venue_id"], set()).add(f["user_id"])
    out = []
    for u in ups:
        e = evs.get(u["event_id"])
        if not e:
            continue
        fans = fans_by.get(u["venue_id"], set())
        tickets, buyers, from_followers = 0, set(), 0
        async for t in db.tickets.find({"event_id": e["id"], "status": {"$nin": ["cancelled", "refunded"]},
                                        "created_at": {"$gte": u["created_at"], "$lte": utc(e["date"]) + timedelta(hours=6)}},
                                       {"_id": 0, "user_id": 1, "quantity": 1}):
            q = t.get("quantity") or 1
            tickets += q
            buyers.add(t["user_id"])
            from_followers += q if t["user_id"] in fans else 0
        o = _update_out(u, {})
        out.append({"update_id": u["id"], "event_id": e["id"], "title": e["title"], "date": e["date"], "text": u["text"],
                    "posted_at": u["created_at"], "auto": bool(u.get("auto")), "tickets_after": tickets, "buyers": len(buyers),
                    "from_followers": from_followers, "event_tickets": e.get("tickets_sold", 0), "likes": o["likes"], "replies": o["reply_count"]})
    return out


# ---------- Follower insights ----------

@router.get("/host/follower-insights")
async def follower_insights(user: UserDep):
    """Which parties brought the most new followers (last 90 days). A follow counts for the party the guest
    attended up to 7 days before following, otherwise the venue's party nearest before the follow (within 3 days)."""
    if user["role"] not in ("venue_owner", "admin"):
        raise HTTPException(403, "Hosts only")
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=90)
    vq = {} if user["role"] == "admin" else {"owner_id": user["id"]}
    vids = [v["id"] async for v in db.venues.find(vq, {"_id": 0, "id": 1})]
    evs, follows, picks = await _attribute_follows(vids, since, now)
    thanked_before = {(r["venue_id"], r["user_id"]) async for r in db.regular_rewards.find(
        {"venue_id": {"$in": vids}, "kind": "follow_thanks"}, {"_id": 0, "venue_id": 1, "user_id": 1})}
    counts: dict = {}
    unthanked: dict = {}
    unattributed = 0
    for f, pick in zip(follows, picks):
        if pick:
            counts[pick] = counts.get(pick, 0) + 1
            if not f.get("thanked") and (f["venue_id"], f["user_id"]) not in thanked_before:
                unthanked[pick] = unthanked.get(pick, 0) + 1
        else:
            unattributed += 1
    evmap = {e["id"]: e for e in evs}
    top = sorted(counts.items(), key=lambda kv: (-kv[1], -evmap[kv[0]]["date"].timestamp()))[:5]
    return {"total": len(follows), "other": unattributed,
            "parties": [{"event_id": k, "title": evmap[k]["title"], "venue_name": evmap[k].get("venue_name", ""), "date": evmap[k]["date"], "followers": n,
                         "unthanked": unthanked.get(k, 0)}
                        for k, n in top]}


async def _attribute_follows(vids: list, since: datetime, now: datetime):
    """Each follow since `since` -> the party that won it: one the follower held a ticket for up to 7 days before,
    else the venue's party nearest before the follow (within 3 days, 12h grace). Returns (events, follows, event ids|None)."""
    evs = await db.events.find({"venue_id": {"$in": vids}, "date": {"$gte": since - timedelta(days=7), "$lte": now}},
                               {"_id": 0, "id": 1, "title": 1, "date": 1, "venue_id": 1, "venue_name": 1}).to_list(None)
    utc = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
    by_venue: dict = {}
    for e in evs:
        e["date"] = utc(e["date"])
        by_venue.setdefault(e["venue_id"], []).append(e)
    follows = await db.venue_follows.find({"venue_id": {"$in": vids}, "created_at": {"$gte": since}}, {"_id": 0}).to_list(None)
    held = {}
    async for t in db.tickets.find({"event_id": {"$in": [e["id"] for e in evs]}, "user_id": {"$in": list({f["user_id"] for f in follows})},
                                    "status": {"$nin": ["cancelled", "refunded"]}}, {"_id": 0, "event_id": 1, "user_id": 1}):
        held.setdefault(t["user_id"], set()).add(t["event_id"])
    picks = []
    for f in follows:
        at = utc(f["created_at"])
        before = sorted([e for e in by_venue.get(f["venue_id"], []) if e["date"] - timedelta(hours=12) <= at], key=lambda e: e["date"], reverse=True)
        mine = [e for e in before if e["id"] in held.get(f["user_id"], ()) and at - e["date"] <= timedelta(days=7)]
        near = [e for e in before if at - e["date"] <= timedelta(days=3)]
        pick = (mine or near or [None])[0]
        picks.append(pick["id"] if pick else None)
    return evs, follows, picks


class ThankIn(RewardIn):
    top: int = 0  # unused here


@router.post("/host/events/{eid}/thank-followers")
async def thank_followers(eid: str, user: UserDep, body: Optional[ThankIn] = None):
    """One tap: everyone who followed the venue because of this party gets a thank-you and a free drink on their next visit."""
    from routes.features import _own_event  # noqa: E402

    ev = await _own_event(eid, user)
    now = datetime.now(timezone.utc)
    evd = ev["date"] if ev["date"].tzinfo else ev["date"].replace(tzinfo=timezone.utc)
    if evd > now + timedelta(hours=12):
        raise HTTPException(400, "Thank followers after the party")
    _, follows, picks = await _attribute_follows([ev["venue_id"]], evd - timedelta(hours=12), now)
    # someone who unfollows and re-follows isn't thanked (or given a drink) twice
    before = {r["user_id"] async for r in db.regular_rewards.find({"venue_id": ev["venue_id"], "kind": "follow_thanks"}, {"_id": 0, "user_id": 1})}
    targets = [f for f, p in zip(follows, picks) if p == eid and not f.get("thanked") and f["user_id"] not in before]
    await db.regular_rewards.update_many(
        {"venue_id": ev["venue_id"], "used": False, "$or": [{"expires_at": {"$lte": now}},
                                                          {"expires_at": {"$exists": False}, "created_at": {"$lte": now - timedelta(days=REWARD_DAYS)}}]},
        {"$set": {"used": True, "expired": True}})
    perk = body.perk if body else "drink"
    note = (body.note if body else None) or "Thanks for following us!"
    sent, had = [], []
    for f in targets:
        claimed = await db.venue_follows.update_one({"venue_id": ev["venue_id"], "user_id": f["user_id"], "thanked": {"$ne": True}},
                                                    {"$set": {"thanked": True, "thanked_event": eid, "thanked_at": now}})
        if not claimed.modified_count:
            continue  # a second tap raced this one
        try:
            res = await db.regular_rewards.update_one(
                {"venue_id": ev["venue_id"], "user_id": f["user_id"], "used": False},
                {"$setOnInsert": {"perk": perk, "event_id": eid, "by": user["id"], "created_at": now, "kind": "follow_thanks",
                                  "expires_at": now + timedelta(days=REWARD_DAYS), "note": note}}, upsert=True)
        except DuplicateKeyError:
            res = None
        if res is not None and res.upserted_id is not None:
            sent.append(f["user_id"])
        else:
            had.append(f["user_id"])  # thanked, but they already hold an unused reward here
    title = f"Thanks for following {ev.get('venue_name', 'us')} 🥂"
    if sent:
        notify(sent, title, f"Loved having you at {ev['title']} — {'your next drink is on us' if perk == 'drink' else 'free entry on your next visit'} · “{note}”", "/wallet",
               key=f"fthanks-{eid}-{now.timestamp():.0f}", kind="updates")
    if had:
        notify(had, title, f"Loved having you at {ev['title']} — “{note}”", f"/venue/{ev['venue_id']}",
               key=f"fthanks2-{eid}-{now.timestamp():.0f}", kind="updates")
    return {"thanked": len(sent) + len(had), "drinks": len(sent), "already_had_reward": len(had)}


# ---------- Welcome gift results ----------

@router.get("/host/welcome-results")
async def welcome_results(user: UserDep):
    """Per venue: welcome gifts sent to new followers, how many were used, and how many of those followers came to a party."""
    if user["role"] not in ("venue_owner", "admin"):
        raise HTTPException(403, "Hosts only")
    vq = {} if user["role"] == "admin" else {"owner_id": user["id"]}
    venues = await db.venues.find(vq, {"_id": 0, "id": 1, "name": 1, "welcome_perk": 1}).to_list(None)
    out = []
    for v in venues:
        gifts = await db.regular_rewards.find({"venue_id": v["id"], "kind": "welcome"}, {"_id": 0}).to_list(None)
        if not gifts and v.get("welcome_perk") not in REWARD_TEXT:
            continue
        uids = list({g["user_id"] for g in gifts})
        used = sum(1 for g in gifts if g.get("used") and not g.get("expired"))
        eids = [e["id"] async for e in db.events.find({"venue_id": v["id"]}, {"_id": 0, "id": 1})]
        since = {g["user_id"]: g["created_at"] for g in gifts}
        utc = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
        # only visits after the gift went out count (a regular who follows later isn't "won" by the gift)
        came = len({t["user_id"] async for t in db.tickets.find(
            {"event_id": {"$in": eids}, "user_id": {"$in": uids}, "checked_in": True}, {"_id": 0, "user_id": 1, "checked_in_at": 1})
            if t.get("checked_in_at") and utc(t["checked_in_at"]) >= utc(since[t["user_id"]])}) if uids else 0
        n = len(gifts)
        out.append({"venue_id": v["id"], "venue_name": v["name"], "perk": v.get("welcome_perk") or None, "gifts": n, "used": used,
                    "came": came, "used_rate": round(used / n * 100) if n else None, "came_rate": round(came / n * 100) if n else None})
    return out


# ---------- New-follower nudges ----------

NUDGE_AFTER = timedelta(days=3)


async def send_first_party_nudges(now: Optional[datetime] = None) -> int:
    """A few days after someone follows, remind them of the venue's next party (once per follow, skipped if they already have a ticket)."""
    now = now or datetime.now(timezone.utc)
    n = 0
    q = {"created_at": {"$lte": now - NUDGE_AFTER, "$gte": now - NUDGE_AFTER - timedelta(days=7)}, "nudged": {"$ne": True}}
    async for f in db.venue_follows.find(q, {"_id": 0}):
        ev = await db.events.find_one({"venue_id": f["venue_id"], "date": {"$gt": now, "$lte": now + timedelta(days=14)},
                                       "status": {"$nin": ["cancelled", "draft"]}}, {"_id": 0}, sort=[("date", 1)])
        if not ev:
            continue  # no party yet; retried on later runs while the follow is under 10 days old
        if not (await db.venue_follows.update_one({"venue_id": f["venue_id"], "user_id": f["user_id"], "nudged": {"$ne": True}},
                                                  {"$set": {"nudged": True, "nudged_at": now}})).modified_count:
            continue
        if await db.tickets.find_one({"event_id": ev["id"], "user_id": f["user_id"], "status": {"$nin": ["cancelled", "refunded"]}}, {"_id": 1}):
            continue
        from routes.alerts import VENUE_TZ  # noqa: E402

        when = (ev["date"] if ev["date"].tzinfo else ev["date"].replace(tzinfo=timezone.utc)).astimezone(VENUE_TZ).strftime("%a %b %-d, %-I:%M %p")
        gift = await db.regular_rewards.find_one({"venue_id": f["venue_id"], "user_id": f["user_id"], "kind": "welcome", **_live_reward(now)}, {"_id": 0, "perk": 1})
        extra = f" — your welcome {REWARD_TEXT[gift['perk']].replace('a ', '')} is waiting" if gift else ""
        notify([f["user_id"]], f"Your first night at {ev.get('venue_name', 'the venue')}? 🎉", f"{ev['title']} · {when}{extra}",
               f"/event/{ev['id']}", key=f"nudge-{f['venue_id']}-{f['user_id']}", kind="updates")
        n += 1
    return n


GIFT_DAY_FROM_HOUR = 12  # party-day reminder from noon venue time


async def send_gift_day_reminders(now: Optional[datetime] = None) -> int:
    """On a party's day, remind followers holding an unused welcome gift at that venue (once per gift)."""
    from routes.alerts import VENUE_TZ  # noqa: E402

    now = now or datetime.now(timezone.utc)
    local = now.astimezone(VENUE_TZ)
    if local.hour < GIFT_DAY_FROM_HOUR:
        return 0
    end = local.replace(hour=23, minute=59, second=59).astimezone(timezone.utc) + timedelta(hours=5)  # tonight incl. after-midnight starts
    n = 0
    async for ev in db.events.find({"date": {"$gt": now, "$lte": end}, "status": {"$nin": ["cancelled", "draft"]}}, {"_id": 0}).sort("date", 1):
        start = (ev["date"] if ev["date"].tzinfo else ev["date"].replace(tzinfo=timezone.utc)).astimezone(VENUE_TZ)
        if start.date() != local.date() and not (start.date() == (local + timedelta(days=1)).date() and start.hour < 5):
            continue
        async for g in db.regular_rewards.find({"venue_id": ev["venue_id"], "kind": "welcome", "gift_day_reminded": {"$ne": True}, **_live_reward(now)}, {"_id": 0}):
            if not (await db.regular_rewards.update_one({"venue_id": g["venue_id"], "user_id": g["user_id"], "used": False, "gift_day_reminded": {"$ne": True}},
                                                        {"$set": {"gift_day_reminded": True}})).modified_count:
                continue
            notify([g["user_id"]], f"Tonight at {ev.get('venue_name', 'the venue')} 🎁",
                   f"Your welcome gift — {REWARD_TEXT[g['perk']]} — is still unused. {ev['title']} starts {start.strftime('%-I:%M %p')}.",
                   f"/event/{ev['id']}", key=f"giftday-{g['venue_id']}-{g['user_id']}", kind="updates")
            n += 1
    return n


# ---------- Bring a friend: share your welcome gift ----------

GIFT_FRIENDS = 3  # friends per member per venue


def _base(request: Request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    return f"{request.headers.get('x-forwarded-proto') or 'https'}://{host}" if host else str(request.base_url).rstrip("/")


@router.post("/me/gift-invite/{vid}")
async def gift_invite(vid: str, request: Request, user: UserDep):
    """A member who got this venue's welcome gift gets a link; up to 3 friends who open it get the same gift."""
    if not await db.regular_rewards.find_one({"venue_id": vid, "user_id": user["id"], "kind": "welcome"}, {"_id": 1}):
        raise HTTPException(403, "Only members who got this venue's welcome gift can share it")
    try:
        await db.gift_invites.update_one({"venue_id": vid, "from_user": user["id"]},
                                         {"$setOnInsert": {"code": uuid.uuid4().hex[:10].upper(), "claims": [], "created_at": datetime.now(timezone.utc)}},
                                         upsert=True)
    except DuplicateKeyError:
        pass
    inv = await db.gift_invites.find_one({"venue_id": vid, "from_user": user["id"]}, {"_id": 0})
    return {"code": inv["code"], "url": f"{_base(request)}/api/gift/{inv['code']}", "remaining": GIFT_FRIENDS - len(inv["claims"])}


async def _invite(code: str) -> tuple:
    inv = await db.gift_invites.find_one({"code": "".join(c for c in code.upper() if c.isalnum())[:16]}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Gift link not found")
    v = await db.venues.find_one({"id": inv["venue_id"]}, {"_id": 0, "id": 1, "name": 1, "image_url": 1, "city": 1, "welcome_perk": 1}) or {}
    sender = await db.users.find_one({"id": inv["from_user"]}, {"_id": 0, "full_name": 1}) or {}
    return inv, v, (sender.get("full_name") or "A friend").split(" ")[0]


@router.get("/gift-invites/{code}")
async def gift_invite_info(code: str):
    inv, v, name = await _invite(code)
    perk = v.get("welcome_perk")
    return {"venue_id": v.get("id"), "venue_name": v.get("name"), "from_name": name, "perk": perk if perk in REWARD_TEXT else None,
            "remaining": max(0, GIFT_FRIENDS - len(inv["claims"]))}


@router.post("/gift-invites/{code}/claim")
async def claim_gift(code: str, user: UserDep):
    """The friend follows the venue and gets the welcome gift (once per member per venue, never their own link)."""
    inv, v, name = await _invite(code)
    perk = v.get("welcome_perk")
    if inv["from_user"] == user["id"]:
        raise HTTPException(400, "Share this link with a friend — it's yours")
    if perk not in REWARD_TEXT:
        raise HTTPException(400, "This venue isn't offering a welcome gift right now")
    res = await db.gift_invites.update_one({"code": inv["code"], f"claims.{GIFT_FRIENDS - 1}": {"$exists": False}, "claims": {"$ne": user["id"]}},
                                           {"$push": {"claims": user["id"]}})
    if not res.modified_count:
        fresh = await db.gift_invites.find_one({"code": inv["code"]}, {"_id": 0, "claims": 1})
        raise HTTPException(400, "You already claimed this gift" if user["id"] in fresh["claims"] else "All the gifts on this link are taken")
    now = datetime.now(timezone.utc)
    try:  # their welcome (gift) at this venue — only ever once
        await db.venue_welcomes.insert_one({"venue_id": v["id"], "user_id": user["id"], "created_at": now, "via": inv["code"]})
    except DuplicateKeyError:
        await db.gift_invites.update_one({"code": inv["code"]}, {"$pull": {"claims": user["id"]}})
        raise HTTPException(400, "You've already had this venue's welcome gift")
    try:
        await db.venue_follows.update_one({"venue_id": v["id"], "user_id": user["id"]}, {"$setOnInsert": {"created_at": now}}, upsert=True)
    except DuplicateKeyError:
        pass
    try:
        await db.regular_rewards.update_one(
            {"venue_id": v["id"], "user_id": user["id"], "used": False},
            {"$setOnInsert": {"perk": perk, "event_id": None, "by": inv["from_user"], "created_at": now, "kind": "welcome",
                              "expires_at": now + timedelta(days=REWARD_DAYS), "note": f"A gift from {name}"}}, upsert=True)
    except DuplicateKeyError:
        pass
    me = (user.get("full_name") or "Your friend").split(" ")[0]
    notify([user["id"]], f"{name}'s gift: {REWARD_TEXT[perk]} at {v['name']} 🎁", "It's in your wallet — show it at the door.", "/wallet",
           key=f"giftclaim-{inv['code']}-{user['id']}", kind="updates")
    notify([inv["from_user"]], f"{me} claimed your gift 🥂", f"You're both set for {v['name']} — go together!", f"/venue/{v['id']}",
           key=f"giftfrom-{inv['code']}-{user['id']}", kind="updates")
    return {"ok": True, "venue_id": v["id"], "perk": perk}


@router.get("/gift/{code}", response_class=HTMLResponse)
async def gift_page(code: str):
    """Public share page for a welcome-gift link."""
    from html import escape

    inv, v, name = await _invite(code)
    perk = REWARD_TEXT.get(v.get("welcome_perk"), "a welcome gift")
    left = max(0, GIFT_FRIENDS - len(inv["claims"]))
    t = escape(f"{name} sent you {perk} at {v.get('name', 'Nocturne')}")
    img = escape(v.get("image_url") or "")
    return HTMLResponse(
        f"<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'><title>{t}</title>"
        f"<meta property='og:title' content='{t}'><meta property='og:image' content='{img}'></head>"
        "<body style='margin:0;background:#0b0b0d;color:#eee;font-family:Arial,sans-serif'>"
        f"<img src='{img}' style='width:100%;max-height:300px;object-fit:cover'><div style='padding:20px'><h1 style='color:#d4af37'>{t} 🎁</h1>"
        + (f"<p>{left} gift{'s' if left != 1 else ''} left on this link. Open it in the Nocturne app and tap Claim — it lands in your wallet.</p>"
           f"<p><a href='frontend://venue/{escape(v.get('id', ''))}?gift={escape(inv['code'])}' style='display:inline-block;padding:14px 22px;border-radius:999px;"
           "background:#d4af37;color:#1a0a00;font-weight:bold;text-decoration:none'>Claim in Nocturne</a></p>" if left else "<p>All the gifts on this link are taken.</p>")
        + f"<p style='color:#888'>Gift code: {escape(inv['code'])}</p></div></body></html>")

