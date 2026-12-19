"""Iteration 30 UI seed: TEST_ guest + a security request quoted by venue@ and accepted (for sec-pay button). Prints JSON."""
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

if len(sys.argv) > 1 and sys.argv[1] == "cleanup":
    d = json.load(open("/tmp/iter30_seed.json"))
    DB.security_requests.delete_many({"id": {"$in": d["sec"]}})
    DB.payment_transactions.delete_many({"user_id": d["uid"]})
    DB.files.delete_many({"owner_id": {"$in": [d["uid"]]}})
    DB.users.delete_one({"id": d["uid"]})
    print("cleaned")
    sys.exit()

email = f"test_i30ui_{uuid.uuid4().hex[:6]}@nocturne.app"
u = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": "guest", "full_name": "TEST_ I30 UI",
                                               "membership_tier": "member", "marketing_opt_in": False}).json()
H = {"Authorization": f"Bearer {u['access_token']}"}
v = requests.post(f"{API}/auth/login", json={"email": "venue@nocturne.app", "password": "VenuePass123!"}).json()
VH = {"Authorization": f"Bearer {v['access_token']}"}
prov = DB.venues.find_one({"category": "Private Security", "owner_id": v["user"]["id"]}, {"_id": 0})
sec = []
for status in ("accepted", "requested"):
    r = requests.post(f"{API}/security/requests", headers=H, json={"provider_id": prov["id"], "location": f"TEST_ UI {status}", "guards": 2,
                                                                  "date": (datetime.now(timezone.utc) + timedelta(days=4)).isoformat()}).json()
    sec.append(r["id"])
    if status == "accepted":
        requests.put(f"{API}/security/requests/{r['id']}/quote", headers=VH, json={"price": 800, "message": "TEST_ quote"})
        requests.put(f"{API}/security/requests/{r['id']}/accept", headers=H)
out = {"uid": u["user"]["id"], "token": u["access_token"], "venue_token": v["access_token"], "sec": sec, "provider": prov["id"]}
json.dump(out, open("/tmp/iter30_seed.json", "w"))
print(json.dumps({k: out[k] for k in ("uid", "sec", "provider")}))
