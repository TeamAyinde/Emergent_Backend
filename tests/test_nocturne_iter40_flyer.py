"""Iteration 40: printable promoter flyer (GET /api/flyer/{eid}) — content, venue-time formatting, QR target, sanitizing."""
import base64
import io
import os
import re
import uuid
from datetime import datetime, timedelta

import pytest
import requests
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")
BASE_URL = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")).rstrip("/")
API = f"{BASE_URL}/api"
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
T = 90
C = {"events": []}


def decode_qr(html):
    """Pull the QR data URI out of the flyer and decode it (zxing-cpp)."""
    from PIL import Image
    import zxingcpp
    m = re.search(r"<div class='qr'><img alt='Scan for tickets' src='data:image/png;base64,([A-Za-z0-9+/=]+)'", html)
    assert m, "QR data URI not found"
    res = zxingcpp.read_barcodes(Image.open(io.BytesIO(base64.b64decode(m.group(1)))))
    assert res, "QR could not be decoded"
    return res[0].text


def mk_event(**kw):
    eid = str(uuid.uuid4())
    base = {"id": eid, "title": "TEST_Flyer Night", "venue_id": "x", "venue_name": "TEST_Venue", "city": "Los Angeles",
            "date": datetime(2027, 3, 6, 3, 0), "price": 35, "image_url": "https://images.unsplash.com/photo-1?crop=entropy&w=1400",
            "description": "d", "tags": ["House", "Techno"], "tickets_sold": 0, "created_at": datetime.utcnow()}
    base.update(kw)
    DB.events.insert_one(base)
    C["events"].append(eid)
    return eid


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    DB.events.delete_many({"id": {"$in": C["events"]}})
    DB.promoter_links.delete_many({"event_id": {"$in": C["events"]}})


# ---- flyer content with doors/ends in venue time (PST) ----
def test_flyer_full_content():
    eid = mk_event(doors_at=datetime(2027, 3, 6, 2, 0), ends_at=datetime(2027, 3, 6, 10, 0))
    r = requests.get(f"{API}/flyer/{eid}?code=MARCO1", timeout=T)
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    h = r.text
    assert "@page { size: letter" in h
    assert "NOCTURNE PRESENTS" in h and "<h1>TEST_Flyer Night</h1>" in h
    assert "TEST_Venue · Los Angeles" in h
    assert "Friday, March 5" in h, "weekday date in venue tz"
    assert "Doors 6:00 PM · Starts 7:00 PM · Ends 2:00 AM" in h
    assert "House · Techno" in h and "From $35" in h
    assert "Promoter code <b>MARCO1</b>" in h
    assert "Print / Save as PDF" in h and re.search(r"@media print \{[^}]*\}?\s*\.print \{ display: none", h)
    assert decode_qr(h) == f"{BASE_URL}/api/invite/{eid}?code=MARCO1"


# ---- spec: cover image is an <img> in .cover ----
def test_cover_is_img_tag():
    eid = mk_event()
    h = requests.get(f"{API}/flyer/{eid}?code=MARCO1", timeout=T).text
    assert re.search(r"<div class='cover'[^>]*>\s*<img[^>]+src=", h), "cover rendered as CSS background, no <img> inside .cover"


# ---- cover url must not be HTML-entity-mangled inside CSS ----
def test_cover_url_not_entity_mangled():
    eid = mk_event()
    h = requests.get(f"{API}/flyer/{eid}", timeout=T).text
    assert "crop=entropy&amp;w=1400')" not in h, "HTML escape inside <style> url() leaves literal &amp; in image URL"


# ---- DST (PDT) + no doors/ends -> only Starts ----
def test_flyer_summer_no_doors():
    eid = mk_event(date=datetime(2027, 7, 10, 4, 0), price=0, tags=[])
    h = requests.get(f"{API}/flyer/{eid}", timeout=T).text
    assert "Friday, July 9" in h
    assert "<div class='times'>Starts 9:00 PM</div>" in h
    assert "Free" in h and "From $" not in h
    assert "class='tags'" not in h
    assert "Promoter code" not in h
    assert decode_qr(h) == f"{BASE_URL}/api/invite/{eid}"


def test_flyer_unknown_event_404():
    r = requests.get(f"{API}/flyer/{uuid.uuid4()}?code=MARCO1", timeout=T)
    assert r.status_code == 404


# ---- sanitizing ----
def test_code_sanitized_and_qr():
    eid = mk_event()
    h = requests.get(f"{API}/flyer/{eid}", params={"code": "<script>m-a'r\"co1</script>abcdefghij"}, timeout=T).text
    assert "<script>m" not in h and "r\"co1" not in h  # (ignore the CDN-injected challenge <script>)
    clean = "SCRIPTMARCO1SCRI"
    assert f"Promoter code <b>{clean}</b>" in h
    assert decode_qr(h) == f"{BASE_URL}/api/invite/{eid}?code={clean}"


def test_code_only_symbols_means_no_code():
    eid = mk_event()
    h = requests.get(f"{API}/flyer/{eid}", params={"code": "<>'\"-"}, timeout=T).text
    assert "Promoter code" not in h and decode_qr(h) == f"{BASE_URL}/api/invite/{eid}"


def test_title_venue_tags_escaped():
    eid = mk_event(title="TEST_<script>alert(1)</script>", venue_name="<b>V</b>", tags=["<img src=x onerror=alert(1)>"],
                   image_url="x'); } body { display:none } .a { b: url('")
    h = requests.get(f"{API}/flyer/{eid}?code=MARCO1", timeout=T).text
    assert "<script>alert" not in h and "<b>V</b>" not in h and "<img src=x" not in h
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in h
    assert "body { display:none }" not in h.split("</style>")[0].split(".cover {")[1].split("}")[0] or "&#x27;" in h


def test_flyer_does_not_count_open():
    eid = mk_event()
    requests.get(f"{API}/flyer/{eid}?code=MARCO1", timeout=T)
    assert DB.promoter_links.find_one({"event_id": eid}) is None
