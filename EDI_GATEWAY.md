# EDI gateway: design spec (phase 1)

Status: spec approved and merged. **Phase 2 (app side) is built**: outbox, CERT/PROD switch, approvals, queue screens (`ftz/edi.py`, `tests/test_edi.py`).
**Phase 3 is built** (`edi_gateway/`, `ftz/gateway_api.py`, `tests/test_gateway.py`): the gateway, the loopback transport and the offline CBP simulator. Still nothing is sent to CBP: the only transport is the simulator, which carries CERT jobs only. The service-center adapter (3b) waits for the chosen service center's specification. New tables `ft_outbox` and `ft_transmissions` need the updated tenant DDL applied to each production client (see DEPLOY.md).

## Decisions already made
- Each client files under **its own filer code** (self-filing). The vendor never files on a client's behalf and never holds a filer code.
- First transport: **Service Center / VAN**. A direct MQ/VPN adapter may follow later; the gateway keeps transports swappable.
- CBP onboarding has **not started**. Phases that need CBP access are blocked until it does (see the checklist below).

## What exists today
- `ftz/catair.py`, `catair_fz.py`: build the 80-character FT/FZ records and the A/B/Y/Z envelope.
- `ftz/ftfiling.py`: filings (`ft_filings`), exports (`ft_exports`), pasted-in responses (`ft_responses`), status ranks `draft < ready < exported < rejected < accepted < authorized`.
- The ABI password is typed per download and never stored. Automated filing needs it stored (see Secrets).

## Components
1. **App tier** (existing service). Owns warehouse logic and filings. Gains a Transmit action that writes to an outbox. It never connects to CBP or to a service center.
2. **EDI gateway** (new, separate deploy). Serializes, wraps, transmits, parses ACK/NAK, retries. One process serves all clients but handles each job under exactly that client's profile.
3. **Transport adapters** (inside the gateway): `loopback` (tests), `service_center` (first real one), `mq_vpn` (later).

## Data model (per client database)
- `ft_outbox(id, filing_id, export_id, env, status, attempts, next_attempt_at, batch_ref, idempotency_key UNIQUE, last_error, created_by, created_at, approved_by, approved_at, sent_at)`
  - `env` is `CERT` or `PROD`. `status`: `queued`, `sent`, `acked`, `nak`, `failed`, `canceled`.
- `ft_transmissions(id, outbox_id, ts, direction, transport, sha256, size, body)`: immutable copy of what went out and what came back.
- `ft_responses` (existing): decoded CBP responses, keyed to the filing. The gateway posts raw responses; the existing decoder updates the status.
- Filer profile (extends the existing `abi_*` settings): filer code, sender id, site code, office, port, service-center name, `env_enabled` (CERT / PROD), `prod_approved_by/at`.
- Audit entry on every enqueue, approval, cancel, retry and response.

## Status flow
`ready` -> (Transmit) -> outbox `queued` -> `sent` -> transport ACK -> CBP response -> `accepted` / `rejected` / `authorized`.
A NAK or transport failure leaves the filing `ready` with the reason shown. It is never silently resent.

## Safety rules
- **Idempotency:** one `idempotency_key` per filing export. A duplicate Transmit returns the existing outbox row.
- **No auto-resend after an ambiguous result** (sent, no ACK): the user must check and confirm.
- **CERT and PROD are separate:** different credentials, different endpoints, a visible banner, and a CERT filing can never be routed to PROD.
- **Production needs approval:** a client's first PROD transmission needs an admin to enable `PROD` for that client, then a per-filing confirmation by a compliance or admin user.
- **Kill switches:** global (vendor) and per client.
- **Client isolation:** a job is processed with one client's profile and credentials only. Tests must prove client A's job can never use client B's filer code.

## Gateway to app interface
- Gateway authenticates with a dedicated per-environment machine credential (not a user token).
- `GET /api/gateway/jobs?limit=n` returns queued jobs across clients (client slug, outbox id, record file, profile reference). Marks them leased with a timeout.
- `POST /api/gateway/jobs/<id>/result` sends transport outcome and any CBP response text. The app stores it and runs the existing decoder.
- All calls audited; leases expire so a crashed gateway never loses a job.

## Secrets
- Service-center credentials and any certificates are stored **encrypted**, with a key held outside the database (Fly secret for the gateway only). The app can write them but never read them back; the UI shows only "set / not set".
- Never logged, never in backups in plain form.

## Phases and what blocks them
| Phase | Needs CBP / service center? |
|---|---|
| 2 App: outbox, profile, UI, approvals | No |
| 3 Gateway + loopback transport | No |
| 4 Offline CBP simulator, fault-injection tests | No |
| 3b Service-center adapter | **Yes**: their message format, connection details, test account |
| 5 CERT testing | **Yes**: CBP Client Representative, CERT access |
| 6/7 Pilot, general availability | **Yes**: CBP sign-off |

## CBP and service-center onboarding checklist (for each client)
Ask CBP / the Client Representative:
1. Is the client's filer code already authorized for **FTZ (FT/FZ) filing** in ACE, and are we onboarded for CERT?
2. Which ACE CATAIR FTZ and ABI Batch/Block Control versions are current? (Our envelope source is a 2021 CBP draft.)
3. What is the CERT test script for FTZ admissions, corrections, deletions and FZ messages?
4. Is a Service Center/VAN accepted for this filer, and who are the approved ones?

Ask the service center:
1. Do they support the FT/FZ application identifiers and ABI batch control?
2. How do we submit (protocol, endpoint, authentication) and how do responses come back (push, pull, polling)?
3. Pricing, test account, support hours.
4. How are the ACK and CBP application responses delimited, so the parser can split them?

Each client supplies: filer code, sender id / site code, office and port codes, ACE portal access, and an approved contact.

## Open items to settle before phase 3b
- The service center chosen (determines the adapter).
- Whether the client or we hold the service-center account.
- Current CATAIR/ABI versions from CBP.


## Phase 3 as built

**Doorway (app):** `ftz/gateway_api.py`. One machine credential, `FTZ_GATEWAY_TOKEN` (32+ characters, set on the app and the gateway). Without it the whole doorway answers 404. A user session cannot use it and it opens nothing else.
`GET /api/gateway/jobs` leases queued jobs across all clients; `POST /api/gateway/jobs/<company>/<id>/result` reports progress; `POST /api/gateway/responses` records a CBP response.

**Credentials (decision):** the ABI password per client is held only in the gateway's own secret `FTZ_GATEWAY_CREDENTIALS` (`{"acme": {"abi_password": "ABC123"}}`). The app has no field for it, stores nothing and returns nothing; this is stricter than "write-only in the app".

**Job life:** `queued` -> leased -> the gateway reports `sending` BEFORE a batch leaves -> `sent` -> transport answer `acked` / `nak` -> CBP's NF response is recorded against the filing (accepted / rejected / authorized).
- Failure before anything left (cannot connect): `retry` with back-off (30 s doubling, max 1 h), `failed` after `FTZ_GATEWAY_MAX_ATTEMPTS` (default 6).
- Crash or lost connection after sending: the job stays `sent`, is never retried by the gateway, is flagged in the app after an hour, and a person re-queues it only after confirming it did not arrive.
- A job is only handed out for the environment the client has switched on; a PROD job is never leased in test mode. The simulator refuses PROD jobs.
- Kill switches: `FTZ_EDI_KILL=1` on the app (no jobs handed out, none queued); `FTZ_GATEWAY_PAUSED=1` on the gateway; a client switching its mode off.

**Run it locally (simulator, CERT only):**
```
export FTZ_APP_URL=http://127.0.0.1:8214 FTZ_GATEWAY_TOKEN=<same 32+ characters as the app> FTZ_GATEWAY_CREDENTIALS='{"acme":{"abi_password":"ABC123"}}'
python -m edi_gateway --once     # one pass
python -m edi_gateway            # keep running (every FTZ_GATEWAY_POLL seconds, default 15)
```
`FTZ_GATEWAY_JOURNAL=<file>` keeps the batch-to-client map across restarts so a late CBP response is filed under the right client.

**Not deployed.** Running the simulator in production would only produce fake acknowledgements, so no production gateway deployment exists until the service-center adapter (3b) does. The simulator proves the plumbing, never that CBP will accept a filing.


## Specification sources (checked against the PDFs)
| Document | Version used | Checked |
|---|---|---|
| ACE CATAIR FTZ Admission (e214) | 3.1.3, August 2026 (CBP lists it as posted September 14, 2026) | 224 fields match (`tools/verify_catair.py`) |
| ABI Batch and Block Control | Revision 21, March 7, 2023 (labelled DRAFT, states it is final). Rev. 20 renamed "Remote Preparer" to "Preparer"; labels updated | A, B, Y, Z records: 40 fields match |
| Appendix P, e214 error codes | 2.4, July 2026 (219 codes) | `tools/make_appendix_p.py --check` |

Facts from revision 21 that the design relies on:
- FT (admission) and FZ (concurrence / permit to transfer / arrival) are separate application identifier codes, both answered with NF.
- The A and Z records carry a transmission **date** (MMDDYY) only: no time, and **no test/production indicator**. A batch does not say whether it is a test or live filing; that is decided only by where it is sent. This is why CERT and production are kept apart by environment, endpoint and credentials, never by a field in the batch.
- FT and FZ are not among the applications that need a National Broker permit or allow Preparer codes, so those envelope fields stay blank.
- If CBP lists a revision later than 21 (22 or 23), it has not been read yet: obtain that PDF and run `python3 tools/verify_catair.py FTZ.pdf ABI.pdf`.
