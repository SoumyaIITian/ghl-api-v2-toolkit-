#!/usr/bin/env python3
"""
================================================================================
 n8n  →  GoHighLevel API v2  Contact Bridge
================================================================================
 A small Flask service that:
   1. Receives a webhook POST from n8n with a stripped-down payload:
          { "Name": "Jane Doe", "Email": "jane@acme.com", "Intent Score": 87 }
   2. Maps it onto the GHL v2 **Upsert Contact** endpoint (upsert, not create, so
      a repeat lead updates instead of erroring as a duplicate).
   3. Authenticates with an OAuth 2.0 access token, transparently refreshing it
      when GHL returns 401 (tokens live ~24h and refresh tokens rotate).
   4. Survives GHL rate limits: on HTTP 429 it backs off using GHL's own
      X-RateLimit-* headers (or Retry-After), retries with capped exponential
      backoff, and logs every step. 5xx and network blips are retried too.

 Run (dev):
     pip install -r requirements.txt
     cp .env.example .env   # fill it in, then `export $(grep -v '^#' .env | xargs)`
     python bridge.py
 Run (production):
     gunicorn -w 2 -b 0.0.0.0:8080 bridge:app

 GHL gotchas handled here:
   - token endpoint + API calls need the `Version: 2021-07-28` header
   - custom fields use the shape {"id": "<fieldId>", "field_value": "<value>"}
   - rate limit is 100 req / 10s burst AND 200k/day, *per location per app*
================================================================================
"""

import os
import json
import time
import random
import logging
import threading

import requests
from flask import Flask, request, jsonify

# --------------------------------------------------------------------------
# CONFIG (all from environment — never hard-code secrets)
# --------------------------------------------------------------------------
API_BASE = "https://services.leadconnectorhq.com"
API_VERSION = "2021-07-28"

LOCATION_ID = os.environ.get("GHL_LOCATION_ID", "")          # target sub-account
PORT = int(os.environ.get("PORT", "8080"))

# Shared secret so only your n8n can call this bridge (sent as X-Webhook-Secret).
WEBHOOK_SECRET = os.environ.get("BRIDGE_WEBHOOK_SECRET", "")

# Where the "Intent Score" lands in GHL. Provide the custom field id (preferred)
# OR its unique key. If neither is set, intent score is logged but not sent.
INTENT_FIELD_ID = os.environ.get("GHL_INTENT_SCORE_FIELD_ID", "")
INTENT_FIELD_KEY = os.environ.get("GHL_INTENT_SCORE_FIELD_KEY", "")

# OAuth credentials. ACCESS_TOKEN alone works until it expires; add REFRESH_TOKEN
# + CLIENT_ID/SECRET to auto-refresh and keep the bridge running indefinitely.
CLIENT_ID = os.environ.get("GHL_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("GHL_CLIENT_SECRET", "")
INITIAL_ACCESS_TOKEN = os.environ.get("GHL_ACCESS_TOKEN", "")
INITIAL_REFRESH_TOKEN = os.environ.get("GHL_REFRESH_TOKEN", "")
USER_TYPE = os.environ.get("GHL_USER_TYPE", "Location")  # "Location" or "Company"

# Token persistence: refresh tokens ROTATE, so we save the latest to disk to
# survive restarts (otherwise a restart could leave you with a dead token).
TOKEN_FILE = os.environ.get("GHL_TOKEN_FILE",
                            os.path.join(os.path.dirname(__file__), "ghl3-token.json"))

MAX_RETRIES = int(os.environ.get("GHL_MAX_RETRIES", "5"))
REQUEST_TIMEOUT = 30

# --------------------------------------------------------------------------
# LOGGING
# --------------------------------------------------------------------------
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
)
log = logging.getLogger("ghl-bridge")


# --------------------------------------------------------------------------
# TOKEN MANAGER  (thread-safe; refreshes on demand and on 401)
# --------------------------------------------------------------------------
class TokenManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._access = INITIAL_ACCESS_TOKEN
        self._refresh = INITIAL_REFRESH_TOKEN
        self._expires_at = 0.0  # epoch seconds; 0 = unknown
        self._load()

    def _load(self):
        try:
            with open(TOKEN_FILE) as fh:
                data = json.load(fh)
            self._access = data.get("access_token") or self._access
            self._refresh = data.get("refresh_token") or self._refresh
            self._expires_at = float(data.get("expires_at") or 0.0)
            log.info("Loaded persisted tokens from %s", TOKEN_FILE)
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read token file %s: %s", TOKEN_FILE, exc)

    def _save(self):
        try:
            with open(TOKEN_FILE, "w") as fh:
                json.dump({"access_token": self._access,
                           "refresh_token": self._refresh,
                           "expires_at": self._expires_at}, fh)
            os.chmod(TOKEN_FILE, 0o600)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not persist token file: %s", exc)

    def _can_refresh(self):
        return bool(self._refresh and CLIENT_ID and CLIENT_SECRET)

    def _do_refresh(self):
        if not self._can_refresh():
            if self._access:
                return  # static token only; nothing to refresh with
            raise RuntimeError("No access token and no refresh credentials configured.")
        log.info("Refreshing GHL access token…")
        resp = requests.post(
            f"{API_BASE}/oauth/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": self._refresh,
                "user_type": USER_TYPE,
            },
            headers={"Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        self._access = data["access_token"]
        self._refresh = data.get("refresh_token", self._refresh)  # rotation
        self._expires_at = time.time() + int(data.get("expires_in", 86399))
        self._save()
        log.info("Token refreshed (expires in ~%ss).", data.get("expires_in"))

    def get(self, force_refresh=False):
        with self._lock:
            need = force_refresh or not self._access or (
                self._expires_at and time.time() >= self._expires_at - 300
            )
            if need:
                self._do_refresh()
            return self._access


tokens = TokenManager()


# --------------------------------------------------------------------------
# RETRY / BACKOFF HELPERS
# --------------------------------------------------------------------------
def _backoff_seconds(attempt):
    """Capped exponential backoff with jitter: ~1, 2, 4, 8 … (max 30) + jitter."""
    return min(2 ** (attempt - 1), 30) + random.uniform(0, 0.5)


def _rate_limit_wait(resp, attempt):
    """
    How long to wait after a 429. Prefer an explicit Retry-After header; otherwise
    use exponential backoff. (GHL's X-RateLimit-Interval-Milliseconds is the limit
    *window size*, not a retry delay — we log the headers but don't wait the whole
    window, since the sliding window frees up capacity continuously.)
    """
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return float(retry_after)
        except ValueError:
            pass
    return _backoff_seconds(attempt)


# --------------------------------------------------------------------------
# GHL API CALL  (upsert contact, with full retry handling)
# --------------------------------------------------------------------------
def upsert_contact(contact_payload):
    """
    POST /contacts/upsert with retries. Returns the parsed JSON on success.
    Raises requests.exceptions.HTTPError on a non-retryable / exhausted failure.
    """
    url = f"{API_BASE}/contacts/upsert"
    refreshed = False

    for attempt in range(1, MAX_RETRIES + 1):
        headers = {
            "Authorization": f"Bearer {tokens.get()}",
            "Version": API_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        # --- the request itself (network errors are retryable) ---
        try:
            resp = requests.post(url, json=contact_payload, headers=headers,
                                 timeout=REQUEST_TIMEOUT)
        except requests.exceptions.RequestException as exc:
            log.warning("Network error talking to GHL (attempt %d/%d): %s",
                        attempt, MAX_RETRIES, exc)
            if attempt == MAX_RETRIES:
                raise
            time.sleep(_backoff_seconds(attempt))
            continue

        # --- RATE LIMITED (429) ---
        if resp.status_code == 429:
            wait = _rate_limit_wait(resp, attempt)
            log.warning(
                "GHL rate limit (429). remaining=%s daily_remaining=%s — backing "
                "off %.1fs (attempt %d/%d)",
                resp.headers.get("X-RateLimit-Remaining"),
                resp.headers.get("X-RateLimit-Daily-Remaining"),
                wait, attempt, MAX_RETRIES,
            )
            if attempt == MAX_RETRIES:
                resp.raise_for_status()  # give up -> surfaces as HTTPError 429
            time.sleep(wait)
            continue

        # --- TOKEN EXPIRED (401): refresh once, then retry ---
        if resp.status_code == 401 and not refreshed:
            log.info("GHL returned 401 — refreshing access token and retrying.")
            tokens.get(force_refresh=True)
            refreshed = True
            continue

        # --- TRANSIENT SERVER ERROR (5xx): retry ---
        if resp.status_code >= 500:
            log.warning("GHL server error %d (attempt %d/%d): %s",
                        resp.status_code, attempt, MAX_RETRIES, resp.text[:300])
            if attempt == MAX_RETRIES:
                resp.raise_for_status()
            time.sleep(_backoff_seconds(attempt))
            continue

        # --- SUCCESS or non-retryable client error (400/422/etc.) ---
        resp.raise_for_status()  # raises on remaining 4xx with GHL's error body
        return resp.json()

    # Unreachable, but keeps linters happy.
    raise RuntimeError("upsert_contact: retry loop exited unexpectedly")


# --------------------------------------------------------------------------
# PAYLOAD MAPPING
# --------------------------------------------------------------------------
def map_to_contact(data):
    """
    Map the stripped n8n payload -> a GHL contact body.
    Accepts both "Name"/"Email"/"Intent Score" and lower/camel variants.
    """
    name = str(data.get("Name") or data.get("name") or "").strip()
    email = str(data.get("Email") or data.get("email") or "").strip().lower()
    intent = (data.get("Intent Score")
              if "Intent Score" in data else
              data.get("intentScore", data.get("intent_score")))

    if not email:
        raise ValueError("Missing required field 'Email'.")

    # Split a single Name into first/last (GHL stores them separately).
    first_name, last_name = "", ""
    if name:
        parts = name.split()
        first_name = parts[0]
        last_name = " ".join(parts[1:])

    contact = {
        "locationId": LOCATION_ID,
        "name": name,
        "firstName": first_name,
        "lastName": last_name,
        "email": email,
        "source": "n8n bridge",
    }
    contact = {k: v for k, v in contact.items() if v}  # drop empties

    # Attach the Intent Score as a custom field if we know where it goes.
    if intent is not None and intent != "":
        if INTENT_FIELD_ID:
            contact["customFields"] = [{"id": INTENT_FIELD_ID, "field_value": str(intent)}]
        elif INTENT_FIELD_KEY:
            contact["customFields"] = [{"key": INTENT_FIELD_KEY, "field_value": str(intent)}]
        else:
            log.warning("Intent Score=%s received but no GHL_INTENT_SCORE_FIELD_ID/"
                        "_KEY configured — not sending it.", intent)
    return contact


# --------------------------------------------------------------------------
# FLASK APP
# --------------------------------------------------------------------------
app = Flask(__name__)


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/webhook", methods=["POST"])
def webhook():
    # 1) authenticate the caller (your n8n)
    if WEBHOOK_SECRET and request.headers.get("X-Webhook-Secret") != WEBHOOK_SECRET:
        log.warning("Rejected webhook from %s: bad/missing X-Webhook-Secret",
                    request.remote_addr)
        return jsonify({"error": "unauthorized"}), 401

    # 2) parse + validate
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "invalid or missing JSON body"}), 400
    try:
        contact = map_to_contact(data)
    except ValueError as exc:
        log.info("Validation failed: %s", exc)
        return jsonify({"error": str(exc)}), 422

    # 3) push to GHL
    try:
        result = upsert_contact(contact)
    except requests.exceptions.HTTPError as exc:
        resp = exc.response
        status = resp.status_code if resp is not None else 502
        detail = (resp.text[:500] if resp is not None else str(exc))
        log.error("GHL upsert failed [%s]: %s", status, detail)
        # Echo 429 back so n8n can choose to re-queue; everything else -> 502.
        return (jsonify({"error": "ghl_api_error", "status": status, "detail": detail}),
                429 if status == 429 else 502)
    except Exception as exc:  # noqa: BLE001
        log.exception("Unexpected error during upsert")
        return jsonify({"error": "internal_error", "detail": str(exc)}), 500

    contact_obj = result.get("contact", {}) if isinstance(result, dict) else {}
    log.info("Upserted contact id=%s new=%s email=%s",
             contact_obj.get("id"), result.get("new"), contact.get("email"))
    return jsonify({
        "ok": True,
        "contactId": contact_obj.get("id"),
        "new": result.get("new"),
    }), 200


# --------------------------------------------------------------------------
# STARTUP
# --------------------------------------------------------------------------
def _check_config():
    problems = []
    if not LOCATION_ID:
        problems.append("GHL_LOCATION_ID is required.")
    if not (INITIAL_ACCESS_TOKEN or (INITIAL_REFRESH_TOKEN and CLIENT_ID and CLIENT_SECRET)
            or os.path.exists(TOKEN_FILE)):
        problems.append("Provide GHL_ACCESS_TOKEN, or a refresh setup "
                        "(GHL_REFRESH_TOKEN + GHL_CLIENT_ID + GHL_CLIENT_SECRET).")
    if problems:
        for p in problems:
            log.error("CONFIG: %s", p)
        raise SystemExit(1)


if __name__ == "__main__":
    _check_config()
    log.info("GHL bridge listening on :%d  (POST /webhook, GET /health)", PORT)
    # Flask's built-in server is for development. In production run with gunicorn:
    #   gunicorn -w 2 -b 0.0.0.0:%d bridge:app
    app.run(host="0.0.0.0", port=PORT)
