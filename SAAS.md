# Running FTZ Control as a subscription service (multi-client)

Several client companies use one installation. Each client's records live in **their own database** (a file on SQLite, a schema on
PostgreSQL), so the application can only ever open one client's data at a time. User accounts, sessions, plans and subscription
status live in a separate **platform** database.

## Who is who

| Person | Where they sign in | What they can do |
|---|---|---|
| **Platform administrator** (you, the vendor) | company code `platform` | Clients console only: create clients, change plan/status/seats/dates, support actions on accounts. **Cannot open any client's records.** |
| **Client administrator** | the client's company code | Everything inside their own company, including their users and user groups. |
| **Client staff** | the client's company code (or email) | The screens their user group allows: Compliance officer, Warehouse, Accounts / sales, Standard user, Auditor (read-only). |

Users sign in with **company code + user name + password**. An email address works without a code. While the platform has only one
client, the code is optional (so existing logins keep working).

## Plans and subscription status (edit `PLANS` in `ftz/tenancy.py`)

| Plan | Seats | Includes |
|---|---|---|
| Starter | 5 | core zone work, invoices |
| Professional | 25 | + CATAIR filing, integrations / API tokens |
| Enterprise | unlimited | everything |

A client's **status** is trial, active, past due, suspended or canceled. A trial past its end date is *expired*. An active client past its
*paid-up-to* date is *past due* for 7 days (people can work, with a warning), then *suspended*. Expired, suspended and canceled clients
cannot sign in and anyone already signed in is signed out immediately; their data is kept untouched. Seat limits and plan features are
enforced by the server. There is no payment-provider connection yet: you record payments by setting **Paid up to**.

## One-time set-up (platform administrator account)

Set these in your host's secrets (Fly.io: `fly secrets set ...`), then restart. The account is created only if no platform administrator exists:

```
FTZ_PLATFORM_USER=<your platform user name>
FTZ_PLATFORM_PASSWORD=<a long unique password>
FTZ_PLATFORM_EMAIL=<optional>
```
Optional: `FTZ_ORG_NAME` / `FTZ_ORG_SLUG` name the first client (default "Globlexus Group" / `globlexus`, the existing database).

## Onboarding a client

1. Sign in with company code `platform`. Open **Clients**, press **+ New client**.
2. Enter the name, a company code, the plan, trial length and the first administrator. Press **Create client** and copy the sign-in details to the client.
3. The client's administrator signs in, changes the password, turns on two-factor, creates their users under **Users**, and enters their company details under **Sales > Invoices > Invoice settings**.

## Upgrading an existing installation (once)

*SQLite:* nothing to do. On first start the platform database (`platform.db`, next to `FTZ_DB`) is created, the existing database becomes the first
client, and its user accounts are copied across.

*PostgreSQL / Supabase (production):* the app's database role has no DDL rights, so the platform layer is installed by migration:

1. Apply `supabase/migrations/20261211000000_platform.sql` as the database owner (Supabase SQL editor, or the Supabase MCP).
   It creates schema `platform`, the provisioning functions, and the protections. It does not touch existing data.
2. Deploy the new release (`git pull origin main`, `fly deploy`). On start it registers the existing `public` schema as the first client
   and copies its user accounts into `platform.users`. Existing sessions end; everyone signs in again.
3. After any later release that changes the client tables, re-apply the generated `*_ftz_schema.sql` / `*_platform.sql` and run, as owner:
   `SELECT platform.migrate_tenants();` to bring every client's schema up to date.

The legacy `users`, `sessions` and `reset_tokens` tables stay in the first client's database, unused, and are excluded from backups.
Remove them yourself when you are satisfied: `DROP TABLE public.users, public.sessions, public.reset_tokens;`

## Security model in one paragraph

Clients are separated by database, not by a filter on every query, so a missing `WHERE` cannot leak another client's rows. A signed-in
person carries one `org_id`; every account action checks the target belongs to the same client; integration tokens carry the company
code (`ftz_<code>.<secret>`) so they only ever open their own client's database. The application's database role can call exactly one
function to create a client's schema (`platform.provision_tenant`), which only accepts a correctly formed schema name and uses stored
DDL the role cannot edit. Backups contain one client's data and no accounts.
