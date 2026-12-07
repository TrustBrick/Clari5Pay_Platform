# Secure Payment Links — production deployment & infrastructure gate

This document records what production needs before Secure Payment Links can be switched on, and the
exact steps to enable it. **Nothing here has been applied to production.** The Compose and Caddy
changes are *prepared* in this branch only; a normal deploy of the existing stack is unchanged.

Secure Payment Links is **off by default** on every layer:

| Layer | Flag | Default | Where |
| --- | --- | --- | --- |
| Backend | `SECURE_LINKS_ENABLED` | `false` | `.env` / `app/core/config.py` |
| Backend | `SECURE_LINK_ENC_KEY` | unset | `.env` (Fernet key; link tokens are sealed with it) |
| Backend | `SECURE_LINK_BASE_URL` | unset | `.env` (must equal `https://<player-host>`) |
| Frontend (player build) | `VITE_SECURE_LINKS` | `false` | `frontend/Dockerfile` ARG → `src/utils/portal.ts` |
| Frontend (player build) | `VITE_PORTAL` | `app` | `pay` selects the player page |
| Compose | `frontend-pay` service | not started | `docker-compose.https.yml`, `secure-links` profile |
| Caddy | player site block | commented out | `Caddyfile` |

The merchant and admin **secure panels are data-driven**: they render whenever a transaction's
`secureDelivery` flag is set, so any deposit the backend has already secured is redacted correctly
in those portals even when a build has `VITE_SECURE_LINKS=false`. The flag only gates the
unauthenticated **player** page and the `pay` portal build.

## Required infrastructure (NOT yet provisioned)

Production currently has **no `frontend-pay` service** and no player hostname. To run the feature:

1. **Player hostname: `pay.win365jackpot.com`**
   The player page is served from its own public hostname — a new subdomain on the same apex
   (`win365jackpot.com`) as the existing merchant / admin / sa / support portals. It is referenced
   in three places that must all use the same value:
   - the backend env `SECURE_LINK_BASE_URL=https://pay.win365jackpot.com` (the link the player
     receives is `https://pay.win365jackpot.com/pay#<token>`);
   - the Caddy site block in `Caddyfile` (currently commented out, ready to uncomment);
   - DNS.

2. **DNS.** Add an `A` record for `pay.win365jackpot.com` pointing at the production EC2
   (`13.127.94.68`), exactly like the existing portal subdomains. Caddy needs the name to resolve to
   this host **before** it can obtain a certificate.

   ```
   Type: A
   Name: pay
   Value: 13.127.94.68
   TTL: 600
   ```

3. **TLS.** No manual certificate work — Caddy issues and renews a Let's Encrypt certificate
   automatically once the site block is uncommented and DNS resolves. Inbound 443 is already open.

4. **Backend env** (`.env` at the repo root on the prod host):
   ```
   SECURE_LINKS_ENABLED=true
   SECURE_LINK_ENC_KEY=<a Fernet key: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())">
   SECURE_LINK_BASE_URL=https://pay.win365jackpot.com
   ```
   `SECURE_LINK_ENC_KEY` must be kept stable: rotating it invalidates every live link's sealed
   token (existing links stop resolving and must be reissued).

## Enable steps (deliberate, separately approved)

1. Add the DNS `A` record `pay.win365jackpot.com → 13.127.94.68`.
2. In `Caddyfile`, uncomment the `pay.win365jackpot.com` site block.
3. Set the backend env vars above; keep `SECURE_LINK_ENC_KEY` in the secret store.
4. Build + start the player portal with the compose profile:
   ```
   docker compose -f docker-compose.prod.yml -f docker-compose.https.yml --profile secure-links up -d --build
   ```
5. Smoke-test: an eligible UPI/IMPS/NEFT/RTGS deposit → Admin assigns an account → the merchant sees
   a `/pay#…` link (no bank details) → opening it on the player host shows the account and accepts
   UTR + proof → Admin sees the proof and marks it deposited.

## Rollback

Set `SECURE_LINKS_ENABLED=false` (backend refuses every secure endpoint and stops issuing links),
or simply omit the `--profile secure-links` flag on the next deploy (the player container is not
started and Caddy — with the block re-commented — serves only the existing portals). Already-secured
deposits remain redacted in the merchant/admin portals regardless, which is the safe state.

## Scope notes

- **No new deposit type.** A secure link is the *delivery mechanism* for an ordinary
  UPI/IMPS/NEFT/RTGS (and legacy BANK) deposit's receiving-account details — not a new type.
- **No duplicate deposit creation.** Issuance is wired into the existing manual account-assignment
  path (`account-submit`); reissue is the same account-send with a different account; revoke is the
  existing `secure-link/revoke` route. There is no separate admin transaction workflow.
- **Ordinary deposits are unchanged** whether the feature is on or off.
