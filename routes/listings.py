"""Business listings Nocturne adds itself (clubs, bars, lounges, restaurants, hotels, afterhours spots) and the
claim flow that hands a listing to its real owner.

- Admin pastes the business list (CSV, or rows copied straight from Excel/Google Sheets) → listings are created
  or updated (matched by name + city). They show to members right away with address, phone and photos.
- An unclaimed listing can't take bookings or payments; members call the business instead.
- The business taps "Claim this page" with a business account → admin approves → the page is theirs to edit,
  post events and take bookings once they're on a business plan.
"""
import csv
import io
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from server import current_user, db, require_roles
from routes.social import maybe_user

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]
AdminDep = Annotated[dict, Depends(require_roles("admin"))]

# Explore / Home groups → the venue categories in each
GROUPS = {
    "clubs": ["Nightclub", "Club"],
    "bars": ["Bars & Lounges", "Bar", "Sports Bar", "Lounge", "Rooftop", "Rooftop Lounge", "Cocktail Bar"],
    "restaurants": ["Restaurant", "Restaurant & Bar"],
    "hotels": ["Hotel"],
    "afterhours": ["Afterhours"],
}
_IMG = "?crop=entropy&cs=srgb&fm=jpg&w=1200&q=80"
DEFAULT_IMAGE = {
    "Nightclub": "https://images.unsplash.com/photo-1545128485-c400e7702796" + _IMG,
    "Bars & Lounges": "https://images.unsplash.com/photo-1572116469696-31de0f17cc34" + _IMG,
    "Sports Bar": "https://images.unsplash.com/photo-1572116469696-31de0f17cc34" + _IMG,
    "Lounge": "https://images.unsplash.com/photo-1630395822970-acd6a691d97e" + _IMG,
    "Restaurant": "https://images.unsplash.com/photo-1600891964599-f61ba0e24092" + _IMG,
    "Hotel": "https://images.unsplash.com/photo-1756981168649-0e3c3c8a32f3" + _IMG,
    "Afterhours": "https://images.unsplash.com/photo-1545128485-c400e7702796" + _IMG,
}


def group_categories(group: str) -> List[str]:
    return GROUPS.get(group.lower(), [])


def _category(raw: str) -> str:
    """Maps whatever the sheet says to Nocturne's categories (sport bars go under bars)."""
    t = (raw or "").strip().lower()
    if re.search(r"after ?hours?", t):
        return "Afterhours"
    if re.search(r"night ?club|\bclub\b|disco", t):
        return "Nightclub"
    if re.search(r"hotel|resort|motel|inn\b", t):
        return "Hotel"
    if re.search(r"sport", t):
        return "Sports Bar"
    if re.search(r"lounge|hookah", t):
        return "Lounge"
    if re.search(r"rooftop", t):
        return "Rooftop"
    if re.search(r"bar|pub|tavern|brewery|saloon|cocktail|wine", t):
        return "Bars & Lounges"
    if re.search(r"restaurant|grill|kitchen|steak|sushi|bistro|cafe|eatery|dining|pizz|taco|bbq", t):
        return "Restaurant"
    return "Bars & Lounges" if not t else raw.strip().title()[:40]


# header names people actually use → our field
ALIASES = {
    "name": ["name", "business", "business name", "venue", "venue name", "company", "title"],
    "category": ["category", "type", "business type", "section", "kind"],
    "address": ["address", "street", "street address", "full address", "location"],
    "city": ["city", "town"],
    "state": ["state", "region", "province"],
    "zip": ["zip", "zip code", "zipcode", "postal", "postal code", "postcode"],
    "phone": ["phone", "phone number", "telephone", "tel", "mobile", "contact"],
    "email": ["email", "e-mail", "email address"],
    "website": ["website", "web", "url", "site", "link"],
    "image_url": ["image", "image url", "photo", "photo url", "picture", "img"],
    "description": ["description", "about", "notes", "summary"],
    "country": ["country"],
    "price_range": ["price", "price range", "price level", "cost"],
    "cuisine": ["cuisine", "food", "food type"],
    "happy_hours": ["happy hour", "happy hours"],
    "gallery": ["photos", "more photos", "gallery", "extra photos", "images"],
    "health_grade": ["health grade", "grade", "inspection grade"],
}


def _norm(h: str) -> str:
    return re.sub(r"[^a-z ]", "", (h or "").strip().lower().replace("_", " "))


def parse_rows(text: str) -> List[dict]:
    text = text.strip("\ufeff\n\r ")
    if not text:
        return []
    first = text.splitlines()[0]
    delim = "\t" if first.count("\t") >= first.count(",") and "\t" in first else ","
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    rows = list(reader)
    header = [_norm(h) for h in rows[0]]
    col = {}
    for field, names in ALIASES.items():
        for i, h in enumerate(header):
            if h in names and field not in col:
                col[field] = i
    if "name" not in col:
        raise HTTPException(400, "The first row must be the column names, including a Name column")
    out = []
    for r in rows[1:]:
        if not any(c.strip() for c in r):
            continue
        out.append({f: (r[i].strip() if i < len(r) else "") for f, i in col.items()})
    return out


_CITY_STATE = re.compile(r",\s*([^,]+?),\s*([A-Z]{2})\s*(\d{5})?(?:,\s*(?:USA|United States|US))?\s*$")


class ImportIn(BaseModel):
    text: str = Field(min_length=5, max_length=2_000_000)
    default_city: Optional[str] = Field(default=None, max_length=60)
    default_state: str = Field(default="CA", max_length=30)


class ImportOut(BaseModel):
    created: int
    updated: int
    skipped: List[str]


@router.post("/admin/listings/import", response_model=ImportOut)
async def import_listings(body: ImportIn, _: AdminDep):
    rows = parse_rows(body.text)
    created = updated = 0
    skipped: List[str] = []
    now = datetime.now(timezone.utc)
    for n, r in enumerate(rows, start=2):
        name = r.get("name", "")[:80]
        if len(name) < 2:
            skipped.append(f"Row {n}: no name")
            continue
        city, state, zipc = r.get("city", ""), r.get("state", ""), r.get("zip", "")
        m = _CITY_STATE.search(r.get("address", ""))
        if m:
            city, state, zipc = city or m.group(1).strip(), state or m.group(2), zipc or (m.group(3) or "")
        city = (city or body.default_city or "").strip()[:60]
        if not city:
            skipped.append(f"Row {n} ({name}): no city — add a City column or a full address")
            continue
        category = _category(r.get("category", ""))
        image = r.get("image_url", "")
        image = image if image.startswith("https://") else DEFAULT_IMAGE.get(category, DEFAULT_IMAGE["Bars & Lounges"])
        website = r.get("website", "")
        if website and not website.startswith(("http://", "https://")):
            website = "https://" + website
        fields = {
            "name": name, "city": city, "state": (state or body.default_state)[:30], "category": category,
            "address": r.get("address") or None, "zip": zipc or None, "phone": r.get("phone") or None,
            "email": (r.get("email") or "").lower() or None, "website": website or None,
            "listing": True,
        }
        desc = r.get("description") or f"{name} — {category.lower()} in {city}."
        price = r.get("price_range", "").strip()
        if price.isdigit():  # "3" → "$$$"
            price = "$" * max(1, min(4, int(price)))
        if price and not re.fullmatch(r"\${1,4}", price):
            price = ""
        gallery = [u for u in re.split(r"[\s|,;]+", r.get("gallery", "")) if u.startswith("https://")][:12]
        grade = r.get("health_grade", "").strip().upper()[:1]
        fields.update({
            "country": r.get("country") or None, "cuisine": (r.get("cuisine") or "")[:60] or None,
            "happy_hours": (r.get("happy_hours") or "")[:200] or None,
            # grades from the list still need an admin check before the A-grade restaurant board shows them
            "health_grade": grade if grade in ("A", "B", "C") else None,
            "grade_verified": False if grade in ("A", "B", "C") else None,
        })
        existing = await db.venues.find_one({"name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}, "city": city},
                                            {"_id": 0, "id": 1, "owner_id": 1, "image_url": 1, "description": 1})
        if existing:
            if existing.get("owner_id"):  # the business owns its page now — don't overwrite their edits
                skipped.append(f"Row {n} ({name}): already claimed by the business")
                continue
            upd = {k: v for k, v in fields.items() if v}
            if r.get("image_url", "").startswith("https://"):
                upd["image_url"] = image
            if r.get("description"):
                upd["description"] = desc
            if price:
                upd["price_range"] = price
            if gallery:
                upd["gallery"] = gallery
            await db.venues.update_one({"id": existing["id"]}, {"$set": upd})
            updated += 1
        else:
            await db.venues.insert_one({
                "id": str(uuid.uuid4()), **fields, "image_url": image, "description": desc,
                "rating": 0.0, "price_range": price or "$$", "min_level": "bronze", "owner_id": None, "gallery": gallery,
                "created_at": now,
            })
            created += 1
    return ImportOut(created=created, updated=updated, skipped=skipped[:200])


# ---------- claim a listing ----------

class ClaimIn(BaseModel):
    note: str = Field(default="", max_length=400)  # e.g. "I'm the GM, call me on …"


class ClaimOut(BaseModel):
    id: str
    venue_id: str
    venue_name: str
    venue_city: str
    venue_phone: Optional[str] = None
    user_id: str
    user_name: str
    user_email: str
    user_phone: Optional[str] = None
    note: str
    status: str
    created_at: datetime


@router.post("/venues/{vid}/claim", response_model=ClaimOut, status_code=201)
async def claim_listing(vid: str, body: ClaimIn, user: UserDep):
    if user["role"] != "venue_owner":
        raise HTTPException(403, "Sign up with a business account to claim this page")
    v = await db.venues.find_one({"id": vid}, {"_id": 0})
    if not v:
        raise HTTPException(404, "Listing not found")
    if v.get("owner_id"):
        raise HTTPException(409, "This page is already managed by its business")
    if await db.venue_claims.find_one({"venue_id": vid, "user_id": user["id"], "status": "pending"}, {"_id": 1}):
        raise HTTPException(409, "Your claim is already waiting for review")
    doc = {"id": str(uuid.uuid4()), "venue_id": vid, "venue_name": v["name"], "venue_city": v.get("city", ""),
           "venue_phone": v.get("phone"), "user_id": user["id"], "user_name": user["full_name"], "user_email": user["email"],
           "user_phone": user.get("phone"), "note": body.note.strip(), "status": "pending",
           "created_at": datetime.now(timezone.utc)}
    await db.venue_claims.insert_one(doc)
    await db.venues.update_one({"id": vid}, {"$set": {"claim_pending": True}})
    from routes.push import notify as push  # noqa: E402

    admins = [a["id"] async for a in db.users.find({"role": "admin"}, {"id": 1})]
    push(admins, "New listing claim", f"{user['full_name']} wants to manage {v['name']}", "/admin/claims", key=f"claim-{doc['id']}")
    doc.pop("_id", None)
    return ClaimOut(**doc)


@router.get("/admin/claims", response_model=List[ClaimOut])
async def list_claims(_: AdminDep, status: str = "pending"):
    cur = db.venue_claims.find({"status": status}, {"_id": 0}).sort("created_at", -1).limit(200)
    return [ClaimOut(**c) async for c in cur]


@router.post("/admin/claims/{cid}/{decision}", response_model=ClaimOut)
async def decide_claim(cid: str, decision: str, _: AdminDep):
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "Approve or reject")
    c = await db.venue_claims.find_one({"id": cid, "status": "pending"}, {"_id": 0})
    if not c:
        raise HTTPException(404, "Claim not found or already decided")
    from routes.push import notify as push  # noqa: E402

    if decision == "approve":
        res = await db.venues.update_one({"id": c["venue_id"], "owner_id": None},
                                         {"$set": {"owner_id": c["user_id"], "claim_pending": False, "claimed_at": datetime.now(timezone.utc)}})
        if not res.modified_count:
            raise HTTPException(409, "This page was already given to another business")
        # every other pending claim on the same page is turned down
        await db.venue_claims.update_many({"venue_id": c["venue_id"], "status": "pending", "id": {"$ne": cid}}, {"$set": {"status": "rejected"}})
        push([c["user_id"]], f"{c['venue_name']} is yours", "Your page is approved — add photos, events and tables.",
             f"/venue/{c['venue_id']}", key=f"claim-ok-{cid}")
        # tell everyone following the page it's bookable in the app now
        fans = [f["user_id"] async for f in db.venue_follows.find({"venue_id": c["venue_id"]}, {"user_id": 1})
                if f["user_id"] != c["user_id"]]
        if fans:
            push(fans, f"{c['venue_name']} is now on Nocturne", "Book tables and get on the guest list right in the app.",
                 f"/venue/{c['venue_id']}", key=f"claim-fans-{cid}")
    else:
        if not await db.venue_claims.find_one({"venue_id": c["venue_id"], "status": "pending", "id": {"$ne": cid}}, {"_id": 1}):
            await db.venues.update_one({"id": c["venue_id"]}, {"$set": {"claim_pending": False}})
        push([c["user_id"]], "Listing claim not approved", f"We couldn't confirm you manage {c['venue_name']}. Reply in Support to try again.",
             "/support", key=f"claim-no-{cid}")
    await db.venue_claims.update_one({"id": cid}, {"$set": {"status": "approved" if decision == "approve" else "rejected",
                                                             "decided_at": datetime.now(timezone.utc)}})
    c["status"] = "approved" if decision == "approve" else "rejected"
    return ClaimOut(**c)


# ---------- leads: taps on Call / Directions / Website / Email ----------

TAP_KINDS = ("call", "directions", "website", "email")


class TapIn(BaseModel):
    kind: str


@router.post("/venues/{vid}/tap", status_code=204)
async def log_tap(vid: str, body: TapIn, user: Optional[dict] = Depends(maybe_user)):
    """Counts the people Nocturne sends to a business. Each person counts once per venue, action and day."""
    if body.kind not in TAP_KINDS:
        raise HTTPException(400, "Unknown action")
    if not await db.venues.find_one({"id": vid}, {"_id": 1}):
        raise HTTPException(404, "Venue not found")
    now = datetime.now(timezone.utc)
    if user:
        key = {"venue_id": vid, "kind": body.kind, "user_id": user["id"], "day": now.strftime("%Y-%m-%d")}
        await db.venue_taps.update_one(key, {"$setOnInsert": {**key, "created_at": now}}, upsert=True)
    else:
        await db.venue_taps.insert_one({"venue_id": vid, "kind": body.kind, "user_id": None,
                                        "day": now.strftime("%Y-%m-%d"), "created_at": now})


class LeadRow(BaseModel):
    venue_id: str
    name: str
    city: str = ""
    category: str = ""
    phone: Optional[str] = None
    email: Optional[str] = None
    verified: bool = False
    claim_pending: bool = False
    calls: int = 0
    directions: int = 0
    website: int = 0
    email_taps: int = 0
    total: int = 0
    people: int = 0


class LeadsOut(BaseModel):
    days: int
    total: int
    calls: int
    venues: List[LeadRow]


@router.get("/admin/leads", response_model=LeadsOut)
async def leads(_: AdminDep, days: int = 30, unclaimed_only: bool = False):
    """Per venue: how many people Nocturne sent them. Sales uses this to get businesses to claim their page."""
    days = max(1, min(days, 365))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows: dict = {}
    async for r in db.venue_taps.aggregate([
        {"$match": {"created_at": {"$gte": since}}},
        {"$group": {"_id": {"v": "$venue_id", "k": "$kind"}, "n": {"$sum": 1}, "people": {"$addToSet": "$user_id"}}},
    ]):
        row = rows.setdefault(r["_id"]["v"], {"people": set()})
        row[r["_id"]["k"]] = r["n"]
        row["people"].update(p for p in r["people"] if p)
    out = []
    if rows:
        async for v in db.venues.find({"id": {"$in": list(rows)}}, {"_id": 0, "id": 1, "name": 1, "city": 1, "category": 1,
                                                                     "phone": 1, "email": 1, "owner_id": 1, "claim_pending": 1}):
            if unclaimed_only and v.get("owner_id"):
                continue
            t = rows[v["id"]]
            calls, dirs, web, mail = (t.get(k, 0) for k in TAP_KINDS)
            out.append(LeadRow(venue_id=v["id"], name=v["name"], city=v.get("city", ""), category=v.get("category", ""),
                               phone=v.get("phone"), email=v.get("email"), verified=bool(v.get("owner_id")),
                               claim_pending=bool(v.get("claim_pending")), calls=calls, directions=dirs, website=web,
                               email_taps=mail, total=calls + dirs + web + mail, people=len(t["people"])))
    out.sort(key=lambda r: (-r.total, -r.calls, r.name))
    return LeadsOut(days=days, total=sum(r.total for r in out), calls=sum(r.calls for r in out), venues=out[:500])
