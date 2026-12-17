#!/usr/bin/env python3
"""
================================================================================
 GoHighLevel API v2 — Bulk client infrastructure provisioner
================================================================================
 Provisions a new client's sub-account in one run:
   1. Bulk-creates 5 custom fields (Lead Tier, Churn Risk, OPEX Savings, ...).
   2. Ensures an 'Infrastructure Leads' pipeline exists.

 Run:
   pip install requests
   export GHL_API_TOKEN="<sub-account access token OR Private Integration Token>"
   export GHL_LOCATION_ID="<the specific sub-account id>"
   python provision_client.py

 ----------------------------------------------------------------------------
 ⚠️  IMPORTANT API REALITY CHECK (pipelines):
 As of GHL API v2 there is NO public endpoint to CREATE a pipeline — only GET.
 (It's a long-standing, still-open feature request.) So `ensure_pipeline()`:
   - is idempotent: if 'Infrastructure Leads' already exists, it returns its id;
   - otherwise it makes a best-effort POST (works only if/when GHL ships it) and,
     on the expected failure, prints clear manual-setup guidance instead of
     crashing or silently doing nothing.
 Custom fields, by contrast, have a fully documented create endpoint and work.
 ----------------------------------------------------------------------------
"""

import os
import sys
import requests

# --------------------------------------------------------------------------
# CONFIG
# --------------------------------------------------------------------------
API_BASE = "https://services.leadconnectorhq.com"
API_VERSION = "2021-07-28"  # required header on every GHL API v2 call

ACCESS_TOKEN = os.environ.get("GHL_API_TOKEN", "")   # Sub-Account token or PIT
LOCATION_ID = os.environ.get("GHL_LOCATION_ID", "")  # the target sub-account

PIPELINE_NAME = "Infrastructure Leads"

# dataType enum: TEXT, LARGE_TEXT, NUMERICAL, PHONE, MONETARY, CHECKBOX,
#                SINGLE_OPTIONS, MULTIPLE_OPTIONS, DATE, TEXTBOX_LIST,
#                FILE_UPLOAD, RADIO
# model: "contact" (default) or "opportunity"
CUSTOM_FIELDS = [
    {"name": "Lead Tier", "dataType": "SINGLE_OPTIONS",
     "acceptableResponses": ["Tier 1", "Tier 2", "Tier 3"], "model": "contact"},
    {"name": "Churn Risk", "dataType": "SINGLE_OPTIONS",
     "acceptableResponses": ["Low", "Medium", "High"], "model": "contact"},
    # If the API rejects "MONETARY", GHL's legacy spelling is "MONETORY".
    {"name": "OPEX Savings", "dataType": "MONETARY", "model": "contact"},
    {"name": "Automation Stack", "dataType": "MULTIPLE_OPTIONS",
     "acceptableResponses": ["n8n", "Make.com", "Zapier", "Custom API"], "model": "contact"},
    {"name": "Go-Live Date", "dataType": "DATE", "model": "contact"},
]

# A single Session reuses the TCP connection and carries auth headers on every
# request — cleaner and faster than re-specifying headers each call.
session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {ACCESS_TOKEN}",
    "Version": API_VERSION,
    "Content-Type": "application/json",
    "Accept": "application/json",
})

REQUEST_TIMEOUT = 30  # seconds — never let a hung socket stall the whole run


# --------------------------------------------------------------------------
# CUSTOM FIELDS
# --------------------------------------------------------------------------
def get_existing_custom_fields():
    """Fetch current custom fields so we can skip duplicates (idempotency)."""
    url = f"{API_BASE}/locations/{LOCATION_ID}/customFields"
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json().get("customFields", [])
    except requests.exceptions.RequestException as exc:
        print(f"  ! could not read existing custom fields: {exc}")
        return []


def create_custom_field(field):
    """POST one custom field. Returns the created object, or None on failure."""
    url = f"{API_BASE}/locations/{LOCATION_ID}/customFields"
    try:
        resp = session.post(url, json=field, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        created = resp.json().get("customField", resp.json())
        print(f"  ✓ created custom field '{field['name']}' (id: {created.get('id')})")
        return created
    except requests.exceptions.HTTPError:
        # 4xx/5xx: GHL puts the real reason in the response body — show it.
        print(f"  ✗ failed '{field['name']}' [{resp.status_code}]: {resp.text}")
    except requests.exceptions.RequestException as exc:
        # timeout / DNS / connection reset, etc.
        print(f"  ✗ network error on '{field['name']}': {exc}")
    return None


def bulk_create_custom_fields():
    """Create every field in CUSTOM_FIELDS, skipping any that already exist."""
    existing_names = {cf.get("name", "").strip().lower()
                      for cf in get_existing_custom_fields()}
    for field in CUSTOM_FIELDS:
        if field["name"].strip().lower() in existing_names:
            print(f"  = skipped '{field['name']}' (already exists)")
            continue
        create_custom_field(field)


# --------------------------------------------------------------------------
# PIPELINE
# --------------------------------------------------------------------------
def get_pipelines():
    """List pipelines for the sub-account (GET is the only supported verb)."""
    url = f"{API_BASE}/opportunities/pipelines"
    try:
        resp = session.get(url, params={"locationId": LOCATION_ID}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json().get("pipelines", [])
    except requests.exceptions.RequestException as exc:
        print(f"  ! could not read pipelines: {exc}")
        return []


def ensure_pipeline(name):
    """
    Idempotently ensure a pipeline named `name` exists.
    Returns its id if it already exists or gets created; otherwise None.
    """
    # 1) Already there? Return its id — nothing to do.
    for pipeline in get_pipelines():
        if pipeline.get("name", "").strip().lower() == name.strip().lower():
            print(f"  = pipeline '{name}' already exists (id: {pipeline.get('id')})")
            return pipeline.get("id")

    # 2) Best-effort create. NOTE: no documented public POST exists today, so
    #    this will most likely return 404/405. We try anyway (future-proof) and
    #    fall back to actionable guidance.
    url = f"{API_BASE}/opportunities/pipelines"
    payload = {
        "locationId": LOCATION_ID,
        "name": name,
        "stages": [
            {"name": "New Lead"},
            {"name": "Qualified"},
            {"name": "Proposal Sent"},
            {"name": "Won"},
        ],
    }
    try:
        resp = session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        pipeline_id = resp.json().get("pipeline", {}).get("id")
        print(f"  ✓ created pipeline '{name}' (id: {pipeline_id})")
        return pipeline_id
    except requests.exceptions.HTTPError:
        print(f"  ✗ pipeline create is not exposed by the GHL public API "
              f"[{resp.status_code}].")
        print(f"    → Create '{name}' manually: Opportunities → Pipelines in the "
              f"sub-account, then re-run this script to confirm/fetch its id.")
    except requests.exceptions.RequestException as exc:
        print(f"  ✗ network error creating pipeline: {exc}")
    return None


# --------------------------------------------------------------------------
# ENTRYPOINT
# --------------------------------------------------------------------------
def main():
    if not ACCESS_TOKEN or not LOCATION_ID:
        sys.exit("Set GHL_API_TOKEN and GHL_LOCATION_ID environment variables first.")

    print(f"Provisioning GHL sub-account: {LOCATION_ID}\n")

    print("Custom fields")
    bulk_create_custom_fields()

    print("\nPipeline")
    ensure_pipeline(PIPELINE_NAME)

    print("\nDone.")


if __name__ == "__main__":
    main()
