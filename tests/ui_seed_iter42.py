"""Seed/clean a TEST_ wallet reward for guest@ (UI check of 'expires <date>'). Usage: python tests/ui_seed_iter42.py seed|clean"""
import os
import sys
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/backend/.env")
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
TAG = "TEST_iter42_ui"

if sys.argv[1] == "seed":
    g = DB.users.find_one({"email": "guest@nocturne.app"})
    v = DB.venues.find_one({"name": "Club Noire"})
    now = datetime.now(timezone.utc)
    DB.regular_rewards.insert_one({"venue_id": v["id"], "user_id": g["id"], "perk": "drink", "event_id": "TEST_ev", "used": False,
                                   "created_at": now, "expires_at": now + timedelta(days=60), "_tid": TAG})
    print("seeded", (now + timedelta(days=60)).date())
else:
    print("deleted rewards", DB.regular_rewards.delete_many({"_tid": TAG}).deleted_count)
    # UI-created updates are deleted by id by the tester (ids printed by the Playwright run)
