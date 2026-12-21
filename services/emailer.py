"""Transactional email via Resend (https://resend.com). Needs RESEND_API_KEY and EMAIL_FROM."""
import ipaddress
import logging
import os
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
logger = logging.getLogger(__name__)

RESEND_URL = "https://api.resend.com/emails"
EMAIL_KEY = os.environ.get("RESEND_API_KEY", "")
EMAIL_FROM = os.environ.get("EMAIL_FROM", "")  # e.g. no-reply@yourdomain.com (domain verified in Resend)
EMAIL_FROM_NAME = os.environ.get("EMAIL_FROM_NAME", "Nocturne")
EMAIL_REPLY_TO = os.environ.get("EMAIL_REPLY_TO")

_SHORTENERS = ("bit.ly", "tinyurl.com", "t.co", "is.gd", "cutt.ly", "goo.gl", "rebrand.ly")
_CRED_ASK = ("reply with your password", "reply with the code", "send your password", "cvv",
             "send us your password", "enter your password below", "confirm your card number",
             "your full card number", "seed phrase", "recovery phrase", "verify your card",
             "social security number", "confirm your bank details")
_HOSTISH = re.compile(r"\b(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})", re.I)


def _host_ok(host: str) -> bool:
    if not host or "xn--" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    return not any(host == s or host.endswith("." + s) for s in _SHORTENERS)


def _same_site(shown: str, real: str) -> bool:
    return shown == real or real.endswith("." + shown) or shown.endswith("." + real)


class _EmailScan(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.urls, self.anchors = set(), [], []
        self._href, self._text = None, []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag.lower())
        self.urls += [v for k, v in attrs if k.lower() in ("href", "src") and v]
        if tag.lower() == "a":
            self._href = dict((k.lower(), v) for k, v in attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.anchors.append((self._href, "".join(self._text)))
            self._href, self._text = None, []


def _assert_safe_email(subject: str, html: str) -> None:
    scan = _EmailScan()
    scan.feed(html)
    if scan.tags & {"form", "input", "textarea", "select"}:
        raise ValueError("No forms or input fields in email (G2)")
    body = f"{subject}\n{html}".lower()
    for p in _CRED_ASK:
        if p in body:
            raise ValueError(f"Email asks the recipient for credentials: {p!r} (G2)")
    for url in scan.urls:
        low = url.strip().lower()
        if low.startswith(("mailto:", "tel:", "cid:", "#")):
            continue
        if not low.startswith("https://"):
            raise ValueError(f"Email links/assets must be absolute https: {url!r} (G3)")
        host = urlparse(low).hostname or ""
        if not _host_ok(host) or urlparse(low).username is not None:
            raise ValueError(f"Shortened, numeric-host or credential-bearing URL: {url!r} (G3)")
    for href, text in scan.anchors:
        real = urlparse(href.strip().lower()).hostname or ""
        if not real:
            continue
        for m in _HOSTISH.finditer(text):
            if not _same_site(m.group(1).lower(), real):
                raise ValueError(f"Anchor text {m.group(1)!r} ≠ real link host {real!r} (G3)")


def _is_test_address(addr: str) -> bool:
    """Seed/demo accounts (@nocturne.app) and automated test users never get real mail."""
    a = addr.strip().lower()
    return a.endswith("@nocturne.app") or a.startswith("test_") or a.endswith(".test") or a.endswith("@example.com")


async def send_email(*, to: str, subject: str, html: str, headers: dict | None = None) -> str:
    """Sends one email; raises RuntimeError with a short reason on failure."""
    _assert_safe_email(subject, html)
    if _is_test_address(to):
        logger.info("Skipping email to test address %s", to)
        return "skipped-test-address"
    if not EMAIL_KEY or not EMAIL_FROM:
        logger.warning("Email not configured (RESEND_API_KEY / EMAIL_FROM) — skipping email to %s", to)
        err = RuntimeError("Email is temporarily unavailable")
        err.provider_reason = "RESEND_API_KEY or EMAIL_FROM is not set on the server"
        raise err
    payload = {"from": f"{EMAIL_FROM_NAME} <{EMAIL_FROM}>", "to": [to], "subject": subject, "html": html}
    if EMAIL_REPLY_TO:
        payload["reply_to"] = EMAIL_REPLY_TO
    if headers:
        payload["headers"] = headers
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(RESEND_URL, headers={"Authorization": f"Bearer {EMAIL_KEY}"}, json=payload)
        resp.raise_for_status()
        return resp.json().get("id", "")
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (429,):
            logger.warning("Email rate-limited: %s", e.response.text[:300])
            raise RuntimeError("Email is temporarily unavailable")
        logger.error("Email send failed: %s %s", e.response.status_code, e.response.text[:300])
        try:
            why = e.response.json().get("message") or ""
        except Exception:
            why = ""
        err = RuntimeError("Failed to send email")
        err.provider_reason = f"Resend {e.response.status_code}: {why}".strip()  # shown only to admins (email test)
        raise err
    except Exception as e:  # network etc.
        logger.error("Email send error: %s", e)
        raise RuntimeError("Failed to send email")
