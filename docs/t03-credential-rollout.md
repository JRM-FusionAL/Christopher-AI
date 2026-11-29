# T03 downstream credential rollout

Christopher's authenticated HTTP caller identity and its downstream service credentials are separate trust boundaries. `FUSIONAL_API_KEY` is a legacy shared credential and is ignored unless `FUSIONAL_LEGACY_SHARED_KEY=1` is explicitly set. Remove the flag and legacy key after migration. New credentials are scoped by receiving service: `FUSIONAL_BI_READ_KEY`, `FUSIONAL_CONTENT_READ_KEY`, `FUSIONAL_API_READ_KEY`, and `FUSIONAL_API_WRITE_KEY`. The last two support the API integration hub's lookup versus mutation split; receiver enforcement must be verified before treating that split as effective.

Christopher compares each service URL against its separate `FUSIONAL_BI_ORIGIN`, `FUSIONAL_API_ORIGIN`, or `FUSIONAL_CONTENT_ORIGIN` approval, then sends the key only to that origin and disables HTTP redirects for credentialed requests. A URL change is an operator trust decision and must be reviewed before changing it. Missing credentials fail closed. The incoming owner-authentication token must never be copied into these downstream variables or forwarded by this client. `christopher.py` currently reads these settings from its checkout-local `.env` through `dotenv_values`; changing the service process environment alone does not override that file.

## Ordered rollout

1. Record the receiver, service, credential alias, permissions, exact origin, owner, and rollback route in the deployment register. The operator provisions a new synthetic or least-privilege key at the receiver and verifies receiver acceptance without exposing the value in logs or chat.
2. Deploy the receiver accepting the new key while the old key remains temporarily valid. Set an overlap owner and expiry. Confirm a wrong key is denied.
3. Deploy the gateway with an explicit exact-origin/service-to-key mapping. Run one permitted mock/read action, one permitted mock/write if applicable, and wrong-service and wrong-origin denials. Verify no denied request reached the destination.
4. Migrate Christopher and any other direct callers one service at a time. Run the synthetic caller tests, then an operator-authorized canary. Observe successful calls and denials without recording key material.
5. Revoke the old receiver key, verify it is denied, and remove `FUSIONAL_LEGACY_SHARED_KEY` and the legacy key from caller configuration. Record receiver confirmation and deployed revisions.

## Recovery and approvals

Before old-key revocation, revert only the affected caller to the old credential while the approved overlap window is active. If the receiver rejects both, disable that service route and issue a fresh scoped credential; do not restore a revoked key. Reconcile any partial writes before retrying. Keep unrelated services available when their credentials and routes remain healthy.

Operational approvals still required: access to provision or revoke receiver credentials; approval of service scopes and exact origins; selection of the actual deployment env source; overlap owner and expiry; production canary; restart/deployment; and confirmation that the old credential is revoked. `rotate_keys.py` is now a read-only checklist and does not generate, print, write, or restart with credentials.
