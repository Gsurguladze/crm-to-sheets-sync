# CRM to Google Sheets sync (Pipedrive)

> **Demo project.** Everything in this repository runs on fictional sample data (`fixtures/`). No real company, deal or person is included.

Keeps a Google Sheet up to date with the deals in Pipedrive, in two ways:

1. **Scheduled sync.** Run `crmsync sync` every 15 minutes (Task Scheduler, cron). The first run copies every deal; later runs fetch only deals changed since the last run.
2. **Real-time webhooks.** `crmsync serve` receives Pipedrive webhooks, so a won, new or deleted deal shows up in the sheet within seconds.

Custom fields arrive from Pipedrive as 40-character codes and option numbers. The sheet shows their real names and labels ("Lead source: Trade show", "Services: Website, Automation").

![Offline demo run](docs/terminal.png)

![The resulting sheet](docs/sheet.png)

## Try it in 30 seconds (no account, no API key)

Requires Python 3.10 or newer. It uses only the standard library, so there is nothing to install.

```
git clone https://github.com/Gsurguladze/crm-to-sheets-sync.git
cd crm-to-sheets-sync
python -m crmsync demo
python -m unittest discover -s tests -t .
```

The demo runs everything against a local stand-in for the Pipedrive API and writes `output/demo-sheet.csv`:

- a full sync, read in pages and rate-limited once on purpose;
- a salesperson's own "Notes" column, which later syncs leave alone;
- an incremental sync after an edit;
- four webhooks posted to a real local HTTP endpoint (won deal, new deal, a retry of the same event, a deleted deal);
- one webhook request with a wrong password.

## What a client usually asks for, and how it is handled

| Need | How |
|---|---|
| No duplicate rows | Rows are matched on Deal ID and updated in place (upsert). The same deal twice in one batch is written once. |
| Do not overwrite our own columns | Only the columns this tool manages are written. Notes, formulas or dates added by hand to other columns are never touched, even when a new managed column is added. |
| Real-time, not just every hour | Webhook endpoint with HTTP Basic auth. It answers Pipedrive at once and writes to the sheet on a background worker. Pipedrive treats anything slower than 10 seconds as a failure. |
| Pipedrive retries a webhook | Events are de-duplicated by their event ID, so a retry does not apply the same change twice. |
| Deleted deals | The row stays for history and its Status becomes `deleted`. |
| Rate limits | On HTTP 429 the client waits (using `x-ratelimit-reset` when present) and retries. Each run prints how many requests and roughly how many Pipedrive API tokens it used. |
| Custom fields | Option IDs are turned into labels and multi-option fields become lists. Money fields show as `6900 EUR`. A field created later is picked up automatically: unknown fields trigger one metadata refresh. |
| Safe cell values | Text that starts with `=`, `+`, `-` or `@` is stored as plain text, so a deal title can never become a spreadsheet formula (formula injection). |
| Restart-safe | The newest `update_time` is saved in `output/state.json`. `updated_since` is inclusive, so the last deal is read again and left unchanged rather than missed. |

## Run it for real

1. Copy `.env.example` to `.env`.
2. **Pipedrive:** add your company domain (the `yourcompany` in `yourcompany.pipedrive.com`) and your personal API token (Pipedrive's help page "How to find the API token" shows where it is).
3. **Google Sheets:**
   1. In Google Cloud, enable the Google Sheets API, create a service account and download its JSON key. Keep the key file outside this folder.
   2. Put the key's path in `GOOGLE_SERVICE_ACCOUNT_FILE`.
   3. Share the spreadsheet with the service account's email address as Editor.
   4. Set `SHEET_ID` (the long ID in the sheet's URL).
   5. If the tab does not exist yet, it is created with a frozen header row.
4. Run:

```
python -m crmsync sync --full     # first time
python -m crmsync sync            # from then on, on a schedule
```

Without `SHEET_ID` the rows go to `output/deals.csv`, which is useful for a first check.

**Schedule it.**
- Windows: `schtasks /Create /SC MINUTE /MO 15 /TN crmsync /TR "cmd /c cd /d C:\path\to\crm-to-sheets-sync && python -m crmsync sync"`.
- Linux: `*/15 * * * * cd /opt/crm-to-sheets-sync && python3 -m crmsync sync`.

**Webhooks.**
1. Set `WEBHOOK_USER` and `WEBHOOK_PASSWORD`, then run `python -m crmsync serve --host 0.0.0.0 --port 8787`. The endpoint refuses to start without a user and password.
2. Put it behind HTTPS (a reverse proxy, or a tunnel such as Cloudflare Tunnel).
3. In Pipedrive, create a webhook with:
   - event action `*` and event object `deal`
   - version `2.0`
   - your URL ending in `/pipedrive`
   - the same user and password as HTTP auth

Keep the scheduled sync running as well. It catches anything a webhook missed, for example while the server was down.

## Project layout

```
crmsync/
  pipedrive.py      Pipedrive API v2 client: deals, dealFields, stages, cursor paging, 429 retry
  transform.py      deal -> row: custom field names, option labels, stage names
  sheet_plan.py     which cells to write: upsert by Deal ID, manual columns untouched, formula-safe
  targets.py        Google Sheets API v4 target, and a CSV target with the same behaviour
  google_auth.py    service-account sign-in (RS256 JWT) using only the standard library
  sync.py           full / incremental sync and saved state
  webhook.py        webhook endpoint: Basic auth, background worker, de-duplication, deletes
  fake_pipedrive.py offline stand-in for the Pipedrive API, used by the demo and the tests
  cli.py            sync | serve | replay | demo
fixtures/           fictional deals, fields, stages and webhook payloads
tests/              37 tests, offline, about one second
```

## Notes and limits

- **API details** follow Pipedrive's API v2 documentation:
  - the `x-api-token` header
  - `/api/v2/deals` with `updated_since`, `sort_by` and `cursor`
  - `additional_data.next_cursor`
  - the webhook v2 `meta` / `data` / `previous` payload
- **Field metadata:** the documentation does not show a full list response for the field metadata endpoint. The code therefore accepts both the v2 names (`field_code`, `field_name`) and the v1 names (`key`, `name`).
- **Google sign-in:**
  - The RS256 signature is computed in pure Python. A test checks it byte for byte against OpenSSL.
  - The other Google Sheets tests use a simulated Google API.
- **Owner and contact columns:** the sheet shows owner, person and organisation IDs, not names. Looking up names costs extra API calls and is a common add-on per client.
- **Sheets quota:** the Sheets API allows about 60 write requests per minute per user. Each webhook event is one read and one write. For very busy pipelines, batch webhooks or rely on the scheduled sync.

## How it was built

Built with Claude Code (an AI coding agent). I wrote the instructions and reviewed every change. The offline tests above cover every stage.

## Licence

MIT
