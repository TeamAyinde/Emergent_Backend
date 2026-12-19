"""Seed/clean TEST_ data for iter44 UI checks (party post photo/edit, thank-followers, wallet note, venue-time slots).
Usage: python tests/ui_seed_iter44.py seed|clean   (ids kept in /tmp/ui44.json; clean deletes by id / exact unique text only)"""
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/backend/.env")
load_dotenv("/app/frontend/.env")
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
API = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/") + "/api"
F = "/tmp/ui44.json"
now = datetime.now(timezone.utc)
uid = lambda: str(uuid.uuid4())  # noqa: E731

if sys.argv[1] == "seed":
    v = DB.venues.find_one({"name": "Club Noire"})
    email = f"test_i44ui_{uuid.uuid4().hex[:6]}@nocturne.app"
    u = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": "TEST_ I44UI Follower", "city": "Miami"}, timeout=60).json()["user"]
    base = {"venue_id": v["id"], "venue_name": v["name"], "city": "Miami", "price": 20.0, "image_url": "https://images.unsplash.com/photo-1545128485-c400e7702796?w=600",
            "description": "TEST_", "tags": ["house"], "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1,
            "guest_list_visible": True, "tables": [], "has_tables": False, "tickets_sold": 0, "created_at": now, "status": "published", "created_by": v["owner_id"]}
    fut = (now.astimezone(ZoneInfo("America/Los_Angeles")) + timedelta(days=3)).replace(hour=22, minute=0, second=0, microsecond=0)
    evs = [dict(base, id=uid(), title="TEST_ I44UI Past Party", date=now - timedelta(hours=2)),
           dict(base, id=uid(), title="TEST_ I44UI Photo Party", date=fut.astimezone(timezone.utc)),
           dict(base, id=uid(), title="TEST_ I44UI NoPhoto Party", date=fut.astimezone(timezone.utc) + timedelta(days=1), image_url=None)]
    DB.events.insert_many([dict(e) for e in evs])
    DB.venue_follows.insert_one({"venue_id": v["id"], "user_id": u["id"], "created_at": now - timedelta(hours=1)})
    token = f"TEST_ I44UI {uuid.uuid4().hex[:6]}"
    json.dump({"user": u["id"], "email": email, "venue": v["id"], "events": [e["id"] for e in evs], "token": token}, open(F, "w"))
    print(json.dumps({"email": email, "venue": v["id"], "past": evs[0]["id"], "photo": evs[1]["id"], "nophoto": evs[2]["id"], "token": token}))
else:
    s = json.load(open(F))
    print("updates(event)", DB.venue_updates.delete_many({"event_id": {"$in": s["events"]}, "venue_id": s["venue"]}).deleted_count)
    print("updates(text)", DB.venue_updates.delete_many({"venue_id": s["venue"], "text": {"$regex": f"^{s['token']}"}}).deleted_count)
    print("rewards", DB.regular_rewards.delete_many({"user_id": s["user"]}).deleted_count)
    print("follows", DB.venue_follows.delete_many({"user_id": s["user"]}).deleted_count)
    print("events", DB.events.delete_many({"id": {"$in": s["events"]}}).deleted_count)
    print("users", DB.users.delete_many({"id": s["user"], "email": s["email"]}).deleted_count)
