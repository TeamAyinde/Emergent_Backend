"""Nocturne API — hospitality + nightlife events + promoter payouts."""
import asyncio
import logging
import os
import re
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, List, Optional

import bcrypt
import jwt
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, EmailStr, Field, ValidationError, model_validator
from pymongo import ASCENDING, DESCENDING, IndexModel
from starlette.middleware.cors import CORSMiddleware

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]
JWT_SECRET = os.environ["JWT_SECRET"]
JWT_ALG = "HS256"
JWT_ISSUER = "nocturne-api"
JWT_EXPIRE_MINUTES = 60 * 24 * 7  # one week
if len(JWT_SECRET) < 32:
    logging.getLogger(__name__).warning("JWT_SECRET is shorter than 32 characters — use a long random value in production")

# Public URL of this API (used for the Google sign-in callback), e.g. https://api.yourdomain.com
PUBLIC_API_URL = os.environ.get("PUBLIC_API_URL", "").rstrip("/")
# Comma-separated list of web origins allowed to call the API, e.g. https://emergents.netlify.app
CORS_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
# Mobile deep-link schemes the API may redirect back to (payments, Google sign-in)
APP_SCHEME = os.environ.get("APP_SCHEME", "nocturne").strip().rstrip(":/")
APP_SCHEMES = tuple(dict.fromkeys(["exp://", "exps://", f"{APP_SCHEME}://", "nocturne://", "frontend://", "emergents://"]))
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
# Demo accounts + sample venues are created ONLY when this is "true" (local development)
SEED_DEMO_DATA = os.environ.get("SEED_DEMO_DATA", "false").strip().lower() == "true"
# Luxe partners + Journal articles (catalog content, no accounts or passwords) — on by default
SEED_CATALOG = os.environ.get("SEED_CATALOG", "true").strip().lower() == "true"

ALLOWED_ROLES = {"guest", "promoter", "venue_owner", "admin"}
MEMBERSHIP_TIERS = {"free_girl", "trial_male", "member", "premium", "venue", "corporate"}
SELF_SERVE_TIERS = {"free_girl", "trial_male", "member"}
LEVEL_RANK = {"bronze": 0, "silver": 1, "gold": 2}
LEVEL_PRICE = {"bronze": 14.99, "silver": 49.0, "gold": 149.0}
LEVEL_BOOKING_FEE = {"bronze": 0.25, "silver": 0.20, "gold": 0.15}
LEVEL_TICKET_DISCOUNT = {"bronze": 0.0, "silver": 0.10, "gold": 0.20}
SERVICE_PRICES = {"table": 200.0, "booth": 400.0, "bottle": 800.0}
PLATFORM_FEE_PCT = 0.15  # 15% platform fee on tickets / reservations
WITHDRAWAL_FEE = 2.00

client = AsyncIOMotorClient(MONGO_URL, tz_aware=True)
db = client[DB_NAME]
security = HTTPBearer(auto_error=False)

INDEXES: dict[str, list[IndexModel]] = {
    "users": [
        IndexModel([("id", ASCENDING)], name="id", unique=True),
        IndexModel([("email", ASCENDING)], name="email", unique=True),
        IndexModel([("referral_code", ASCENDING)], name="referral_code"),
    ],
    "events": [
        IndexModel([("id", ASCENDING)], name="id", unique=True),
        IndexModel([("date", ASCENDING)], name="date_asc"),
        IndexModel([("venue_id", ASCENDING)], name="venue"),
    ],
    "venues": [
        IndexModel([("id", ASCENDING)], name="id", unique=True),
        IndexModel([("city", ASCENDING)], name="city"),
    ],
    "tickets": [
        IndexModel([("id", ASCENDING)], name="id", unique=True),
        IndexModel([("user_id", ASCENDING)], name="user"),
        IndexModel([("event_id", ASCENDING)], name="event"),
        IndexModel([("promoter_id", ASCENDING)], name="promoter"),
        IndexModel([("event_date", ASCENDING)], name="event_date"),
    ],
    "venue_vips": [IndexModel([("venue_id", ASCENDING), ("user_id", ASCENDING)], name="venue_user", unique=True)],
    "door_staff": [
        IndexModel([("venue_id", ASCENDING), ("user_id", ASCENDING)], name="venue_user"),
        IndexModel([("email", ASCENDING)], name="email"),
    ],
    "reservations": [
        IndexModel([("id", ASCENDING)], name="id", unique=True),
        IndexModel([("user_id", ASCENDING)], name="user"),
    ],
}


async def ensure_indexes() -> None:
    for collection, models in INDEXES.items():
        for model in models:
            try:
                await db[collection].create_indexes([model])
            except Exception as exc:
                logging.getLogger(__name__).error("index %s: %s", model.document["name"], exc)


app = FastAPI(title="Nocturne API")


@app.get("/health", include_in_schema=False)
@app.head("/health", include_in_schema=False)
async def health():
    return {"status": "ok"}


api = APIRouter(prefix="/api")

# ---------- Models ----------

class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)
    full_name: str = Field(min_length=1, max_length=80)
    role: str = "guest"
    membership_tier: str = "member"
    phone: Optional[str] = Field(default=None, max_length=30)
    city: Optional[str] = Field(default=None, max_length=60)
    marketing_opt_in: bool = True
    invite_code: Optional[str] = Field(default=None, max_length=20)  # a friend's referral code
    ladies: bool = False  # self-declared for ladies' free guest lists (ID checked at the door)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    biz_active: bool = True  # venue owners: has a business plan
    id: str
    email: EmailStr
    full_name: str
    role: str
    membership_tier: str
    level: str = "bronze"
    level_since: Optional[datetime] = None
    referral_code: str
    wallet_balance: float
    points: int = 0
    credit_balance: float = 0.0
    gift_level: Optional[str] = None
    gift_until: Optional[datetime] = None
    marketing_opt_in: bool = False
    phone: Optional[str] = None
    city: Optional[str] = None
    ladies: bool = False
    bio: Optional[str] = None
    photo_url: Optional[str] = None


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class VenueOut(BaseModel):
    id: str
    name: str
    city: str
    state: str
    category: str
    image_url: str
    rating: float
    price_range: str
    description: str
    min_level: str = "bronze"
    featured_until: Optional[datetime] = None
    featured: bool = False
    guest_rating: Optional[float] = None  # average of post-event feedback
    guest_rating_count: int = 0
    owner_id: Optional[str] = None
    gallery: List[str] = []
    address: Optional[str] = None
    website: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    contact_phones: List[str] = []
    promotions: Optional[str] = None
    happy_hours: Optional[str] = None
    ladies_fee: Optional[float] = None
    birthday_perk: Optional[str] = None  # e.g. "Free bottle for your birthday week"
    welcome_message: Optional[str] = None
    welcome_perk: Optional[str] = None  # drink | entry — free offer with the welcome
    health_grade: Optional[str] = None  # A | B | C (restaurants)
    grade_verified: Optional[bool] = None  # False = waiting for an admin grade check
    dinner_settings: Optional[dict] = None  # {open, close, max_tables}
    plan_rank: Optional[int] = None  # owner's business plan (placement)
    plan_badge: Optional[str] = None  # "Verified Elite" / "Luxe Collection"
    zip: Optional[str] = None
    country: Optional[str] = None
    cuisine: Optional[str] = None
    auto_party_posts: bool = False
    cancel_hours: Optional[int] = 24  # members can cancel for money back until this many hours before (None = no refunds)
    cancel_refund_to: str = "card"  # "card" | "credit"
    table_commission_pct: Optional[float] = None  # promoter share of tables (10–20%, default 10)
    listing: bool = False  # added by Nocturne from public info; the business hasn't claimed it yet if owner_id is empty
    claim_pending: bool = False
    verified: bool = False  # the business runs this page on Nocturne (claimed or signed up) — bookable in the app

    @model_validator(mode="before")
    @classmethod
    def _verified_from_owner(cls, data):
        if isinstance(data, dict):
            data = {**data, "verified": bool(data.get("owner_id"))}
        return data


def _tier_open(t: dict, now: datetime) -> tuple[bool, str]:
    """(on sale, why not)."""
    if t.get("hidden"):
        return False, "Hidden"
    q = t.get("quantity")
    if q is not None and t.get("sold", 0) >= q:
        return False, "Sold out"
    ends = t.get("ends_at")
    if ends and (ends if ends.tzinfo else ends.replace(tzinfo=timezone.utc)) <= now:
        return False, "Sales ended"
    return True, ""


def tier_states(ev: dict) -> list:
    """Every ticket type with its live state. A tier set to open after the one above stays closed until that one
    sells out or ends (early bird → general → at the door)."""
    now = datetime.now(timezone.utc)
    out, prev_open = [], False
    for t in sorted(ev.get("tiers") or [], key=lambda x: x.get("order", 0)):
        ok, why = _tier_open(t, now)
        if ok and t.get("after_previous") and prev_open:
            ok, why = False, "Opens when the tier above sells out"
        out.append({**t, "on_sale": ok, "note": why})
        if not t.get("hidden"):
            prev_open = ok
    return out


def public_tiers(ev: dict) -> list:
    out = []
    for t in tier_states(ev):
        if t.get("hidden"):
            continue
        q = t.get("quantity")
        out.append({"id": t["id"], "name": t["name"], "price": t["price"], "on_sale": t["on_sale"], "note": t["note"],
                    "left": None if q is None else max(0, q - t.get("sold", 0)),
                    "ends_at": t.get("ends_at").isoformat() if isinstance(t.get("ends_at"), datetime) else t.get("ends_at")})
    return out


class EventOut(BaseModel):
    plan_rank: Optional[int] = None
    id: str
    title: str
    venue_id: str
    venue_name: str
    city: str
    date: datetime
    price: float
    image_url: str
    description: str
    tags: List[str]
    tickets_sold: int = 0
    min_level: str = "bronze"
    capacity: int = 200
    approval_required: bool = False
    plus_one_limit: int = 7
    guest_list_visible: bool = True
    has_tables: bool = False
    created_by: Optional[str] = None
    featured: bool = False
    spotlight: bool = False
    doors_at: Optional[datetime] = None  # `date` is the start time
    ends_at: Optional[datetime] = None
    series_id: Optional[str] = None  # weekly party
    tiers: List[dict] = []  # ticket types on sale (public view: id, name, price, left, on_sale, note)
    kickback_pct: Optional[float] = None  # guests earn this % of each ticket sold through their link
    private: bool = False  # hidden from feeds; the page needs the password
    locked: bool = False  # private and this viewer hasn't entered the password

    @model_validator(mode="before")
    @classmethod
    def _public_view(cls, data):
        if isinstance(data, dict):
            data = {**data, "tiers": public_tiers(data), "private": bool(data.get("password_hash"))}
        return data


class EventCreate(BaseModel):
    title: str
    venue_id: str
    date: datetime
    price: float
    image_url: str
    description: str
    tags: List[str] = []
    min_level: Optional[str] = None
    capacity: int = Field(default=200, ge=1, le=10000)
    approval_required: bool = False
    plus_one_limit: int = Field(default=3, ge=0, le=7)
    guest_list_visible: bool = True
    table_min_spend: Optional[float] = Field(default=None, ge=0, le=100000)
    doors_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None


class TicketPurchaseIn(BaseModel):
    event_id: str
    promoter_code: Optional[str] = None
    quantity: int = 1


class TicketOut(BaseModel):
    id: str
    event_id: str
    event_title: str
    event_date: datetime
    venue_name: str
    user_id: str
    promoter_id: Optional[str]
    quantity: int
    total_paid: float
    platform_fee: float
    promoter_earning: float
    checked_in: bool
    created_at: datetime
    credit_used: float = 0.0
    status: str = "confirmed"  # confirmed | cancelled | refunded
    ladies_free: bool = False
    guest_woman: Optional[bool] = None  # filled at the door check-in: the guest registered as a woman (check ID)
    tier_name: Optional[str] = None  # ticket type (Early bird, VIP…)
    comp: bool = False  # free guest added by the host


class ReservationIn(BaseModel):
    venue_id: str
    date: datetime
    party_size: int
    service_type: str  # "table" | "bottle" | "booth"
    base_price: Optional[float] = None
    notes: Optional[str] = ""


class ReservationOut(BaseModel):
    id: str
    venue_id: str
    venue_name: str
    user_id: str
    date: datetime
    party_size: int
    service_type: str
    base_price: float
    platform_fee: float
    total: float
    status: str
    notes: str
    created_at: datetime


class PromoterStats(BaseModel):
    total_earnings: float
    tickets_sold: int
    guests_checked_in: int
    referral_code: str
    rank: int


class LeaderboardEntry(BaseModel):
    user_id: str
    full_name: str
    earnings: float
    tickets_sold: int


class WithdrawIn(BaseModel):
    amount: float


# ---------- Helpers ----------

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), stored.encode())
    except (ValueError, TypeError):
        return False


def issue_token(user: dict) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user["id"],
        "role": user["role"],
        "iss": JWT_ISSUER,
        "iat": now,
        "exp": now + timedelta(minutes=JWT_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALG)


def _active_gift(u: dict) -> dict:
    until = u.get("gift_until")
    if until and (until if until.tzinfo else until.replace(tzinfo=timezone.utc)) > datetime.now(timezone.utc):
        return {"gift_level": u.get("gift_level"), "gift_until": until}
    return {}


def public_user(u: dict) -> UserOut:
    return UserOut(
        id=u["id"],
        email=u["email"],
        full_name=u["full_name"],
        role=u["role"],
        membership_tier=u["membership_tier"],
        biz_active=u.get("role") != "venue_owner" or bool(u.get("biz_comp")) or u.get("biz_status") in ("trialing", "active", "past_due"),
        level=user_level(u),
        level_since=u.get("level_since"),
        referral_code=u["referral_code"],
        wallet_balance=round(u.get("wallet_balance", 0.0), 2),
        points=int(u.get("points", 0)),
        credit_balance=round(u.get("credit_balance", 0.0), 2),
        **_active_gift(u),
        marketing_opt_in=u.get("marketing_opt_in", False),
        phone=u.get("phone"),
        city=u.get("city"),
        ladies=bool(u.get("ladies")),
        bio=u.get("bio"),
        photo_url=u.get("photo_url"),
    )


def _referral_code(name: str) -> str:
    base = "".join(c for c in name.upper() if c.isalpha())[:4] or "NOC"
    return f"{base}{uuid.uuid4().hex[:4].upper()}"


async def current_user(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)],
) -> dict:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not credentials or credentials.scheme.lower() != "bearer":
        raise unauthorized
    try:
        payload = jwt.decode(
            credentials.credentials,
            JWT_SECRET,
            algorithms=[JWT_ALG],
            issuer=JWT_ISSUER,
            options={"require": ["sub", "iss", "iat", "exp"]},
        )
        uid = payload["sub"]
    except (jwt.InvalidTokenError, KeyError):
        raise unauthorized
    user = await db.users.find_one({"id": uid}, {"_id": 0})
    if not user:
        raise unauthorized
    return user


def user_level(u: dict) -> str:
    if u.get("role") in ("admin", "venue_owner"):
        return "gold"
    base = u.get("level", "bronze")
    until = u.get("gift_until")
    if until and (until if until.tzinfo else until.replace(tzinfo=timezone.utc)) > datetime.now(timezone.utc):
        gift = u.get("gift_level", "bronze")
        if LEVEL_RANK.get(gift, 0) > LEVEL_RANK.get(base, 0):
            return gift  # a friend's gifted month
    return base


def require_level(u: dict, min_level: str) -> None:
    if LEVEL_RANK[user_level(u)] < LEVEL_RANK.get(min_level, 0):
        raise HTTPException(403, f"{min_level.capitalize()} membership required")


POINTS_MULTIPLIER = {"bronze": 1.0, "silver": 1.5, "gold": 2.0}


async def award_points(user: dict, amount: float, reason: str) -> int:
    """1 point per $1 spent; Silver 1.5x, Gold 2x."""
    pts = int(round(max(0.0, amount) * POINTS_MULTIPLIER[user_level(user)]))
    if pts <= 0:
        return 0
    await db.users.update_one({"id": user["id"]}, {"$inc": {"points": pts}})
    await db.points_ledger.insert_one({
        "id": str(uuid.uuid4()), "user_id": user["id"], "points": pts, "reason": reason,
        "created_at": datetime.now(timezone.utc),
    })
    return pts


async def record_venue_share(venue_id: Optional[str], amount: float, source: str, record_id: str) -> None:
    """Nocturne collected the money; log what it owes the venue (paid out by the admin)."""
    if not venue_id or amount <= 0:
        return
    venue = await db.venues.find_one({"id": venue_id}, {"_id": 0, "name": 1})
    await db.venue_payables.insert_one({
        "id": str(uuid.uuid4()), "venue_id": venue_id, "venue_name": (venue or {}).get("name", ""),
        "amount": round(amount, 2), "source": source, "record_id": record_id, "status": "owed",
        "created_at": datetime.now(timezone.utc),
    })


def make_tables(base: float, min_level: str) -> list:
    """Default floor plan: 4 main-floor tables, 3 VIP booths, 1 stage-side skybox (positions in %)."""
    plan = [
        ("T1", "Main Floor", 6, 1.0, 15, 62), ("T2", "Main Floor", 6, 1.0, 38, 62),
        ("T3", "Main Floor", 6, 1.0, 62, 62), ("T4", "Main Floor", 6, 1.0, 85, 62),
        ("V1", "VIP", 8, 2.0, 15, 85), ("V2", "VIP", 8, 2.0, 50, 85), ("V3", "VIP", 8, 2.0, 85, 85),
        ("S1", "Stage Skybox", 12, 4.0, 85, 30),
    ]
    tier_up = {"bronze": "silver", "silver": "gold", "gold": "gold"}
    return [
        {"id": tid, "name": tid, "section": sec, "capacity": cap, "min_spend": round(base * mult, 2),
         "x": x, "y": y, "min_level": tier_up[min_level] if sec != "Main Floor" else min_level}
        for (tid, sec, cap, mult, x, y) in plan
    ]


def require_roles(*roles: str):
    async def dep(user: Annotated[dict, Depends(current_user)]):
        if user["role"] not in roles:
            raise HTTPException(403, "Insufficient role")
        return user

    return dep


# ---------- Auth ----------

@api.post("/auth/register", response_model=TokenOut, status_code=201)
async def register(body: RegisterIn):
    if body.role not in ALLOWED_ROLES or body.role == "admin":
        raise HTTPException(400, "Role not allowed for self-registration")
    if body.role == "venue_owner":
        body.membership_tier = "venue"
    elif body.membership_tier not in SELF_SERVE_TIERS:
        raise HTTPException(400, "This membership tier requires payment")
    existing = await db.users.find_one({"email": body.email.lower()})
    if existing:
        raise HTTPException(409, "Email already registered")
    doc = {
        "id": str(uuid.uuid4()),
        "email": body.email.lower(),
        "password_hash": hash_password(body.password),
        "full_name": body.full_name.strip(),
        "role": body.role,
        "membership_tier": body.membership_tier,
        "level": "bronze",
        "level_since": datetime.now(timezone.utc),
        "referral_code": _referral_code(body.full_name),
        "wallet_balance": 0.0,
        "phone": (body.phone or "").strip() or None,
        "city": (body.city or "").strip() or None,
        "marketing_opt_in": body.marketing_opt_in,
        "ladies": body.ladies,
        "marketing_opt_in_at": datetime.now(timezone.utc) if body.marketing_opt_in else None,
        "created_at": datetime.now(timezone.utc),
    }
    if body.invite_code and body.invite_code.strip():
        friend = await db.users.find_one({"referral_code": body.invite_code.strip().upper()}, {"_id": 0, "id": 1})
        if not friend:
            raise HTTPException(400, "That invite code doesn't exist — check it or leave it blank")
        doc["referred_by"] = friend["id"]
    await db.users.insert_one(doc)
    doc.pop("_id", None)
    from routes.staff import claim_invites  # noqa: E402

    await claim_invites(doc)
    return {"access_token": issue_token(doc), "user": public_user(doc)}


def admin_login_alert(user: dict, request: Request, method: str) -> None:
    """Email the owner (SUPPORT_EMAIL, else the admin's own address) every time the admin account signs in."""
    if user.get("role") != "admin":
        return
    from html import escape

    from routes.notify import background  # noqa: E402
    from services.emailer import send_email  # noqa: E402

    to = os.environ.get("SUPPORT_EMAIL", "").strip() or user.get("email")
    if not to:
        return
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "unknown").split(",")[0].strip()
    agent = request.headers.get("user-agent", "unknown")[:200]
    when = datetime.now(timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("America/Los_Angeles")).strftime("%a %b %-d, %Y · %-I:%M %p PT")
    html = (f"<div style='font-family:Arial,sans-serif;color:#111;padding:24px'><h2>Admin sign-in to Nocturne</h2>"
            f"<p><b>{escape(user.get('email', ''))}</b> signed in with {escape(method)}.</p><ul style='line-height:1.7'>"
            f"<li>When: {escape(when)}</li><li>IP address: {escape(ip)}</li><li>Device: {escape(agent)}</li></ul>"
            "<p>If this wasn't you, change the ADMIN_PASSWORD secret and redeploy right away.</p></div>")
    background(send_email(to=to, subject="Nocturne: admin account signed in", html=html))


@api.post("/auth/login", response_model=TokenOut)
async def login(body: LoginIn, request: Request):
    user = await db.users.find_one({"email": body.email.lower()}, {"_id": 0})
    if not user or not verify_password(body.password, user.get("password_hash") or ""):
        raise HTTPException(401, "Incorrect email or password")
    admin_login_alert(user, request, "email and password")
    return {"access_token": issue_token(user), "user": public_user(user)}


class GoogleSessionIn(BaseModel):
    session_id: str = Field(min_length=1, max_length=512)


GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def _redirect_allowed(url: str) -> bool:
    """Only send sign-in results back to our own app or our own website."""
    if url.startswith(APP_SCHEMES):
        return True
    return any(url == o or url.startswith(o + "/") for o in CORS_ORIGINS)


def _google_callback_url() -> str:
    if not PUBLIC_API_URL:
        raise HTTPException(500, "PUBLIC_API_URL is not configured")
    return f"{PUBLIC_API_URL}/api/auth/google/callback"


def _auth_page(title: str, text: str):
    """A readable page instead of raw JSON when sign-in can't continue (the user sees this in their browser)."""
    from html import escape

    from fastapi.responses import HTMLResponse

    web = os.environ.get("WEB_APP_URL", "https://emergentapp.netlify.app").rstrip("/")
    return HTMLResponse(
        '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<body style="margin:0;background:#08070C;color:#FAFAFA;font-family:Helvetica,Arial,sans-serif;display:flex;'
        'min-height:100vh;align-items:center;justify-content:center"><div style="max-width:420px;padding:32px;text-align:center">'
        '<div style="color:#E5A93C;font-weight:bold;letter-spacing:2px;font-size:12px">NOCTURNE</div>'
        f'<h1 style="font-size:24px">{escape(title)}</h1><p style="color:#A6A3B3;line-height:1.5">{escape(text)}</p>'
        f'<p><a style="color:#E5A93C" href="{escape(web)}/sign-in">Back to sign in</a></p></div></body>', status_code=400)


async def _log_auth_error(reason: str, detail: str = "") -> None:
    """Keeps the last Google sign-in failures so an admin can see why (Admin → Google sign-in check)."""
    logging.getLogger("google_auth").warning("Google sign-in failed: %s %s", reason, detail[:300])
    try:
        await db.auth_errors.insert_one({"provider": "google", "reason": reason, "detail": detail[:500], "at": datetime.now(timezone.utc)})
    except Exception:
        pass


@api.get("/auth/google/start", include_in_schema=False)
async def google_start(redirect: str = Query(..., max_length=500)):
    """Step 1: send the user to Google's consent screen."""
    from urllib.parse import urlencode

    from fastapi.responses import RedirectResponse

    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET or not PUBLIC_API_URL:
        await _log_auth_error("not_configured", "GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET or PUBLIC_API_URL is missing")
        return _auth_page("Google sign-in isn't set up yet", "Please sign in with your email and password for now.")
    if not _redirect_allowed(redirect):
        await _log_auth_error("redirect_not_allowed", f"{redirect} is not in CORS_ORIGINS or the app schemes")
        return _auth_page("This sign-in link isn't allowed", "Open Nocturne from its official website or app and try again.")
    now = datetime.now(timezone.utc)
    state = jwt.encode(
        {"redirect": redirect, "iss": JWT_ISSUER, "iat": now, "exp": now + timedelta(minutes=10), "typ": "g-state"},
        JWT_SECRET, algorithm=JWT_ALG,
    )
    params = {
        "client_id": GOOGLE_CLIENT_ID, "redirect_uri": _google_callback_url(), "response_type": "code",
        "scope": "openid email profile", "state": state, "prompt": "select_account",
    }
    return RedirectResponse(f"{GOOGLE_AUTH_URL}?{urlencode(params)}", status_code=302)


@api.get("/auth/google/callback", include_in_schema=False)
async def google_callback(code: Optional[str] = None, state: Optional[str] = None, error: Optional[str] = None):
    """Step 2: Google sends the user back here; we hand the app a one-time session_id.
    Failures go back to the app as google_error=<reason> so it can say what happened."""
    import httpx
    from fastapi.responses import RedirectResponse

    try:
        st = jwt.decode(state or "", JWT_SECRET, algorithms=[JWT_ALG], issuer=JWT_ISSUER)
        redirect = st["redirect"]
        if st.get("typ") != "g-state" or not _redirect_allowed(redirect):
            raise ValueError
    except Exception:
        await _log_auth_error("state_expired")
        return _auth_page("That sign-in took too long", "The Google sign-in link expired. Go back and tap Continue with Google again.")
    sep = "&" if "?" in redirect else "?"

    def back(reason: str):
        return RedirectResponse(f"{redirect}{sep}google_error={reason}", status_code=302)

    if error or not code:
        await _log_auth_error("denied" if error == "access_denied" else "google_error", error or "no code")
        return back("denied" if error == "access_denied" else "failed")
    try:
        async with httpx.AsyncClient(timeout=15) as http:
            tok = await http.post(GOOGLE_TOKEN_URL, data={
                "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": _google_callback_url(), "grant_type": "authorization_code",
            })
            if tok.status_code != 200:
                # e.g. redirect_uri_mismatch, invalid_client (wrong secret), invalid_grant (code reused)
                await _log_auth_error("token_exchange", tok.text)
                return back("failed")
            info = await http.get(GOOGLE_USERINFO_URL, headers={"Authorization": f"Bearer {tok.json().get('access_token')}"})
    except httpx.HTTPError as e:
        await _log_auth_error("network", str(e))
        return back("failed")
    data = info.json() if info.status_code == 200 else {}
    if not data.get("email") or not data.get("email_verified"):
        await _log_auth_error("email_unverified", str(info.status_code))
        return back("email")
    sid = uuid.uuid4().hex + uuid.uuid4().hex
    await db.oauth_sessions.insert_one({
        "_id": sid, "email": data["email"].lower(), "name": data.get("name"), "picture": data.get("picture"),
        "created_at": datetime.now(timezone.utc),
    })
    return RedirectResponse(f"{redirect}{sep}session_id={sid}", status_code=302)


@api.get("/admin/google-check")
async def google_check(user: dict = Depends(current_user)):
    """Admin: is Google sign-in set up right, and why did recent attempts fail?"""
    if user.get("role") != "admin":
        raise HTTPException(403, "Admins only")
    web = os.environ.get("WEB_APP_URL", "https://emergentapp.netlify.app").rstrip("/")
    problems = []
    if not GOOGLE_CLIENT_ID:
        problems.append("GOOGLE_CLIENT_ID is not set on the server.")
    elif not GOOGLE_CLIENT_ID.endswith(".apps.googleusercontent.com"):
        problems.append("GOOGLE_CLIENT_ID doesn't look like a Google web client ID (…apps.googleusercontent.com).")
    if not GOOGLE_CLIENT_SECRET:
        problems.append("GOOGLE_CLIENT_SECRET is not set on the server.")
    if not PUBLIC_API_URL:
        problems.append("PUBLIC_API_URL is not set, so Google can't send people back.")
    elif not PUBLIC_API_URL.startswith("https://"):
        problems.append("PUBLIC_API_URL must start with https://")
    if web not in CORS_ORIGINS:
        problems.append(f"{web} is not in CORS_ORIGINS, so the website can't use Google sign-in.")
    recent = [{"reason": e["reason"], "detail": e.get("detail", ""), "at": e["at"]}
              async for e in db.auth_errors.find({"provider": "google"}).sort("at", -1).limit(8)]
    return {
        "ok": not problems, "problems": problems,
        "callback_url": f"{PUBLIC_API_URL}/api/auth/google/callback" if PUBLIC_API_URL else "",
        "web_origin": web, "client_id_end": GOOGLE_CLIENT_ID[-28:] if GOOGLE_CLIENT_ID else "",
        "recent_failures": recent,
    }


@api.post("/auth/session", response_model=TokenOut)
async def google_session(body: GoogleSessionIn, request: Request):
    """Step 3: the app exchanges the one-time session_id for a normal login token (valid 5 minutes, single use)."""
    data = await db.oauth_sessions.find_one_and_delete({"_id": body.session_id})
    if not data:
        raise HTTPException(401, "Google sign-in failed — try again")
    created = data["created_at"] if data["created_at"].tzinfo else data["created_at"].replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - created > timedelta(minutes=5):
        raise HTTPException(401, "Google sign-in expired — try again")
    email = data["email"]
    user = await db.users.find_one({"email": email}, {"_id": 0})
    if not user:
        name = (data.get("name") or email.split("@")[0]).strip()[:80]
        user = {
            "id": str(uuid.uuid4()), "email": email, "password_hash": None, "full_name": name,
            "role": "guest", "membership_tier": "member", "level": "bronze",
            "level_since": datetime.now(timezone.utc), "referral_code": _referral_code(name),
            "wallet_balance": 0.0, "phone": None, "city": None, "picture": data.get("picture"),
            "auth_provider": "google", "marketing_opt_in": True,
            "marketing_opt_in_at": datetime.now(timezone.utc), "created_at": datetime.now(timezone.utc),
        }
        await db.users.insert_one(user)
        user.pop("_id", None)
        from routes.staff import claim_invites  # noqa: E402

        await claim_invites(user)
    admin_login_alert(user, request, "Google")
    return {"access_token": issue_token(user), "user": public_user(user)}


class AppleIn(BaseModel):
    identity_token: str = Field(min_length=20, max_length=4096)
    full_name: Optional[str] = Field(default=None, max_length=80)
    email: Optional[str] = Field(default=None, max_length=200)


_apple_jwks = jwt.PyJWKClient("https://appleid.apple.com/auth/keys", cache_keys=True)


@api.post("/auth/apple", response_model=TokenOut)
async def apple_sign_in(body: AppleIn, request: Request):
    """Sign in with Apple (iPhone): verify Apple's identity token, then find or create the member by Apple id."""
    auds = [a.strip() for a in os.environ.get("APPLE_AUDIENCES", "").split(",") if a.strip()]
    try:
        key = (await asyncio.to_thread(_apple_jwks.get_signing_key_from_jwt, body.identity_token)).key
        claims = jwt.decode(body.identity_token, key, algorithms=["RS256"], audience=auds, issuer="https://appleid.apple.com")
    except Exception:
        raise HTTPException(401, "Apple sign-in failed — try again")
    sub = claims["sub"]
    email = (claims.get("email") or body.email or "").lower() or None
    user = await db.users.find_one({"apple_sub": sub}, {"_id": 0})
    if not user and email:
        user = await db.users.find_one({"email": email}, {"_id": 0})  # existing account with the same email: link it
        if user:
            await db.users.update_one({"id": user["id"]}, {"$set": {"apple_sub": sub}})
    if not user:
        name = (body.full_name or (email or "").split("@")[0] or "Member").strip()[:80]
        user = {
            "id": str(uuid.uuid4()), "email": email or f"apple-{sub[:12]}@privaterelay.appleid.com", "password_hash": None,
            "full_name": name, "role": "guest", "membership_tier": "member", "level": "bronze",
            "level_since": datetime.now(timezone.utc), "referral_code": _referral_code(name), "apple_sub": sub,
            "wallet_balance": 0.0, "phone": None, "city": None, "auth_provider": "apple", "marketing_opt_in": True,
            "marketing_opt_in_at": datetime.now(timezone.utc), "created_at": datetime.now(timezone.utc),
        }
        await db.users.insert_one(user)
        user.pop("_id", None)
        from routes.staff import claim_invites  # noqa: E402

        await claim_invites(user)
    admin_login_alert(user, request, "Apple")
    return {"access_token": issue_token(user), "user": public_user(user)}


@api.get("/auth/me", response_model=UserOut)
async def me(user: Annotated[dict, Depends(current_user)]):
    return public_user(user)


@api.post("/auth/me/become-promoter", response_model=UserOut)
async def become_promoter(user: Annotated[dict, Depends(current_user)]):
    """A member turns their account into a promoter account (keeps their membership, code and history)."""
    if user["role"] == "promoter":
        return public_user(user)
    if user["role"] != "guest":
        raise HTTPException(400, "Business and admin accounts already have promoter tools")
    await db.users.update_one({"id": user["id"]}, {"$set": {"role": "promoter", "promoter_since": datetime.now(timezone.utc)}})
    return public_user(await db.users.find_one({"id": user["id"]}, {"_id": 0}))


# ---------- Venues ----------

RESTAURANT_RX = "restaurant|eatery|bistro|grill|steakhouse|trattoria|brasserie|dining|sushi|kitchen"


@api.get("/venues", response_model=List[VenueOut])
async def list_venues(city: Optional[str] = None, q: Optional[str] = None, section: Optional[str] = None,
                      group: Optional[str] = None, bookable: bool = False):
    filt: dict = {}
    if group:  # clubs | bars | restaurants | hotels | afterhours
        from routes.listings import group_categories  # noqa: E402

        cats = group_categories(group)
        filt["category"] = {"$in": cats} if group != "restaurants" else {"$regex": RESTAURANT_RX, "$options": "i"}
    if section == "restaurants":  # Restaurants board: A health grade only (reviews filtered below)
        filt.update({"category": {"$regex": RESTAURANT_RX, "$options": "i"}, "health_grade": "A", "grade_verified": {"$ne": False}})
    if city:
        filt["city"] = city
    if q:
        filt["name"] = {"$regex": re.escape(q), "$options": "i"}
    from routes.business import hidden_venue_ids  # noqa: E402

    hidden = await hidden_venue_ids()
    if hidden:
        filt["id"] = {"$nin": list(hidden)}
    cursor = db.venues.find(filt, {"_id": 0}).sort("rating", DESCENDING)
    docs = [v async for v in cursor]
    ratings = await venue_ratings([v["id"] for v in docs])
    venues = []
    for v in docs:
        try:
            venues.append(VenueOut(**v, featured=_is_featured(v), verified=bool(v.get("owner_id")), **ratings.get(v["id"], {})))
        except (ValidationError, TypeError):
            logging.getLogger(__name__).warning("skipping malformed venue %s", v.get("id"))  # one bad record never breaks the list
    if section == "restaurants":  # good reviews: 4.0+ from guests (or the listed rating before any reviews)
        # host-run restaurants need at least one real guest review; curated listings (no owner) use their listed rating
        venues = [v for v in venues if (v.guest_rating_count and (v.guest_rating or 0) >= 4.0)
                  or (not v.guest_rating_count and not v.owner_id and v.rating >= 4.0)]
    # boosted first, then by the rating guests actually see
    if bookable:  # Explore "Bookable now": only venues run by the business itself
        venues = [v for v in venues if v.verified]
    # boosted first, then verified (bookable in the app), then higher business plans, then by the rating guests see
    return sorted(venues, key=lambda v: (not v.featured, not v.verified, -(v.plan_rank or 0), -(v.guest_rating or v.rating)))


@api.get("/venues/{venue_id}", response_model=VenueOut)
async def get_venue(venue_id: str):
    v = await db.venues.find_one({"id": venue_id}, {"_id": 0})
    if not v:
        raise HTTPException(404, "Venue not found")
    return VenueOut(**v, featured=_is_featured(v), verified=bool(v.get("owner_id")),
                    **(await venue_ratings([v["id"]])).get(v["id"], {}))


MIN_GUEST_RATINGS = 3


async def venue_ratings(ids: list) -> dict:
    """venue_id -> {guest_rating, guest_rating_count} from guests' post-event feedback."""
    out = {}
    async for r in db.feedback.aggregate([
        {"$match": {"venue_id": {"$in": ids}}},
        {"$group": {"_id": "$venue_id", "avg": {"$avg": "$rating"}, "n": {"$sum": 1}}},
    ]):
        if r["n"] >= MIN_GUEST_RATINGS:  # a single review shouldn't replace the venue's rating
            out[r["_id"]] = {"guest_rating": round(r["avg"], 1), "guest_rating_count": r["n"]}
    return out


def _is_featured(v: dict) -> bool:
    until = v.get("featured_until")
    if not until:
        return False
    until = until if until.tzinfo else until.replace(tzinfo=timezone.utc)
    return until > datetime.now(timezone.utc)


async def featured_venue_ids() -> set:
    return {v["id"] async for v in db.venues.find({"featured_until": {"$gt": datetime.now(timezone.utc)}}, {"id": 1})}


# ---------- Events ----------

@api.get("/events", response_model=List[EventOut])
async def list_events(city: Optional[str] = None, upcoming: bool = True):
    filt: dict = {}
    if city:
        filt["city"] = city
    if upcoming:
        filt["date"] = {"$gte": datetime.now(timezone.utc)}
    filt["password_hash"] = {"$in": [None, ""]}  # private events never show in feeds
    from routes.business import hidden_venue_ids  # noqa: E402

    hidden = await hidden_venue_ids()
    if hidden:
        filt["venue_id"] = {"$nin": list(hidden)}
    cursor = db.events.find(filt, {"_id": 0}).sort("date", ASCENDING)
    boosted = await featured_venue_ids()
    events = []
    async for e in cursor:
        try:
            events.append(EventOut(**{**e, "featured": e.get("venue_id") in boosted,
                                      "spotlight": _is_featured({"featured_until": e.get("spotlight_until")})}))
        except ValidationError:
            logging.getLogger(__name__).warning("skipping malformed event %s", e.get("id"))  # one bad record never breaks the feed
    # promoter spotlights first, then boosted venues' events, then by date
    return sorted(events, key=lambda e: (not e.spotlight, not e.featured, -(e.plan_rank or 0)))


async def maybe_current_user(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)],
) -> Optional[dict]:
    try:
        return await current_user(credentials)
    except HTTPException:
        return None


def password_hash(event_id: str, password: str) -> str:
    import hashlib  # noqa: E402

    return hashlib.sha256(f"{event_id}:{password.strip()}".encode()).hexdigest()


async def can_see_private(e: dict, user: Optional[dict], password: Optional[str]) -> bool:
    """Private event: the host, admins, guests who already have a ticket or the right password."""
    if not e.get("password_hash"):
        return True
    if password and password_hash(e["id"], password) == e["password_hash"]:
        return True
    if not user:
        return False
    if user["role"] == "admin" or e.get("created_by") == user["id"]:
        return True
    if await db.tickets.find_one({"event_id": e["id"], "user_id": user["id"]}, {"_id": 1}):
        return True
    v = await db.venues.find_one({"id": e.get("venue_id")}, {"_id": 0, "owner_id": 1})
    return bool(v and v.get("owner_id") == user["id"])


@api.get("/events/{event_id}", response_model=EventOut)
async def get_event(event_id: str, pw: Optional[str] = None,
                    user: Annotated[Optional[dict], Depends(maybe_current_user)] = None):
    e = await db.events.find_one({"id": event_id}, {"_id": 0})
    if not e:
        raise HTTPException(404, "Event not found")
    out = EventOut(**{**e, "spotlight": _is_featured({"featured_until": e.get("spotlight_until")})})
    if not await can_see_private(e, user, pw):
        # the lock screen shows only the title, venue and date
        out = out.model_copy(update={"locked": True, "description": "", "tiers": [], "tags": [], "image_url": e["image_url"]})
    return out


@api.post("/events", response_model=EventOut, status_code=201)
async def create_event(
    body: EventCreate,
    user: Annotated[dict, Depends(require_roles("venue_owner", "admin"))],
):
    from routes.business import require_business  # noqa: E402

    require_business(user)
    venue = await db.venues.find_one({"id": body.venue_id}, {"_id": 0})
    if not venue:
        raise HTTPException(404, "Venue not found")
    if user["role"] != "admin" and venue.get("owner_id") != user["id"]:
        raise HTTPException(403, "You can only post events for your own venues")
    ev_date = body.date if body.date.tzinfo else body.date.replace(tzinfo=timezone.utc)
    if ev_date < datetime.now(timezone.utc):
        raise HTTPException(400, "Event date must be in the future")
    if not body.title.strip() or body.price < 0 or body.price > 10000:
        raise HTTPException(400, "Title and a price between $0 and $10,000 are required")
    if not body.image_url.startswith("https://"):
        raise HTTPException(400, "Image must be an https link")
    utc = lambda d: d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
    doors, ends = utc(body.doors_at), utc(body.ends_at)
    if doors and not (ev_date - timedelta(hours=6) <= doors <= ev_date):
        raise HTTPException(400, "Doors must open before the start time (within 6 hours)")
    if ends and not (ev_date < ends <= ev_date + timedelta(hours=24)):
        raise HTTPException(400, "End time must be after the start time (within 24 hours)")
    min_level = body.min_level or venue.get("min_level", "bronze")
    if min_level not in LEVEL_RANK:
        raise HTTPException(400, "Unknown level")
    tables = make_tables(body.table_min_spend, min_level) if body.table_min_spend else []
    doc = {
        "id": str(uuid.uuid4()),
        "title": body.title,
        "venue_id": body.venue_id,
        "venue_name": venue["name"],
        "city": venue["city"],
        "date": body.date,
        "doors_at": doors,
        "ends_at": ends,
        "price": body.price,
        "image_url": body.image_url,
        "description": body.description,
        "tags": body.tags,
        "tickets_sold": 0,
        "min_level": min_level,
        "capacity": body.capacity,
        "approval_required": body.approval_required,
        "plus_one_limit": body.plus_one_limit,
        "guest_list_visible": body.guest_list_visible,
        "tables": tables,
        "has_tables": bool(tables),
        "created_by": user["id"],
        "created_at": datetime.now(timezone.utc),
        "plan_rank": venue.get("plan_rank"), "fee_pct": venue.get("fee_pct", PLATFORM_FEE_PCT),  # owner's business plan
    }
    await db.events.insert_one(doc)
    doc.pop("_id", None)
    from routes.social import alert_followers  # noqa: E402

    alert_followers(doc)
    return EventOut(**doc)


# ---------- Tickets ----------

@api.post("/tickets/purchase", response_model=TicketOut, status_code=201)
async def purchase_ticket(
    body: TicketPurchaseIn, user: Annotated[dict, Depends(current_user)]
):
    event = await db.events.find_one({"id": body.event_id}, {"_id": 0})
    if not event:
        raise HTTPException(404, "Event not found")
    if not 1 <= body.quantity <= 8:
        raise HTTPException(400, "Quantity must be between 1 and 8")
    ev_date = event["date"] if event["date"].tzinfo else event["date"].replace(tzinfo=timezone.utc)
    if ev_date < datetime.now(timezone.utc):
        raise HTTPException(400, "This event has already happened")
    require_level(user, event.get("min_level", "bronze"))
    if body.quantity > 1 + event.get("plus_one_limit", 7):
        raise HTTPException(400, f"Max {1 + event.get('plus_one_limit', 7)} tickets per guest")
    if event.get("approval_required"):
        raise HTTPException(409, "This event needs host approval — request to join")
    if amount_due(ticket_price(event, user, body.quantity)[2], user) > 0:
        raise HTTPException(402, "Payment required — continue to checkout")
    return await issue_ticket(event, user, body.quantity, body.promoter_code)


def ticket_price(event: dict, user: dict, qty: int) -> tuple[float, float, float]:
    """(base after member discount and any live last-minute deal for this guest, platform fee, total) for `qty` tickets.
    A deal covers only as many tickets as the guest asked for on the waitlist, until it expires."""
    each = event["price"] * (1 - LEVEL_TICKET_DISCOUNT[user_level(user)])
    deal = event.get("deal") or {}
    uid = user.get("id")
    allowed = (deal.get("user_qty") or {}).get(uid) or (1 if uid in deal.get("user_ids", []) else 0)
    exp = deal.get("expires_at")
    if exp and (exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
        allowed = 0
    base = round(each * qty - each * min(qty, allowed) * deal.get("pct", 0) / 100, 2)
    from routes.community import ladies_free  # noqa: E402

    if ladies_free(event, user):  # her own spot on a ladies' free guest list costs nothing; plus-ones pay
        base = max(0.0, round(base - each, 2))
    fee = round(base * event.get("fee_pct", PLATFORM_FEE_PCT), 2)  # lower on higher business plans
    return base, fee, round(base + fee, 2)


def amount_due(total: float, user: dict) -> float:
    """What the member still owes after their reward credit."""
    return round(max(0.0, total - user.get("credit_balance", 0.0)), 2)


async def issue_ticket(
    event: dict, user: dict, qty: int, promoter_code: Optional[str], override: bool = False,
    credit_used: Optional[float] = None, payment_session: Optional[str] = None,
) -> "TicketOut":
    """Atomically reserves `qty` spots (unless the host overrides capacity), then writes the ticket.
    When `credit_used` is given the credit was already taken at checkout."""
    cond = {"id": event["id"]}
    if not override:
        cond["$expr"] = {"$lte": [{"$add": [{"$ifNull": ["$tickets_sold", 0]}, qty]}, {"$ifNull": ["$capacity", 1000000]}]}
    res = await db.events.update_one(cond, {"$inc": {"tickets_sold": qty}})
    if res.modified_count == 0:
        raise HTTPException(409, "Sold out — join the waitlist")
    base, platform_fee, total = ticket_price(event, user, qty)
    prepaid = credit_used is not None
    credit_used = credit_used or 0.0
    if not prepaid and user.get("credit_balance", 0) > 0 and total > 0:
        credit_used = round(min(user["credit_balance"], total), 2)
        res_c = await db.users.update_one({"id": user["id"], "credit_balance": {"$gte": credit_used}},
                                          {"$inc": {"credit_balance": -credit_used}})
        if res_c.modified_count == 0:
            credit_used = 0.0

    promoter_id = None
    promoter_earning = 0.0
    if promoter_code:
        promoter = await db.users.find_one(
            {"referral_code": promoter_code.upper(), "role": {"$in": ["promoter", "venue_owner", "admin"]}},
            {"_id": 0},
        )
        if promoter and promoter["id"] != user["id"]:
            promoter_id = promoter["id"]
            # promoter gets 40% of the platform fee
            promoter_earning = round(platform_fee * 0.4, 2)

    doc = {
        "id": str(uuid.uuid4()),
        "event_id": event["id"],
        "event_title": event["title"],
        "event_date": event["date"],
        "venue_name": event["venue_name"],
        "user_id": user["id"],
        "promoter_id": promoter_id,
        "ladies_free": __import__("routes.community", fromlist=["ladies_free"]).ladies_free(event, user),
        "quantity": qty,
        "total_paid": round(total - credit_used, 2),
        "credit_used": credit_used,
        "platform_fee": platform_fee,
        "promoter_earning": promoter_earning,
        "venue_share": base,
        "payment_session": payment_session,
        "checked_in": False,
        "created_at": datetime.now(timezone.utc),
    }
    await db.tickets.insert_one(doc)
    await record_venue_share(event.get("venue_id"), base, "ticket", doc["id"])
    await award_points(user, doc["total_paid"], f"Tickets · {event['title']}")
    if promoter_id and promoter_earning > 0:
        await db.users.update_one(
            {"id": promoter_id}, {"$inc": {"wallet_balance": promoter_earning}}
        )
    if promoter_id:
        from routes.push import notify as push  # noqa: E402

        earned = f" · +${promoter_earning:,.2f} to your wallet" if promoter_earning > 0 else ""
        push([promoter_id], "New sale through your link 🎉",
             f"{(user.get('full_name') or 'A guest').split(' ')[0]} got {qty} ticket{'s' if qty > 1 else ''} for {event['title']}{earned}",
             "/(tabs)/promote", key=f"sale-{doc['id']}", kind="sales")
    doc.pop("_id", None)
    return TicketOut(**doc)


@api.get("/tickets/mine", response_model=List[TicketOut])
async def my_tickets(user: Annotated[dict, Depends(current_user)]):
    cursor = db.tickets.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", DESCENDING)
    return [TicketOut(**t) async for t in cursor]


@api.post("/tickets/{ticket_id}/checkin", response_model=TicketOut)
async def check_in(
    ticket_id: str,
    user: Annotated[dict, Depends(current_user)],
):
    code = ticket_id.strip().lstrip("#").lower()
    if len(code) == 36:
        t = await db.tickets.find_one({"id": code}, {"_id": 0})
    elif len(code) >= 6:
        matches = await db.tickets.find({"id": {"$regex": f"^{re.escape(code)}"}}, {"_id": 0}).to_list(2)
        t = matches[0] if len(matches) == 1 else None
    else:
        t = None
    if not t:
        raise HTTPException(404, "Ticket not found")
    if user["role"] == "venue_owner":  # owners only scan their own venues' events
        own = await db.events.find_one({"id": t["event_id"]}, {"_id": 0, "venue_id": 1, "created_by": 1})
        v_own = await db.venues.find_one({"id": (own or {}).get("venue_id"), "owner_id": user["id"]}, {"_id": 1})
        if not v_own and (own or {}).get("created_by") != user["id"]:
            from routes.staff import is_door_staff  # noqa: E402

            if not await is_door_staff((own or {}).get("venue_id"), user["id"], t["event_id"]):
                raise HTTPException(403, "You can only check in guests for your own venues")
    if user["role"] not in ("venue_owner", "admin"):  # promoters & guests: only when on a door shift
        from routes.staff import is_door_staff  # noqa: E402

        ev = await db.events.find_one({"id": t["event_id"]}, {"_id": 0, "venue_id": 1})
        if not await is_door_staff((ev or {}).get("venue_id"), user["id"], t["event_id"]):
            raise HTTPException(403, "Only door staff on shift for this event can check in this ticket")
    if t.get("status") in ("cancelled", "refunded"):
        raise HTTPException(400, "This ticket was cancelled")
    res = await db.tickets.update_one(
        {"id": t["id"], "checked_in": False, "status": {"$nin": ["cancelled", "refunded"]}},
        {"$set": {"checked_in": True, "checked_in_at": datetime.now(timezone.utc)}},
    )
    if res.modified_count == 0:
        raise HTTPException(400, "Already checked in")
    t["checked_in"] = True
    from routes.alerts import bump_checkins, door_rush  # noqa: E402
    from routes.notify import background  # noqa: E402

    background(door_rush(t["event_id"], t["quantity"], await bump_checkins(t["event_id"], t["quantity"])))
    from routes.venueops import vip_arrival  # noqa: E402

    background(vip_arrival(t))
    from routes.community import on_checkin  # noqa: E402

    background(on_checkin(t, user))
    guest = await db.users.find_one({"id": t["user_id"]}, {"_id": 0, "ladies": 1, "membership_tier": 1})
    t["guest_woman"] = bool((guest or {}).get("ladies") or (guest or {}).get("membership_tier") == "free_girl")
    return TicketOut(**t)


# ---------- Promoter ----------

@api.get("/promoter/stats", response_model=PromoterStats)
async def promoter_stats(
    user: Annotated[dict, Depends(require_roles("promoter", "venue_owner", "admin"))],
):
    pipeline = [
        {"$match": {"promoter_id": user["id"]}},
        {
            "$group": {
                "_id": "$promoter_id",
                "earnings": {"$sum": "$promoter_earning"},
                "tickets": {"$sum": "$quantity"},
                "checked_in": {"$sum": {"$cond": ["$checked_in", "$quantity", 0]}},
            }
        },
    ]
    stats_doc = await db.tickets.aggregate(pipeline).to_list(1)
    earnings = stats_doc[0]["earnings"] if stats_doc else 0.0
    tickets = stats_doc[0]["tickets"] if stats_doc else 0
    checked = stats_doc[0]["checked_in"] if stats_doc else 0

    # rank = position on this month's leaderboard (the one that wins the bonus)
    from routes.growth import _rank  # noqa: E402

    board = await _rank(datetime.now(timezone.utc).strftime("%Y-%m"), 1000)
    rank = next((i + 1 for i, r in enumerate(board) if r.user_id == user["id"]), 0)  # 0 = not ranked yet

    return PromoterStats(
        total_earnings=round(earnings, 2),
        tickets_sold=tickets,
        guests_checked_in=checked,
        referral_code=user["referral_code"],
        rank=rank,
    )


@api.get("/promoter/leaderboard", response_model=List[LeaderboardEntry])
async def leaderboard():
    rows = await db.tickets.aggregate(
        [
            {"$match": {"promoter_id": {"$ne": None}}},
            {
                "$group": {
                    "_id": "$promoter_id",
                    "earnings": {"$sum": "$promoter_earning"},
                    "tickets": {"$sum": "$quantity"},
                }
            },
            {"$sort": {"earnings": -1}},
            {"$limit": 20},
        ]
    ).to_list(20)
    out: List[LeaderboardEntry] = []
    for r in rows:
        u = await db.users.find_one({"id": r["_id"]}, {"_id": 0})
        if not u:
            continue
        out.append(
            LeaderboardEntry(
                user_id=u["id"],
                full_name=u["full_name"],
                earnings=round(r["earnings"], 2),
                tickets_sold=r["tickets"],
            )
        )
    return out


@api.post("/promoter/withdraw")
async def withdraw(
    body: WithdrawIn,
    user: Annotated[dict, Depends(require_roles("promoter", "venue_owner", "admin"))],
):
    if body.amount <= 0:
        raise HTTPException(400, "Amount must be positive")
    return await create_withdrawal(user, body.amount)


async def create_withdrawal(user: dict, amount: float, scheduled: bool = False) -> dict:
    """Moves `amount` out of the wallet into a payout (sent to the linked bank when connected)."""
    fee = WITHDRAWAL_FEE
    amount = round(amount, 2)
    net = round(amount - fee, 2)
    if net <= 0:
        raise HTTPException(400, f"Amount must exceed ${fee:.2f} withdrawal fee")
    res = await db.users.update_one(
        {"id": user["id"], "wallet_balance": {"$gte": amount}},
        {"$inc": {"wallet_balance": -amount}},
    )
    if res.modified_count == 0:
        raise HTTPException(400, "Insufficient balance")
    wid = str(uuid.uuid4())
    await db.withdrawals.insert_one({
        "id": wid, "user_id": user["id"], "user_name": user["full_name"],
        "amount": amount, "fee": fee, "net": net, "status": "pending", "scheduled": scheduled,
        "created_at": datetime.now(timezone.utc),
    })
    from routes.billing import try_auto_withdraw  # noqa: E402 — sends to the linked bank when connected

    res = await try_auto_withdraw(wid)
    return {"withdrawn": amount, "fee": fee, "net": net, "status": res["status"], "id": wid}


# ---------- Reservations ----------

async def quote_reservation(body: "ReservationIn", user: dict) -> tuple[dict, float, float]:
    """Validates a reservation request; returns (venue, platform fee, total)."""
    venue = await db.venues.find_one({"id": body.venue_id}, {"_id": 0})
    if not venue:
        raise HTTPException(404, "Venue not found")
    if body.service_type not in SERVICE_PRICES:
        raise HTTPException(400, "Unknown service type")
    if not 1 <= body.party_size <= 30:
        raise HTTPException(400, "Party size must be between 1 and 30")
    body.base_price = SERVICE_PRICES[body.service_type]
    res_date = body.date if body.date.tzinfo else body.date.replace(tzinfo=timezone.utc)
    if res_date < datetime.now(timezone.utc):
        raise HTTPException(400, "Reservation date must be in the future")
    require_level(user, venue.get("min_level", "bronze"))
    fee = round(body.base_price * LEVEL_BOOKING_FEE[user_level(user)], 2)
    return venue, fee, round(body.base_price + fee, 2)


@api.post("/reservations", response_model=ReservationOut, status_code=201)
async def create_reservation(body: ReservationIn, user: Annotated[dict, Depends(current_user)]):
    _, _, total = await quote_reservation(body, user)
    if total > 0:
        raise HTTPException(402, "Payment required — continue to checkout")
    return await save_reservation(body, user)


async def save_reservation(body: "ReservationIn", user: dict, payment_session: Optional[str] = None) -> "ReservationOut":
    venue, fee, total = await quote_reservation(body, user)
    doc = {
        "id": str(uuid.uuid4()),
        "venue_id": body.venue_id,
        "venue_name": venue["name"],
        "user_id": user["id"],
        "date": body.date,
        "party_size": body.party_size,
        "service_type": body.service_type,
        "base_price": body.base_price,
        "platform_fee": fee,
        "total": total,
        "status": "confirmed",
        "notes": body.notes or "",
        "payment_session": payment_session,
        "created_at": datetime.now(timezone.utc),
    }
    await db.reservations.insert_one(doc)
    await record_venue_share(venue["id"], body.base_price, "reservation", doc["id"])
    await award_points(user, doc["total"], f"Reservation · {venue['name']}")
    from routes.push import notify as push  # noqa: E402

    push([venue.get("owner_id")], "New reservation",
         f"{user['full_name']} · {body.service_type} · party of {body.party_size} · {body.date:%b %d}",
         "/host", key=f"res-{doc['id']}")
    doc.pop("_id", None)
    return ReservationOut(**doc)


@api.get("/reservations/mine", response_model=List[ReservationOut])
async def my_reservations(user: Annotated[dict, Depends(current_user)]):
    cursor = db.reservations.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", DESCENDING)
    return [ReservationOut(**r) async for r in cursor]


# ---------- Routes mounting ----------

from routes.extras import router as extras_router  # noqa: E402
from routes.features import ensure_feature_indexes, router as features_router  # noqa: E402
from routes.rewards import router as rewards_router  # noqa: E402
from routes.payments import router as payments_router  # noqa: E402
from routes.billing import router as billing_router  # noqa: E402
from routes.growth import router as growth_router  # noqa: E402
from routes.notify import router as notify_router  # noqa: E402
from routes.engage import router as engage_router  # noqa: E402
from routes.push import router as push_router  # noqa: E402
from routes.hostlive import router as hostlive_router  # noqa: E402
from routes.staff import router as staff_router  # noqa: E402
from routes.venueops import router as venueops_router  # noqa: E402
from routes.support import router as support_router  # noqa: E402
from routes.account import router as account_router  # noqa: E402
from routes.community import router as community_router  # noqa: E402
from routes.uploads import router as uploads_router  # noqa: E402
from routes.payouts import router as payouts_router  # noqa: E402
from routes.hostedit import router as hostedit_router  # noqa: E402
from routes.social import router as social_router  # noqa: E402

app.include_router(api)
app.include_router(uploads_router)
app.include_router(payouts_router)
app.include_router(hostedit_router)
app.include_router(social_router)
app.include_router(extras_router)
app.include_router(features_router)
app.include_router(rewards_router)
app.include_router(payments_router)
app.include_router(billing_router)
app.include_router(growth_router)
app.include_router(notify_router)
app.include_router(engage_router)
app.include_router(push_router)
app.include_router(hostlive_router)
app.include_router(staff_router)
app.include_router(venueops_router)
app.include_router(support_router)
app.include_router(account_router)
app.include_router(community_router)
from routes.dining import router as dining_router  # noqa: E402

app.include_router(dining_router)
from routes.business import router as business_router  # noqa: E402
from routes.search import router as search_router  # noqa: E402

app.include_router(business_router)
app.include_router(search_router)
from routes.saves import router as saves_router  # noqa: E402
from routes.orders import router as orders_router  # noqa: E402
from routes.listings import router as listings_router  # noqa: E402
from routes.sales import ensure_sales_indexes, router as sales_router  # noqa: E402
from routes.hospitality import ensure_hospitality_indexes, router as hospitality_router  # noqa: E402
from routes.alert_email import ensure_alert_email_indexes, router as alert_email_router  # noqa: E402

app.include_router(saves_router)
app.include_router(orders_router)
app.include_router(listings_router)
app.include_router(sales_router)
app.include_router(hospitality_router)
app.include_router(alert_email_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=False,  # the app sends a Bearer token, not cookies
    allow_origins=CORS_ORIGINS or ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


@app.on_event("startup")
async def _startup():
    app.state.index_task = asyncio.create_task(ensure_indexes())
    app.state.feature_index_task = asyncio.create_task(ensure_feature_indexes())
    app.state.sales_index_task = asyncio.create_task(ensure_sales_indexes())
    app.state.hospitality_index_task = asyncio.create_task(ensure_hospitality_indexes())
    app.state.alert_email_index_task = asyncio.create_task(ensure_alert_email_indexes())
    app.state.auth_error_index_task = asyncio.ensure_future(  # failed sign-in log keeps two weeks
        db.auth_errors.create_index("at", expireAfterSeconds=14 * 86400, name="auth_err_ttl"))
    app.state.dinner_index_task = asyncio.ensure_future(db.dinners.create_index(
        "active_key", unique=True, partialFilterExpression={"active_key": {"$type": "string"}}, name="one_active_dinner"))
    app.state.waitlist_index_task = asyncio.ensure_future(db.dinner_waitlist.create_index(
        [("venue_id", 1), ("date", 1), ("time", 1), ("user_id", 1)], unique=True, name="one_wait"))
    app.state.gift_index_task = asyncio.ensure_future(db.gifts.create_index("code", unique=True, name="gift_code"))
    app.state.link_index_task = asyncio.ensure_future(
        db.promoter_links.create_index([("code", 1), ("event_id", 1)], unique=True, name="promoter_link"))
    app.state.reward_index_task = asyncio.ensure_future(db.regular_rewards.create_index(
        [("venue_id", 1), ("user_id", 1)], unique=True, partialFilterExpression={"used": False}, name="one_open_reward"))
    app.state.follow_index_task = asyncio.ensure_future(
        db.venue_follows.create_index([("venue_id", 1), ("user_id", 1)], unique=True, name="venue_follow"))
    app.state.taps_index_task = asyncio.ensure_future(db.venue_taps.create_index("created_at", name="tap_time"))
    app.state.welcome_index_task = asyncio.ensure_future(
        db.venue_welcomes.create_index([("venue_id", 1), ("user_id", 1)], unique=True, name="venue_welcome"))
    app.state.gift_index_task = asyncio.ensure_future(db.gift_invites.create_index("code", unique=True, name="gift_code"))
    app.state.gift_from_index_task = asyncio.ensure_future(db.gift_invites.create_index(
        [("venue_id", 1), ("from_user", 1)], unique=True, name="gift_from"))
    app.state.apple_index_task = asyncio.ensure_future(db.users.create_index(
        "apple_sub", unique=True, partialFilterExpression={"apple_sub": {"$type": "string"}}, name="apple_sub"))
    app.state.autopost_index_task = asyncio.ensure_future(db.venue_updates.create_index(
        [("event_id", 1)], unique=True, partialFilterExpression={"auto": True, "deleted": False}, name="one_auto_post"))
    app.state.oauth_index_task = asyncio.ensure_future(
        db.oauth_sessions.create_index("created_at", expireAfterSeconds=600, name="oauth_ttl"))
    app.state.push_index_task = asyncio.ensure_future(asyncio.gather(
        db.push_tokens.create_index("token", unique=True, name="token"),
        db.push_tokens.create_index("user_id", name="user"),
        db.push_sent.create_index("created_at", expireAfterSeconds=7 * 24 * 3600, name="push_sent_ttl"),
    ))
    # Demo users/venues/restaurants only in development — never in production (their passwords are public)
    if SEED_DEMO_DATA:
        from services.seed import seed_all  # local
        app.state.seed_task = asyncio.create_task(seed_all(db))
    else:
        logging.getLogger(__name__).info("SEED_DEMO_DATA is off — skipping demo data")
        if SEED_CATALOG:
            from services.seed import seed_catalog  # local
            app.state.catalog_task = asyncio.create_task(seed_catalog(db))
    from routes.notify import reminder_loop  # local

    app.state.reminder_task = asyncio.create_task(reminder_loop())
    from routes.engage import feedback_loop  # local

    app.state.feedback_task = asyncio.create_task(feedback_loop())
    from routes.push import night_alert_loop  # local

    app.state.night_task = asyncio.create_task(night_alert_loop())
    from routes.alerts import alerts_loop  # local

    app.state.alerts_task = asyncio.create_task(alerts_loop())
    from routes.payouts import payout_loop  # local

    app.state.payout_task = asyncio.create_task(payout_loop())


@app.on_event("shutdown")
async def _shutdown():
    app.state.index_task.cancel()
    with suppress(asyncio.CancelledError):
        await app.state.index_task
    client.close()
