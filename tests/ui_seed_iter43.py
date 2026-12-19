"""Seed/clean TEST_ data for iter43 UI checks (party posts, follower insights, regulars reward note, wallet note).
Usage: python tests/ui_seed_iter43.py seed|clean   (ids kept in /tmp/ui43.json; clean deletes by id only)"""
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
F = "/tmp/ui43.json"
now = datetime.now(timezone.utc)
uid = lambda: str(uuid.uuid4())  # noqa: E731

if sys.argv[1] == "seed":
    v = DB.venues.find_one({"name": "Club Noire"})
    email = f"test_i43ui_{uuid.uuid4().hex[:6]}@nocturne.app"
    u = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": "TEST_ I43UI Regular", "city": "Miami"}, timeout=60).json()["user"]
    base = {"venue_id": v["id"], "venue_name": v["name"], "city": "Miami", "price": 20.0, "image_url": v.get("image_url") or "https://images.unsplash.com/photo-1",
            "description": "TEST_", "tags": ["house"], "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1,
            "guest_list_visible": True, "tables": [], "has_tables": False, "tickets_sold": 0, "created_at": now, "status": "published", "created_by": v["owner_id"]}
    series = "TEST_ I43UI Weekly"
    fut = (now.astimezone(ZoneInfo("America/Los_Angeles")) + timedelta(days=3)).replace(hour=22, minute=0, second=0, microsecond=0)
    evs = [dict(base, id=uid(), title=series, date=now - timedelta(days=14)), dict(base, id=uid(), title=series, date=now - timedelta(days=7)),
           dict(base, id=uid(), title=series, date=now + timedelta(hours=3)),
           dict(base, id=uid(), title="TEST_ I43UI Future Party", date=fut.astimezone(timezone.utc))]
    DB.events.insert_many([dict(e) for e in evs])
    tks = [{"id": uid(), "event_id": e["id"], "user_id": u["id"], "quantity": 1, "checked_in": True, "status": "confirmed", "total_paid": 0, "created_at": now}
           for e in evs[:2]]
    DB.tickets.insert_many([dict(t) for t in tks])
    DB.venue_follows.insert_one({"venue_id": v["id"], "user_id": u["id"], "created_at": now - timedelta(days=7) + timedelta(hours=2)})
    json.dump({"user": u["id"], "email": email, "venue": v["id"], "events": [e["id"] for e in evs], "tickets": [t["id"] for t in tks]}, open(F, "w"))
    print(json.dumps({"email": email, "past": evs[1]["id"], "tonight": evs[2]["id"], "future": evs[3]["id"]}))
else:
    s = json.load(open(F))
    print("updates", DB.venue_updates.delete_many({"event_id": {"$in": s["events"]}, "venue_id": s["venue"]}).deleted_count)
    print("rewards", DB.regular_rewards.delete_many({"user_id": s["user"]}).deleted_count)
    print("follows", DB.venue_follows.delete_many({"user_id": s["user"]}).deleted_count)
    print("tickets", DB.tickets.delete_many({"id": {"$in": s["tickets"]}}).deleted_count)
    print("events", DB.events.delete_many({"id": {"$in": s["events"]}}).deleted_count)
    print("users", DB.users.delete_many({"id": s["user"], "email": s["email"]}).deleted_count)
