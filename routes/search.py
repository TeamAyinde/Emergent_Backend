"""One search for members: events, venues/restaurants and Luxe eateries/services, narrowed by ZIP code, city, state or country."""
import re
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Query

from server import db

router = APIRouter(prefix="/api")

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado", "CT": "Connecticut",
    "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin",
    "WY": "Wyoming", "DC": "District of Columbia",
}
US_NAMES = {"usa", "us", "united states", "united states of america", "america"}
ZIP_RX = re.compile(r"^\d{5}(-\d{4})?$")


def _rx(s: str) -> dict:
    return {"$regex": re.escape(s), "$options": "i"}


def location_filter(where: str, kind: Literal["venue", "partner"] = "venue") -> Optional[dict]:
    """ZIP → exact zip; US state name/code → state; country (USA = venues without a country too); otherwise city/state/country text."""
    w = where.strip()[:60]
    if not w:
        return None
    if ZIP_RX.match(w):
        return {"zip": {"$regex": f"^{w[:5]}"}}
    up = w.upper()
    if up in US_STATES or w.lower() in {n.lower() for n in US_STATES.values()}:
        code = up if up in US_STATES else next(k for k, n in US_STATES.items() if n.lower() == w.lower())
        return {"$or": [{"state": {"$regex": f"^({code}|{re.escape(US_STATES[code])})$", "$options": "i"}}]}
    if w.lower() in US_NAMES:
        return {"$or": [{"country": {"$in": [None, ""]}}, {"country": {"$regex": "^(usa|us|united states.*)$", "$options": "i"}}]} \
            if kind == "venue" else {"country": {"$regex": "^(usa|us|united states.*)$", "$options": "i"}}
    return {"$or": [{"city": _rx(w)}, {"state": _rx(w)}, {"country": _rx(w)}, {"zip": _rx(w)}]}


@router.get("/search")
async def search(q: str = Query(default="", max_length=80), where: str = Query(default="", max_length=60),
                 type: Literal["all", "events", "venues", "luxe"] = "all"):
    from routes.business import hidden_venue_ids  # noqa: E402

    q = q.strip()
    loc = location_filter(where)
    hidden = list(await hidden_venue_ids())
    out: dict = {"events": [], "venues": [], "luxe": [], "where": where.strip()}

    vfilt: dict = {"$and": [{"id": {"$nin": hidden}}]}
    if loc:
        vfilt["$and"].append(loc)
    if type in ("all", "venues"):
        f = dict(vfilt)
        if q:
            f["$and"] = f["$and"] + [{"$or": [{"name": _rx(q)}, {"category": _rx(q)}, {"cuisine": _rx(q)}, {"description": _rx(q)}]}]
        out["venues"] = await db.venues.find(f, {"_id": 0, "id": 1, "name": 1, "city": 1, "state": 1, "country": 1, "zip": 1, "category": 1,
                                                 "image_url": 1, "rating": 1, "health_grade": 1, "plan_badge": 1, "plan_rank": 1, "cuisine": 1}) \
            .sort([("plan_rank", -1), ("rating", -1)]).to_list(40)
    if type in ("all", "events"):
        ef: dict = {"date": {"$gte": datetime.now(timezone.utc)}, "venue_id": {"$nin": hidden}, "status": {"$nin": ["cancelled", "draft"]}, "password_hash": {"$in": [None, ""]}}
        if loc:
            ids = await db.venues.distinct("id", vfilt)
            ef["venue_id"] = {"$in": ids, "$nin": hidden}
        if q:
            ef["$or"] = [{"title": _rx(q)}, {"description": _rx(q)}, {"venue_name": _rx(q)}, {"category": _rx(q)}]
        out["events"] = await db.events.find(ef, {"_id": 0, "id": 1, "title": 1, "date": 1, "venue_name": 1, "venue_id": 1, "city": 1,
                                                  "image_url": 1, "price": 1, "plan_rank": 1}).sort("date", 1).to_list(40)
    if type in ("all", "luxe"):
        pf: dict = {"retired": {"$ne": True}}
        ploc = location_filter(where, "partner")
        conds = [c for c in (ploc, {"$or": [{"name": _rx(q)}, {"description": _rx(q)}, {"kind": _rx(q)}, {"category": _rx(q)}]} if q else None) if c]
        if conds:
            pf["$and"] = conds
        out["luxe"] = await db.partners.find(pf, {"_id": 0, "id": 1, "name": 1, "city": 1, "country": 1, "category": 1, "kind": 1,
                                                  "image_url": 1, "rating": 1, "accolade": 1, "base_price": 1, "price_unit": 1}) \
            .sort("rating", -1).to_list(40)
    return out
