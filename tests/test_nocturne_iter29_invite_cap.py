"""Iteration 29: invite daily cap counts unique emails only (routes/community.py)."""
import os
import uuid
from datetime import datetime, timezone

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
LADIES_EVENT = "Ladies Night: Free Before Midnight"


@pytest.fixture(scope="module")
def U():
    email = f"test_i29_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": "guest",
                                                    "full_name": "TEST_ I29", "membership_tier": "member", "marketing_opt_in": False})
    assert r.status_code == 201, r.text
    u = r.json()
    yield u
    uid = u["user"]["id"]
    DB.invites.delete_many({"by": uid})
    DB.points_ledger.delete_many({"user_id": uid})
    DB.users.delete_one({"id": uid, "email": email})


def _eid():
    return DB.events.find_one({"title": LADIES_EVENT}, {"_id": 0, "id": 1})["id"]


# Daily cap: 98 already sent + 3 emails (2 unique) = 100 -> allowed; next unique -> 429
def test_cap_counts_unique_only(U):
    uid = U["user"]["id"]
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    DB.invites.insert_many([{"event_id": "TEST_seed", "by": uid, "email": f"test_seed{i}@example.com", "day": day,
                             "created_at": datetime.now(timezone.utc)} for i in range(98)])
    hd = {"Authorization": f"Bearer {U['access_token']}"}
    r = requests.post(f"{API}/events/{_eid()}/invite", headers=hd,
                      json={"emails": ["test_x@example.com", "TEST_X@example.com", "test_y@example.com"]})
    assert r.status_code == 200, r.text
    assert r.json().get("sent") == 2
    assert DB.invites.count_documents({"by": uid, "day": day}) == 100
    r2 = requests.post(f"{API}/events/{_eid()}/invite", headers=hd, json={"emails": ["test_z@example.com"]})
    assert r2.status_code == 429
    assert "Daily invite limit" in r2.json().get("detail", "")
