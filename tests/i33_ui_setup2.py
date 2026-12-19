"""iter33 UI setup 2: TEST_ security review + door event/ticket for the guest note. Usage: create | delete <json>"""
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
API = os.environ["EXPO_PUBLIC_BACKEND_URL"].rstrip("/") + "/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
NOW = datetime.now(timezone.utc)

if sys.argv[1] == "delete":
    o = json.loads(sys.argv[2])
    print(DB.security_reviews.delete_one({"id": o["review"]}).deleted_count,
          DB.guest_notes.delete_many({"user_id": o["guest_id"]}).deleted_count,
          DB.tickets.delete_one({"id": o["ticket"]}).deleted_count,
          DB.events.delete_one({"id": o["event"]}).deleted_count,
          DB.users.delete_one({"id": o["guest_id"], "email": {"$regex": "^test_i33_"}}).deleted_count)
    sys.exit()
owner = DB.users.find_one({"email": "venue@nocturne.app"}, {"_id": 0})
prov = DB.venues.find_one({"category": "Private Security", "owner_id": owner["id"]}, {"_id": 0})
rid = f"TEST_{uuid.uuid4().hex[:10]}"
DB.security_reviews.insert_one({"id": rid, "request_id": rid, "provider_id": prov["id"], "user_id": "TEST_none", "name": "TEST_",
                                "stars": 3, "comment": "TEST_ ok", "created_at": NOW})
email = f"test_i33_{uuid.uuid4().hex[:8]}@nocturne.app"
g = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": "guest", "full_name": "TEST_ Notee",
                                                "membership_tier": "member", "marketing_opt_in": False}, timeout=60).json()["user"]
v = DB.venues.find_one({"owner_id": owner["id"], "category": {"$ne": "Private Security"}, "id": {"$not": {"$regex": "^TEST_"}}}, {"_id": 0})
eid = f"TEST_{uuid.uuid4().hex[:10]}"
DB.events.insert_one({"id": eid, "title": "TEST_ I33 door", "venue_id": v["id"], "venue_name": v["name"], "city": "LA",
                      "date": NOW + timedelta(hours=3), "price": 0, "tags": [], "tickets_sold": 1, "created_at": NOW,
                      "min_level": "bronze", "capacity": 20, "plus_one_limit": 7, "tables": [], "created_by": owner["id"],
                      "image_url": "", "summary_sent": True})
tid = str(uuid.uuid4())
DB.tickets.insert_one({"id": tid, "event_id": eid, "user_id": g["id"], "quantity": 1, "checked_in": False, "created_at": NOW})
print(json.dumps({"provider": prov["id"], "review": rid, "guest_id": g["id"], "event": eid, "ticket": tid}))
