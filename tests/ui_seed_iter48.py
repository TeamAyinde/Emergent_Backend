"""Iter48 UI helper: `seed` creates a TEST_ Restaurant venue for venue@nocturne.app; `cleanup <vid>` removes it and
the guest's UI-made Ladurée booking (by id)."""
import os
import sys
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
API = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/") + "/api"
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]

if sys.argv[1] == "seed":
    tok = requests.post(f"{API}/auth/login", json={"email": "venue@nocturne.app", "password": "VenuePass123!"}, timeout=60).json()["access_token"]
    r = requests.post(f"{API}/host/venues", headers={"Authorization": f"Bearer {tok}"}, json={
        "name": "TEST_UI_Bistro", "city": "Los Angeles", "category": "Restaurant",
        "image_url": "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"}, timeout=60)
    vid = r.json()["id"]
    other = next(v["id"] for v in requests.get(f"{API}/host/venues", headers={"Authorization": f"Bearer {tok}"}, timeout=60).json()
                 if "restaurant" not in v["category"].lower())
    print(vid, other)
else:
    vid = sys.argv[2]
    print("venue deleted:", DB.venues.delete_one({"id": vid, "name": "TEST_UI_Bistro"}).deleted_count)
    guest = DB.users.find_one({"email": "guest@nocturne.app"}, {"id": 1})
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    for b in DB.partner_bookings.find({"user_id": guest["id"], "partner_name": "Ladurée Champs-Élysées", "created_at": {"$gt": since}}, {"id": 1}):
        print("booking deleted:", b["id"], DB.partner_bookings.delete_one({"id": b["id"]}).deleted_count)
