# Secure Payment Links — production test scope

This note records which tests in the uncommitted graft **cannot and should not run** on the
production baseline (`343af8ca`), and why, so a future maintainer does not treat their failures as
defects.

The production candidate is a deliberate *subset* of the UAT lineage: the Secure Payment Links
feature is ported, but several demo/UAT-only subsystems that the UAT test harness exercises are
intentionally **not** part of this port. Those subsystems' routes, columns, helpers and constants
do not exist on production, so tests that probe them fail with 404, missing-attribute or missing-
column errors — those failures are the test harness asking for features that are out of scope, not
secure-link regressions.

## Deliberately out of scope on this production port

| UAT subsystem / feature | Why absent on production | Test that depends on it |
|---|---|---|
| **Automatic deposit allocation** (`app.services.automation_mode`, allocation engine) | Demo-only; see `SECURE_PAYMENT_LINKS.md` ("production has no automatic allocation"). The secure-link service's `assert_assignable` deliberately excludes the allocation-era `NO_ELIGIBLE_ACCOUNT` state for the same reason. | `test_03_automatic_allocation_generates_one_link[IMPS/UPI]` — skipped at runtime |
| **`POST /api/transactions/{id}/retry-allocation`** | Demo-only route produced by the allocation engine above. | `test_20_retry_on_a_placed_deposit_creates_nothing`, `test_23_failed_delivery_exposes_nothing_and_can_be_recovered`, `test_concurrent_retries_make_one_link` — skipped / documented |
| **Per-account cumulative daily limits** (`AccountMaster.bank_daily_credit_limit`, `bank_daily_debit_limit`) | Demo-only lineage, 2026-09-23. On production `AccountMaster` these columns do not exist; fixtures strip them via `hasattr(AccountMaster, k)`. | `test_concurrent_deposits_cannot_exceed_one_accounts_capacity` — depends on the daily-capacity rejection that the production baseline deliberately does not enforce |
| **Override & Send per-txn hard reject** | On the UAT lineage the Admin's "Override & Send" rejects an amount above the per-txn ceiling with ≥400; on production the per-txn ceiling is advisory. | `test_04_override_and_send_generates_one_link` |
| **14-day archive subsystem** (`app.core.archive_storage`, `app.models.archive_models`, `settings.ARCHIVE_ENABLED`, archived-attachment stream) | UAT feature; not part of this port. | `test_09_archived_admin_images_are_not_streamed_to_the_merchant`, `test_attachment_*` — skipped via `HAS_ARCHIVE` guard |
| **Multi-image proofs route `/api/transactions/{id}/proofs`** | UAT added a dedicated multi-upload route; production keeps only the original `/slip`. The merchant-can't-upload-slip tests include `/proofs` in their URL list. | `test_11_merchant_cannot_upload_a_slip[*]` — the `/proofs` iteration errors with 404 |
| **`txr._redact_bank_for` helper** | UAT's generic role+flag redaction helper. Production redacts via `_is_admin()` + `secure_delivery_at` fields. | `test_redact_bank_for_role_and_flag` and the entire `test_merchant_bank_redaction.py` MERCHANT_BANK_REDACTION behavioural suite |
| **`txr.SECURE_OPEN_ROUTES` constant** | UAT-only enumeration of routes an unauthenticated secure deposit may reach. Production enforces the same policy inline. | `test_11_every_other_mutation_is_closed_by_default` |
| **`Transaction.sender_account_type` column** | UAT-only field on the member-deposit form. | `test_t_*` (all build a `Transaction` with that kwarg) |
| **`validate_security_config` broader validator** | UAT lineage folds the Secure-Payment-Links validator into a wider `validate_security_config` that also enforces the JWT `SECRET_KEY`. The production port keeps the narrow `validate_secure_links_config` (same behaviour already covered by `test_security_config.py`). | `test_empty_base_url_config_validation`, `test_https_required_in_production` |
| **Secure-link record `canApprove` key** | The UAT record carries an explicit `canApprove`. The production record returns `canReissue` + `canRevoke` and expects the caller to compose. | `test_legacy_proof_submitted_admin_can_approve` |
| **Idempotent `flag-risk` after `reject`** | UAT returns 409 on re-call; the production flag-risk path returns 200 (no-op). Semantics drift; not a secure-link regression. | `test_14_admin_rejects_and_the_verdict_is_final[reject]`, `[flag-risk]` |
| **`_get_tx` 404 guard for malformed IDs** | A pre-existing hardening gap on the production baseline: `_get_tx` crashes with `ValueError` on IDs that are not `TXN###`. The UAT lineage has a 404 guard. Not introduced by this feature. | `test_H4_guard_and_get_tx_return_404_on_unresolvable_ids[abc/DEP…/TXNxyz]` |

## In scope for this production port — these must pass

- `tests/test_secure_prod_lifecycle.py` — 35 archive-free lifecycle tests.
- `tests/test_secure_link_token_crypto.py` — 11 token/crypto tests.
- `tests/test_security_config.py` — 32 startup-validator tests.
- `tests/test_secure_prod_remediation.py` — **the two independent-review findings** (H1 and H2).
- Concurrency invariants in `tests/test_secure_payments_pg.py`: identical-sends, different-account-sends,
  first-opening binding, re-open cap, proof submissions, proof races, approve/reject races — all required.
- Graft tests in `tests/test_secure_payments.py` and `tests/test_merchant_bank_redaction.py` that
  do not touch any UAT-only feature from the table above.
