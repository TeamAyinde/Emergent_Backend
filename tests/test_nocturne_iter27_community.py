"""Iteration 27: sections, profiles, venue business info, ladies' free list + promoter commissions/tally, RSVP/invites, security quotes."""
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import run

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
PW = "TestPass123!"
C = {"users": [], "events": [], "tickets": [], "tables": [], "sec": [], "ledger_refs": []}
SECTION_TAGS = ["Afterhours", "Afterparties", "Bars & Lounges", "Ladies Free Guest List", "Special Events"]


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register(ladies=False):
    email = f"test_i27_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={
        "email": email, "password": PW, "role": "guest", "full_name": "TEST_ I27 User",
        "membership_tier": "member", "marketing_opt_in": False, "ladies": ladies})
    assert r.status_code == 201, r.text
    u = r.json()
    C["users"].append(u["user"]["id"])
    return u


@pytest.fixture(scope="module")
def S():
    s = {"guest": login("guest@nocturne.app", "GuestPass123!"), "promoter": login("promoter@nocturne.app", "PromoterPass123!"),
         "venue": login("venue@nocturne.app", "VenuePass123!"), "admin": login("admin@nocturne.app", "AdminPass123!")}
    pid = s["promoter"]["user"]["id"]
    s["promoter_wallet0"] = DB.users.find_one({"id": pid})["wallet_balance"] if "wallet_balance" in DB.users.find_one({"id": pid}) else 0
    yield s
    # cleanup by id
    DB.users.update_one({"id": pid}, {"$set": {"wallet_balance": s["promoter_wallet0"]}})
    refs = C["tickets"] + C["tables"]
    DB.promoter_ledger.delete_many({"ref": {"$in": refs}})
    DB.venue_payables.delete_many({"record_id": {"$in": refs}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.table_bookings.delete_many({"id": {"$in": C["tables"]}})
    DB.rsvps.delete_many({"user_id": {"$in": C["users"]}})
    DB.invites.delete_many({"by": {"$in": C["users"]}})
    DB.security_requests.delete_many({"id": {"$in": C["sec"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.points_ledger.delete_many({"user_id": {"$in": C["users"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def owned_venue(S, security=False):
    q = {"owner_id": S["venue"]["user"]["id"], "id": {"$not": {"$regex": "^TEST_"}}}
    q["category"] = "Private Security" if security else {"$ne": "Private Security"}
    v = DB.venues.find_one(q, {"_id": 0})
    assert v, "no venue owned by venue@nocturne.app"
    return v


def make_event(S, tags, tables=None, price=40.0):
    v = owned_venue(S)
    base = DB.events.find_one({"title": "Ladies Night: Free Before Midnight"}, {"_id": 0})
    eid = f"TEST_{uuid.uuid4().hex[:10]}"
    doc = {**base, "id": eid, "title": f"TEST_ I27 {eid}", "venue_id": v["id"], "venue_name": v["name"], "tags": tags,
           "price": price, "tickets_sold": 0, "capacity": 100, "date": datetime.now(timezone.utc) + timedelta(days=3),
           "tables": tables or [], "has_tables": bool(tables), "approval_required": False}
    doc.pop("checkins", None)
    DB.events.insert_one(doc)
    C["events"].append(eid)
    return eid, v


# ---------- Sections & seed ----------
class TestSections:
    def test_sections_list(self):
        r = requests.get(f"{API}/sections")
        assert r.status_code == 200
        assert r.json() == SECTION_TAGS + ["Private Security"]

    def test_section_events_seeded(self):
        r = requests.get(f"{API}/events")
        assert r.status_code == 200
        tags = {t for e in r.json() for t in (e.get("tags") or [])}
        missing = [t for t in SECTION_TAGS if t not in tags]
        assert not missing, f"sections without events in /api/events: {missing}"

    def test_security_venue_seeded(self, S):
        v = DB.venues.find_one({"category": "Private Security"}, {"_id": 0})
        assert v and v["name"] == "Sentinel Executive Protection"
        assert v["owner_id"] == S["venue"]["user"]["id"]
        r = requests.get(f"{API}/venues/{v['id']}")
        assert r.status_code == 200 and r.json()["category"] == "Private Security"


# ---------- Profiles ----------
class TestProfiles:
    def test_register_ladies_and_me(self):
        u = register(ladies=True)
        me = requests.get(f"{API}/auth/me", headers=h(u)).json()
        assert me["ladies"] is True
        assert "bio" in me and "photo_url" in me

    def test_update_profile_and_public(self, S):
        u = register()
        body = {"bio": "TEST_ bio", "photo_url": "https://example.com/a.jpg", "gallery": ["https://example.com/1.jpg"] * 3,
                "instagram": "test_ig", "phone": "+15550001", "city": "Miami", "ladies": True}
        r = requests.put(f"{API}/me/profile", json=body, headers=h(u))
        assert r.status_code == 200, r.text
        assert r.json()["bio"] == "TEST_ bio" and r.json()["ladies"] is True and len(r.json()["gallery"]) == 3
        g = requests.get(f"{API}/me/profile", headers=h(u)).json()
        assert g["photo_url"] == "https://example.com/a.jpg" and g["city"] == "Miami"
        me = requests.get(f"{API}/auth/me", headers=h(u)).json()
        assert me["bio"] == "TEST_ bio" and me["photo_url"] == "https://example.com/a.jpg" and me["ladies"] is True
        p = requests.get(f"{API}/users/{u['user']['id']}/profile", headers=h(S["guest"]))
        assert p.status_code == 200 and p.json()["instagram"] == "test_ig"
        assert "phone" not in p.json() and "email" not in p.json()
        assert requests.get(f"{API}/users/{u['user']['id']}/profile").status_code == 401
        assert requests.get(f"{API}/users/nope/profile", headers=h(S["guest"])).status_code == 404

    def test_profile_validation(self):
        u = register()
        assert requests.put(f"{API}/me/profile", json={"photo_url": "notaurl"}, headers=h(u)).status_code == 422
        assert requests.put(f"{API}/me/profile", json={"gallery": ["https://e.com/x.jpg"] * 7}, headers=h(u)).status_code == 422
        assert requests.put(f"{API}/me/profile", json={"bio": "x" * 501}, headers=h(u)).status_code == 422


# ---------- Venue business info ----------
class TestVenueInfo:
    def test_update_and_get(self, S):
        v = owned_venue(S)
        keys = ["description", "category", "image_url", "gallery", "address", "website", "phone", "email", "contact_phones",
                "promotions", "happy_hours", "ladies_fee"]
        orig = {k: v.get(k) for k in keys}
        try:
            body = {"address": "1 TEST St", "website": "https://test.example.com", "phone": "+1 555 0100",
                    "email": "test@venue.example.com", "contact_phones": ["+1 1", "+1 2"], "promotions": "TEST_ promo",
                    "happy_hours": "5-7pm", "ladies_fee": 15, "gallery": ["https://example.com/g.jpg"], "category": "Lounge"}
            r = requests.put(f"{API}/host/venues/{v['id']}/info", json=body, headers=h(S["venue"]))
            assert r.status_code == 200, r.text
            g = requests.get(f"{API}/venues/{v['id']}").json()
            for k in ("address", "phone", "email", "promotions", "happy_hours", "contact_phones", "category"):
                assert g.get(k) == body[k], k
            assert g["website"].startswith("https://test.example.com") and g["ladies_fee"] == 15
            assert requests.put(f"{API}/host/venues/{v['id']}/info", json={"address": "x"}, headers=h(S["admin"])).status_code == 200
        finally:
            DB.venues.update_one({"id": v["id"]}, {"$set": {k: val for k, val in orig.items() if val is not None},
                                                    "$unset": {k: "" for k, val in orig.items() if val is None}})

    def test_forbidden_and_validation(self, S):
        v = owned_venue(S)
        url = f"{API}/host/venues/{v['id']}/info"
        assert requests.put(url, json={"address": "x"}, headers=h(S["guest"])).status_code == 403
        assert requests.put(url, json={"address": "x"}, headers=h(S["promoter"])).status_code == 403
        assert requests.put(url, json={"category": "Casino"}, headers=h(S["venue"])).status_code == 400
        assert requests.put(url, json={"ladies_fee": 5}, headers=h(S["venue"])).status_code == 422
        assert requests.put(url, json={"contact_phones": ["1"] * 5}, headers=h(S["venue"])).status_code == 422
        assert requests.put(url, json={"email": "bad"}, headers=h(S["venue"])).status_code == 422
        other = DB.venues.find_one({"owner_id": {"$ne": S["venue"]["user"]["id"]}}, {"_id": 0, "id": 1})
        if other:
            r = requests.put(f"{API}/host/venues/{other['id']}/info", json={"address": "x"}, headers=h(S["venue"]))
            assert r.status_code == 403


# ---------- Ladies pricing, check-in pay, table commission, tally ----------
class TestLadiesAndCommission:
    def test_ladies_free_flow(self, S):
        eid, v = make_event(S, ["Ladies Free Guest List"])
        pid = S["promoter"]["user"]["id"]
        DB.venues.update_one({"id": v["id"]}, {"$set": {"ladies_fee": 15.0}})
        try:
            tally0 = requests.get(f"{API}/promoter/tally", headers=h(S["promoter"])).json()
            lady, guy = register(ladies=True), register()
            # plus-one pays
            r = requests.post(f"{API}/tickets/purchase", json={"event_id": eid, "quantity": 2, "promoter_code": "MARCO1"}, headers=h(lady))
            assert r.status_code == 402, r.text
            # non-lady pays normally
            r = requests.post(f"{API}/events/{eid}/join", json={"quantity": 1}, headers=h(guy))
            assert r.status_code == 200 and r.json()["result"] == "payment_required"
            r = requests.post(f"{API}/events/{eid}/join", json={"quantity": 1, "promoter_code": "MARCO1"}, headers=h(lady))
            assert r.status_code == 200, r.text
            t = r.json()["ticket"]
            C["tickets"].append(t["id"])
            assert t["total_paid"] == 0 and t["promoter_id"] == pid
            assert DB.tickets.find_one({"id": t["id"]})["ladies_free"] is True
            w0 = DB.users.find_one({"id": pid}).get("wallet_balance", 0)
            r = requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(S["venue"]))
            assert r.status_code == 200, r.text
            time.sleep(2)
            assert round(DB.users.find_one({"id": pid}).get("wallet_balance", 0) - w0, 2) == 15.0
            led = list(DB.promoter_ledger.find({"ref": t["id"]}))
            assert len(led) == 1 and led[0]["kind"] == "ladies" and led[0]["amount"] == 15.0
            pay = list(DB.venue_payables.find({"record_id": t["id"], "source": "promoter_ladies"}))
            assert len(pay) == 1 and pay[0]["amount"] == -15.0 and pay[0]["venue_id"] == v["id"]
            # idempotent: second check-in rejected, re-running hook doesn't pay twice
            assert requests.post(f"{API}/tickets/{t['id']}/checkin", headers=h(S["venue"])).status_code == 400
            sys.path.insert(0, "/app/backend")
            import server  # noqa: F401
            from routes import community
            run(community.on_checkin(DB.tickets.find_one({"id": t["id"]}, {"_id": 0}), DB.users.find_one({"email": "venue@nocturne.app"}, {"_id": 0})))
            assert DB.promoter_ledger.count_documents({"ref": t["id"]}) == 1
            assert round(DB.users.find_one({"id": pid}).get("wallet_balance", 0) - w0, 2) == 15.0
            tally = requests.get(f"{API}/promoter/tally", headers=h(S["promoter"])).json()
            assert tally["ladies_checked_in"] == tally0["ladies_checked_in"] + 1
            assert round(tally["ladies_earnings"] - tally0["ladies_earnings"], 2) == 15.0
            assert tally["tickets_sold"] == tally0["tickets_sold"] + 1
        finally:
            DB.venues.update_one({"id": v["id"]}, {"$unset": {"ladies_fee": ""}}) if v.get("ladies_fee") is None else \
                DB.venues.update_one({"id": v["id"]}, {"$set": {"ladies_fee": v["ladies_fee"]}})

    def test_non_lady_ticket_no_ladies_free(self, S):
        eid, _ = make_event(S, ["Ladies Free Guest List"], price=0.0)
        guy = register()
        r = requests.post(f"{API}/events/{eid}/join", json={"quantity": 1, "promoter_code": "MARCO1"}, headers=h(guy))
        assert r.status_code == 200 and r.json()["result"] == "ticket"
        tid = r.json()["ticket"]["id"]
        C["tickets"].append(tid)
        assert DB.tickets.find_one({"id": tid})["ladies_free"] is False
        assert requests.post(f"{API}/tickets/{tid}/checkin", headers=h(S["venue"])).status_code == 200
        time.sleep(1.5)
        assert DB.promoter_ledger.count_documents({"ref": tid}) == 0

    def test_table_commission(self, S):
        tables = [{"id": "T1", "section": "VIP", "capacity": 6, "min_spend": 500.0, "min_level": "bronze"}]
        eid, v = make_event(S, ["Ladies Free Guest List"], tables=tables)
        pid = S["promoter"]["user"]["id"]
        lady = register(ladies=True)
        r = requests.post(f"{API}/events/{eid}/join", json={"quantity": 1, "promoter_code": "MARCO1"}, headers=h(lady))
        assert r.status_code == 200, r.text
        C["tickets"].append(r.json()["ticket"]["id"])
        sys.path.insert(0, "/app/backend")
        import server  # noqa: F401
        from routes import features, push

        orig = push.send_push

        async def fake_send(*a, **k):
            return None
        push.send_push = fake_send
        w0 = DB.users.find_one({"id": pid}).get("wallet_balance", 0)
        user = DB.users.find_one({"id": lady["user"]["id"]}, {"_id": 0})

        async def go():
            import asyncio
            b = await features.save_table(eid, "T1", 2, user)
            await asyncio.sleep(1.5)
            return b
        try:
            b = run(go())
        finally:
            push.send_push = orig
        C["tables"].append(b.id)
        led = list(DB.promoter_ledger.find({"ref": b.id}))
        assert len(led) == 1 and led[0]["kind"] == "table" and led[0]["amount"] == 50.0
        assert DB.venue_payables.find_one({"record_id": b.id, "source": "promoter_table"})["amount"] == -50.0
        assert round(DB.users.find_one({"id": pid}).get("wallet_balance", 0) - w0, 2) == 50.0

    def test_promoter_cannot_self_checkin_own_ladies_ticket(self, S):
        """Fraud guard: the promoter who referred a free lady should not be able to check her in and pay themselves the venue's fee."""
        eid, _ = make_event(S, ["Ladies Free Guest List"])
        lady = register(ladies=True)
        r = requests.post(f"{API}/events/{eid}/join", json={"quantity": 1, "promoter_code": "MARCO1"}, headers=h(lady))
        tid = r.json()["ticket"]["id"]
        C["tickets"].append(tid)
        r = requests.post(f"{API}/tickets/{tid}/checkin", headers=h(S["promoter"]))
        time.sleep(1.5)
        paid = DB.promoter_ledger.count_documents({"ref": tid})
        assert paid == 0, f"promoter self check-in paid out: status {r.status_code}, ledger rows={paid}"  # scan may succeed, but never pays

    def test_tally_access(self, S):
        r = requests.get(f"{API}/promoter/tally", headers=h(S["promoter"]))
        assert r.status_code == 200
        d = r.json()
        for k in ("ladies_checked_in", "ladies_earnings", "tickets_sold", "ticket_earnings", "tables_booked", "table_earnings", "total"):
            assert k in d
        assert round(d["ladies_earnings"] + d["ticket_earnings"] + d["table_earnings"], 2) == d["total"]
        assert requests.get(f"{API}/promoter/tally", headers=h(S["admin"])).status_code == 200
        assert requests.get(f"{API}/promoter/tally", headers=h(S["guest"])).status_code == 403


# ---------- RSVP & invites ----------
class TestRsvpInvites:
    def test_rsvp_flow(self, S):
        eid, _ = make_event(S, ["Special Events"])
        a, b = register(), register()
        r = requests.post(f"{API}/events/{eid}/rsvp", json={"status": "going"}, headers=h(a))
        assert r.status_code == 200 and r.json()["mine"] == "going" and r.json()["counts"]["going"] == 1
        requests.post(f"{API}/events/{eid}/rsvp", json={"status": "maybe"}, headers=h(b))
        r = requests.post(f"{API}/events/{eid}/rsvp", json={"status": "no"}, headers=h(a))
        assert r.json()["counts"] == {"going": 0, "maybe": 1, "no": 1}
        assert DB.rsvps.count_documents({"event_id": eid, "user_id": a["user"]["id"]}) == 1
        g = requests.get(f"{API}/events/{eid}/rsvps", headers=h(b)).json()
        assert g["mine"] == "maybe" and g["going"] == []
        assert requests.post(f"{API}/events/{eid}/rsvp", json={"status": "yes"}, headers=h(a)).status_code == 422
        assert requests.post(f"{API}/events/nope/rsvp", json={"status": "going"}, headers=h(a)).status_code == 404
        assert requests.get(f"{API}/events/{eid}/rsvps").status_code == 401

    def test_invite_page(self, S):
        eid, _ = make_event(S, ["Special Events"])
        r = requests.get(f"{API}/invite/{eid}")
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        assert "og:title" in r.text and "og:image" in r.text and f"TEST_ I27 {eid}" in r.text
        assert requests.get(f"{API}/invite/nope").status_code == 404

    def test_email_invites(self, S):
        eid, _ = make_event(S, ["Special Events"])
        u = register()
        url = f"{API}/events/{eid}/invite"
        assert requests.post(url, json={"emails": []}, headers=h(u)).status_code == 422
        assert requests.post(url, json={"emails": [f"x{i}@e.com" for i in range(51)]}, headers=h(u)).status_code == 422
        assert requests.post(url, json={"emails": ["bad"]}, headers=h(u)).status_code == 422
        # in-process send with patched emailer
        sys.path.insert(0, "/app/backend")
        import server  # noqa: F401
        from routes import community
        from services import emailer
        mails = []

        async def fake_mail(*, to, subject, html):
            mails.append({"to": to, "subject": subject, "html": html})
            return "fake"
        orig = emailer.send_email
        emailer.send_email = fake_mail
        user = DB.users.find_one({"id": u["user"]["id"]}, {"_id": 0})

        async def go():
            import asyncio
            res = await community.email_invites(eid, community.InviteIn(emails=["a_i27@example.com", "A_I27@example.com", "b_i27@example.com"], note="<b>hi</b>"), user)
            await asyncio.sleep(0.5)
            return res
        try:
            res = run(go())
        finally:
            emailer.send_email = orig
        assert {m["to"] for m in mails} == {"a_i27@example.com", "b_i27@example.com"}
        assert "&lt;b&gt;hi&lt;/b&gt;" in mails[0]["html"]
        print("sent reported:", res, "rows:", DB.invites.count_documents({"by": u["user"]["id"]}))
        # cap: 100/day
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        n = DB.invites.count_documents({"by": u["user"]["id"], "day": day})
        DB.invites.insert_many([{"event_id": eid, "by": u["user"]["id"], "email": f"f{i}@e.com", "day": day} for i in range(99 - n)])
        r = requests.post(url, json={"emails": ["c_i27@example.com", "d_i27@example.com"]}, headers=h(u))
        assert r.status_code == 429, r.text


# ---------- Private security ----------
class TestSecurity:
    def test_security_flow(self, S):
        prov = owned_venue(S, security=True)
        other = owned_venue(S)
        u, stranger = register(), register()
        body = {"provider_id": prov["id"], "date": (datetime.now(timezone.utc) + timedelta(days=5)).isoformat(),
                "location": "TEST_ 1 Main St", "guards": 2, "armed": True, "hours": 6, "notes": "TEST_"}
        assert requests.post(f"{API}/security/requests", json={**body, "provider_id": other["id"]}, headers=h(u)).status_code == 404
        assert requests.post(f"{API}/security/requests", json={**body, "guards": 0}, headers=h(u)).status_code == 422
        r = requests.post(f"{API}/security/requests", json=body, headers=h(u))
        assert r.status_code == 201, r.text
        rid = r.json()["id"]
        C["sec"].append(rid)
        assert r.json()["status"] == "requested" and "_id" not in r.json()
        assert any(x["id"] == rid for x in requests.get(f"{API}/security/requests", headers=h(u)).json())
        assert any(x["id"] == rid for x in requests.get(f"{API}/security/requests", headers=h(S["venue"])).json())
        assert not any(x["id"] == rid for x in requests.get(f"{API}/security/requests", headers=h(stranger)).json())
        # accept before quote fails
        assert requests.put(f"{API}/security/requests/{rid}/accept", headers=h(u)).status_code == 404
        # quote: only provider owner/admin
        assert requests.put(f"{API}/security/requests/{rid}/quote", json={"price": 900}, headers=h(stranger)).status_code == 403
        assert requests.put(f"{API}/security/requests/{rid}/quote", json={"price": 0}, headers=h(S["venue"])).status_code == 422
        q = requests.put(f"{API}/security/requests/{rid}/quote", json={"price": 900, "message": "ok"}, headers=h(S["venue"]))
        assert q.status_code == 200 and q.json()["status"] == "quoted" and q.json()["quote"]["price"] == 900
        assert requests.put(f"{API}/security/requests/{rid}/accept", headers=h(stranger)).status_code == 404
        a = requests.put(f"{API}/security/requests/{rid}/accept", headers=h(u))
        assert a.status_code == 200 and a.json()["status"] == "accepted"
        assert DB.security_requests.find_one({"id": rid})["status"] == "accepted"
