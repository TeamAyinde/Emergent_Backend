"""Iter52 UI seed: TEST_ restaurant (owner venue@nocturne.app) with deposit/closed/full slot, a guest pending_deposit dinner, a party-box pickup.
Usage: python ui_seed_iter52.py seed | clean"""
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/backend/.env")
DB = MongoClient(os.environ["MONGO_URL"], tz_aware=True)[os.environ["DB_NAME"]]
STATE = "/tmp/ui_seed_iter52.json"
LA = ZoneInfo("America/Los_Angeles")

if sys.argv[1] == "seed":
    host = DB.users.find_one({"email": "venue@nocturne.app"})
    guest = DB.users.find_one({"email": "guest@nocturne.app"})
    today = datetime.now(LA).date()
    full_day, closed_wd_day, closed_day = today + timedelta(days=3), today + timedelta(days=4), (today + timedelta(days=5)).isoformat()
    import requests
    base = os.environ.get("EXPO_PUBLIC_BACKEND_URL") or open("/app/frontend/.env").read().split("EXPO_PUBLIC_BACKEND_URL=")[1].split()[0]
    tok = requests.post(f"{base}/api/auth/login", json={"email": "venue@nocturne.app", "password": "VenuePass123!"}, timeout=60).json()["access_token"]
    r = requests.post(f"{base}/api/host/venues", headers={"Authorization": f"Bearer {tok}"}, timeout=60,
                      json={"name": "TEST_UI52 Bistro", "city": "Los Angeles", "category": "Restaurant", "address": "1 Test St",
                            "image_url": "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1200&q=80"})
    assert r.status_code == 201, r.text
    vid = r.json()["id"]
    DB.venues.update_one({"id": vid}, {"$set": {"dinner_settings": {"open": "17:00", "close": "22:00", "max_tables": 1, "deposit_party": 6, "deposit_amount": 25,
                                                                     "closed_weekdays": [closed_wd_day.weekday()], "closed_dates": [closed_day]}}})
    fd = f"TEST52_{uuid.uuid4()}"
    DB.dinners.insert_one({"id": fd, "venue_id": vid, "venue_name": "TEST_UI52 Bistro", "owner_id": host["id"], "user_id": "TEST52_other", "guest_name": "TEST_",
                           "date": full_day.isoformat(), "time": "19:30", "party": 2, "status": "confirmed", "created_at": datetime.now(timezone.utc)})
    DB.dinner_slots.insert_one({"_id": f"{vid}|{full_day.isoformat()}|19:30", "n": 1})
    pd = f"TEST52_{uuid.uuid4()}"
    DB.dinners.insert_one({"id": pd, "venue_id": vid, "venue_name": "TEST_UI52 Bistro", "owner_id": host["id"], "user_id": guest["id"], "guest_name": guest.get("full_name"),
                           "date": (today + timedelta(days=6)).isoformat(), "time": "20:00", "party": 8, "status": "pending_deposit", "deposit": 25, "deposit_paid": False,
                           "created_at": datetime.now(timezone.utc) + timedelta(hours=3)})  # future created_at so the 30-min release loop leaves it during the UI run
    DB.dinner_slots.insert_one({"_id": f"{vid}|{(today + timedelta(days=6)).isoformat()}|20:00", "n": 1})
    pk = f"TEST52_{uuid.uuid4()}"
    DB.pickups.insert_one({"id": pk, "code": "TST52", "partner_id": "TEST52_partner", "partner_name": "TEST_ Shop", "user_id": guest["id"], "guest_name": "TEST_ Guest",
                           "date": (today + timedelta(days=1)).isoformat(), "time": "17:00", "items": "1× TEST_ Party Box", "lines": [], "total": 40, "paid": True,
                           "owner_id": host["id"], "table_booking_id": "TEST52_tb", "table_note": "Party box for table T9 · TEST_ Party at TEST_ Club",
                           "status": "requested", "created_at": datetime.now(timezone.utc)})
    st = {"vid": vid, "full_day": full_day.isoformat(), "closed_wd_day": closed_wd_day.isoformat(), "closed_day": closed_day, "pending": pd, "full": fd, "pickup": pk}
    json.dump(st, open(STATE, "w"))
    print(json.dumps(st))
else:
    st = json.load(open(STATE))
    DB.dinners.delete_many({"venue_id": st["vid"]})
    DB.dinner_slots.delete_many({"_id": {"$regex": f"^{st['vid']}\\|"}})
    DB.dinner_waitlist.delete_many({"venue_id": st["vid"]})
    DB.venues.delete_one({"id": st["vid"], "name": {"$regex": "^TEST_"}})
    DB.pickups.delete_one({"id": st["pickup"]})
    DB.payment_transactions.delete_many({"payload.request_id": st["pending"]})
    print("cleaned")
