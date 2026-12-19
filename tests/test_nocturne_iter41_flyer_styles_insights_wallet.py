"""Iteration 41: flyer styles (poster/minimal/story), host updates insights, wallet perks used by ticket screen."""
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from conftest import admin_password
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
T = 90
C = {"events": [], "updates": [], "tickets": [], "rewards": []}
CREDS = {"guest": ("guest@nocturne.app", "GuestPass123!"), "promoter": ("promoter@nocturne.app", "PromoterPass123!"),
         "venue": ("venue@nocturne.app", "VenuePass123!"), "admin": ("admin@nocturne.app", admin_password())}
_tok = {}


def hdr(role):
    if role not in _tok:
        e, p = CREDS[role]
        r = requests.post(f"{API}/auth/login", json={"email": e, "password": p}, timeout=T)
        if r.status_code != 200:
            pytest.skip(f"login failed for {role}")
        _tok[role] = r.json()["access_token"]
    return {"Authorization": f"Bearer {_tok[role]}"}


def uid(email):
    return DB.users.find_one({"email": email})["id"]


def mk_event(**kw):
    eid = str(uuid.uuid4())
    base = {"id": eid, "title": "TEST_Style Night", "venue_id": "x", "venue_name": "TEST_Venue", "city": "Los Angeles",
            "date": datetime(2027, 3, 6, 3, 0), "price": 20, "image_url": "https://images.unsplash.com/photo-1?crop=entropy&w=1400",
            "description": "d", "tags": ["House"], "tickets_sold": 0, "created_at": datetime.utcnow()}
    base.update(kw)
    DB.events.insert_one(base)
    C["events"].append(eid)
    return eid


def mk_update(venue_id, text, likes=0, replies=0, deleted_replies=0, deleted=False, created_at=None):
    u = str(uuid.uuid4())
    reps = [{"id": str(uuid.uuid4()), "user_id": f"u{i}", "name": "n", "text": "r", "created_at": datetime.now(timezone.utc)} for i in range(replies)]
    reps += [{"id": str(uuid.uuid4()), "user_id": "ud", "name": "n", "text": "r", "deleted": True, "created_at": datetime.now(timezone.utc)}
             for _ in range(deleted_replies)]
    DB.venue_updates.insert_one({"id": u, "venue_id": venue_id, "text": text, "image_url": None, "by": "test", "deleted": deleted,
                                 "likes": [f"l{i}" for i in range(likes)], "replies": reps,
                                 "created_at": created_at or datetime.now(timezone.utc)})
    C["updates"].append(u)
    return u


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.venue_updates.delete_many({"id": {"$in": C["updates"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.regular_rewards.delete_many({"_test_id": {"$in": C["rewards"]}})


# ---- flyer styles ----
@pytest.mark.parametrize("style,page", [("poster", "letter"), ("minimal", "letter"), ("story", "1080px 1920px")])
def test_flyer_style(style, page):
    eid = mk_event()
    r = requests.get(f"{API}/flyer/{eid}?style={style}", timeout=T)
    assert r.status_code == 200
    h = r.text
    assert f"<body class='{style}'>" in h
    assert f"@page {{ size: {page}; margin: 0; }}" in h
    assert re.search(r"<div class='cover'>\s*<img[^>]+src='https://images\.unsplash\.com/photo-1\?crop=entropy&amp;w=1400'", h)
    assert "Promoter code" not in h, "no code → no code line"
    assert f"/api/invite/{eid}" in h or "base64" in h


def test_flyer_unknown_style_falls_back_to_poster():
    eid = mk_event()
    h = requests.get(f"{API}/flyer/{eid}?style=<script>x", timeout=T).text
    assert "<body class='poster'>" in h and "size: letter" in h
    assert "class='<script>" not in h


def test_flyer_style_with_code_sanitized():
    eid = mk_event(image_url="")
    h = requests.get(f"{API}/flyer/{eid}?style=story&code=marco1<b>", timeout=T).text
    assert "<body class='story'>" in h
    assert "Promoter code <b>MARCO1B</b>" in h
    assert "<div class='cover'></div>" in h, "no image → empty cover"


def test_flyer_404():
    assert requests.get(f"{API}/flyer/nope-{uuid.uuid4()}?style=minimal", timeout=T).status_code == 404


# ---- updates insights ----
def test_insights_auth():
    assert requests.get(f"{API}/host/updates/insights", timeout=T).status_code in (401, 403)
    assert requests.get(f"{API}/host/updates/insights", headers=hdr("guest"), timeout=T).status_code == 403
    assert requests.get(f"{API}/host/updates/insights", headers=hdr("promoter"), timeout=T).status_code == 403


def test_insights_scoped_sorted_and_totals():
    owner = uid("venue@nocturne.app")
    mine = [v["id"] for v in DB.venues.find({"owner_id": owner}, {"id": 1})]
    other = DB.venues.find_one({"owner_id": {"$ne": owner}}, {"id": 1})
    assert len(mine) >= 2 and other
    base = requests.get(f"{API}/host/updates/insights", headers=hdr("venue"), timeout=T).json()
    now = datetime.now(timezone.utc)
    a = mk_update(mine[0], "TEST_A likes5", likes=5)                       # score 5
    b = mk_update(mine[1], "TEST_B replies3", replies=3, deleted_replies=4)  # score 6 (deleted replies excluded)
    c = mk_update(mine[0], "TEST_C 1+1", likes=1, replies=1)               # score 3
    mk_update(mine[0], "TEST_D", likes=0)
    mk_update(mine[0], "TEST_E", likes=2)
    mk_update(mine[0], "TEST_F", likes=1)
    x_del = mk_update(mine[0], "TEST_deleted", likes=99, deleted=True)
    x_old = mk_update(mine[0], "TEST_lastmonth", likes=99, created_at=now.replace(day=1) - timedelta(days=3))
    x_other = mk_update(other["id"], "TEST_other owner", likes=99)
    r = requests.get(f"{API}/host/updates/insights", headers=hdr("venue"), timeout=T)
    assert r.status_code == 200
    d = r.json()
    assert d["month"] == now.strftime("%B %Y")
    assert d["posts"] - base["posts"] == 6
    assert d["likes"] - base["likes"] == 9
    assert d["replies"] - base["replies"] == 4
    ids = [t["id"] for t in d["top"]]
    assert len(ids) <= 5
    for bad in (x_del, x_old, x_other):
        assert bad not in ids
    if base["posts"] == 0:
        assert ids[:3] == [b, a, c], ids
        assert d["top"][0]["score"] == 6 and d["top"][0]["reply_count"] == 3 and d["top"][0]["likes"] == 0
        assert len(ids) == 5
    for k in ("id", "venue_id", "venue_name", "text", "created_at", "likes", "reply_count", "score"):
        assert k in d["top"][0]
    scores = [t["score"] for t in d["top"]]
    assert scores == sorted(scores, reverse=True)
    # admin sees other owners' venues too
    ad = requests.get(f"{API}/host/updates/insights", headers=hdr("admin"), timeout=T).json()
    assert x_other in [t["id"] for t in ad["top"]]


# ---- wallet (feeds the ticket screen perks) ----
def test_wallet_birthday_and_regular_for_ticket():
    g = uid("guest@nocturne.app")
    owner = uid("venue@nocturne.app")
    v = DB.venues.find_one({"owner_id": owner}, {"_id": 0, "id": 1, "name": 1})
    if DB.regular_rewards.find_one({"user_id": g, "venue_id": v["id"], "used": False}):
        pytest.skip("guest already has a real unused reward at this venue")
    eid = mk_event(venue_id=v["id"], venue_name=v["name"], date=datetime.now(timezone.utc) + timedelta(days=5))
    tid = str(uuid.uuid4())
    DB.tickets.insert_one({"id": tid, "event_id": eid, "event_title": "TEST_Style Night", "event_date": datetime.now(timezone.utc) + timedelta(days=5),
                           "venue_name": v["name"], "user_id": g, "promoter_id": None, "quantity": 1, "total_paid": 20.0,
                           "platform_fee": 0.0, "promoter_earning": 0.0, "checked_in": False, "status": "paid",
                           "created_at": datetime.now(timezone.utc),
                           "birthday_perk": {"perk": "bottle", "note": None, "by": owner, "at": datetime.now(timezone.utc)}})
    C["tickets"].append(tid)
    rid = str(uuid.uuid4())
    DB.regular_rewards.insert_one({"_test_id": rid, "venue_id": v["id"], "user_id": g, "used": False, "perk": "drink", "event_id": eid,
                                   "by": owner, "created_at": datetime.now(timezone.utc)})
    C["rewards"].append(rid)
    w = requests.get(f"{API}/me/wallet", headers=hdr("guest"), timeout=T).json()
    bday = [x for x in w if x["kind"] == "birthday" and x["ticket_id"] == tid]
    reg = [x for x in w if x["kind"] == "regular" and x["venue_id"] == v["id"]]
    assert bday and bday[0]["perk"] == "bottle" and bday[0]["title"].startswith("Birthday bottle")
    assert reg and reg[0]["venue_name"] == v["name"] and reg[0]["ticket_id"] is None
    mine = requests.get(f"{API}/tickets/mine", headers=hdr("guest"), timeout=T).json()
    assert any(t["id"] == tid and t["venue_name"] == v["name"] for t in mine)
