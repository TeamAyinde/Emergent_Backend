"""Iteration 27 UI helper: `python iter27_ui_seed.py` creates a TEST_ lady guest (+100 invites so the cap triggers) and prints JSON;
`python iter27_ui_seed.py clean <user_id> [<venue_id> <field=json>...]` removes everything that user created."""
import json
import os
import sys
import uuid
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
API = os.environ.get("EXPO_PUBLIC_BACKEND_URL").rstrip("/") + "/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]

if len(sys.argv) > 1 and sys.argv[1] == "clean":
    uid = sys.argv[2]
    DB.rsvps.delete_many({"user_id": uid})
    DB.invites.delete_many({"by": uid})
    DB.security_requests.delete_many({"user_id": uid})
    DB.users.delete_many({"id": uid})
    print("cleaned", uid)
else:
    email = f"test_i27ui_{uuid.uuid4().hex[:6]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": "guest",
                                                   "full_name": "TEST_ Lady UI", "membership_tier": "member", "ladies": True})
    u = r.json()["user"]
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    DB.invites.insert_many([{"event_id": "TEST_x", "by": u["id"], "email": f"f{i}@e.com", "day": day} for i in range(100)])
    ladies = DB.events.find_one({"title": "Ladies Night: Free Before Midnight"}, {"_id": 0, "id": 1})
    sec = DB.venues.find_one({"category": "Private Security"}, {"_id": 0, "id": 1})
    print(json.dumps({"email": email, "id": u["id"], "ladies_event": ladies["id"], "security_venue": sec["id"]}))
