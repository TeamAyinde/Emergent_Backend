"""UI test data for iteration 35. `python i35_ui_setup.py up` creates TEST_ data, `down` deletes it by id."""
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
API = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/") + "/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
F = "/tmp/i35_ui.json"
NOW = datetime.now(timezone.utc)
u = lambda: str(uuid.uuid4())  # noqa: E731
MONTH = "2026-10"


def ev(vid, vname, date, **kw):
    e = {"id": u(), "title": f"TEST_ I35UI {uuid.uuid4().hex[:4]}", "venue_id": vid, "venue_name": vname, "city": "Miami", "price": 20.0,
         "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ weekly party", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True, "tables": [],
         "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW, **kw}
    DB.events.insert_one(dict(e))
    return e


def reg(role, name):
    email = f"test_i35ui_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": "TestPass123!", "role": role, "full_name": name,
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=60)
    r.raise_for_status()
    return r.json()["user"]["id"], email


def up():
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    vs = list(DB.venues.find({"owner_id": vu["id"]}))
    club = next(v for v in vs if v["name"] == "Club Noire")
    prov = next(v for v in vs if "Sentinel" in v["name"])
    d = {"club": club["id"], "prov": prov["id"], "events": [], "fb": [], "sec": [], "tickets": [], "bookings": [], "users": [], "rsvps": []}
    since = NOW - timedelta(days=120)
    for v in DB.venues.find({"category": {"$ne": "Private Security"}}, {"_id": 0, "id": 1}):
        if not DB.feedback.find_one({"venue_id": v["id"], "rating": {"$gte": 4}, "created_at": {"$gte": since}, "comment": {"$ne": None}}):
            d["empty_venue"] = v["id"]
            break
    for tid, stars, cm, ago in (("a", 5, "TEST_ Best night of my life, DJ was unreal", timedelta(days=2)),
                                ("b", 4, "TEST_ Pretty good vibes overall", timedelta(hours=1)),
                                ("c", 5, "Great!", timedelta(minutes=5)),
                                ("d", 5, "TEST_ Old but gold legendary night", timedelta(days=200))):
        k = f"TEST_i35fb_{tid}_{uuid.uuid4().hex[:6]}"
        DB.feedback.insert_one({"_id": k, "ticket_id": k, "event_id": "TEST_none", "user_id": "TEST_none", "venue_id": club["id"],
                                "event_title": "TEST_ Night", "user_name": "Tessa Test", "rating": stars, "comment": cm, "created_at": NOW - ago})
        d["fb"].append(k)
    sid = u()
    DB.security_reviews.insert_one({"id": sid, "request_id": "TEST_none", "provider_id": prov["id"], "user_id": "TEST_none", "name": "Rex",
                                    "stars": 5, "comment": "TEST_ Discreet and professional team", "created_at": NOW - timedelta(days=3)})
    d["sec"].append(sid)
    start = (NOW + timedelta(days=2)).replace(hour=22, minute=0, second=0, microsecond=0)
    rep = ev(club["id"], club["name"], start)
    tonight = ev(club["id"], club["name"], NOW + timedelta(hours=3))
    past = ev(club["id"], club["name"], NOW - timedelta(days=14))
    past2 = ev(club["id"], club["name"], NOW - timedelta(days=21))
    d["events"] += [rep["id"], tonight["id"], past["id"], past2["id"]]
    d["repeat_event"], d["tonight"] = rep["id"], tonight["id"]
    gid, _ = reg("guest", "TEST_ Spendy UI")
    d["users"].append(gid)
    t = {"id": u(), "event_id": tonight["id"], "user_id": gid, "quantity": 1, "checked_in": False, "total_paid": 50.0, "created_at": NOW}
    DB.tickets.insert_one(dict(t))
    d["tickets"].append(t["id"])
    d["spend_ticket"] = t["id"]
    for pe in (past, past2):
        b = {"id": u(), "event_id": pe["id"], "user_id": gid, "table_id": "T1", "section": "Main Floor", "total": 200.0,
             "status": "confirmed", "party_size": 2, "created_at": NOW}
        DB.table_bookings.insert_one(dict(b))
        d["bookings"].append(b["id"])
    pid, pemail = reg("promoter", "TEST_ Badge Promo")
    d["users"].append(pid)
    d["promoter"], d["promoter_email"] = pid, pemail
    DB.users.update_one({"id": pid}, {"$set": {"bio": "TEST_ I run the best guest lists in Miami"}})
    t2 = {"id": u(), "event_id": "TEST_none", "user_id": u(), "quantity": 500, "promoter_id": pid, "promoter_earning": 1.0,
          "created_at": datetime(2026, 10, 12, 12, tzinfo=timezone.utc)}
    DB.tickets.insert_one(dict(t2))
    d["tickets"].append(t2["id"])
    DB.promoter_badges.delete_many({"_id": MONTH})
    r = DB.rsvps.insert_one({"event_id": rep["id"], "user_id": pid, "status": "going", "name": "TEST_ Badge Promo", "updated_at": NOW})
    d["rsvps"].append(str(r.inserted_id))
    json.dump(d, open(F, "w"))
    print(json.dumps(d))


def down():
    from bson import ObjectId
    d = json.load(open(F))
    series = d["events"]
    DB.events.delete_many({"series_id": {"$in": series}, "title": {"$regex": "^TEST_ I35UI"}})
    DB.events.delete_many({"id": {"$in": d["events"]}})
    DB.feedback.delete_many({"_id": {"$in": d["fb"]}})
    DB.security_reviews.delete_many({"id": {"$in": d["sec"]}})
    DB.tickets.delete_many({"id": {"$in": d["tickets"]}})
    DB.table_bookings.delete_many({"id": {"$in": d["bookings"]}})
    DB.rsvps.delete_many({"_id": {"$in": [ObjectId(x) for x in d["rsvps"]]}})
    DB.rsvps.delete_many({"event_id": {"$in": d["events"]}})
    DB.notifications.delete_many({"user_id": {"$in": d["users"]}})
    DB.users.delete_many({"id": {"$in": d["users"]}})
    DB.promoter_badges.delete_many({"_id": MONTH})
    print("cleaned")


if __name__ == "__main__":
    up() if sys.argv[1] == "up" else down()
