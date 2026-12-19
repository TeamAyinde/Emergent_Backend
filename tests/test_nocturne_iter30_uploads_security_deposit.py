"""Iteration 30: photo uploads (object storage), private-security deposit checkout + fulfilment, promoter check-in guard."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

from conftest import simulate_paid

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
PW = "TestPass123!"
T = 90
C = {"users": [], "files": [], "sec": [], "sessions": [], "events": [], "tickets": [], "staff": []}
PNG = bytes.fromhex("89504E470D0A1A0A0000000D49484452000000010000000108060000001F15C4890000000D49444154789C6360000002000154A24F5D0000000049454E44AE426082")
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


def login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=T)
    assert r.status_code == 200, r.text
    return r.json()


def h(u):
    return {"Authorization": f"Bearer {u['access_token']}"}


def register():
    email = f"test_i30_{uuid.uuid4().hex[:8]}@nocturne.app"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": PW, "role": "guest", "full_name": "TEST_ I30",
                                                    "membership_tier": "member", "marketing_opt_in": False}, timeout=T)
    assert r.status_code == 201, r.text
    C["users"].append(r.json()["user"]["id"])
    return r.json()


@pytest.fixture(scope="module")
def S():
    s = {k: login(f"{k}@nocturne.app", pw) for k, pw in
         (("guest", "GuestPass123!"), ("promoter", "PromoterPass123!"), ("venue", "VenuePass123!"), ("admin", "AdminPass123!"))}
    yield s
    DB.files.delete_many({"id": {"$in": C["files"]}})
    DB.payment_transactions.delete_many({"session_id": {"$in": C["sessions"]}})
    DB.venue_payables.delete_many({"record_id": {"$in": C["sec"]}})
    DB.security_requests.delete_many({"id": {"$in": C["sec"]}})
    DB.door_staff.delete_many({"id": {"$in": C["staff"]}})
    DB.tickets.delete_many({"id": {"$in": C["tickets"]}})
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.users.delete_many({"id": {"$in": C["users"]}})


def upload(u, name, data, ct):
    return requests.post(f"{API}/upload", files={"file": (name, data, ct)}, headers=h(u) if u else {}, timeout=T)


# ---------- Uploads ----------
class TestUploads:
    def test_upload_png_and_public_read(self, S):
        r = upload(S["guest"], "TEST_pic.png", PNG, "image/png")
        assert r.status_code == 200, r.text
        d = r.json()
        C["files"].append(d["id"])
        assert set(d) == {"id", "path"}
        assert d["path"].startswith(f"/api/files/nocturne/uploads/{S['guest']['user']['id']}/") and d["path"].endswith(".png")
        rec = DB.files.find_one({"id": d["id"]}, {"_id": 0})
        assert rec["owner_id"] == S["guest"]["user"]["id"] and rec["content_type"] == "image/png"
        assert rec["is_deleted"] is False and rec["size"] == len(PNG) and not rec["storage_path"].startswith("/")
        g = requests.get(f"{BASE_URL}{d['path']}", timeout=T)
        assert g.status_code == 200 and g.headers["content-type"].startswith("image/png") and g.content == PNG

    def test_upload_requires_auth(self):
        assert upload(None, "a.png", PNG, "image/png").status_code == 401

    def test_non_image_rejected(self, S):
        r = upload(S["guest"], "doc.pdf", b"%PDF-1.4 test", "application/pdf")
        assert r.status_code == 400 and "photo" in r.json()["detail"].lower()

    def test_empty_rejected(self, S):
        assert upload(S["guest"], "a.png", b"", "image/png").status_code == 400

    def test_too_large_rejected(self, S):
        r = upload(S["guest"], "big.jpg", b"\0" * (8 * 1024 * 1024 + 1), "image/jpeg")
        assert r.status_code == 413, r.text

    def test_ext_fallback_from_content_type(self, S):
        r = upload(S["guest"], "photo", PNG, "image/webp")
        assert r.status_code == 200, r.text
        C["files"].append(r.json()["id"])
        assert r.json()["path"].endswith(".webp")

    def test_unknown_and_soft_deleted_404(self, S):
        assert requests.get(f"{API}/files/nocturne/uploads/nope/{uuid.uuid4()}.png", timeout=T).status_code == 404
        r = upload(S["guest"], "TEST_del.png", PNG, "image/png")
        C["files"].append(r.json()["id"])
        DB.files.update_one({"id": r.json()["id"]}, {"$set": {"is_deleted": True}})
        assert requests.get(f"{BASE_URL}{r.json()['path']}", timeout=T).status_code == 404

    def test_uploaded_url_saves_on_profile(self, S):
        u = register()
        r = upload(u, "me.jpg", PNG, "image/jpeg")
        C["files"].append(r.json()["id"])
        url = f"{BASE_URL}{r.json()['path']}"
        p = requests.put(f"{API}/me/profile", json={"photo_url": url, "gallery": [url]}, headers=h(u), timeout=T)
        assert p.status_code == 200 and p.json()["photo_url"] == url and p.json()["gallery"] == [url]


# ---------- Security deposit ----------
def _sec_request(S, u):
    prov = DB.venues.find_one({"category": "Private Security", "owner_id": S["venue"]["user"]["id"]}, {"_id": 0})
    assert prov, "no Private Security venue owned by venue@"
    body = {"provider_id": prov["id"], "date": (NOW() + timedelta(days=5)).isoformat(), "location": "TEST_ 1 Main St",
            "guards": 2, "armed": False, "hours": 4}
    r = requests.post(f"{API}/security/requests", json=body, headers=h(u), timeout=T)
    assert r.status_code == 201, r.text
    C["sec"].append(r.json()["id"])
    return r.json()["id"], prov


def _checkout(u, rid):
    return requests.post(f"{API}/payments/checkout", json={"kind": "security", "request_id": rid, "origin_url": BASE_URL},
                         headers=h(u), timeout=T)


class TestSecurityDeposit:
    def test_full_deposit_flow(self, S):
        u, stranger = register(), register()
        rid, prov = _sec_request(S, u)
        assert _checkout(u, rid).status_code == 400  # requested
        q = requests.put(f"{API}/security/requests/{rid}/quote", json={"price": 1000, "message": "TEST_ 2 guards"},
                         headers=h(S["venue"]), timeout=T)
        assert q.status_code == 200 and q.json()["quote"] == {"price": 1000.0, "message": "TEST_ 2 guards"}
        r = _checkout(u, rid)
        assert r.status_code == 400 and "accept" in r.json()["detail"].lower()  # quoted but not accepted
        assert requests.put(f"{API}/security/requests/{rid}/accept", headers=h(u), timeout=T).json()["status"] == "accepted"
        assert _checkout(stranger, rid).status_code == 404
        r = _checkout(u, rid)
        assert r.status_code == 200, r.text
        d = r.json()
        C["sessions"].append(d["session_id"])
        assert d["amount"] == 250.0 and "stripe.com" in (d.get("url") or "")
        simulate_paid(d["session_id"])
        sr = DB.security_requests.find_one({"id": rid}, {"_id": 0})
        assert sr["status"] == "deposit_paid" and sr["deposit"]["amount"] == 250.0 and sr["deposit"]["session_id"] == d["session_id"]
        pays = list(DB.venue_payables.find({"record_id": rid, "source": "security"}, {"_id": 0}))
        assert len(pays) == 1 and pays[0]["amount"] == 225.0 and pays[0]["venue_id"] == prov["id"]
        simulate_paid(d["session_id"])  # idempotent
        assert DB.venue_payables.count_documents({"record_id": rid, "source": "security"}) == 1
        r2 = _checkout(u, rid)
        assert r2.status_code == 400 and "already" in r2.json()["detail"].lower()
        listed = next(x for x in requests.get(f"{API}/security/requests", headers=h(u), timeout=T).json() if x["id"] == rid)
        assert listed["status"] == "deposit_paid"

    def test_admin_can_quote(self, S):
        u = register()
        rid, _ = _sec_request(S, u)
        q = requests.put(f"{API}/security/requests/{rid}/quote", json={"price": 2}, headers=h(S["admin"]), timeout=T)
        assert q.status_code == 200 and q.json()["status"] == "quoted"
        requests.put(f"{API}/security/requests/{rid}/accept", headers=h(u), timeout=T)
        r = _checkout(u, rid)
        assert r.status_code == 200, r.text
        C["sessions"].append(r.json()["session_id"])
        assert r.json()["amount"] == 0.5  # 25% of $2 clamps to the $0.50 minimum

    def test_requote_after_deposit_does_not_reset_status(self, S):
        """Provider re-quoting a request whose deposit is paid must not flip it back to 'quoted'."""
        u = register()
        rid, _ = _sec_request(S, u)
        requests.put(f"{API}/security/requests/{rid}/quote", json={"price": 400}, headers=h(S["venue"]), timeout=T)
        requests.put(f"{API}/security/requests/{rid}/accept", headers=h(u), timeout=T)
        d = _checkout(u, rid).json()
        C["sessions"].append(d["session_id"])
        simulate_paid(d["session_id"])
        assert DB.security_requests.find_one({"id": rid})["status"] == "deposit_paid"
        requests.put(f"{API}/security/requests/{rid}/quote", json={"price": 9000}, headers=h(S["venue"]), timeout=T)
        st = DB.security_requests.find_one({"id": rid})
        assert st["status"] == "deposit_paid", f"re-quote reset a paid request to {st['status']} (quote now {st['quote']})"


# ---------- Check-in guard ----------
def _event_and_ticket(S):
    v = DB.venues.find_one({"owner_id": S["venue"]["user"]["id"], "category": {"$ne": "Private Security"},
                            "id": {"$not": {"$regex": "^TEST_"}}}, {"_id": 0})
    ev = {"id": f"TEST_{uuid.uuid4().hex[:10]}", "title": "TEST_ I30", "venue_id": v["id"], "venue_name": v["name"], "city": "LA",
          "date": NOW() + timedelta(hours=5), "price": 0, "tags": [], "tickets_sold": 0, "created_at": NOW(), "min_level": "bronze",
          "approval_required": False, "capacity": 20, "plus_one_limit": 7, "tables": [], "created_by": S["venue"]["user"]["id"],
          "image_url": "", "summary_sent": True}
    DB.events.insert_one(dict(ev))
    C["events"].append(ev["id"])

    def ticket():
        t = {"id": str(uuid.uuid4()), "event_id": ev["id"], "event_title": ev["title"], "event_date": ev["date"], "venue_name": v["name"],
             "user_id": S["guest"]["user"]["id"], "promoter_id": None, "quantity": 1, "total_paid": 0.0, "credit_used": 0.0,
             "platform_fee": 0.0, "promoter_earning": 0.0, "venue_share": 0.0, "checked_in": False, "created_at": NOW()}
        DB.tickets.insert_one(dict(t))
        C["tickets"].append(t["id"])
        return t["id"]
    return ev, v, ticket


class TestCheckinGuard:
    def test_promoter_needs_shift(self, S):
        ev, v, ticket = _event_and_ticket(S)
        tid = ticket()
        r = requests.post(f"{API}/tickets/{tid}/checkin", headers=h(S["promoter"]), timeout=T)
        assert r.status_code == 403, r.text
        sid = f"TEST_{uuid.uuid4().hex[:8]}"
        C["staff"].append(sid)
        DB.door_staff.insert_one({"id": sid, "venue_id": v["id"], "user_id": S["promoter"]["user"]["id"], "active": True,
                                  "every_night": False, "shift_event_ids": ["some-other-event"], "created_at": NOW()})
        assert requests.post(f"{API}/tickets/{tid}/checkin", headers=h(S["promoter"]), timeout=T).status_code == 403
        DB.door_staff.update_one({"id": sid}, {"$set": {"shift_event_ids": [ev["id"]]}})
        r = requests.post(f"{API}/tickets/{tid}/checkin", headers=h(S["promoter"]), timeout=T)
        assert r.status_code == 200 and r.json()["checked_in"] is True
        DB.door_staff.update_one({"id": sid}, {"$set": {"active": False}})
        assert requests.post(f"{API}/tickets/{ticket()}/checkin", headers=h(S["promoter"]), timeout=T).status_code == 403

    def test_guest_owner_admin(self, S):
        _, _, ticket = _event_and_ticket(S)
        assert requests.post(f"{API}/tickets/{ticket()}/checkin", headers=h(S["guest"]), timeout=T).status_code == 403
        assert requests.post(f"{API}/tickets/{ticket()}/checkin", headers=h(S["venue"]), timeout=T).status_code == 200
        assert requests.post(f"{API}/tickets/{ticket()}/checkin", headers=h(S["admin"]), timeout=T).status_code == 200
