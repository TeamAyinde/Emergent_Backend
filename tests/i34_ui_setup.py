"""UI test data for iteration 34. `python i34_ui_setup.py up` creates TEST_ data, `down` deletes it by id."""
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/backend/.env")
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
F = "/tmp/i34_ui.json"
NOW = datetime.now(timezone.utc)
u = lambda: str(uuid.uuid4())  # noqa: E731


def ev(vid, vname, date, **kw):
    e = {"id": u(), "title": f"TEST_ I34UI {uuid.uuid4().hex[:4]}", "venue_id": vid, "venue_name": vname, "city": "Miami", "price": 20.0,
         "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819", "description": "TEST_ weekly party", "tags": ["house"],
         "min_level": "bronze", "capacity": 100, "approval_required": False, "plus_one_limit": 1, "guest_list_visible": True, "tables": [],
         "has_tables": False, "date": date, "tickets_sold": 0, "created_at": NOW, **kw}
    DB.events.insert_one(dict(e))
    return e


def up():
    vu = DB.users.find_one({"email": "venue@nocturne.app"})
    vs = list(DB.venues.find({"owner_id": vu["id"]}))
    club = next(v for v in vs if v["name"] == "Club Noire")
    prov = next(v for v in vs if "Sentinel" in v["name"])
    out = {"venue_id": club["id"], "provider_id": prov["id"], "users": [], "events": [], "tickets": []}
    g1, g2 = u(), u()
    for gid, name in ((g1, "TEST_ Regularzq"), (g2, "TEST_ Newbiezq")):
        DB.users.insert_one({"id": gid, "email": f"test_i34ui_{gid[:6]}@nocturne.app", "full_name": name, "role": "guest",
                             "membership_tier": "member", "created_at": NOW})
        out["users"].append(gid)
    tid = f"TEST_{u()}"
    DB.feedback.insert_one({"ticket_id": tid, "venue_id": club["id"], "user_id": g1, "rating": 5, "comment": "TEST_ amazing DJ",
                            "user_name": "Regular Zq", "event_title": "TEST_ Night", "created_at": NOW})
    out["feedback"] = tid
    rq, rid = u(), u()
    DB.security_requests.insert_one({"id": rq, "provider_id": prov["id"], "user_id": g1, "status": "paid",
                                     "review": {"stars": 4, "comment": "TEST_ professional", "created_at": NOW}, "created_at": NOW})
    DB.security_reviews.insert_one({"id": rid, "request_id": rq, "provider_id": prov["id"], "user_id": g1, "name": "Regular",
                                    "stars": 4, "comment": "TEST_ professional", "created_at": NOW})
    out.update(sec_req=rq, sec_review=rid)
    past = (NOW - timedelta(days=15)).replace(hour=22, minute=0, second=0, microsecond=0)
    dup = ev(club["id"], club["name"], past, doors_at=past - timedelta(hours=1), ends_at=past + timedelta(hours=5))
    door = ev(club["id"], club["name"], NOW + timedelta(minutes=30))
    old = ev(club["id"], club["name"], NOW - timedelta(days=12))
    out["events"] += [dup["id"], door["id"], old["id"]]
    out.update(dup_event=dup["id"], door_event=door["id"])
    for eid, gid, chk, at in ((door["id"], g1, False, None), (door["id"], g2, False, None), (old["id"], g1, True, NOW - timedelta(days=12))):
        t = {"id": u(), "event_id": eid, "user_id": gid, "quantity": 1, "status": "confirmed", "checked_in": chk, "checked_in_at": at,
             "created_at": NOW, "total": 0.0}
        DB.tickets.insert_one(t)
        out["tickets"].append(t["id"])
    out["t_regular"], out["t_newbie"] = out["tickets"][0], out["tickets"][1]
    json.dump(out, open(F, "w"))
    print(json.dumps(out))


def down():
    d = json.load(open(F))
    copies = [e["id"] for e in DB.events.find({"copied_from": {"$in": d["events"]}}, {"id": 1})]
    print("copies", copies, "extra", d.get("extra_events", []))
    DB.events.delete_many({"id": {"$in": d["events"] + copies + d.get("extra_events", [])}})
    DB.tickets.delete_many({"id": {"$in": d["tickets"]}})
    DB.feedback.delete_one({"ticket_id": d["feedback"]})
    DB.security_reviews.delete_one({"id": d["sec_review"]})
    DB.security_requests.delete_one({"id": d["sec_req"]})
    DB.notifications.delete_many({"user_id": {"$in": d["users"]}})
    DB.users.delete_many({"id": {"$in": d["users"]}})
    print("cleaned")


{"up": up, "down": down}[sys.argv[1]]()
