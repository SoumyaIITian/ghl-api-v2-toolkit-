# GHL API v2 — OAuth 2.0 Server

A small Express server that runs the complete GoHighLevel Marketplace OAuth 2.0
flow: builds the authorization URL, handles the callback, exchanges the code for
tokens, and **auto-refreshes** the access token before it expires.

## Setup

```bash
cd ghl
npm install
cp .env.example .env      # then edit .env with your real credentials
npm start
```

Open <http://localhost:3000/oauth/install> and approve the app. You'll be
redirected back, the tokens get saved to `ghl-tokens.json`, and you can verify
with `/api/token-status`.

## Endpoints

| Route                 | What it does                                                        |
| --------------------- | ------------------------------------------------------------------- |
| `GET /oauth/install`  | Redirects to GHL's consent screen (Step 1).                         |
| `GET /oauth/callback` | Handles GHL's redirect, exchanges `?code` for tokens (Steps 2–3).   |
| `GET /oauth/refresh`  | Manually force a refresh (testing).                                 |
| `GET /api/token-status` | Shows token metadata + time-to-expiry (triggers refresh if due).  |
| `GET /api/location`   | Example real API call (`GET /locations/{id}`; needs `locations.readonly`). |

Use `?key=location:<id>` on the `/api/*` and `/oauth/refresh` routes to target a
specific install; omit it to use the first/only one.

## Using it from your own code

```js
const { getValidAccessToken, ghlApi } = require('./oauth-server');

const token = await getValidAccessToken('location:abc123'); // auto-refreshes
const { data } = await ghlApi(token).get('/contacts/?locationId=abc123');
```

## Before you ship to production

1. **HTTPS only.** Run behind Nginx/Caddy and register the `https://` callback in
   your Marketplace app. GHL won't redirect to a callback that isn't registered.
2. **Replace the token store.** `ghl-tokens.json` is a local-file placeholder.
   Swap `readStore()` / `writeStore()` (section 2 of `oauth-server.js`) for a
   database, and encrypt tokens at rest. Everything else stays the same.
3. **State storage.** CSRF `state` values are in-memory; use Redis if you run more
   than one instance.
4. **Scopes.** `GHL_SCOPES` must be a subset of the scopes enabled on your app.

## The GHL gotchas this handles for you

- Token requests are `application/x-www-form-urlencoded` (not JSON).
- `user_type` (`Location`/`Company`) is required on both code-exchange and refresh.
- **Refresh tokens rotate** — each refresh returns a new one and kills the old.
  The server persists the new token every time and serializes concurrent
  refreshes so parallel requests can't invalidate each other's token.
- Real API calls send the `Version: 2021-07-28` header.
