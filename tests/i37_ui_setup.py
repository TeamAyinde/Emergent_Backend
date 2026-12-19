"""UI test data for iteration 37. `python i37_ui_setup.py up` creates TEST_ data, `down` deletes it by id (/tmp/i37_ui.json)."""
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
API = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/") + "/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
F = "/tmp/i37_ui.json"
NOW = datetime.now(timezone.utc)
u = lambda: str(uuid.uuid4())  # noqa: E731


def reg(name):
    email = f"test_i37ui_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": "guest", "full_name": name,
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=60)
    r.raise_for_status()
    return r.json()["user"]["id"], email


def up():
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    club = next(v for v in DB.venues.find({"owner_id": vu["id"]}) if v["name"] == "Club Noire")
    sid = f"TEST_series_{uuid.uuid4().hex[:6]}"
    evs = []
    for k in (-21, -14, -7, 1):
        night = (NOW + timedelta(days=k)).replace(hour=3, minute=0, second=0, microsecond=0)
        e = {"id": u(), "title": "TEST_ I37UI Weekly", "venue_id": club["id"], "venue_name": club["name"], "city": "Miami", "price": 20.0,
             "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ weekly party", "tags": ["house"],
             "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True, "tables": [],
             "has_tables": False, "date": night, "tickets_sold": 0, "created_at": NOW, "created_by": vu["id"], "series_id": sid}
        DB.events.insert_one(dict(e))
        evs.append(e["id"])
    r1, _ = reg("TEST_ Regular One")
    r2, _ = reg("TEST_ Regular Two")
    gid, gemail = reg("TEST_ I37UI Guest")
    tickets = []
    for uid_, nights in ((r1, evs[:3]), (r2, evs[1:3])):
        for eid in nights:
            t = {"id": u(), "event_id": eid, "user_id": uid_, "quantity": 1, "checked_in": True, "status": "confirmed", "total_paid": 20, "created_at": NOW}
            DB.tickets.insert_one(dict(t))
            tickets.append(t["id"])
    d = {"club": club["id"], "events": evs, "upcoming": evs[3], "tickets": tickets, "users": [r1, r2, gid], "r1": r1, "r2": r2,
         "guest_email": gemail}
    json.dump(d, open(F, "w"), default=str)
    print(json.dumps(d, default=str))


def down():
    d = json.load(open(F))
    DB.events.delete_many({"id": {"$in": d["events"]}})
    DB.tickets.delete_many({"id": {"$in": d["tickets"]}})
    for x in d["users"]:
        DB.venue_vips.delete_one({"venue_id": d["club"], "user_id": x})
    DB.venue_follows.delete_many({"user_id": {"$in": d["users"]}})
    DB.rsvps.delete_many({"user_id": {"$in": d["users"]}})
    DB.notifications.delete_many({"user_id": {"$in": d["users"]}})
    DB.users.delete_many({"id": {"$in": d["users"]}})
    print("cleaned")


if __name__ == "__main__":
    up() if sys.argv[1] == "up" else down()
