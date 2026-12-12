---
name: potato-login
description: Add "Login with Potato" to an app using Potato (OAuth 2.0 / OIDC, Authorization Code + PKCE, company Google Workspace accounts only). Load for any login, sign-in, session, logout or user-identity work.
---
# Potato - Login with Potato

Source: the Potato auth docs (read 2026-12-10). Employee Data API and the other Potato docs were NOT read; do not invent them.

## Rules
- Login MUST use Potato: Authorization Code flow with PKCE (`code_challenge_method=S256`). No home-made login, no implicit flow (`response_type=token`), no password forms.
- Only the company's Google Workspace accounts can sign in; Potato rejects others at the Google step.
- `client_secret` is server-side only. Never in browser code, never committed. Read `POTATO_CLIENT_ID`, `POTATO_CLIENT_SECRET`, `POTATO_BASE_URL` (the Potato server address, no default) and the callback URL from environment variables; list them in `.env.example`.
- The PKCE `code_verifier` stays on the server (or in the server-side session); only the challenge goes to Potato. Verify `state` on the callback (CSRF).

## Flow
1. Generate `code_verifier` (43-128 URL-safe chars), `code_challenge = base64url(sha256(verifier))`, and random `state`.
2. Redirect the browser to `GET {BASE}/auth` with query: `response_type=code`, `client_id`, `redirect_uri` (must match a registered callback), `scope=openid profile email`, `code_challenge`, `code_challenge_method=S256`, `state`.
3. Potato -> Google SSO -> back to your `redirect_uri` with `?code=...&state=...`. Check `state`.
4. Server calls `POST {BASE}/auth/token` (JSON): `{"grant_type":"authorization_code","code","redirect_uri","client_id","client_secret","code_verifier"}`
   -> `{access_token, id_token, refresh_token, token_type:"Bearer", expires_in:604800}`.
5. `GET {BASE}/auth/userinfo` with `Authorization: Bearer <access_token>` -> `{sub, name, email, picture, email_verified}`. 401 = missing/invalid/expired token.

## Tokens
- `access_token`, `id_token`: RS256 JWT, 7 days. `refresh_token`: opaque, 30 days of inactivity.
- Verify locally with `{BASE}/.well-known/jwks.json` (or `/.well-known/openid-configuration`), BUT local verification does not see revocation; call `/auth/userinfo` when you need a revocation-aware check.
- Refresh: `POST {BASE}/auth/token` JSON `{"grant_type":"refresh_token","refresh_token","client_id","client_secret"}`. Refresh tokens ROTATE: store the new one every time; replaying an old one is rejected.
- Server-to-server (no user): `POST {BASE}/auth/token` form-encoded `grant_type=client_credentials&client_id=...&client_secret=...` -> access token only (scope `api`, no refresh/id token).

## Logout
`POST {BASE}/auth/logout` with `Authorization: Bearer <access_token>` and JSON `{"refresh_token": "..."}`; then clear access, id and refresh tokens from cookies/storage.

## Apps and environments
- An app must be registered to get `client_id`/`client_secret` (`POST /auth/applications` or the Potato developer portal `/register-app`; needs a logged-in Bearer token).
- Non-production: instant credentials, one registration for dev/QA/staging/UAT, Employee Data API returns fake data for sensitive fields. Production: admin approval, real data, origin validation against Authorised URLs (`X-Potato-Origin` header on server calls).
- In a test/CI environment without real credentials, mock the Potato endpoints; never put real credentials in tests.
