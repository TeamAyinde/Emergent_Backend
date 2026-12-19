"""Iter41 UI seed/cleanup. Usage: python ui_seed_iter41.py seed|clean  (ids saved in /tmp/iter41_ids.json)"""
import json
import sys
import uuid
import os
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/backend/.env")
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
F = "/tmp/iter41_ids.json"
now = datetime.now(timezone.utc)

if sys.argv[1] == "seed":
    g = DB.users.find_one({"email": "guest@nocturne.app"})["id"]
    owner = DB.users.find_one({"email": "venue@nocturne.app"})["id"]
    vs = list(DB.venues.find({"owner_id": owner}, {"_id": 0, "id": 1, "name": 1}))
    ids = {"events": [], "updates": [], "tickets": [], "rewards": [], "links": []}
    ev = {}
    for i, v in enumerate(vs[:2]):
        eid = str(uuid.uuid4())
        DB.events.insert_one({"id": eid, "title": f"TEST_UI Night {i}", "venue_id": v["id"], "venue_name": v["name"], "city": "Los Angeles",
                              "date": now + timedelta(days=6), "price": 25, "capacity": 200, "created_by": owner,
                              "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819?crop=entropy&w=1400",
                              "description": "d", "tags": ["House"], "tickets_sold": 0, "created_at": now})
        ids["events"].append(eid)
        ev[i] = (eid, v)
    # tickets: 0 → birthday perk + regular reward at venue 0; 1 → nothing
    for i in (0, 1):
        eid, v = ev[i]
        tid = str(uuid.uuid4())
        doc = {"id": tid, "event_id": eid, "event_title": f"TEST_UI Night {i}", "event_date": now + timedelta(days=6), "venue_name": v["name"],
               "user_id": g, "promoter_id": None, "quantity": 1, "total_paid": 25.0, "platform_fee": 0.0, "promoter_earning": 0.0,
               "checked_in": False, "status": "paid", "created_at": now}
        if i == 0:
            doc["birthday_perk"] = {"perk": "bottle", "note": None, "by": owner, "at": now}
        DB.tickets.insert_one(doc)
        ids["tickets"].append(tid)
    rid = str(uuid.uuid4())
    DB.regular_rewards.insert_one({"_test_id": rid, "venue_id": ev[0][1]["id"], "user_id": g, "used": False, "perk": "drink",
                                   "event_id": ev[0][0], "by": owner, "created_at": now})
    ids["rewards"].append(rid)
    for j, (lk, rp) in enumerate([(4, 0), (1, 3), (2, 0)]):
        u = str(uuid.uuid4())
        DB.venue_updates.insert_one({"id": u, "venue_id": ev[j % 2][1]["id"], "text": f"TEST_update {j} likes{lk} replies{rp}", "image_url": None,
                                     "by": owner, "deleted": False, "likes": [f"l{k}" for k in range(lk)],
                                     "replies": [{"id": str(uuid.uuid4()), "user_id": f"r{k}", "name": "n", "text": "hi", "created_at": now} for k in range(rp)],
                                     "created_at": now})
        ids["updates"].append(u)
    lid = str(uuid.uuid4())
    DB.promoter_links.insert_one({"_test_id": lid, "code": "MARCO1", "event_id": ev[0][0], "opens": 3, "last_open": now})
    ids["links"].append(lid)
    json.dump(ids, open(F, "w"))
    print(json.dumps(ids))
else:
    ids = json.load(open(F))
    print(DB.events.delete_many({"id": {"$in": ids["events"]}}).deleted_count,
          DB.tickets.delete_many({"id": {"$in": ids["tickets"]}}).deleted_count,
          DB.regular_rewards.delete_many({"_test_id": {"$in": ids["rewards"]}}).deleted_count,
          DB.venue_updates.delete_many({"id": {"$in": ids["updates"]}}).deleted_count,
          DB.promoter_links.delete_many({"_test_id": {"$in": ids["links"]}}).deleted_count,
          DB.promoter_links.delete_many({"code": "MARCO1", "event_id": {"$in": ids["events"]}}).deleted_count)
