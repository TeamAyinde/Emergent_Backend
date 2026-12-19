"""Iteration 55: Google session route, saves endpoints, email login regression."""
import os
import uuid
import pytest
import requests

def _load_env():
    try:
        with open("/app/frontend/.env", "r") as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"'))
    except Exception:
        pass


_load_env()
BASE = os.environ["EXPO_PUBLIC_BACKEND_URL"].rstrip("/")
TIMEOUT = 30


@pytest.fixture(scope="module")
def guest_token():
    r = requests.post(
        f"{BASE}/api/auth/login",
        json={"email": "guest@nocturne.app", "password": "GuestPass123!"},
        timeout=TIMEOUT,
    )
    assert r.status_code == 200, f"guest login failed: {r.status_code} {r.text}"
    data = r.json()
    assert "access_token" in data and "user" in data
    return data["access_token"]


@pytest.fixture(scope="module")
def venue_token():
    r = requests.post(
        f"{BASE}/api/auth/login",
        json={"email": "venue@nocturne.app", "password": "VenuePass123!"},
        timeout=TIMEOUT,
    )
    assert r.status_code == 200
    return r.json()["access_token"]


# -- Email login regression --
class TestLoginRegression:
    def test_email_login_guest(self, guest_token):
        assert isinstance(guest_token, str) and len(guest_token) > 10

    def test_email_login_venue(self, venue_token):
        assert isinstance(venue_token, str) and len(venue_token) > 10

    def test_email_login_bad_password(self):
        r = requests.post(
            f"{BASE}/api/auth/login",
            json={"email": "guest@nocturne.app", "password": "wrong-password"},
            timeout=TIMEOUT,
        )
        assert r.status_code == 401


# -- Google session exchange --
class TestGoogleSession:
    def test_fake_session_id_returns_401(self):
        r = requests.post(
            f"{BASE}/api/auth/session",
            json={"session_id": f"made-up-{uuid.uuid4()}"},
            timeout=30,
        )
        assert r.status_code == 401, f"expected 401 for fake session_id, got {r.status_code} {r.text[:200]}"

    def test_missing_session_id_returns_422(self):
        r = requests.post(f"{BASE}/api/auth/session", json={}, timeout=TIMEOUT)
        assert r.status_code == 422

    def test_empty_session_id_returns_422(self):
        r = requests.post(f"{BASE}/api/auth/session", json={"session_id": ""}, timeout=TIMEOUT)
        assert r.status_code == 422


# -- Saved events --
class TestSavedEvents:
    def test_saved_requires_auth(self):
        r = requests.get(f"{BASE}/api/me/saved", timeout=TIMEOUT)
        assert r.status_code == 401

    def test_save_requires_auth(self):
        r = requests.put(
            f"{BASE}/api/events/some-id/save",
            json={"saved": True},
            timeout=TIMEOUT,
        )
        assert r.status_code == 401

    def test_saved_list_shape(self, guest_token):
        r = requests.get(
            f"{BASE}/api/me/saved",
            headers={"Authorization": f"Bearer {guest_token}"},
            timeout=TIMEOUT,
        )
        assert r.status_code == 200
        data = r.json()
        assert "event_ids" in data and isinstance(data["event_ids"], list)

    def test_save_unknown_event_returns_404(self, guest_token):
        r = requests.put(
            f"{BASE}/api/events/does-not-exist-xyz/save",
            headers={"Authorization": f"Bearer {guest_token}"},
            json={"saved": True},
            timeout=TIMEOUT,
        )
        assert r.status_code == 404

    def test_toggle_and_idempotent(self, guest_token):
        # pick an existing event
        ev = requests.get(f"{BASE}/api/events", timeout=TIMEOUT).json()
        assert len(ev) > 0, "no events seeded"
        eid = ev[0]["id"]
        h = {"Authorization": f"Bearer {guest_token}"}

        # unsave first (clean slate)
        r = requests.put(f"{BASE}/api/events/{eid}/save", headers=h, json={"saved": False}, timeout=TIMEOUT)
        assert r.status_code == 200

        # save
        r = requests.put(f"{BASE}/api/events/{eid}/save", headers=h, json={"saved": True}, timeout=TIMEOUT)
        assert r.status_code == 200 and r.json() == {"saved": True}

        # save again (idempotent)
        r = requests.put(f"{BASE}/api/events/{eid}/save", headers=h, json={"saved": True}, timeout=TIMEOUT)
        assert r.status_code == 200 and r.json() == {"saved": True}

        # GET shows it
        r = requests.get(f"{BASE}/api/me/saved", headers=h, timeout=TIMEOUT)
        assert r.status_code == 200
        assert eid in r.json()["event_ids"]

        # unsave
        r = requests.put(f"{BASE}/api/events/{eid}/save", headers=h, json={"saved": False}, timeout=TIMEOUT)
        assert r.status_code == 200 and r.json() == {"saved": False}

        # unsave again (idempotent)
        r = requests.put(f"{BASE}/api/events/{eid}/save", headers=h, json={"saved": False}, timeout=TIMEOUT)
        assert r.status_code == 200

        # GET no longer shows it
        r = requests.get(f"{BASE}/api/me/saved", headers=h, timeout=TIMEOUT)
        assert eid not in r.json()["event_ids"]
