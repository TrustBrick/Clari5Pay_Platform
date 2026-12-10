# Secure Payment Links

A secure link is how a receiving account reaches the payer of an ordinary Bank/UPI deposit. It is not
a deposit type and has no merchant screen of its own.

## Which deposits

Only these deposit types, by allowlist: `UPI`, `IMPS`, `NEFT`, `RTGS`, `BANK`. CDM, Card, Cash and
Crypto are unchanged.

## Workflow

1. The merchant raises the usual **Deposit Management → Deposit Request**. The form is unchanged.
2. The Admin assigns a receiving account by hand on the normal deposit screen (**Send Account**).
   The link is generated in the same database transaction as the assignment. (This production
   stack has no automatic allocation engine; every assignment is manual.)
3. The merchant copies or shares the link from the deposit's history row or details.
4. The player opens it, sees the account details, pays, and submits a UTR and screenshot.
5. The proof goes straight to the Admin. Supervisors and Managers do not see it.
6. The Admin approves (**Mark Deposited**) or rejects on the normal deposit screen.

**Revoke** and **Reissue** are on the same screen. Reissue is the account send repeated; only the
newest link of a deposit is ever usable. **Secure Bank Distribution** is a read-only monitor.

If a link cannot be generated, nothing about the deposit changes (the account send fails before any
field is written) — the Admin fixes the cause and assigns an account again.

## What the merchant receives

The link, its status and expiry. Never the receiving account, UPI ID, account image, the player's UTR
or screenshot, or the Admin's identity or remarks. This keys off `transactions.secure_delivery_at`,
which is never cleared, so it holds after expiry, revocation, cancellation, rejection and reissue.

A merchant can cancel until the player submits proof. Cancelling invalidates the link in the same
transaction. After proof is submitted, only the Admin closes the deposit.

## Link rules

- 15 minutes from generation, at most three openings, with a short same-device refresh grace.
- Bound to the first device that opens it; proof submission needs a CSRF token; requests are rate
  limited; refused attempts stay in the audit log.
- The link is `/pay#<token>`. A fragment is not sent to a server or in a `Referer` header, and the
  player page sends the token only in POST bodies. Anything added later that logs request bodies
  must exclude these routes.
- Lookup is by SHA-256 hash. The recoverable copy is Fernet-encrypted with `SECURE_LINK_ENC_KEY`.

## Limitations

- **The link is a bearer URL.** Whoever opens it first is treated as the player, including the
  merchant who is sharing it. Hiding bank details from the merchant holds for the merchant portal and
  APIs, not against a merchant who opens the link. A wrong first opener is visible only in the access
  log (device, IP, time). Device binding does not verify identity.
- An expired link leaves the deposit at *Account Submitted*, with the account's capacity still
  reserved, until the Admin reissues or rejects it.
- A deposit that has used secure delivery keeps that mark. While `SECURE_LINKS_ENABLED` is off it
  cannot be assigned an account again.
- Deposits that received an account before the feature was switched on stay on the old workflow.
- With an empty `SECURE_LINK_BASE_URL` the link is relative and cannot be shared.

## Settings

| Setting | Where | Effect |
|---|---|---|
| `SECURE_LINKS_ENABLED` | backend, default off | While off, no links are generated and the player endpoints answer 404. |
| `SECURE_LINK_ENC_KEY` | backend | Required once enabled. Losing or changing it makes existing links unreadable; reissue them. |
| `SECURE_LINK_BASE_URL` | backend | Origin of the `pay` portal. |
| `VITE_SECURE_LINKS` | frontend build argument | Compiles in the Admin nav entry, the Admin monitor and the merchant-side link display. |

The backend and all frontends (merchant, admin and the unauthenticated `pay` portal) must be
deployed together: the player endpoints take the token in a POST body only.

## Database

`ensure_schema` adds `transactions.secure_delivery_at` and the partial unique index
`uq_secure_session_live` (one live link per deposit) at startup.
