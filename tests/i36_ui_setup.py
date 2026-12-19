"""UI test data for iteration 36. `python i36_ui_setup.py up` creates TEST_ data, `down` deletes it by id (/tmp/i36_ui.json)."""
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
F = "/tmp/i36_ui.json"
NOW = datetime.now(timezone.utc)
MONTH = (NOW.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
u = lambda: str(uuid.uuid4())  # noqa: E731


def reg(name):
    email = f"test_i36ui_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": "guest", "full_name": name,
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=60)
    r.raise_for_status()
    return r.json()["user"]["id"], email


def up():
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    club = next(v for v in DB.venues.find({"owner_id": vu["id"]}) if v["name"] == "Club Noire")
    night = (NOW + timedelta(days=1)).replace(hour=3, minute=0, second=0, microsecond=0)  # 22:00 Miami (UTC-5)
    e = {"id": u(), "title": "TEST_ I36UI Weekly", "venue_id": club["id"], "venue_name": club["name"], "city": "Miami", "price": 20.0,
         "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ weekly party", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True, "tables": [],
         "has_tables": False, "date": night, "doors_at": night - timedelta(hours=1), "ends_at": night + timedelta(hours=5),
         "tickets_sold": 1, "created_at": NOW, "created_by": vu["id"]}
    DB.events.insert_one(dict(e))
    gid, gemail = reg("TEST_ I36UI Birthday Girl")
    DB.users.update_one({"id": gid}, {"$set": {"birthday": (night + timedelta(days=1)).strftime("%m-%d")}})
    t = {"id": u(), "event_id": e["id"], "user_id": gid, "quantity": 1, "checked_in": False, "status": "confirmed", "total_paid": 20, "created_at": NOW}
    DB.tickets.insert_one(dict(t))
    pid = DB.users.find_one({"email": "promoter@nocturne.app"})["id"]
    orig = DB.promoter_badges.find_one({"_id": MONTH})
    DB.promoter_badges.update_one({"_id": MONTH}, {"$set": {"top": [pid]}}, upsert=True)
    d = {"club": club["id"], "event": e["id"], "series": e["id"], "ticket": t["id"], "users": [gid], "guest_email": gemail,
         "badge_orig": orig, "month": MONTH}
    json.dump(d, open(F, "w"), default=str)
    print(json.dumps(d, default=str))


def down():
    d = json.load(open(F))
    DB.events.delete_many({"series_id": d["series"], "title": {"$regex": "^TEST_"}})
    DB.events.delete_one({"id": d["event"]})
    DB.tickets.delete_one({"id": d["ticket"]})
    DB.venue_follows.delete_many({"user_id": {"$in": d["users"]}})
    DB.notifications.delete_many({"user_id": {"$in": d["users"]}})
    DB.users.delete_many({"id": {"$in": d["users"]}})
    if d["badge_orig"]:
        DB.promoter_badges.replace_one({"_id": d["month"]}, {"_id": d["month"], "top": d["badge_orig"]["top"]})
    else:
        DB.promoter_badges.delete_one({"_id": d["month"]})
    print("cleaned")


if __name__ == "__main__":
    up() if sys.argv[1] == "up" else down()
