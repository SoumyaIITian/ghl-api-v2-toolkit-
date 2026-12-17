/**
 * ============================================================================
 *  GoHighLevel (GHL) API v2 — OAuth 2.0 Server
 * ============================================================================
 *
 *  A clean, production-ready Express server that implements the full GHL
 *  Marketplace OAuth 2.0 "Authorization Code" flow:
 *
 *    1. /oauth/install  -> builds the authorization URL and redirects the user
 *                          to GHL to choose a location/agency and approve scopes.
 *    2. /oauth/callback -> GHL redirects back here with a ?code=...; we exchange
 *                          that code for an access_token + refresh_token.
 *    3. getValidAccessToken() -> returns a known-good access token, transparently
 *                          refreshing it when it is about to expire.
 *    4. /api/*          -> example protected routes that call the GHL API using
 *                          a valid (auto-refreshed) token.
 *
 *  WHY THE FIDDLY BITS MATTER (GHL-specific gotchas, learned the hard way):
 *    - The token endpoint expects `application/x-www-form-urlencoded`, NOT JSON.
 *    - You MUST send `user_type` ("Location" or "Company") on BOTH the code
 *      exchange and the refresh call.
 *    - Refresh tokens ROTATE: every refresh returns a brand-new refresh_token and
 *      invalidates the old one ("valid 1 year or until used"). We persist the new
 *      one every time, and we serialize concurrent refreshes so two parallel
 *      requests can't burn each other's token.
 *    - Real API calls need the `Version: 2021-07-28` header.
 *
 *  DEPLOY NOTES (read README.md):
 *    - Copy .env.example -> .env and fill in your Marketplace app credentials.
 *    - `npm install && npm start`.
 *    - Put this behind HTTPS (a reverse proxy like Nginx/Caddy) in production and
 *      register the HTTPS callback URL in your Marketplace app settings.
 *    - Tokens are stored in ghl-tokens.json for simplicity. For real production,
 *      swap readStore()/writeStore() for a database + encryption at rest (see the
 *      clearly-marked section below — it's the ONLY thing you need to replace).
 * ============================================================================
 */

'use strict';

// `dotenv` loads variables from a local .env file into process.env.
require('dotenv').config();

const express = require('express');
const axios = require('axios');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

// ---------------------------------------------------------------------------
// 1. CONFIGURATION (all from environment variables — never hard-code secrets)
// ---------------------------------------------------------------------------
const {
  GHL_CLIENT_ID,
  GHL_CLIENT_SECRET,
  GHL_REDIRECT_URI,
  GHL_SCOPES, // space-separated list, must match the scopes enabled on your app

  PORT = 3000,
  GHL_USER_TYPE = 'Location', // "Location" (sub-account) or "Company" (agency)
  AUTO_REFRESH = 'true', // proactively refresh idle tokens before they expire

  // These almost never change, but are configurable just in case GHL moves them.
  GHL_MARKETPLACE_BASE = 'https://marketplace.gohighlevel.com', // authorize host
  GHL_API_BASE = 'https://services.leadconnectorhq.com', // token + API host
  GHL_API_VERSION = '2021-07-28', // required header on real API calls
} = process.env;

// File where we persist tokens. 0600 perms so only the owner can read it.
const TOKEN_STORE_PATH =
  process.env.TOKEN_STORE_PATH || path.join(__dirname, 'ghl-tokens.json');

// Refresh when fewer than this many ms remain before expiry (5-minute safety margin).
const EXPIRY_BUFFER_MS = 5 * 60 * 1000;

// Fail fast on boot if the essential config is missing — better than a confusing
// 401 later.
function assertConfig() {
  const missing = ['GHL_CLIENT_ID', 'GHL_CLIENT_SECRET', 'GHL_REDIRECT_URI', 'GHL_SCOPES']
    .filter((k) => !process.env[k]);
  if (missing.length) {
    console.error(`[FATAL] Missing required env vars: ${missing.join(', ')}`);
    console.error('        Copy .env.example to .env and fill it in.');
    process.exit(1);
  }
}

// ---------------------------------------------------------------------------
// 2. TOKEN STORE  (👈 REPLACE THIS BLOCK with a DB in real production)
// ---------------------------------------------------------------------------
// The store is a JSON object keyed by install, e.g. "location:abc123" or
// "company:xyz789". A single GHL Marketplace app is typically installed on many
// sub-accounts, so we key by the resource the token belongs to.
//
// Shape of each entry:
// {
//   access_token, refresh_token, token_type, scope, userType,
//   locationId, companyId, userId,
//   expires_at,   // absolute epoch ms when the access token dies
//   obtained_at   // when we got it (for debugging)
// }

function readStore() {
  try {
    return JSON.parse(fs.readFileSync(TOKEN_STORE_PATH, 'utf8'));
  } catch (_) {
    return {}; // file doesn't exist yet / is empty
  }
}

function writeStore(store) {
  // Write atomically-ish and lock the file down to the owner only.
  fs.writeFileSync(TOKEN_STORE_PATH, JSON.stringify(store, null, 2), { mode: 0o600 });
}

// Build the store key from a token response (Location installs carry a
// locationId; Company/agency installs carry a companyId).
function keyForToken(t) {
  return t.userType === 'Company'
    ? `company:${t.companyId}`
    : `location:${t.locationId}`;
}

// Persist a fresh token response. Used after BOTH the initial code exchange and
// every refresh. `expires_in` from GHL is seconds-from-now; we convert it to an
// absolute timestamp so expiry checks are trivial later.
function saveTokens(tokenResponse) {
  const store = readStore();
  const key = keyForToken(tokenResponse);

  store[key] = {
    access_token: tokenResponse.access_token,
    refresh_token: tokenResponse.refresh_token, // ⚠️ new value on every refresh
    token_type: tokenResponse.token_type, // "Bearer"
    scope: tokenResponse.scope,
    userType: tokenResponse.userType,
    locationId: tokenResponse.locationId || null,
    companyId: tokenResponse.companyId || null,
    userId: tokenResponse.userId || null,
    expires_at: Date.now() + Number(tokenResponse.expires_in) * 1000,
    obtained_at: Date.now(),
  };

  writeStore(store);
  return key;
}

// ---------------------------------------------------------------------------
// 3. LOW-LEVEL OAUTH HTTP CALLS
// ---------------------------------------------------------------------------
// One helper for both grant types. GHL wants form-encoded bodies, so we use
// URLSearchParams (built into Node) rather than a JSON body.
async function postTokenRequest(params) {
  const body = new URLSearchParams(params).toString();
  const { data } = await axios.post(`${GHL_API_BASE}/oauth/token`, body, {
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
      Accept: 'application/json',
    },
  });
  return data;
}

// Step 3a: exchange the one-time ?code from the callback for tokens.
async function exchangeCodeForToken(code) {
  return postTokenRequest({
    client_id: GHL_CLIENT_ID,
    client_secret: GHL_CLIENT_SECRET,
    grant_type: 'authorization_code',
    code,
    user_type: GHL_USER_TYPE,
    redirect_uri: GHL_REDIRECT_URI, // must match the one used to get the code
  });
}

// ---------------------------------------------------------------------------
// 4. AUTOMATIC REFRESH
// ---------------------------------------------------------------------------
// Concurrency guard: because refresh tokens rotate, two simultaneous refreshes
// for the same install would race — the second would use a token the first just
// invalidated. We cache the in-flight refresh Promise per-key so everyone awaits
// the same single refresh.
const inFlightRefreshes = new Map();

function refreshAccessToken(key) {
  if (inFlightRefreshes.has(key)) return inFlightRefreshes.get(key);

  const promise = (async () => {
    const current = readStore()[key];
    if (!current) {
      throw new Error(`No stored tokens for "${key}". The app must be re-installed.`);
    }

    console.log(`[refresh] refreshing token for ${key}…`);
    const data = await postTokenRequest({
      client_id: GHL_CLIENT_ID,
      client_secret: GHL_CLIENT_SECRET,
      grant_type: 'refresh_token',
      refresh_token: current.refresh_token,
      user_type: current.userType || GHL_USER_TYPE,
    });

    saveTokens(data); // persists the NEW refresh_token too — critical
    return data.access_token;
  })();

  inFlightRefreshes.set(key, promise);
  // Always clear the lock, success or failure.
  return promise.finally(() => inFlightRefreshes.delete(key));
}

/**
 * THE function your app code should call before every GHL API request.
 * Returns a valid access token, refreshing it first if it is missing-soon.
 *
 * @param {string} [key] e.g. "location:abc123". Omit to use the first/only
 *                        install (handy while developing single-tenant).
 */
async function getValidAccessToken(key) {
  const store = readStore();
  const resolvedKey = key || Object.keys(store)[0];

  if (!resolvedKey || !store[resolvedKey]) {
    throw new Error('No GHL tokens yet — open /oauth/install to connect an account.');
  }

  const token = store[resolvedKey];
  const expiringSoon = Date.now() >= token.expires_at - EXPIRY_BUFFER_MS;

  return expiringSoon ? refreshAccessToken(resolvedKey) : token.access_token;
}

// Optional proactive refresher: keeps long-idle installs warm so a token never
// silently dies between requests. Lazy refresh (above) already covers the
// on-demand case; this just runs it on a timer. Disable with AUTO_REFRESH=false.
function startProactiveRefresh() {
  if (String(AUTO_REFRESH).toLowerCase() !== 'true') return;
  const everyMs = 30 * 60 * 1000; // check every 30 minutes
  setInterval(async () => {
    const store = readStore();
    for (const [key, t] of Object.entries(store)) {
      if (Date.now() >= t.expires_at - EXPIRY_BUFFER_MS) {
        try {
          await refreshAccessToken(key);
        } catch (e) {
          console.error(`[refresh] proactive refresh failed for ${key}:`, e.message);
        }
      }
    }
  }, everyMs).unref(); // unref so the timer never blocks process shutdown
}

// ---------------------------------------------------------------------------
// 5. A SMALL GHL API CLIENT (for the example routes below)
// ---------------------------------------------------------------------------
function ghlApi(accessToken) {
  return axios.create({
    baseURL: GHL_API_BASE,
    headers: {
      Authorization: `Bearer ${accessToken}`,
      Version: GHL_API_VERSION, // required by GHL API v2
      Accept: 'application/json',
    },
  });
}

// ---------------------------------------------------------------------------
// 6. CSRF PROTECTION FOR THE OAUTH HANDSHAKE
// ---------------------------------------------------------------------------
// We send a random `state` to GHL and require the same value back on the
// callback. This prevents a forged callback from injecting someone else's code.
// In a multi-server deployment, store these in Redis instead of memory.
const pendingStates = new Map(); // state -> expiry epoch ms

function newState() {
  const state = crypto.randomBytes(16).toString('hex');
  pendingStates.set(state, Date.now() + 10 * 60 * 1000); // 10-minute TTL
  return state;
}

function consumeState(state) {
  const expiry = pendingStates.get(state);
  pendingStates.delete(state); // one-time use
  return Boolean(expiry) && Date.now() < expiry;
}

// ---------------------------------------------------------------------------
// 7. ROUTES
// ---------------------------------------------------------------------------
const app = express();

// Health/landing page.
app.get('/', (_req, res) => {
  res.type('text').send('GHL OAuth server is up. Visit /oauth/install to connect an account.');
});

// Step 1: kick off the flow — redirect the user to GHL's consent screen.
app.get('/oauth/install', (_req, res) => {
  const state = newState();

  // Use the URL builder so query params are correctly encoded.
  const authorizeUrl = new URL('/oauth/chooselocation', GHL_MARKETPLACE_BASE);
  authorizeUrl.searchParams.set('response_type', 'code');
  authorizeUrl.searchParams.set('redirect_uri', GHL_REDIRECT_URI);
  authorizeUrl.searchParams.set('client_id', GHL_CLIENT_ID);
  authorizeUrl.searchParams.set('scope', GHL_SCOPES);
  authorizeUrl.searchParams.set('state', state);

  res.redirect(authorizeUrl.toString());
});

// Step 2: GHL redirects back here with ?code (success) or ?error (denied).
app.get('/oauth/callback', async (req, res) => {
  const { code, state, error, error_description } = req.query;

  if (error) {
    return res.status(400).type('text')
      .send(`Authorization failed: ${error}${error_description ? ' — ' + error_description : ''}`);
  }
  if (!code) return res.status(400).type('text').send('Missing ?code in callback.');
  if (!state || !consumeState(state)) {
    return res.status(400).type('text').send('Invalid or expired "state" (possible CSRF). Try /oauth/install again.');
  }

  try {
    const tokenResponse = await exchangeCodeForToken(code);
    const key = saveTokens(tokenResponse);
    console.log(`[oauth] connected install: ${key}`);
    res.type('text').send(
      `Connected ✅\nInstall key: ${key}\nTokens saved to ${path.basename(TOKEN_STORE_PATH)}.\n` +
      `Test it: /api/token-status?key=${encodeURIComponent(key)}`
    );
  } catch (e) {
    // Surface GHL's error body if present — it usually says exactly what's wrong.
    const detail = e.response?.data ? JSON.stringify(e.response.data) : e.message;
    console.error('[oauth] token exchange failed:', detail);
    res.status(500).type('text').send('Token exchange failed: ' + detail);
  }
});

// Convenience: force a manual refresh (handy for testing).
app.get('/oauth/refresh', async (req, res) => {
  try {
    const store = readStore();
    const key = req.query.key || Object.keys(store)[0];
    if (!key) throw new Error('No installs to refresh.');
    await refreshAccessToken(key);
    res.type('text').send(`Refreshed ✅ — ${key}`);
  } catch (e) {
    res.status(500).type('text').send('Refresh failed: ' + (e.response?.data ? JSON.stringify(e.response.data) : e.message));
  }
});

// Example protected route #1: shows token metadata and time-to-expiry. Calling
// getValidAccessToken() here will transparently refresh if we're inside the buffer.
app.get('/api/token-status', async (req, res) => {
  try {
    await getValidAccessToken(req.query.key); // triggers refresh if needed
    const store = readStore();
    const key = req.query.key || Object.keys(store)[0];
    const t = store[key];
    res.json({
      key,
      userType: t.userType,
      locationId: t.locationId,
      companyId: t.companyId,
      scope: t.scope,
      expires_in_seconds: Math.round((t.expires_at - Date.now()) / 1000),
      expires_at: new Date(t.expires_at).toISOString(),
    });
  } catch (e) {
    res.status(400).json({ error: e.message });
  }
});

// Example protected route #2: a REAL GHL API call, proving the token works.
// NOTE: this hits GET /locations/{locationId}, which needs the `locations.readonly`
// scope. Swap the path for any endpoint your app is scoped for.
app.get('/api/location', async (req, res) => {
  try {
    const store = readStore();
    const key = req.query.key || Object.keys(store)[0];
    const accessToken = await getValidAccessToken(key);
    const locationId = store[key].locationId;
    if (!locationId) {
      return res.status(400).json({ error: 'This install is not a Location token.' });
    }
    const { data } = await ghlApi(accessToken).get(`/locations/${locationId}`);
    res.json(data);
  } catch (e) {
    const detail = e.response?.data || e.message;
    res.status(e.response?.status || 500).json({ error: detail });
  }
});

// ---------------------------------------------------------------------------
// 8. BOOT
// ---------------------------------------------------------------------------
assertConfig();
startProactiveRefresh();
app.listen(PORT, () => {
  console.log(`GHL OAuth server listening on http://localhost:${PORT}`);
  console.log(`→ Begin the flow at http://localhost:${PORT}/oauth/install`);
});

// Export the helpers so other modules in your app can reuse them
// (e.g. const { getValidAccessToken, ghlApi } = require('./oauth-server')).
module.exports = { getValidAccessToken, ghlApi, refreshAccessToken, readStore };
