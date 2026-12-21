import re
"""Journal (newsletter), luxury partners marketplace, member preferences, admin dashboard."""
import csv
import io
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator
from pymongo import ASCENDING, DESCENDING

from server import (
    LEVEL_BOOKING_FEE, LEVEL_PRICE, LEVEL_RANK, LEVEL_TICKET_DISCOUNT,
    current_user, db, public_user, require_level, require_roles, user_level, UserOut,
)

router = APIRouter(prefix="/api")

PARTNER_CATEGORIES = {"hotel", "black_car", "limo", "mansion", "yacht", "jet", "helicopter", "exotic_car", "chef", "security", "fine_dining"}
DINING_KINDS = {"fine_dining", "bakery", "desserts", "patisserie"}
# Photo used when an imported Luxe row has none (a sports car — fine for cars, wrong for food).
LUXE_DEFAULT_IMAGE = "https://images.pexels.com/photos/3802510/pexels-photo-3802510.jpeg?auto=compress&cs=tinysrgb&w=1200"
# Fine Cuisine places without their own photo get one that matches what they sell.
DINING_DEFAULT_IMAGE = {
    "bakery": "https://images.pexels.com/photos/2000498/pexels-photo-2000498.jpeg?auto=compress&cs=tinysrgb&w=1200",
    "patisserie": "https://cdn.pixabay.com/photo/2019/03/21/14/31/dessert-4071142_640.jpg",
    "desserts": "https://cdn.pixabay.com/photo/2013/11/28/04/15/cake-219595_1280.jpg",
    "fine_dining": "https://images.pexels.com/photos/19456977/pexels-photo-19456977.jpeg?auto=compress&cs=tinysrgb&w=1200",
}
ARTICLE_CATEGORIES = {"nightlife", "travel", "luxury"}
VENUE_FEE = 99.0
AdminDep = Annotated[dict, Depends(require_roles("admin"))]
UserDep = Annotated[dict, Depends(current_user)]


# ---------- Models ----------

class PrefsIn(BaseModel):
    marketing_opt_in: bool


class PartnerOut(BaseModel):
    id: str
    name: str
    category: str
    city: str
    image_url: str
    description: str
    base_price: float
    price_unit: str
    rating: float
    public_price: float = 0.0
    min_level: str = "bronze"
    kind: Optional[str] = None  # fine_dining | bakery | desserts | patisserie (Fine Cuisine & Luxe Eateries)
    country: Optional[str] = None
    accolade: Optional[str] = None  # e.g. "3 Michelin stars"
    menu: Optional[list] = None  # pickup menu [{id, name, price}] for bakeries/patisseries
    listing: bool = False  # imported business, not booked through Nocturne yet: price on request, call or ask concierge
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None

    @model_validator(mode="after")
    def _dining_photo(self):
        # Rows imported before the food photos existed still carry the car photo: swap it on the way out.
        if self.kind in DINING_DEFAULT_IMAGE and (not self.image_url or self.image_url == LUXE_DEFAULT_IMAGE):
            self.image_url = DINING_DEFAULT_IMAGE[self.kind]
        return self


class PartnerBookingIn(BaseModel):
    partner_id: str
    date: datetime
    units: int = Field(ge=1, le=14)  # nights / hours / days
    guests: int = Field(ge=1, le=100)
    notes: Optional[str] = Field(default="", max_length=500)


class PartnerBookingOut(BaseModel):
    id: str
    partner_id: str
    partner_name: str
    category: str
    user_id: str
    user_name: str
    date: datetime
    units: int
    guests: int
    price_unit: str
    base_price: float
    platform_fee: float
    total: float
    status: str
    notes: str
    created_at: datetime
    public_total: float = 0.0
    member_savings: float = 0.0


class StatusIn(BaseModel):
    status: str


class ArticleIn(BaseModel):
    title: str = Field(min_length=1, max_length=140)
    category: str
    cover_image: str = Field(min_length=1, max_length=500)
    summary: str = Field(default="", max_length=300)
    body: str = Field(min_length=1, max_length=20000)
    published: bool = False


class ArticleOut(BaseModel):
    id: str
    title: str
    category: str
    cover_image: str
    summary: str
    body: str
    published: bool
    created_at: datetime


class DraftIn(BaseModel):
    topic: str = Field(min_length=3, max_length=200)
    category: str


# ---------- Member preferences ----------

@router.patch("/me/preferences", response_model=UserOut)
async def update_prefs(body: PrefsIn, user: UserDep):
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {
            "marketing_opt_in": body.marketing_opt_in,
            "marketing_opt_in_at": datetime.now(timezone.utc) if body.marketing_opt_in else None,
        }},
    )
    fresh = await db.users.find_one({"id": user["id"]}, {"_id": 0})
    return public_user(fresh)


# ---------- Partners ----------

@router.get("/partners", response_model=List[PartnerOut])
async def list_partners(category: Optional[str] = None, kind: Optional[str] = None, q: Optional[str] = None):
    if category and category not in PARTNER_CATEGORIES:
        raise HTTPException(400, "Unknown category")
    if kind and kind not in DINING_KINDS:
        raise HTTPException(400, "Unknown kind")
    filt: dict = {"retired": {"$ne": True}}
    if category:
        filt["category"] = category
    if kind:
        filt["kind"] = kind
    if q:  # city, state or country search ("Paris", "Japan", "New York")
        rx = {"$regex": re.escape(q.strip()[:60]), "$options": "i"}
        filt["$or"] = [{"city": rx}, {"country": rx}, {"name": rx}, {"state": rx}]
    return [PartnerOut(**p) async for p in db.partners.find(filt, {"_id": 0}).sort("rating", DESCENDING)]


@router.get("/partners/{pid}", response_model=PartnerOut)
async def get_partner(pid: str):
    p = await db.partners.find_one({"id": pid, "retired": {"$ne": True}}, {"_id": 0})
    if not p:
        raise HTTPException(404, "Partner not found")
    return PartnerOut(**p)


@router.post("/partner-bookings", response_model=PartnerBookingOut, status_code=201)
async def request_partner_booking(body: PartnerBookingIn, user: UserDep):
    p = await db.partners.find_one({"id": body.partner_id, "retired": {"$ne": True}}, {"_id": 0})
    if not p:
        raise HTTPException(404, "Partner not found")
    if p.get("listing") or not p.get("base_price"):
        raise HTTPException(400, "This business doesn't take bookings in the app yet — call them or ask the concierge")
    d = body.date if body.date.tzinfo else body.date.replace(tzinfo=timezone.utc)
    if d < datetime.now(timezone.utc):
        raise HTTPException(400, "Date must be in the future")
    if (d - datetime.now(timezone.utc)).total_seconds() > 180 * 86400:
        raise HTTPException(400, "Bookings open up to 6 months ahead")
    require_level(user, p.get("min_level", "bronze"))
    base = round(p["base_price"] * body.units, 2)
    fee = round(base * LEVEL_BOOKING_FEE[user_level(user)], 2)
    public_total = round(p.get("public_price", p["base_price"]) * body.units, 2)
    doc = {
        "id": str(uuid.uuid4()), "partner_id": p["id"], "partner_name": p["name"],
        "category": p["category"], "user_id": user["id"], "user_name": user["full_name"],
        "date": d, "units": body.units, "guests": body.guests, "price_unit": p["price_unit"],
        "base_price": base, "platform_fee": fee, "total": round(base + fee, 2),
        "status": "requested", "notes": body.notes or "", "created_at": datetime.now(timezone.utc),
        "public_total": public_total, "member_savings": round(max(0.0, public_total - (base + fee)), 2),
    }
    await db.partner_bookings.insert_one(doc)
    doc.pop("_id", None)
    return PartnerBookingOut(**doc)


@router.get("/partner-bookings/mine", response_model=List[PartnerBookingOut])
async def my_partner_bookings(user: UserDep):
    cur = db.partner_bookings.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", DESCENDING)
    return [PartnerBookingOut(**b) async for b in cur]


# ---------- Journal (newsletter) ----------

@router.get("/journal", response_model=List[ArticleOut])
async def list_articles(category: Optional[str] = None):
    filt: dict = {"published": True}
    if category:
        filt["category"] = category
    return [ArticleOut(**a) async for a in db.articles.find(filt, {"_id": 0}).sort("created_at", DESCENDING)]


@router.get("/journal/{aid}", response_model=ArticleOut)
async def get_article(aid: str, user: UserDep):
    a = await db.articles.find_one({"id": aid}, {"_id": 0})
    if not a or (not a["published"] and user["role"] != "admin"):
        raise HTTPException(404, "Article not found")
    return ArticleOut(**a)


def _check_article(body: ArticleIn):
    if body.category not in ARTICLE_CATEGORIES:
        raise HTTPException(400, "Category must be nightlife, travel or luxury")
    if not body.cover_image.startswith("https://"):
        raise HTTPException(400, "Cover image must be an https link")


@router.post("/admin/journal", response_model=ArticleOut, status_code=201)
async def create_article(body: ArticleIn, _: AdminDep):
    _check_article(body)
    doc = {"id": str(uuid.uuid4()), **body.model_dump(), "created_at": datetime.now(timezone.utc)}
    await db.articles.insert_one(doc)
    doc.pop("_id", None)
    return ArticleOut(**doc)


@router.put("/admin/journal/{aid}", response_model=ArticleOut)
async def update_article(aid: str, body: ArticleIn, _: AdminDep):
    _check_article(body)
    res = await db.articles.update_one({"id": aid}, {"$set": body.model_dump()})
    if res.matched_count == 0:
        raise HTTPException(404, "Article not found")
    return ArticleOut(**(await db.articles.find_one({"id": aid}, {"_id": 0})))


@router.get("/admin/journal", response_model=List[ArticleOut])
async def admin_articles(_: AdminDep):
    return [ArticleOut(**a) async for a in db.articles.find({}, {"_id": 0}).sort("created_at", DESCENDING)]


@router.post("/admin/journal/draft")
async def draft_article(body: DraftIn, user: AdminDep):
    if body.category not in ARTICLE_CATEGORIES:
        raise HTTPException(400, "Category must be nightlife, travel or luxury")
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise HTTPException(503, "AI drafting is not configured (ANTHROPIC_API_KEY)")
    from anthropic import AsyncAnthropic  # local import keeps startup fast

    client = AsyncAnthropic(api_key=api_key)
    system = (
        "You are the editor of Nocturne Journal, a members-only newsletter about nightlife, "
        "travel and the luxury lifestyle in California and beyond. Write vivid, confident, "
        "upscale copy. Output plain text only (no markdown symbols like # or *). "
        "First line: the article title. Second line: a one-sentence summary. "
        "Then a blank line and 4-6 short paragraphs (about 350 words total)."
    )

    async def gen():
        try:
            async with client.messages.stream(
                model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
                max_tokens=1200,
                system=system,
                messages=[{"role": "user", "content": f"Category: {body.category}. Topic: {body.topic}"}],
            ) as stream:
                async for text in stream.text_stream:
                    yield text
        except Exception:
            logging.getLogger(__name__).exception("AI draft failed")
            yield "\n\n[[DRAFT_ERROR]]"

    return StreamingResponse(
        gen(), media_type="text/plain",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------- Admin: members, bookings, revenue ----------

class MemberRow(BaseModel):
    id: str
    full_name: str
    email: str
    phone: Optional[str]
    city: Optional[str]
    role: str
    membership_tier: str
    marketing_opt_in: bool
    created_at: datetime


@router.get("/admin/members", response_model=List[MemberRow])
async def admin_members(_: AdminDep, opted_in: bool = False):
    filt = {"marketing_opt_in": True} if opted_in else {}
    cur = db.users.find(filt, {"_id": 0, "password_hash": 0}).sort("created_at", DESCENDING)
    return [MemberRow(**{**u, "marketing_opt_in": u.get("marketing_opt_in", False),
                         "phone": u.get("phone"), "city": u.get("city")}) async for u in cur]


def _cell(v) -> str:
    v = str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v


@router.get("/admin/members/export", response_class=PlainTextResponse)
async def export_members(_: AdminDep):
    """CSV of members who agreed to marketing emails (for use in a newsletter tool)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["full_name", "email", "phone", "city", "role", "level", "perk", "opted_in_at", "joined_at"])
    async for u in db.users.find({"marketing_opt_in": True}, {"_id": 0}).sort("created_at", ASCENDING):
        w.writerow([_cell(v) for v in [u["full_name"], u["email"], u.get("phone") or "", u.get("city") or "", u["role"],
                    user_level(u), u["membership_tier"], u.get("marketing_opt_in_at") or "", u.get("created_at") or ""]])
    return PlainTextResponse(buf.getvalue(), media_type="text/csv")


# ---------- Admin: manage Luxe partners ----------

PRICE_UNITS = {"night", "hour", "day", "seat"}


class PartnerIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    category: str
    city: str = Field(min_length=2, max_length=60)
    image_url: str = Field(max_length=500)
    description: str = Field(min_length=10, max_length=600)
    base_price: float = Field(gt=0, le=1_000_000)
    public_price: float = Field(default=0.0, ge=0, le=1_000_000)
    price_unit: str = "hour"
    rating: float = Field(default=5.0, ge=0, le=5)
    min_level: str = "bronze"
    kind: Optional[str] = None  # Fine Cuisine only: fine_dining | bakery | desserts | patisserie
    country: Optional[str] = Field(default=None, max_length=60)
    accolade: Optional[str] = Field(default=None, max_length=80)


def _check_partner(body: PartnerIn):
    if body.category not in PARTNER_CATEGORIES:
        raise HTTPException(400, "Unknown category")
    if body.price_unit not in PRICE_UNITS:
        raise HTTPException(400, "Price unit must be night, hour, day or seat")
    if body.min_level not in LEVEL_RANK:
        raise HTTPException(400, "Level must be bronze, silver or gold")
    if not body.image_url.strip().startswith("https://"):
        raise HTTPException(400, "Image must be an https link")
    if body.category == "fine_dining" and body.kind not in DINING_KINDS:
        raise HTTPException(400, "Choose fine dining, bakery, desserts or patisserie")


def _clean_partner(body: PartnerIn) -> dict:
    d = body.model_dump()
    for k in ("name", "city", "description", "image_url", "country", "accolade"):
        if isinstance(d.get(k), str):
            d[k] = d[k].strip() or None if k in ("country", "accolade") else d[k].strip()
    if d["category"] != "fine_dining":
        d["kind"] = None
    return d


@router.post("/admin/partners", response_model=PartnerOut, status_code=201)
async def create_partner(body: PartnerIn, _: AdminDep):
    _check_partner(body)
    doc = {"id": str(uuid.uuid4()), **_clean_partner(body), "created_at": datetime.now(timezone.utc)}
    await db.partners.insert_one(doc)
    doc.pop("_id", None)
    return PartnerOut(**doc)


@router.put("/admin/partners/{pid}", response_model=PartnerOut)
async def update_partner(pid: str, body: PartnerIn, _: AdminDep):
    _check_partner(body)
    res = await db.partners.update_one({"id": pid, "retired": {"$ne": True}}, {"$set": _clean_partner(body)})
    if res.matched_count == 0:
        raise HTTPException(404, "Partner not found")
    return PartnerOut(**(await db.partners.find_one({"id": pid}, {"_id": 0})))


@router.delete("/admin/partners/{pid}", status_code=204)
async def delete_partner(pid: str, _: AdminDep):
    # Soft delete: hidden from members, kept so past bookings and pickups still resolve.
    res = await db.partners.update_one({"id": pid, "retired": {"$ne": True}},
                                       {"$set": {"retired": True, "retired_at": datetime.now(timezone.utc)}})
    if res.matched_count == 0:
        raise HTTPException(404, "Partner not found")


@router.get("/admin/partner-bookings", response_model=List[PartnerBookingOut])
async def admin_partner_bookings(_: AdminDep):
    cur = db.partner_bookings.find({}, {"_id": 0}).sort("created_at", DESCENDING)
    return [PartnerBookingOut(**b) async for b in cur]


@router.patch("/admin/partner-bookings/{bid}", response_model=PartnerBookingOut)
async def set_booking_status(bid: str, body: StatusIn, _: AdminDep):
    if body.status not in {"confirmed", "declined"}:
        raise HTTPException(400, "Status must be confirmed or declined")
    res = await db.partner_bookings.update_one({"id": bid, "status": "requested"}, {"$set": {"status": body.status}})
    if res.matched_count == 0:
        raise HTTPException(400, "Booking not found or already handled")
    b = await db.partner_bookings.find_one({"id": bid}, {"_id": 0})
    if body.status == "confirmed":
        from server import award_points
        guest = await db.users.find_one({"id": b["user_id"]}, {"_id": 0})
        if guest:
            await award_points(guest, b["total"], f"Luxe · {b['partner_name']}")
    return PartnerBookingOut(**(await db.partner_bookings.find_one({"id": bid}, {"_id": 0})))


async def _sum(coll: str, field: str, match: dict) -> float:
    rows = await db[coll].aggregate([{"$match": match}, {"$group": {"_id": None, "s": {"$sum": field}}}]).to_list(1)
    return round(rows[0]["s"], 2) if rows else 0.0


@router.get("/admin/overview")
async def admin_overview(_: AdminDep):
    ticket_fees = await _sum("tickets", {"$subtract": ["$platform_fee", "$promoter_earning"]}, {})
    reservation_fees = await _sum("reservations", "$platform_fee", {})
    partner_fees = await _sum("partner_bookings", "$platform_fee", {"status": "confirmed"})
    withdrawal_fees = await _sum("withdrawals", "$fee", {})
    membership_mrr = 0.0
    by_level = {"bronze": 0, "silver": 0, "gold": 0}
    async for u in db.users.find({"role": {"$in": ["guest", "promoter"]}}, {"_id": 0}):
        lvl = user_level(u)
        by_level[lvl] += 1
        if lvl == "bronze" and _bronze_free(u):
            continue
        membership_mrr += LEVEL_PRICE[lvl]
    membership_mrr = round(membership_mrr + await db.users.count_documents({"role": "venue_owner"}) * VENUE_FEE, 2)
    return {
        "members_total": await db.users.count_documents({}),
        "members_opted_in": await db.users.count_documents({"marketing_opt_in": True}),
        "members_by_level": by_level,
        "pending_partner_requests": await db.partner_bookings.count_documents({"status": "requested"}),
        "revenue": {
            "ticket_fees": ticket_fees,
            "reservation_fees": reservation_fees,
            "partner_fees": partner_fees,
            "withdrawal_fees": withdrawal_fees,
            "membership_mrr_estimate": membership_mrr,
        },
        "revenue_total": round(ticket_fees + reservation_fees + partner_fees + withdrawal_fees, 2),
    }


# ---------- Membership levels (payments simulated) ----------

def _bronze_free(u: dict) -> bool:
    if u.get("membership_tier") == "free_girl":
        return True
    created = u.get("created_at")
    if u.get("membership_tier") == "trial_male" and created:
        created = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created).days < 7  # 7-day free trial, then auto-renews
    return False


class UpgradeIn(BaseModel):
    level: str


@router.get("/membership/plans")
async def membership_plans():
    return [
        {"level": lvl, "price": LEVEL_PRICE[lvl], "booking_fee_pct": LEVEL_BOOKING_FEE[lvl],
         "ticket_discount_pct": LEVEL_TICKET_DISCOUNT[lvl]}
        for lvl in ("bronze", "silver", "gold")
    ]


@router.post("/membership/upgrade", response_model=UserOut)
async def change_level(body: UpgradeIn, user: UserDep):
    if body.level not in LEVEL_RANK:
        raise HTTPException(400, "Unknown level")
    if user["role"] in ("admin", "venue_owner"):
        raise HTTPException(400, "Business accounts already have full access")
    if body.level == user_level(user):
        raise HTTPException(400, "You are already on this level")
    # every paid level is a monthly Stripe plan; only a free Bronze switch happens here
    if not (body.level == "bronze" and user.get("membership_tier") == "free_girl"):
        raise HTTPException(402, "Payment required — continue to checkout")
    from routes.billing import cancel_subscription_now  # noqa: E402

    await cancel_subscription_now(user)
    now = datetime.now(timezone.utc)
    await db.users.update_one({"id": user["id"]}, {"$set": {"level": body.level, "level_since": now}})
    await db.membership_payments.insert_one({
        "id": str(uuid.uuid4()), "user_id": user["id"], "level": body.level,
        "amount": 0.0, "kind": "downgrade", "created_at": now,
    })
    return public_user(await db.users.find_one({"id": user["id"]}, {"_id": 0}))


# ---------- Bulk import of Luxe businesses (paste a CSV/TSV, like the business-list import) ----------

LUXE_CATEGORY = {  # spreadsheet category → (Luxe category, price unit[, Fine Cuisine kind])
    "fine dining": ("fine_dining", "seat", "fine_dining"), "fine cuisine": ("fine_dining", "seat", "fine_dining"),
    "luxe eatery": ("fine_dining", "seat", "fine_dining"), "omakase": ("fine_dining", "seat", "fine_dining"),
    "patisserie": ("fine_dining", "seat", "patisserie"), "pastry": ("fine_dining", "seat", "patisserie"),
    "pastries": ("fine_dining", "seat", "patisserie"), "bakery": ("fine_dining", "seat", "bakery"),
    "bakeries": ("fine_dining", "seat", "bakery"), "dessert": ("fine_dining", "seat", "desserts"),
    "black car": ("black_car", "hour"), "chauffeur": ("black_car", "hour"), "car service": ("black_car", "hour"),
    "limousine": ("limo", "hour"), "limo": ("limo", "hour"), "party bus": ("limo", "hour"),
    "exotic car": ("exotic_car", "day"), "car rental": ("exotic_car", "day"),
    "mansion": ("mansion", "night"), "villa": ("mansion", "night"), "estate": ("mansion", "night"),
    "yacht": ("yacht", "hour"), "boat": ("yacht", "hour"),
    "private jet": ("jet", "hour"), "jet": ("jet", "hour"), "helicopter": ("helicopter", "hour"),
    "private chef": ("chef", "seat"), "chef": ("chef", "seat"), "catering": ("chef", "seat"),
    "security": ("security", "hour"), "bodyguard": ("security", "hour"),
}


def _luxe_category(raw: str):
    r = (raw or "").lower()
    for key, val in LUXE_CATEGORY.items():
        if key in r:
            return val
    return None


class LuxeImportIn(BaseModel):
    text: str = Field(min_length=5, max_length=2_000_000)


class LuxeImportOut(BaseModel):
    created: int
    updated: int
    skipped: List[str]


@router.post("/admin/partners/import", response_model=LuxeImportOut)
async def import_partners(body: LuxeImportIn, _: AdminDep):
    """Paste rows with Name, Category, City (+ Phone, Email, Website, Image, Description, Address, State, Country).
    Each becomes a Luxe listing: shown in Luxe with "price on request", Call and Ask concierge, until a price is set."""
    from routes.listings import parse_rows  # noqa: E402

    created = updated = 0
    skipped: List[str] = []
    for r in parse_rows(body.text):
        name = r.get("name", "").strip()
        cat = _luxe_category(r.get("category", ""))
        if not name:
            continue
        if not cat:
            skipped.append(f"{name}: category “{r.get('category', '')}” isn't a Luxe service")
            continue
        city = r.get("city", "").strip()
        if not city:
            skipped.append(f"{name}: no city")
            continue
        img = r.get("image_url", "").strip()
        site = r.get("website", "").strip()
        doc = {
            "name": name[:80], "category": cat[0], "price_unit": cat[1], "city": city[:60],
            "state": r.get("state", "").strip() or None, "country": r.get("country", "").strip() or None,
            "image_url": img if img.startswith("https://") else DINING_DEFAULT_IMAGE.get(cat[2] if len(cat) > 2 else "", LUXE_DEFAULT_IMAGE),
            "description": (r.get("description", "").strip() or f"{r.get('category', '').strip()} in {city}.")[:600],
            "phone": r.get("phone", "").strip() or None, "email": r.get("email", "").strip().lower() or None,
            "website": (site if not site or site.startswith("http") else f"https://{site}") or None,
            "address": r.get("address", "").strip() or None, "listing": True,
            "kind": cat[2] if len(cat) > 2 else None,
        }
        old = await db.partners.find_one({"name": doc["name"], "city": doc["city"], "retired": {"$ne": True}}, {"_id": 0, "id": 1, "listing": 1})
        if old:
            if old.get("listing"):  # never overwrite a partner the team set up with prices
                await db.partners.update_one({"id": old["id"]}, {"$set": doc})
                updated += 1
            else:
                skipped.append(f"{name}: already a bookable partner")
            continue
        await db.partners.insert_one({"id": str(uuid.uuid4()), **doc, "base_price": 0.0, "public_price": 0.0, "rating": 0.0,
                                      "min_level": "bronze", "created_at": datetime.now(timezone.utc)})
        created += 1
    return LuxeImportOut(created=created, updated=updated, skipped=skipped[:200])
