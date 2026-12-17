# GoHighLevel (GHL) API v2 Toolkit

Production-focused scripts for integrating GoHighLevel API v2 (`services.leadconnectorhq.com`) with webhooks and n8n workflows. All secrets are read from environment variables.

## Included Tools

| File | Stack | Purpose |
| --- | --- | --- |
| `clean-lead.js` | n8n Code Node (JS) | Normalizes messy GHL webhook payloads (nested bodies, inconsistent field casings, array/object custom fields) and tags invalid items with `_error: true` without breaking the batch. |
| `ghl1/oauth-server.js` | Node.js / Express | Full GHL Marketplace OAuth 2.0 server with serialized rotating refresh-token persistence, `application/x-www-form-urlencoded` exchange, `user_type` handling, and `Version: 2021-07-28` header. |
| `ghl2/provision_client.py` | Python / `requests` | Idempotent sub-account provisioner: bulk-creates custom fields and checks whether target pipelines already exist (with clear fallback notes where GHL API v2 lacks pipeline creation). |
| `ghl3/bridge.py` | Python / Flask | n8n-to-GHL Contact Upsert webhook bridge with `X-Webhook-Secret` auth, auto token refresh on HTTP 401, and capped exponential backoff on HTTP 429 (`X-RateLimit-*` / `Retry-After`) and 5xx errors. |

## Quick Setup

Copy `.env.example` to `.env` inside `ghl1/` or `ghl3/` and fill in your own sub-account / Marketplace app credentials before running. Never commit `.env` or rotating token files.

## Author

Soumyajit Mondal | GoHighLevel Automation & CRM Specialist | IIT Kharagpur
