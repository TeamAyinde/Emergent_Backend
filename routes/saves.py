"""Members save parties they like (the heart on the home screen)."""
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from server import current_user, db

router = APIRouter(prefix="/api")

UserDep = Annotated[dict, Depends(current_user)]


class SaveIn(BaseModel):
    saved: bool


@router.get("/me/saved")
async def my_saved(user: UserDep):
    cursor = db.saved_events.find({"user_id": user["id"]}, {"_id": 0, "event_id": 1}).sort("created_at", -1)
    return {"event_ids": [d["event_id"] async for d in cursor]}


@router.put("/events/{eid}/save")
async def save_event(eid: str, body: SaveIn, user: UserDep):
    key = {"user_id": user["id"], "event_id": eid}
    if body.saved:
        if not await db.events.find_one({"id": eid}, {"_id": 0, "id": 1}):
            raise HTTPException(404, "Party not found")
        await db.saved_events.update_one(key, {"$setOnInsert": {**key, "created_at": datetime.now(timezone.utc)}}, upsert=True)
    else:
        await db.saved_events.delete_one(key)
    return {"saved": body.saved}
