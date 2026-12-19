"""Seed/clean TEST_ data for iter47 UI checks (Welcome gift results card on Host Studio).
Usage: python tests/ui_seed_iter47.py seed|clean   (ids kept in /tmp/ui47.json; clean deletes by id only, restores welcome_perk)"""
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/backend/.env")
load_dotenv("/app/frontend/.env")
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
API = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/") + "/api"
F = "/tmp/ui47.json"
now = datetime.now(timezone.utc)
uid = lambda: str(uuid.uuid4())  # noqa: E731

if sys.argv[1] == "seed":
    v = DB.venues.find_one({"name": "Club Noire"})
    st = {"venue_id": v["id"], "orig_perk": v.get("welcome_perk", "__unset__"), "users": [], "events": [], "tickets": []}
    DB.venues.update_one({"id": v["id"]}, {"$set": {"welcome_perk": "drink"}})
    toks = []
    for i in range(3):
        email = f"test_i47ui_{uuid.uuid4().hex[:6]}@nocturne.app"
        j = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "full_name": f"TEST_ I47UI Fan{i}", "city": "Miami"}, timeout=60).json()
        st["users"].append(j["user"]["id"])
        toks.append(j["access_token"])
        requests.post(f"{API}/venues/{v['id']}/follow", headers={"Authorization": f"Bearer {j['access_token']}"}, timeout=60)
    DB.regular_rewards.update_one({"venue_id": v["id"], "user_id": st["users"][0], "kind": "welcome"}, {"$set": {"used": True, "used_at": now}})
    e = {"id": uid(), "title": "TEST_ I47UI Past Party", "venue_id": v["id"], "venue_name": v["name"], "city": "Miami", "price": 20.0,
         "image_url": "https://images.unsplash.com/photo-1545128485-c400e7702796?w=600", "description": "TEST_", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True,
         "tables": [], "has_tables": False, "tickets_sold": 1, "created_at": now, "status": "published", "created_by": v["owner_id"],
         "date": now - timedelta(days=2)}
    DB.events.insert_one(e)
    st["events"].append(e["id"])
    t = uid()
    DB.tickets.insert_one({"id": t, "event_id": e["id"], "user_id": st["users"][0], "quantity": 1, "status": "confirmed", "checked_in": True,
                           "checked_in_at": now - timedelta(days=2), "total_paid": 0, "created_at": now - timedelta(days=3)})
    st["tickets"].append(t)
    json.dump(st, open(F, "w"))
    print("seeded", v["id"])
else:
    st = json.load(open(F))
    DB.tickets.delete_many({"id": {"$in": st["tickets"]}})
    DB.events.delete_many({"id": {"$in": st["events"]}})
    DB.regular_rewards.delete_many({"venue_id": st["venue_id"], "user_id": {"$in": st["users"]}})
    DB.venue_follows.delete_many({"venue_id": st["venue_id"], "user_id": {"$in": st["users"]}})
    DB.venue_welcomes.delete_many({"venue_id": st["venue_id"], "user_id": {"$in": st["users"]}})
    DB.notifications.delete_many({"user_id": {"$in": st["users"]}})
    DB.users.delete_many({"id": {"$in": st["users"]}})
    if st["orig_perk"] == "__unset__":
        DB.venues.update_one({"id": st["venue_id"]}, {"$unset": {"welcome_perk": ""}})
    else:
        DB.venues.update_one({"id": st["venue_id"]}, {"$set": {"welcome_perk": st["orig_perk"]}})
    print("cleaned")
