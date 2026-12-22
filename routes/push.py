"""Push notifications via the Expo Push Service (guest list, tables, reservations, concierge)."""
import asyncio
import inspect
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from server import current_user, db

router = APIRouter(prefix="/api")
logger = logging.getLogger("push")
UserDep = Annotated[dict, Depends(current_user)]

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
# Optional: only needed if "Enhanced push security" is switched on in your Expo account
EXPO_ACCESS_TOKEN = os.environ.get("EXPO_ACCESS_TOKEN", "")

_headers = {"Accept": "application/json", "Content-Type": "application/json"}
if EXPO_ACCESS_TOKEN:
    _headers["Authorization"] = f"Bearer {EXPO_ACCESS_TOKEN}"
_client = httpx.AsyncClient(headers=_headers, timeout=10.0)
_tasks: set = set()


class RegisterPushBody(BaseModel):
    user_id: str
    platform: str  # "android" | "ios"
    device_token: str


@router.post("/register-push", status_code=201)
async def register_push(body: RegisterPushBody, user: UserDep):
    if body.user_id != user["id"]:
        raise HTTPException(403, "You can only register your own device")
    if body.platform not in {"android", "ios"}:
        raise HTTPException(400, "Platform must be android or ios")
    token = body.device_token.strip()
    if not token.startswith(("ExponentPushToken[", "ExpoPushToken[")):
        raise HTTPException(400, "Expected an Expo push token")
    await db.push_tokens.update_one(
        {"token": token},
        {"$set": {"token": token, "user_id": user["id"], "platform": body.platform,
                  "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return {"status": "registered"}


async def send_push(recipients: list[str], data: dict, idempotency_key: Optional[str] = None, _attempt: int = 0) -> None:
    """Sends one notification to every registered device of the given user ids."""
    if not recipients:
        return
    if len(recipients) > 100:
        raise ValueError("max 100 recipients per call; chunk before sending")
    if "title" not in data or "message" not in data:
        raise ValueError("data must include title and message")
    if idempotency_key:
        try:
            await db.push_sent.insert_one({"_id": idempotency_key, "created_at": datetime.now(timezone.utc)})
        except Exception:
            return  # already sent
    tokens = [t["token"] async for t in db.push_tokens.find({"user_id": {"$in": recipients}}, {"token": 1})]
    if not tokens:
        return
    extra = {k: v for k, v in data.items() if k not in ("title", "message")}
    for i in range(0, len(tokens), 100):
        batch = tokens[i:i + 100]
        messages = [{"to": t, "title": data["title"], "body": data["message"], "data": extra, "sound": "default"}
                    for t in batch]
        resp = await _client.post(EXPO_PUSH_URL, json=messages)
        if resp.status_code >= 500 and _attempt < 2:
            await asyncio.sleep(2)
            return await send_push(recipients, data, None, _attempt + 1)
        if resp.status_code >= 400:
            logger.warning("Expo push error %s: %s", resp.status_code, resp.text[:300])
            continue
        # Remove tokens for uninstalled apps so we stop sending to them
        for tok, ticket in zip(batch, resp.json().get("data", [])):
            if ticket.get("status") == "error" and (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                await db.push_tokens.delete_one({"token": tok})


def notify(user_ids, title: str, message: str, url: str = "", key: Optional[str] = None, kind: str = "updates",
           email: bool = True) -> None:
    """Fire-and-forget push, plus an email copy for members who want this category by email (email=False when the
    caller already emails the same people). `user_ids` may be a list or an awaitable that resolves to one (looked up
    off the request path). Members who switched `kind` off are skipped. A failed push or email never blocks the action."""

    async def runner():
        try:
            resolved = await user_ids if inspect.isawaitable(user_ids) else user_ids
            ids = list(dict.fromkeys(u for u in resolved if u))
        except Exception as e:
            logger.warning(f"Alert recipients failed (non-blocking): {e}")
            return
        try:
            muted = {u["id"] async for u in db.users.find({"id": {"$in": ids}, f"push_prefs.{kind}": False}, {"id": 1})}
            to_push = [u for u in ids if u not in muted]
            if to_push:
                data = {"title": title, "message": message}
                if url:
                    data["action_url"] = url
                await send_push(to_push[:100], data, idempotency_key=key)
        except Exception as e:
            logger.warning(f"Push failed (non-blocking): {e}")
        if email and ids:  # after the push, so a slow email never delays the phone alert
            try:
                from routes.alert_email import email_alerts  # late import: alert_email imports server, which imports us
                await email_alerts(ids[:500], title, message, url, key, kind)
            except Exception as e:
                logger.warning(f"Alert email failed (non-blocking): {e}")

    task = asyncio.create_task(runner())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def venue_owner(venue_id: Optional[str]) -> Optional[str]:
    v = await db.venues.find_one({"id": venue_id}, {"_id": 0, "owner_id": 1}) if venue_id else None
    return (v or {}).get("owner_id")


# ---------- Push preferences ----------

PUSH_KEYS = ("event_night", "updates", "concierge", "sales", "door_rush", "table_offers")


class PushPrefs(BaseModel):
    event_night: bool = True  # 2 hours before doors open
    updates: bool = True  # guest list decisions, waitlist spots, new requests, bookings, reservations
    concierge: bool = True  # concierge replies
    sales: bool = True  # promoters: someone bought through your link + weekly recap
    door_rush: bool = True  # hosts: live check-in milestones
    table_offers: bool = True  # event-day VIP table offers


class PushPrefsIn(BaseModel):
    event_night: Optional[bool] = None
    updates: Optional[bool] = None
    concierge: Optional[bool] = None
    sales: Optional[bool] = None
    door_rush: Optional[bool] = None
    table_offers: Optional[bool] = None


PUSH_ERRORS = {
    "InvalidCredentials": "Expo has no push key for this app yet: upload the Firebase FCM V1 key (Android) or let EAS create the Apple push key (iPhone) with `eas credentials`.",
    "DeviceNotRegistered": "This phone is no longer registered. Open the app again and allow notifications.",
    "MismatchSenderId": "The Firebase project doesn't match the app's google-services.json. Re-download it and rebuild.",
}


@router.post("/me/push/test")
async def test_push(user: UserDep):
    """Sends the member a test phone alert right away and reports exactly what Expo said."""
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    if await db.push_tests.count_documents({"user_id": user["id"], "at": {"$gte": since}}) >= 5:
        raise HTTPException(429, "You've sent a few test alerts already. Try again in an hour")
    await db.push_tests.insert_one({"user_id": user["id"], "at": datetime.now(timezone.utc)})
    devices = [t async for t in db.push_tokens.find({"user_id": user["id"]}, {"token": 1, "platform": 1})]
    if not devices:
        return {"ok": False, "devices": 0, "reason": "No phone is registered for alerts on this account yet. Install the Nocturne app "
                "(App Store / Play Store / test build), sign in, and tap Allow when it asks about notifications."}
    messages = [{"to": d["token"], "title": "Phone alerts are on 🔔", "body": "This is how Nocturne alerts will look on your lock screen.",
                 "data": {"action_url": "/email-settings"}, "sound": "default"} for d in devices]
    try:
        resp = await _client.post(EXPO_PUSH_URL, json=messages)
    except Exception as e:
        return {"ok": False, "devices": len(devices), "reason": f"Couldn't reach Expo: {e}"}
    if resp.status_code >= 400:
        return {"ok": False, "devices": len(devices), "reason": f"Expo refused the request ({resp.status_code}): {resp.text[:200]}"}
    problems = []
    for d, ticket in zip(devices, resp.json().get("data", [])):
        if ticket.get("status") == "error":
            code = (ticket.get("details") or {}).get("error", "")
            problems.append(f"{d.get('platform', 'phone')}: {PUSH_ERRORS.get(code, ticket.get('message', code))}")
            if code == "DeviceNotRegistered":
                await db.push_tokens.delete_one({"token": d["token"]})
    if problems:
        return {"ok": False, "devices": len(devices), "reason": " ".join(problems)}
    return {"ok": True, "devices": len(devices), "reason": ""}


@router.get("/me/push-prefs", response_model=PushPrefs)
async def get_push_prefs(user: UserDep):
    p = user.get("push_prefs") or {}
    return PushPrefs(**{k: p.get(k, True) for k in PUSH_KEYS})


@router.put("/me/push-prefs", response_model=PushPrefs)
async def put_push_prefs(body: PushPrefsIn, user: UserDep):
    """Partial update: only the keys sent are changed."""
    new = (await get_push_prefs(user)).model_copy(update=body.model_dump(exclude_none=True))
    await db.users.update_one({"id": user["id"]}, {"$set": {"push_prefs": new.model_dump()}})
    return new


# ---------- Event night alerts (2 hours before doors) ----------

NIGHT_EVERY_S = 300
NIGHT_LEAD = timedelta(hours=2)


async def send_night_alerts() -> int:
    """Pushes every ticket holder whose event starts within the next 2 hours, once per ticket."""
    now = datetime.now(timezone.utc)
    sent = 0
    async for t in db.tickets.find({"event_date": {"$gt": now, "$lte": now + NIGHT_LEAD},
                                    "night_alert_sent": {"$ne": True}}, {"_id": 0}):
        claimed = await db.tickets.update_one({"id": t["id"], "night_alert_sent": {"$ne": True}},
                                              {"$set": {"night_alert_sent": True}})
        if not claimed.modified_count:
            continue
        d = t["event_date"] if t["event_date"].tzinfo else t["event_date"].replace(tzinfo=timezone.utc)
        mins = max(1, int((d - now).total_seconds() // 60))
        when = f"{mins // 60}h {mins % 60:02d}m" if mins >= 60 else f"{mins} min"
        notify([t["user_id"]], f"Tonight: {t['event_title']}",
               f"Doors open in {when} at {t.get('venue_name', 'the venue')}. Tap to have your ticket ready to scan.",
               f"/ticket/{t['id']}", key=f"night-{t['id']}", kind="event_night")
        sent += 1
    return sent


async def night_alert_loop() -> None:
    while True:
        try:
            await send_night_alerts()
        except Exception:
            logger.exception("night alert round failed")
        await asyncio.sleep(NIGHT_EVERY_S)
