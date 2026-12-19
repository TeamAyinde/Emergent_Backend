"""Iteration 28 UI seed: a TEST_ lady + a quoted security request. `python iter28_ui_seed.py` / `python iter28_ui_seed.py clean <uid>`."""
import os
import sys
import uuid

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
API = os.environ.get("EXPO_PUBLIC_BACKEND_URL").rstrip("/") + "/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]

if len(sys.argv) > 2 and sys.argv[1] == "clean":
    uid = sys.argv[2]
    for t in DB.tickets.find({"user_id": uid}):
        DB.events.update_one({"id": t["event_id"]}, {"$inc": {"tickets_sold": -t["quantity"]}})
        DB.promoter_ledger.delete_many({"ref": t["id"]})
        DB.tickets.delete_one({"id": t["id"]})
    DB.security_requests.delete_many({"user_id": uid})
    DB.rsvps.delete_many({"user_id": uid})
    DB.invites.delete_many({"by": uid})
    DB.points_ledger.delete_many({"user_id": uid})
    DB.users.delete_one({"id": uid, "email": {"$regex": "^test_"}})
    print("cleaned", uid)
    sys.exit()

email = f"test_i28ui_{uuid.uuid4().hex[:6]}@nocturne.app"
r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": "guest", "full_name": "TEST_ Lady",
                                                "membership_tier": "member", "marketing_opt_in": False, "ladies": True})
u = r.json()
hd = {"Authorization": f"Bearer {u['access_token']}"}
prov = DB.venues.find_one({"category": "Private Security", "id": {"$not": {"$regex": "^TEST_"}}})
r = requests.post(f"{API}/security/requests", headers=hd, json={"provider_id": prov["id"], "date": "2027-01-10T21:00:00Z",
                                                                  "location": "TEST_ 1 Main St", "guards": 2, "hours": 4})
sid = r.json()["id"]
v = requests.post(f"{API}/auth/login", json={"email": "venue@nocturne.app", "password": "VenuePass123!"}).json()
q = requests.put(f"{API}/security/requests/{sid}/quote", headers={"Authorization": f"Bearer {v['access_token']}"},
                 json={"price": 640, "message": "TEST_ Two licensed guards, includes travel"})
print("EMAIL", email, "UID", u["user"]["id"], "SEC", sid, q.status_code)
