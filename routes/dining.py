"""Dining: restaurant grade checks, dinner reservations (with an optional club table after), and bakery/patisserie pickup slots."""
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from routes.features import AdminDep, HostDep
from routes.push import notify
from server import RESTAURANT_RX, current_user, db

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]

TIME_RX = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _day(s: str) -> date:
    try:
        d = date.fromisoformat(s)
    except ValueError:
        raise HTTPException(400, "Pick a valid date")
    today = (datetime.now(timezone.utc) - timedelta(hours=12)).date()  # tolerant of time zones
    if d < today or d > today + timedelta(days=60):
        raise HTTPException(400, "Pick a date within the next 60 days")
    return d


def _not_past(d: date, t: str) -> None:
    from routes.alerts import VENUE_TZ  # noqa: E402

    now = datetime.now(VENUE_TZ)
    if d.isoformat() == now.date().isoformat() and t <= now.strftime("%H:%M"):
        raise HTTPException(400, "That time has already passed — pick a later one")


def _time(s: str) -> str:
    if not TIME_RX.match(s):
        raise HTTPException(400, "Pick a valid time")
    return s


# ---------- Grade check (admin confirms A grades before the Restaurants board) ----------

@router.get("/admin/grade-checks")
async def grade_checks(_: AdminDep):
    """Restaurants waiting for their posted health grade to be confirmed."""
    return await db.venues.find({"health_grade": {"$in": ["A", "B", "C"]}, "grade_verified": False},
                                {"_id": 0, "id": 1, "name": 1, "city": 1, "category": 1, "health_grade": 1, "image_url": 1,
                                 "website": 1, "phone": 1, "grade_submitted_at": 1}).sort("grade_submitted_at", 1).to_list(100)


class GradeDecision(BaseModel):
    approve: bool


@router.post("/admin/venues/{vid}/grade")
async def decide_grade(vid: str, body: GradeDecision, _: AdminDep):
    v = await db.venues.find_one({"id": vid}, {"_id": 0, "owner_id": 1, "name": 1, "health_grade": 1})
    if not v or not v.get("health_grade"):
        raise HTTPException(404, "No grade to check")
    upd = {"grade_verified": True} if body.approve else {"grade_verified": False, "health_grade": ""}
    await db.venues.update_one({"id": vid}, {"$set": {**upd, "grade_checked_at": datetime.now(timezone.utc)}})
    if v.get("owner_id"):
        notify([v["owner_id"]], "Health grade confirmed ✓" if body.approve else "Health grade not confirmed",
               f"{v['name']} {'now appears on the Restaurants board' if body.approve and v['health_grade'] == 'A' else 'grade was confirmed' if body.approve else '— please re-submit with your current inspection grade'}.",
               f"/host/venue-info/{vid}", key=f"grade-{vid}-{body.approve}", kind="updates")
    return {"venue_id": vid, "grade_verified": body.approve}


# ---------- Dinner reservations ----------

class DinnerIn(BaseModel):
    date: str
    time: str
    party: int = Field(ge=2, le=12)
    note: Optional[str] = Field(default=None, max_length=200)
    event_id: Optional[str] = None  # "dinner then club": the party they're heading to after


def _dinner_out(d: dict) -> dict:
    return {"past": _dinner_at(d) <= datetime.now(timezone.utc), **{k: d.get(k) for k in ("id", "venue_id", "venue_name", "user_id", "guest_name", "date", "time", "party", "note",
                                  "status", "event_id", "event_title", "created_at", "reviewed", "deposit", "deposit_paid", "deposit_refund")}}


@router.post("/venues/{vid}/dinner", status_code=201)
async def reserve_dinner(vid: str, body: DinnerIn, user: UserDep):
    v = await db.venues.find_one({"id": vid}, {"_id": 0})
    if not v or not re.search(RESTAURANT_RX, v.get("category", ""), re.I):
        raise HTTPException(400, "Dinner reservations are for restaurants")
    d, t = _day(body.date), _time(body.time)
    _not_past(d, t)
    ev = None
    if body.event_id:
        ev = await db.events.find_one({"id": body.event_id}, {"_id": 0, "id": 1, "title": 1, "date": 1})
        if not ev:
            raise HTTPException(404, "Party not found")
    st = v.get("dinner_settings") or DEFAULT_DINNER
    if _closed(st, d):
        raise HTTPException(400, "The restaurant is closed that day — pick another")
    if t not in _dinner_times(st):
        raise HTTPException(400, f"Seatings are {st['open']}–{st['close']} on the half hour")
    deposit = _deposit(st, body.party)
    # atomic per-slot table counter (respects the owner's max tables per slot)
    slot = f"{vid}|{d.isoformat()}|{t}"
    try:
        await db.dinner_slots.update_one({"_id": slot, "n": {"$lt": st["max_tables"]}}, {"$inc": {"n": 1}}, upsert=True)
    except DuplicateKeyError:
        raise HTTPException(409, "That time is fully booked — pick another")
    if await db.dinners.find_one({"venue_id": vid, "user_id": user["id"], "date": d.isoformat(), "status": {"$in": ["pending_deposit", "requested", "confirmed"]}}, {"_id": 1}):
        await db.dinner_slots.update_one({"_id": slot}, {"$inc": {"n": -1}})
        raise HTTPException(400, "You already have a dinner here that night")
    doc = {"id": str(uuid.uuid4()), "venue_id": vid, "venue_name": v["name"], "owner_id": v.get("owner_id"), "user_id": user["id"],
           "guest_name": user.get("full_name"), "date": d.isoformat(), "time": t, "party": body.party, "note": (body.note or "").strip() or None,
           "status": "pending_deposit" if deposit else "requested" if v.get("owner_id") else "confirmed",  # curated: concierge confirms
           "deposit": deposit, "deposit_paid": False,
           "event_id": ev["id"] if ev else None, "event_title": ev["title"] if ev else None, "created_at": datetime.now(timezone.utc)}
    doc["active_key"] = f"{vid}|{user['id']}|{d.isoformat()}"  # unique while active (index) — blocks double-tap duplicates
    try:
        await db.dinners.insert_one(doc)
    except DuplicateKeyError:
        await db.dinner_slots.update_one({"_id": slot}, {"$inc": {"n": -1}})
        raise HTTPException(400, "You already have a dinner here that night")
    doc.pop("_id", None)
    if v.get("owner_id") and not deposit:
        notify([v["owner_id"]], f"New dinner request · {body.party} guests", f"{user.get('full_name', 'A guest')} · {d.strftime('%a %b %-d')} at {t}",
               "/host/dinners", key=f"dinner-{doc['id']}", kind="sales")
    return _dinner_out(doc)


@router.get("/me/dinners")
async def my_dinners(user: UserDep):
    rows = await db.dinners.find({"user_id": user["id"]}, {"_id": 0}).sort([("date", -1), ("time", -1)]).to_list(50)
    return [_dinner_out(r) for r in rows]


@router.post("/me/dinners/{did}/cancel")
async def cancel_dinner(did: str, user: UserDep):
    r = await db.dinners.find_one_and_update({"id": did, "user_id": user["id"], "status": {"$in": ["pending_deposit", "requested", "confirmed"]}},
                                             {"$set": {"status": "cancelled"}, "$unset": {"active_key": ""}}, {"_id": 0})
    if not r:
        raise HTTPException(404, "Reservation not found")
    await _free_dinner_slot(r)
    refund = None
    if r.get("deposit_paid"):
        if _dinner_at(r) - datetime.now(timezone.utc) >= timedelta(hours=24):
            refund = await _stripe_refund(r.get("payment_session"), {"dinner_id": did})
        else:
            refund = "kept"  # late cancellation: the restaurant keeps the deposit
        await db.dinners.update_one({"id": did}, {"$set": {"deposit_refund": refund}})
    if r.get("owner_id"):
        notify([r["owner_id"]], "Dinner cancelled", f"{r.get('guest_name')} · {r['date']} at {r['time']}", "/host/dinners",
               key=f"dinnercx-{did}", kind="sales")
    return {"ok": True, "deposit_refund": refund}


@router.get("/host/dinners")
async def host_dinners(user: HostDep):
    q = {} if user["role"] == "admin" else {"owner_id": user["id"]}
    since = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    rows = await db.dinners.find({**q, "date": {"$gte": since}}, {"_id": 0}).sort([("date", 1), ("time", 1)]).to_list(200)
    return [_dinner_out(r) for r in rows]


class DinnerDecision(BaseModel):
    status: Literal["confirmed", "declined"]


@router.post("/host/dinners/{did}/status")
async def decide_dinner(did: str, body: DinnerDecision, user: HostDep):
    q = {"id": did, "status": "requested"}
    if user["role"] != "admin":
        q["owner_id"] = user["id"]
    r = await db.dinners.find_one_and_update(q, {"$set": {"status": body.status}, **({"$unset": {"active_key": ""}} if body.status == "declined" else {})}, {"_id": 0})
    if not r:
        raise HTTPException(404, "Request not found")
    ok = body.status == "confirmed"
    if not ok:
        await _free_dinner_slot(r)
        if r.get("deposit_paid"):  # declined by the restaurant: always refund
            await db.dinners.update_one({"id": did}, {"$set": {"deposit_refund": await _stripe_refund(r.get("payment_session"), {"dinner_id": did})}})
    notify([r["user_id"]], f"Dinner {'confirmed ✓' if ok else 'request declined'} · {r['venue_name']}",
           f"{r['date']} at {r['time']} for {r['party']}" + ("" if ok else " — try another time"), "/my-dinners",
           key=f"dinnerst-{did}", kind="bookings")
    return {"id": did, "status": body.status}


@router.get("/dinner-club/parties")
async def parties_after_dinner(date_: str = Query(alias="date"), city: Optional[str] = None):
    """Parties that night (from 8 PM local-ish onward) to book a club table after dinner — same city first."""
    d = _day(date_)
    start = datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=12)  # ≈ 4–5 AM PT next day window
    evs = await db.events.find({"date": {"$gte": start, "$lt": start + timedelta(hours=24)}, "status": {"$nin": ["cancelled", "draft"]}},
                               {"_id": 0, "id": 1, "title": 1, "date": 1, "venue_name": 1, "venue_id": 1, "city": 1, "image_url": 1,
                                "price": 1, "tables": 1}).to_list(50)
    out = [{**{k: e.get(k) for k in ("id", "title", "date", "venue_name", "venue_id", "city", "image_url", "price")},
            "has_tables": bool(e.get("tables"))} for e in evs]
    return sorted(out, key=lambda e: (0 if city and (e.get("city") or "").lower() == city.lower() else 1, e["date"]))


# ---------- Bakery & patisserie pickup ----------

PICKUP_KINDS = {"bakery", "patisserie", "desserts"}
SLOT_CAP = 6  # orders per 30-minute slot
SLOTS = [f"{h:02d}:{m:02d}" for h in range(8, 19) for m in (0, 30)]  # 8:00 – 18:30


async def _pickup_partner(pid: str) -> dict:
    p = await db.partners.find_one({"id": pid, "retired": {"$ne": True}}, {"_id": 0})
    if not p or p.get("kind") not in PICKUP_KINDS:
        raise HTTPException(404, "Pickup is for bakeries, patisseries and dessert shops")
    return p


@router.get("/partners/{pid}/pickup-slots")
async def pickup_slots(pid: str, date_: str = Query(alias="date")):
    await _pickup_partner(pid)
    d = _day(date_).isoformat()
    taken = {}
    async for o in db.pickups.find({"partner_id": pid, "date": d, "status": {"$nin": ["cancelled", "refunded"]}}, {"_id": 0, "time": 1}):
        taken[o["time"]] = taken.get(o["time"], 0) + 1
    return [{"time": s, "left": SLOT_CAP - taken.get(s, 0)} for s in SLOTS]


class PickupLine(BaseModel):
    item_id: str
    qty: int = Field(ge=1, le=24)


class PickupIn(BaseModel):
    date: str
    time: str
    items: Optional[str] = Field(default=None, max_length=200)  # free text when the shop has no menu
    lines: list[PickupLine] = Field(default_factory=list, max_length=20)  # menu items, paid in the app
    table_booking_id: Optional[str] = None  # party box for this club table night


@router.post("/partners/{pid}/pickup", status_code=201)
async def order_pickup(pid: str, body: PickupIn, user: UserDep):
    p = await _pickup_partner(pid)
    d, t = _day(body.date).isoformat(), _time(body.time)
    if t not in SLOTS:
        raise HTTPException(400, "Pick one of the pickup times")
    menu = {m["id"]: m for m in p.get("menu") or []}
    table = None
    if body.table_booking_id:
        from routes.alerts import VENUE_TZ  # noqa: E402

        table = await db.table_bookings.find_one({"id": body.table_booking_id, "user_id": user["id"]}, {"_id": 0})
        if not table or table.get("status") in ("cancelled", "refunded"):
            raise HTTPException(404, "Table booking not found")
        ed = table["event_date"] if table["event_date"].tzinfo else table["event_date"].replace(tzinfo=timezone.utc)
        if ed.astimezone(VENUE_TZ).date().isoformat() != d:
            raise HTTPException(400, "Party boxes are ready on your table night")
        if any(not menu.get(ln.item_id, {}).get("party_box") for ln in body.lines) or not body.lines:
            raise HTTPException(400, "Pick a party box")
    lines, total = [], 0.0
    if menu:
        if not body.lines:
            raise HTTPException(400, "Pick something from the menu")
        for ln in body.lines:
            m = menu.get(ln.item_id)
            if not m:
                raise HTTPException(400, "That item isn't on the menu anymore")
            lines.append({"item_id": m["id"], "name": m["name"], "price": m["price"], "qty": ln.qty})
            total += m["price"] * ln.qty
        text = ", ".join(f"{x['qty']}× {x['name']}" for x in lines)
    else:
        text = (body.items or "").strip()
        if len(text) < 2:
            raise HTTPException(422, "Tell the shop what you'd like")
    _not_past(date.fromisoformat(d), t)
    # atomic slot counter: only SLOT_CAP orders can ever take a slot, even under simultaneous taps
    slot = f"{pid}|{d}|{t}"
    try:
        await db.pickup_slots.update_one({"_id": slot, "n": {"$lt": SLOT_CAP}}, {"$inc": {"n": 1}}, upsert=True)
    except DuplicateKeyError:  # the slot exists and is already full
        raise HTTPException(409, "That pickup time just filled up — pick another")
    doc = {"id": str(uuid.uuid4()), "code": uuid.uuid4().hex[:6].upper(), "partner_id": pid, "partner_name": p["name"], "city": p.get("city"),
           "user_id": user["id"], "guest_name": user.get("full_name"), "date": d, "time": t, "items": text, "lines": lines,
           "total": round(total, 2), "paid": False, "owner_id": p.get("owner_id"),
           "table_booking_id": table["id"] if table else None, "table_note": f"Party box for table {table['table_id']} · {table['event_title']} at {table['venue_name']}" if table else None,
           "status": "pending_payment" if lines else "requested", "created_at": datetime.now(timezone.utc)}
    await db.pickups.insert_one(doc)
    doc.pop("_id", None)
    if doc["status"] == "requested" and p.get("owner_id"):
        notify([p["owner_id"]], f"New pickup · {t}", f"{doc['guest_name']} — {text}", "/host/pickups", key=f"pickup-{doc['id']}", kind="sales")
    return doc


async def quote_pickup(oid: str, user: dict) -> dict:
    o = await db.pickups.find_one({"id": oid, "user_id": user["id"]}, {"_id": 0})
    if not o or o["status"] != "pending_payment":
        raise HTTPException(400, "This order can't be paid")
    return {"total": o["total"], "label": f"Pickup · {o['partner_name']} · {o['items']}"[:240], "venue_id": None,
            "payload": {"request_id": oid}, "no_credit": False}


async def pay_pickup(tx: dict, payment_session: Optional[str]) -> str:
    oid = tx["payload"]["request_id"]
    # only an unpaid hold that lapsed can be revived by a late payment — and only if its slot still has room
    lapsed = await db.pickups.find_one({"id": oid, "status": "cancelled", "lapsed": True}, {"_id": 0})
    if lapsed:
        slot = f"{lapsed['partner_id']}|{lapsed['date']}|{lapsed['time']}"
        try:
            await db.pickup_slots.update_one({"_id": slot, "n": {"$lt": SLOT_CAP}}, {"$inc": {"n": 1}}, upsert=True)
        except DuplicateKeyError:
            raise HTTPException(409, "That pickup time filled up before payment finished")  # card flagged for refund
    o = await db.pickups.find_one_and_update({"id": oid, "$or": [{"status": "pending_payment"}, {"status": "cancelled", "lapsed": True}]},
                                             {"$set": {"status": "requested", "paid": True, "payment_session": payment_session,
                                                       "paid_at": datetime.now(timezone.utc)}}, {"_id": 0})
    if not o:
        raise HTTPException(409, "Order already paid")
    if o.get("owner_id"):
        notify([o["owner_id"]], f"Paid pickup · {o['time']}", f"{o['guest_name']} — {o['items']} (${o['total']:.2f})", "/host/pickups",
               key=f"pickup-{oid}", kind="sales")
    return oid


UNPAID_HOLD = timedelta(minutes=30)


async def release_unpaid_pickups(now: Optional[datetime] = None) -> int:
    """Menu orders not paid within 30 minutes give their slot back."""
    now = now or datetime.now(timezone.utc)
    n = 0
    async for o in db.pickups.find({"status": "pending_payment", "created_at": {"$lte": now - UNPAID_HOLD}}, {"_id": 0}):
        r = await db.pickups.update_one({"id": o["id"], "status": "pending_payment"}, {"$set": {"status": "cancelled", "lapsed": True}})
        if r.modified_count:
            await db.pickup_slots.update_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
            n += 1
    return n


@router.get("/me/pickups")
async def my_pickups(user: UserDep):
    return await db.pickups.find({"user_id": user["id"]}, {"_id": 0}).sort([("date", -1), ("time", -1)]).to_list(50)


@router.post("/me/pickups/{oid}/cancel")
async def cancel_pickup(oid: str, user: UserDep):
    r = await db.pickups.find_one_and_update({"id": oid, "user_id": user["id"], "status": {"$in": ["pending_payment", "requested"]}, "paid": {"$ne": True}},
                                             {"$set": {"status": "cancelled"}})
    if not r:
        raise HTTPException(404, "Order not found")
    await db.pickup_slots.update_one({"_id": f"{r['partner_id']}|{r['date']}|{r['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
    return {"ok": True}


def _pickup_scope(user: dict) -> dict:
    return {} if user["role"] == "admin" else {"owner_id": user["id"]}


@router.get("/admin/pickups")
async def admin_pickups(_: AdminDep):
    since = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    return await db.pickups.find({"date": {"$gte": since}, "status": {"$nin": ["cancelled", "pending_payment"]}}, {"_id": 0}).sort([("date", 1), ("time", 1)]).to_list(200)


@router.get("/host/pickups")
async def host_pickups(user: HostDep):
    """A bakery/patisserie owner's own pickup orders (admins see all)."""
    since = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    return await db.pickups.find({**_pickup_scope(user), "date": {"$gte": since}, "status": {"$nin": ["cancelled", "pending_payment"]}},
                                 {"_id": 0}).sort([("date", 1), ("time", 1)]).to_list(200)


class PickupStatus(BaseModel):
    status: Literal["ready", "picked_up", "delivered", "cancelled"]


@router.post("/host/pickups/{oid}/status")
async def host_pickup_status(oid: str, body: PickupStatus, user: HostDep):
    return await _set_pickup_status(oid, body, _pickup_scope(user))


@router.post("/admin/pickups/{oid}/status")
async def set_pickup_status(oid: str, body: PickupStatus, _: AdminDep):
    return await _set_pickup_status(oid, body, {})


async def _set_pickup_status(oid: str, body: PickupStatus, scope: dict):
    r = await db.pickups.find_one_and_update({"id": oid, "status": {"$nin": ["cancelled", "pending_payment"]}, **scope},
                                             {"$set": {"status": body.status}}, {"_id": 0})
    if not r:
        raise HTTPException(404, "Order not found")
    if body.status == "cancelled":
        await db.pickup_slots.update_one({"_id": f"{r['partner_id']}|{r['date']}|{r['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
    if body.status == "delivered":
        if not r.get("table_booking_id"):
            await db.pickups.update_one({"id": oid}, {"$set": {"status": r["status"]}})
            raise HTTPException(400, "Only party boxes are delivered to a table")
        notify([r["user_id"]], "Your party box is at your table 🎉", r.get("table_note") or r["items"], "/my-dinners",
               key=f"boxdelivered-{oid}", kind="bookings")
    if body.status == "ready":
        notify([r["user_id"]], f"Your order is ready 🥐 · {r['partner_name']}", f"Show code {r['code']} at pickup ({r['time']}).",
               "/my-dinners", key=f"pickupready-{oid}", kind="bookings")
    return {"id": oid, "status": body.status}


# ---------- Shop owners: their bakery/patisserie and its menu ----------

class OwnerIn(BaseModel):
    email: str = Field(max_length=200)


@router.post("/admin/partners/{pid}/owner")
async def assign_partner_owner(pid: str, body: OwnerIn, _: AdminDep):
    """Hand a bakery/patisserie/dessert listing to its owner's business account so they run their own pickups."""
    await _pickup_partner(pid)
    owner = await db.users.find_one({"email": body.email.strip().lower()}, {"_id": 0, "id": 1, "role": 1, "full_name": 1})
    if not owner or owner["role"] not in ("venue_owner", "admin"):
        raise HTTPException(400, "That email isn't a venue owner account")
    await db.partners.update_one({"id": pid}, {"$set": {"owner_id": owner["id"]}})
    await db.pickups.update_many({"partner_id": pid, "status": {"$nin": ["cancelled", "picked_up"]}}, {"$set": {"owner_id": owner["id"]}})
    return {"partner_id": pid, "owner_id": owner["id"], "owner_name": owner.get("full_name")}


@router.get("/host/shops")
async def my_shops(user: HostDep):
    q = {"kind": {"$in": list(PICKUP_KINDS)}, "retired": {"$ne": True}, **({} if user["role"] == "admin" else {"owner_id": user["id"]})}
    return await db.partners.find(q, {"_id": 0, "id": 1, "name": 1, "city": 1, "kind": 1, "menu": 1, "owner_id": 1}).to_list(100)


class MenuItem(BaseModel):
    id: Optional[str] = None
    name: str = Field(min_length=1, max_length=60)
    price: float = Field(ge=0.5, le=500)
    party_box: bool = False  # offered to members as an add-on for their club table night


class MenuIn(BaseModel):
    items: list[MenuItem] = Field(max_length=40)


@router.put("/host/shops/{pid}/menu")
async def set_menu(pid: str, body: MenuIn, user: HostDep):
    """Pickup menu with prices — orders from a shop with a menu are paid in the app."""
    p = await _pickup_partner(pid)
    if user["role"] != "admin" and p.get("owner_id") != user["id"]:
        raise HTTPException(403, "Not your shop")
    menu = [{"id": m.id or str(uuid.uuid4())[:8], "name": m.name.strip(), "price": round(m.price, 2), "party_box": m.party_box} for m in body.items]
    await db.partners.update_one({"id": pid}, {"$set": {"menu": menu}})
    return {"partner_id": pid, "menu": menu}


# ---------- Dinner reminders & next-morning reviews ----------

def _dinner_at(d: dict) -> datetime:
    from routes.alerts import VENUE_TZ  # noqa: E402

    return datetime.combine(date.fromisoformat(d["date"]), datetime.strptime(d["time"], "%H:%M").time(), tzinfo=VENUE_TZ)


async def send_dinner_reminders(now: Optional[datetime] = None) -> int:
    """Two hours before a confirmed dinner: time, party size and the restaurant's address (once per reservation)."""
    now = now or datetime.now(timezone.utc)
    days = [(now - timedelta(days=1)).date().isoformat(), now.date().isoformat(), (now + timedelta(days=1)).date().isoformat()]
    n = 0
    async for d in db.dinners.find({"status": "confirmed", "reminded": {"$ne": True}, "date": {"$in": days}}, {"_id": 0}):
        at = _dinner_at(d)
        if not (now < at <= now + timedelta(hours=2)):
            continue
        if not (await db.dinners.update_one({"id": d["id"], "reminded": {"$ne": True}}, {"$set": {"reminded": True}})).modified_count:
            continue
        v = await db.venues.find_one({"id": d["venue_id"]}, {"_id": 0, "address": 1, "city": 1}) or {}
        where = v.get("address") or v.get("city") or ""
        then = f" Then {d['event_title']} 🍸" if d.get("event_title") else ""
        notify([d["user_id"]], f"Dinner at {d['venue_name']} · {at.strftime('%-I:%M %p')}",
               f"Table for {d['party']}{f' — {where}' if where else ''}.{then}", "/my-dinners", key=f"dinnerrem-{d['id']}", kind="bookings")
        n += 1
    return n


REVIEW_HOUR = 10  # next morning, venue time


async def send_dinner_review_asks(now: Optional[datetime] = None) -> int:
    """The morning after a dinner (10 AM venue time), ask the guest to rate it — feeds the A-grade board's reviews."""
    from routes.alerts import VENUE_TZ  # noqa: E402

    now = now or datetime.now(timezone.utc)
    local = now.astimezone(VENUE_TZ)
    if local.hour < REVIEW_HOUR:
        return 0
    days = [(local - timedelta(days=i)).date().isoformat() for i in (1, 2)]
    n = 0
    async for d in db.dinners.find({"status": "confirmed", "review_asked": {"$ne": True}, "date": {"$in": days}}, {"_id": 0}):
        if not (await db.dinners.update_one({"id": d["id"], "review_asked": {"$ne": True}}, {"$set": {"review_asked": True}})).modified_count:
            continue
        notify([d["user_id"]], f"How was dinner at {d['venue_name']}? ⭐", "Tap to rate it — it keeps the Restaurants board honest.",
               f"/rate-dinner/{d['id']}", key=f"dinnerrev-{d['id']}", kind="bookings")
        n += 1
    return n


class DinnerReviewIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = Field(default=None, max_length=500)


@router.post("/me/dinners/{did}/review")
async def review_dinner(did: str, body: DinnerReviewIn, user: UserDep):
    d = await db.dinners.find_one({"id": did, "user_id": user["id"]}, {"_id": 0})
    if not d or d["status"] != "confirmed":
        raise HTTPException(404, "Reservation not found")
    if _dinner_at(d) > datetime.now(timezone.utc):
        raise HTTPException(400, "You can rate your dinner once it has happened")
    try:
        await db.feedback.insert_one({"_id": f"dinner-{did}", "ticket_id": f"dinner-{did}", "dinner_id": did, "event_id": None, "user_id": user["id"],
                                      "venue_id": d["venue_id"], "event_title": f"Dinner · {d['venue_name']}", "user_name": user.get("full_name"),
                                      "rating": body.rating, "comment": (body.comment or "").strip() or None, "created_at": datetime.now(timezone.utc)})
    except DuplicateKeyError:
        raise HTTPException(409, "You've already rated this dinner — thank you!")
    await db.dinners.update_one({"id": did}, {"$set": {"reviewed": True}})
    return {"ok": True}


# ---------- Pickup refunds (sold out etc.) ----------

class RefundIn(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=140)


async def _stripe_refund(session_id: Optional[str], meta: dict) -> str:
    """Refund a Checkout payment in full. 'refund_pending' (flagged for finance) if Stripe can't be reached."""
    import stripe  # noqa: E402

    from services.stripe_core import call, g, retrieve_session  # noqa: E402

    try:
        sess = await retrieve_session(session_id)
        await call(stripe.Refund.create, payment_intent=g(sess, "payment_intent"), metadata=meta)
        await db.payment_transactions.update_one({"session_id": session_id}, {"$set": {"refunded": True, "refunded_at": datetime.now(timezone.utc)}})
        return "refunded"
    except Exception:
        await db.payment_transactions.update_one({"session_id": session_id}, {"$set": {"needs_refund": True}})
        return "refund_pending"


@router.post("/host/pickups/{oid}/refund")
async def refund_pickup(oid: str, body: RefundIn, user: HostDep):
    """One tap: refund a paid order to the member's card (e.g. sold out). Frees the slot."""

    o = await db.pickups.find_one_and_update(
        {"id": oid, "paid": True, "status": {"$in": ["requested", "ready"]}, "refund_status": {"$exists": False}, **_pickup_scope(user)},
        {"$set": {"refund_status": "processing"}}, {"_id": 0})
    if not o:
        raise HTTPException(404, "Paid order not found (or already refunded / picked up)")
    reason = (body.reason or "").strip() or "Sold out"
    status = await _stripe_refund(o.get("payment_session"), {"pickup_id": oid})
    await db.pickups.update_one({"id": oid}, {"$set": {"status": "refunded", "refund_status": status, "refund_reason": reason,
                                                       "refunded_at": datetime.now(timezone.utc)}})
    await db.pickup_slots.update_one({"_id": f"{o['partner_id']}|{o['date']}|{o['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
    notify([o["user_id"]], f"Refund from {o['partner_name']}", f"{reason} — ${o['total']:.2f} is on its way back to your card. Sorry!",
           "/my-dinners", key=f"pickuprefund-{oid}", kind="bookings")
    return {"id": oid, "refund_status": status}


# ---------- Owner dinner settings & slot capacity ----------

class DinnerSettingsIn(BaseModel):
    open: str = "17:00"
    close: str = "22:00"  # last seating
    max_tables: int = Field(default=6, ge=1, le=100)  # per 30-minute slot
    deposit_party: int = Field(default=0, ge=0, le=12)  # parties this size or bigger pay a deposit (0 = off)
    deposit_amount: float = Field(default=0, ge=0, le=500)  # flat deposit, refunded if cancelled 24h+ ahead
    closed_weekdays: list[int] = Field(default_factory=list, max_length=7)  # 0 = Monday
    closed_dates: list[str] = Field(default_factory=list, max_length=120)  # YYYY-MM-DD holidays / private events


DEFAULT_DINNER = {"open": "17:00", "close": "22:00", "max_tables": 6}


def _closed(st: dict, d: date) -> bool:
    return d.weekday() in (st.get("closed_weekdays") or []) or d.isoformat() in (st.get("closed_dates") or [])


def _deposit(st: dict, party: int) -> float:
    return float(st.get("deposit_amount") or 0) if st.get("deposit_party") and party >= st["deposit_party"] else 0.0


def _dinner_times(st: dict) -> list:
    h, m = map(int, st["open"].split(":"))
    out, cur = [], h * 60 + m
    eh, em = map(int, st["close"].split(":"))
    while cur <= eh * 60 + em:
        out.append(f"{cur // 60:02d}:{cur % 60:02d}")
        cur += 30
    return out


@router.put("/host/venues/{vid}/dinner-settings")
async def set_dinner_settings(vid: str, body: DinnerSettingsIn, user: HostDep):
    v = await db.venues.find_one({"id": vid}, {"_id": 0, "id": 1, "owner_id": 1})
    if v is None:
        raise HTTPException(404, "Venue not found")
    if user["role"] != "admin" and v.get("owner_id") != user["id"]:
        raise HTTPException(403, "Not your venue")
    _time(body.open), _time(body.close)
    if body.open[3:] not in ("00", "30") or body.close[3:] not in ("00", "30") or body.close < body.open:
        raise HTTPException(400, "Use half-hour times, last seating after opening")
    st = body.model_dump()
    if st["deposit_party"] == 1:
        raise HTTPException(400, "Deposits start at parties of 2 or more (0 turns them off)")
    if st["deposit_party"] and st["deposit_amount"] < 1:
        raise HTTPException(400, "Set a deposit of at least $1")
    if any(w not in range(7) for w in st["closed_weekdays"]):
        raise HTTPException(400, "Weekdays are 0 (Mon) to 6 (Sun)")
    for cd in st["closed_dates"]:
        try:
            date.fromisoformat(cd)
        except ValueError:
            raise HTTPException(400, "Closed dates must be YYYY-MM-DD")
    st["closed_weekdays"], st["closed_dates"] = sorted(set(st["closed_weekdays"])), sorted(set(st["closed_dates"]))
    await db.venues.update_one({"id": vid}, {"$set": {"dinner_settings": st}})
    return st


@router.get("/venues/{vid}/dinner-slots")
async def dinner_slots(vid: str, date_: str = Query(alias="date")):
    v = await db.venues.find_one({"id": vid}, {"_id": 0, "id": 1, "dinner_settings": 1})
    if v is None:
        raise HTTPException(404, "Venue not found")
    st = v.get("dinner_settings") or DEFAULT_DINNER
    d = _day(date_).isoformat()
    taken = {}
    async for r in db.dinners.find({"venue_id": vid, "date": d, "status": {"$in": ["pending_deposit", "requested", "confirmed"]}}, {"_id": 0, "time": 1}):
        taken[r["time"]] = taken.get(r["time"], 0) + 1
    if _closed(st, date.fromisoformat(d)):
        return {"settings": st, "closed": True, "slots": []}
    return {"settings": st, "closed": False, "slots": [{"time": t, "left": max(0, st["max_tables"] - taken.get(t, 0))} for t in _dinner_times(st)]}


# ---------- Rebook ----------

@router.post("/me/dinners/{did}/rebook", status_code=201)
async def rebook_dinner(did: str, user: UserDep):
    """Same restaurant, time and party size — on the next same weekday after the original (and after today)."""
    d = await db.dinners.find_one({"id": did, "user_id": user["id"]}, {"_id": 0})
    if not d:
        raise HTTPException(404, "Reservation not found")
    from routes.alerts import VENUE_TZ  # noqa: E402

    today = datetime.now(VENUE_TZ).date()
    nd = date.fromisoformat(d["date"]) + timedelta(days=7)  # always after the original night
    while nd <= today:
        nd += timedelta(days=7)
    return await reserve_dinner(d["venue_id"], DinnerIn(date=nd.isoformat(), time=d["time"], party=d["party"], note=d.get("note")), user)


# ---------- Party boxes for a club table night ----------

@router.get("/party-boxes")
async def party_boxes(table_booking_id: str, user: UserDep):
    t = await db.table_bookings.find_one({"id": table_booking_id, "user_id": user["id"]}, {"_id": 0})
    if not t:
        raise HTTPException(404, "Table booking not found")
    ev = await db.events.find_one({"id": t["event_id"]}, {"_id": 0, "city": 1}) or {}
    out = []
    async for p in db.partners.find({"kind": {"$in": list(PICKUP_KINDS)}, "retired": {"$ne": True}, "menu.party_box": True}, {"_id": 0}):
        for m in p.get("menu") or []:
            if m.get("party_box"):
                out.append({"partner_id": p["id"], "partner_name": p["name"], "city": p.get("city"), "item": m})
    city = (ev.get("city") or "").lower()
    local = [b for b in out if city and (b["city"] or "").lower() == city]
    out = local or out  # same-city shops first; otherwise everywhere (members can send a runner)
    return sorted(out, key=lambda b: (0 if city and (b["city"] or "").lower() == city else 1, b["item"]["price"]))


# ---------- Dinner deposits ----------

async def quote_dinner_deposit(did: str, user: dict) -> dict:
    d = await db.dinners.find_one({"id": did, "user_id": user["id"]}, {"_id": 0})
    if not d or d["status"] != "pending_deposit":
        raise HTTPException(400, "This reservation has no deposit to pay")
    return {"total": d["deposit"], "label": f"Dinner deposit · {d['venue_name']} · {d['date']} {d['time']} · {d['party']} guests",
            "venue_id": d["venue_id"], "payload": {"request_id": did}, "no_credit": True}


async def pay_dinner_deposit(tx: dict, payment_session: Optional[str]) -> str:
    did = tx["payload"]["request_id"]
    d = await db.dinners.find_one({"id": did}, {"_id": 0})
    if not d or d["status"] != "pending_deposit":
        raise HTTPException(409, "Deposit already paid or reservation lapsed")
    nxt = "requested" if d.get("owner_id") else "confirmed"
    await db.dinners.update_one({"id": did, "status": "pending_deposit"},
                                {"$set": {"status": nxt, "deposit_paid": True, "payment_session": payment_session}})
    if d.get("owner_id"):
        notify([d["owner_id"]], f"New dinner request · {d['party']} guests (deposit paid)", f"{d.get('guest_name')} · {d['date']} at {d['time']}",
               "/host/dinners", key=f"dinner-{did}", kind="sales")
    return did


async def release_unpaid_deposits(now: Optional[datetime] = None) -> int:
    """Big-party reservations whose deposit isn't paid within 30 minutes give their table back."""
    now = now or datetime.now(timezone.utc)
    n = 0
    async for d in db.dinners.find({"status": "pending_deposit", "created_at": {"$lte": now - UNPAID_HOLD}}, {"_id": 0}):
        r = await db.dinners.update_one({"id": d["id"], "status": "pending_deposit"},
                                        {"$set": {"status": "cancelled", "lapsed": True}, "$unset": {"active_key": ""}})
        if r.modified_count:
            await _free_dinner_slot(d)
            n += 1
    return n


# ---------- Waitlist for full dinner times ----------

class WaitIn(BaseModel):
    date: str
    time: str
    party: int = Field(ge=2, le=12)


@router.post("/venues/{vid}/dinner-waitlist", status_code=201)
async def join_waitlist(vid: str, body: WaitIn, user: UserDep):
    dd, t = _day(body.date), _time(body.time)
    d = dd.isoformat()
    v = await db.venues.find_one({"id": vid}, {"_id": 0, "category": 1, "dinner_settings": 1})
    if v is None or not re.search(RESTAURANT_RX, v.get("category", ""), re.I):
        raise HTTPException(404, "Restaurant not found")
    st = v.get("dinner_settings") or DEFAULT_DINNER
    if _closed(st, dd) or t not in _dinner_times(st):
        raise HTTPException(400, "That time isn't a seating")
    taken = await db.dinners.count_documents({"venue_id": vid, "date": d, "time": t, "status": {"$in": ["pending_deposit", "requested", "confirmed"]}})
    if taken < st["max_tables"]:
        raise HTTPException(400, "Tables are still free at that time — book it directly")
    now = datetime.now(timezone.utc)
    try:  # re-joining after a missed alert puts you back at the end of the line
        await db.dinner_waitlist.update_one({"venue_id": vid, "date": d, "time": t, "user_id": user["id"]},
                                            {"$set": {"party": body.party, "notified": False, "created_at": now},
                                             "$setOnInsert": {"id": str(uuid.uuid4())}}, upsert=True)
    except DuplicateKeyError:
        pass
    me = await db.dinner_waitlist.find_one({"venue_id": vid, "date": d, "time": t, "user_id": user["id"]}, {"_id": 0, "created_at": 1})
    pos = await db.dinner_waitlist.count_documents({"venue_id": vid, "date": d, "time": t, "notified": False, "created_at": {"$lte": me["created_at"]}})
    return {"ok": True, "position": pos}


@router.delete("/venues/{vid}/dinner-waitlist")
async def leave_waitlist(vid: str, user: UserDep, date_: str = Query(alias="date"), time_: str = Query(alias="time")):
    await db.dinner_waitlist.delete_one({"venue_id": vid, "date": date_, "time": time_, "user_id": user["id"]})
    return {"ok": True}


async def _free_dinner_slot(r: dict) -> None:
    """Give a table back and alert the first person waiting for that time (tap-to-book)."""
    await db.dinner_slots.update_one({"_id": f"{r['venue_id']}|{r['date']}|{r['time']}", "n": {"$gt": 0}}, {"$inc": {"n": -1}})
    w = await db.dinner_waitlist.find_one_and_update({"venue_id": r["venue_id"], "date": r["date"], "time": r["time"], "notified": False},
                                                     {"$set": {"notified": True, "notified_at": datetime.now(timezone.utc)}},
                                                     sort=[("created_at", 1)])
    if w:
        notify([w["user_id"]], f"A table opened at {r['venue_name']} 🍽", f"{r['date']} at {r['time']} — tap to book it before someone else does.",
               f"/venue/{r['venue_id']}?dinner_date={r['date']}&dinner_time={r['time']}", key=f"waitlist-{w['id']}", kind="bookings")

