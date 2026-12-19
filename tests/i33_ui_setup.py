"""Creates/deletes TEST_ events for the iter33 edit-event UI check. Usage: python i33_ui_setup.py create|delete <ids...>"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
API = os.environ["EXPO_PUBLIC_BACKEND_URL"].rstrip("/") + "/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]

if sys.argv[1] == "delete":
    print(DB.events.delete_many({"id": {"$in": sys.argv[2:]}, "title": {"$regex": "^TEST_"}}).deleted_count)
    sys.exit()
tok = requests.post(f"{API}/auth/login", json={"email": "venue@nocturne.app", "password": "VenuePass123!"}, timeout=60).json()
H = {"Authorization": f"Bearer {tok['access_token']}"}
v = DB.venues.find_one({"owner_id": tok["user"]["id"], "category": {"$ne": "Private Security"}, "id": {"$not": {"$regex": "^TEST_"}}}, {"_id": 0})
out = {"token": tok["access_token"]}
for name, days, hh, mm in (("a", 3, 22, 30), ("b", 20, 17, 0)):
    start = (datetime.now(timezone.utc) + timedelta(days=days)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    body = {"title": f"TEST_ I33 {name.upper()}", "venue_id": v["id"], "date": start.isoformat(), "price": 10,
            "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ desc", "tags": [],
            "doors_at": (start - timedelta(hours=1)).isoformat()}
    r = requests.post(f"{API}/events", json=body, headers=H, timeout=60)
    r.raise_for_status()
    out[name] = r.json()["id"]
DB.events.update_one({"id": out["a"]}, {"$set": {"tickets_sold": 1}})
print(json.dumps(out))
