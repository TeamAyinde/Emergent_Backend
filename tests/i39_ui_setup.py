"""UI test data for iteration 39. `python i39_ui_setup.py up` creates TEST_ data, `down` deletes it by id (/tmp/i39_ui.json)."""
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
F = "/tmp/i39_ui.json"
NOW = datetime.now(timezone.utc)
u = lambda: str(uuid.uuid4())  # noqa: E731


def up():
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    vs = {v["name"]: v for v in DB.venues.find({"owner_id": vu["id"]})}
    club, mirage = vs["Club Noire"], vs["Mirage Lounge"]
    email = f"test_i39ui_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": "TEST_ I39UI Guest", "city": "Los Angeles"}, timeout=60)
    r.raise_for_status()
    gid, gtok = r.json()["user"]["id"], r.json()["access_token"]
    requests.post(f"{API}/venues/{club['id']}/follow", headers={"Authorization": f"Bearer {gtok}"}, timeout=60).raise_for_status()
    e = {"id": u(), "title": "TEST_ I39UI Party", "venue_id": club["id"], "venue_name": club["name"], "city": "Los Angeles", "price": 20.0,
         "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ party", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True, "tables": [],
         "has_tables": False, "date": NOW + timedelta(days=3), "tickets_sold": 0, "created_at": NOW, "created_by": vu["id"]}
    DB.events.insert_one(dict(e))
    t = {"id": u(), "event_id": e["id"], "user_id": gid, "quantity": 1, "checked_in": False, "status": "confirmed", "total_paid": 20,
         "created_at": NOW, "birthday_perk": {"perk": "bottle", "note": None, "by": vu["id"], "at": NOW}}
    DB.tickets.insert_one(dict(t))
    rw = DB.regular_rewards.insert_one({"venue_id": mirage["id"], "user_id": gid, "used": False, "perk": "drink", "event_id": e["id"], "by": vu["id"], "created_at": NOW})
    vtok = requests.post(f"{API}/auth/login", json={"email": "venue@nocturne.app", "password": "VenuePass123!"}, timeout=60).json()["access_token"]
    up_ = requests.post(f"{API}/host/venues/{club['id']}/updates", json={"text": "TEST_ I39UI tonight DJ"}, headers={"Authorization": f"Bearer {vtok}"}, timeout=60).json()
    requests.get(f"{API}/invite/{e['id']}", params={"code": "MARCO1"}, timeout=60).raise_for_status()
    d = {"club": club["id"], "mirage": mirage["id"], "event": e["id"], "ticket": t["id"], "reward": str(rw.inserted_id), "update": up_["id"],
         "guest": gid, "guest_email": email, "wallet_reward_id": e["id"] + mirage["id"]}
    json.dump(d, open(F, "w"), default=str)
    print(json.dumps(d))


def down():
    from bson import ObjectId
    d = json.load(open(F))
    DB.events.delete_one({"id": d["event"]})
    DB.tickets.delete_one({"id": d["ticket"]})
    DB.regular_rewards.delete_one({"_id": ObjectId(d["reward"])})
    DB.venue_updates.delete_one({"id": d["update"]})
    DB.promoter_links.delete_one({"code": "MARCO1", "event_id": d["event"]})
    DB.venue_follows.delete_many({"user_id": d["guest"]})
    DB.notifications.delete_many({"user_id": d["guest"]})
    DB.users.delete_one({"id": d["guest"]})
    print("cleaned")


if __name__ == "__main__":
    up() if sys.argv[1] == "up" else down()
