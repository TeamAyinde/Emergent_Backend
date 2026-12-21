"""Email copies of in-app alerts.

Every alert goes through push.notify(); this module sends the same alert by email to members who have that
category switched on. Members choose per category (same categories as phone alerts), every email carries a
one-click "turn these off" link, and nobody gets more than DAILY_CAP alert emails a day.
"""
import asyncio
import hashlib
import hmac
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from pymongo import ReturnDocument

from server import JWT_SECRET, PUBLIC_API_URL, current_user, db
from services.emailer import EMAIL_FROM_NAME, send_email

router = APIRouter(prefix="/api")
log = logging.getLogger("alert_email")
UserDep = Annotated[dict, Depends(current_user)]

WEB_APP_URL = os.environ.get("WEB_APP_URL", "https://emergentapp.netlify.app").rstrip("/")
BRAND = escape(EMAIL_FROM_NAME)
DAILY_CAP = int(os.environ.get("ALERT_EMAIL_DAILY_CAP", "10"))
TEST_PER_HOUR = 3

# category -> on by default? Live door counts and table offers are too chatty for email, so they start off.
EMAIL_KINDS: dict[str, bool] = {
    "updates": True, "concierge": True, "event_night": True, "sales": True, "table_offers": False, "door_rush": False,
}
KIND_ALIAS = {"bookings": "updates"}  # dinner/pickup statuses read as booking updates
LABELS = {
    "updates": "guest list & booking", "concierge": "concierge", "event_night": "event night",
    "sales": "sales", "table_offers": "VIP table offer", "door_rush": "door rush",
}
_send_gate = asyncio.Semaphore(4)


# ---------- links ----------

def _sig(uid: str, kind: str) -> str:
    return hmac.new(JWT_SECRET.encode(), f"unsub:{uid}:{kind}".encode(), hashlib.sha256).hexdigest()[:32]


def unsubscribe_url(uid: str, kind: str) -> str:
    return f"{PUBLIC_API_URL}/api/email/unsubscribe?u={uid}&k={kind}&s={_sig(uid, kind)}" if PUBLIC_API_URL else ""


def app_link(path: str) -> str:
    """App route (e.g. "/(tabs)/promote") → web app URL. Route groups in brackets aren't part of the web path."""
    path = re.sub(r"/\([^/)]+\)", "", path or "") or "/"
    return f"{WEB_APP_URL}{path if path.startswith('/') else '/' + path}"


# ---------- the email ----------

def render(name: str, title: str, message: str, url: str, kind: str, unsub: str) -> str:
    first = escape((name or "").split(" ")[0] or "there")
    button = (f'<a href="{escape(app_link(url))}" style="display:inline-block;background:#E5A93C;color:#1A1205;'
              'font-weight:bold;text-decoration:none;padding:14px 26px;border-radius:999px;font-size:15px">Open in Nocturne</a>')
    off = (f'<a href="{escape(unsub)}" style="color:#A6A3B3">Turn off {escape(LABELS.get(kind, kind))} emails</a> · ' if unsub else "")
    manage = f'<a href="{escape(app_link("/email-settings"))}" style="color:#A6A3B3">Manage notifications</a>'
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#08070C;padding:28px 12px">'
        '<tr><td align="center">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#141219;'
        'border:1px solid #26232F;border-radius:20px;font-family:Helvetica,Arial,sans-serif">'
        '<tr><td style="padding:28px 28px 8px">'
        f'<div style="color:#E5A93C;font-size:12px;font-weight:bold;letter-spacing:2px">{BRAND.upper()}</div>'
        f'<p style="color:#A6A3B3;font-size:14px;margin:18px 0 6px">Hi {first},</p>'
        f'<h1 style="color:#FAFAFA;font-size:24px;line-height:30px;margin:0 0 10px">{escape(title)}</h1>'
        f'<p style="color:#E4E4E7;font-size:16px;line-height:24px;margin:0 0 24px">{escape(message)}</p>'
        f'{button}</td></tr>'
        '<tr><td style="padding:24px 28px 28px">'
        f'<p style="color:#A6A3B3;font-size:12px;line-height:18px;margin:0">{off}{manage}<br>'
        f'Sent by {BRAND}. We never ask for your password or card details by email.</p>'
        '</td></tr></table></td></tr></table>'
    )


async def _deliver(u: dict, title: str, message: str, url: str, kind: str) -> bool:
    unsub = unsubscribe_url(u["id"], kind)
    headers = {"List-Unsubscribe": f"<{unsub}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"} if unsub else None
    async with _send_gate:
        await send_email(to=u["email"], subject=title, html=render(u.get("full_name", ""), title, message, url, kind, unsub), headers=headers)
    return True


async def _under_cap(uid: str) -> bool:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db.alert_email_count.find_one_and_update(
        {"_id": f"{uid}:{day}"}, {"$inc": {"n": 1}, "$setOnInsert": {"day": day, "at": datetime.now(timezone.utc)}}, upsert=True, return_document=ReturnDocument.AFTER)
    return doc["n"] <= DAILY_CAP


async def email_alerts(ids: list[str], title: str, message: str, url: str = "", key: Optional[str] = None, kind: str = "updates") -> int:
    """Emails one alert to every member in `ids` who has this category switched on. Returns how many were sent."""
    pref = KIND_ALIAS.get(kind, kind)
    if pref not in EMAIL_KINDS or not ids:
        return 0
    default = EMAIL_KINDS[pref]
    users = [u async for u in db.users.find({"id": {"$in": ids}, "email": {"$nin": [None, ""]}},
                                            {"_id": 0, "id": 1, "email": 1, "full_name": 1, "alert_emails": 1})]
    jobs = []
    for u in users:
        if not (u.get("alert_emails") or {}).get(pref, default):
            continue
        if key:
            try:
                await db.alert_email_sent.insert_one({"_id": f"{key}:{u['id']}", "at": datetime.now(timezone.utc)})
            except Exception:
                continue  # this alert already went to this member
        if not await _under_cap(u["id"]):
            continue
        jobs.append(_deliver(u, title, message, url, pref))
    results = await asyncio.gather(*jobs, return_exceptions=True)
    for r in results:
        if isinstance(r, Exception):
            log.warning("alert email failed: %s", getattr(r, "provider_reason", r))
    return sum(1 for r in results if r is True)


# ---------- preferences ----------

class AlertEmailPrefs(BaseModel):
    updates: bool = True
    concierge: bool = True
    event_night: bool = True
    sales: bool = True
    table_offers: bool = False
    door_rush: bool = False


class AlertEmailPrefsIn(BaseModel):
    updates: Optional[bool] = None
    concierge: Optional[bool] = None
    event_night: Optional[bool] = None
    sales: Optional[bool] = None
    table_offers: Optional[bool] = None
    door_rush: Optional[bool] = None


def _prefs(user: dict) -> AlertEmailPrefs:
    p = user.get("alert_emails") or {}
    return AlertEmailPrefs(**{k: p.get(k, d) for k, d in EMAIL_KINDS.items()})


@router.get("/me/alert-emails", response_model=AlertEmailPrefs)
async def get_alert_emails(user: UserDep):
    return _prefs(user)


@router.put("/me/alert-emails", response_model=AlertEmailPrefs)
async def put_alert_emails(body: AlertEmailPrefsIn, user: UserDep):
    """Partial update: only the categories sent are changed."""
    new = _prefs(user).model_copy(update=body.model_dump(exclude_none=True))
    await db.users.update_one({"id": user["id"]}, {"$set": {"alert_emails": new.model_dump()}})
    return new


@router.post("/me/alert-emails/test")
async def test_alert_email(user: UserDep):
    """Sends the member a sample alert email so they can see it lands (and isn't in spam)."""
    if not user.get("email"):
        raise HTTPException(400, "Add an email address to your account first")
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    if await db.alert_email_tests.count_documents({"user_id": user["id"], "at": {"$gte": since}}) >= TEST_PER_HOUR:
        raise HTTPException(429, "You've sent a few test emails already — try again in an hour")
    await db.alert_email_tests.insert_one({"user_id": user["id"], "at": datetime.now(timezone.utc)})
    try:
        await _deliver(user, "Your notifications are on ✨", "This is how Nocturne alerts look in your inbox: guest list decisions, "
                       "booking updates and concierge replies will arrive just like this.", "/email-settings", "updates")
    except RuntimeError as e:
        return {"ok": False, "to": user["email"], "reason": str(e)}
    return {"ok": True, "to": user["email"], "reason": ""}


# ---------- one-click unsubscribe ----------

def _page(text: str) -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<body style="margin:0;background:#08070C;font-family:Helvetica,Arial,sans-serif;color:#FAFAFA;display:flex;'
        'min-height:100vh;align-items:center;justify-content:center"><div style="max-width:420px;padding:32px;text-align:center">'
        f'<div style="color:#E5A93C;font-weight:bold;letter-spacing:2px;font-size:12px">{BRAND.upper()}</div>'
        f'<h1 style="font-size:24px">{escape(text)}</h1>'
        f'<p style="color:#A6A3B3">You can switch any of them back on in the app under Profile → Notifications.</p>'
        f'<p><a style="color:#E5A93C" href="{escape(app_link("/email-settings"))}">Open notification settings</a></p></div></body>')


async def _unsubscribe(u: str, k: str, s: str) -> HTMLResponse:
    if k not in EMAIL_KINDS or not hmac.compare_digest(s, _sig(u, k)):
        raise HTTPException(400, "This link is not valid")
    await db.users.update_one({"id": u}, {"$set": {f"alert_emails.{k}": False}})
    return _page(f"You won't get {LABELS[k]} emails any more")


@router.get("/email/unsubscribe", include_in_schema=False)
async def unsubscribe_get(u: str, k: str, s: str):
    return await _unsubscribe(u, k, s)


@router.post("/email/unsubscribe", include_in_schema=False)
async def unsubscribe_post(request: Request, u: str, k: str, s: str):
    """One-click unsubscribe (RFC 8058) — Gmail and Apple Mail post here from their own Unsubscribe button."""
    return await _unsubscribe(u, k, s)


async def ensure_alert_email_indexes():
    # Housekeeping only: old dedupe keys, daily counters and test logs expire on their own.
    await db.alert_email_sent.create_index("at", expireAfterSeconds=30 * 86400, name="aes_ttl")
    await db.alert_email_count.create_index("at", expireAfterSeconds=3 * 86400, name="aec_ttl")
    await db.alert_email_tests.create_index("at", expireAfterSeconds=86400, name="aet_ttl")
