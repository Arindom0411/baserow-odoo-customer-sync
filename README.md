# Baserow → Odoo Customer Sync

Copies **approved** customers from a Baserow table into Odoo as contacts, then writes the Odoo customer ID and sync result back to Baserow. It is safe to run repeatedly: customers that are already synced are skipped, and existing Odoo customers are linked rather than duplicated.

## Highlights

- **No duplicates:** checks Odoo by email and company name before creating anything.
- **No guessing:** ambiguous matches are flagged *Manual review required* for a person to decide.
- **Safe on network failures:** lookups are retried with increasing delays; an uncertain create is searched for, never blindly repeated.
- **Built for unattended runs:** dry-run mode, single-instance lock, rotating logs, clear exit codes and Windows failure notifications.
- **Tested offline:** the unit tests need no credentials and make no network calls.

```mermaid
flowchart LR
    A[Approved row in Baserow] --> B{Already in Odoo?}
    B -->|One clear match| C[Link existing contact]
    B -->|Unclear match| D[Flag for manual review]
    B -->|No match| E[Create contact]
    C --> F[Write Odoo ID and status to Baserow]
    E --> F
```

## Contents

| File | Purpose |
|---|---|
| `sync_customers.py` | The sync script |
| `test_sync_helpers.py` | Offline tests (no network calls, no credentials needed) |
| `requirements.txt` | Python packages |
| `.env.example` | Configuration template — copy to `.env` |
| `register_scheduled_task.ps1` | Optional: creates a Windows Task Scheduler job |

## Requirements

- **Windows** (the single-instance lock uses a Windows file lock)
- **Python 3.10+** (tested on 3.13)
- A **Baserow** database token with read and update access to the customer table
- An **Odoo** user and API key allowed to read and create Contacts (`res.partner`)

## Setup

### 1. Prepare the Baserow table

Create a table with these columns. Upper/lower case and extra spaces do not matter (`Odoo Id` works for `Odoo ID`), but the spelling must match. The same applies to the options. Extra columns are ignored.

| Column | Type |
|---|---|
| Company Name | Single line text |
| Email | Email |
| Phone | Single line text |
| Street | Long text |
| City | Single line text |
| State | Single line text |
| Postal Code | Single line text |
| Country | Single line text |
| Status | Single select with the option `Approved` (add others, such as `Pending`, as you like) |
| Odoo ID | Number |
| Sync Status | Single select with the options `Synced` and `Failed` |
| Sync Error | Long text |

Every run checks the table first. If a column or option is missing, it stops, says which one, and changes nothing.

### 2. Install and configure

Download the project, then open PowerShell in its folder:

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
```

Fill in `.env`:

| Setting | Meaning |
|---|---|
| `BASEROW_TOKEN` | Baserow database token (Settings → Database tokens) |
| `BASEROW_TABLE_ID` | ID of the customer table (from its URL) |
| `ODOO_URL` | e.g. `https://yourcompany.odoo.com` (no trailing path) |
| `ODOO_DATABASE` | Odoo database name |
| `ODOO_USERNAME` | Odoo login (email) |
| `ODOO_API_KEY` | Odoo API key (Odoo → My Profile → Account Security → New API Key) |

The other settings have sensible defaults. `.env` contains secrets — never email it or commit it to version control.

Check the installation (offline, makes no API calls):

```powershell
python -m unittest -v test_sync_helpers.py
```

## Running

**Always start with a dry run.** It reads Baserow and Odoo and logs exactly what it *would* do, without creating or changing anything:

```powershell
python .\sync_customers.py --dry-run
```

Review the summary and `logs\sync.log`. In a dry run the summary says "would be created" and "would be linked", because nothing has been changed yet. When it looks right, run for real:

```powershell
python .\sync_customers.py
```

A summary is printed at the end of every run:

```
Customer sync run summary:
Total records fetched: 11
Not approved: 1
Already synced: 6
New customers created: 1
Existing customers linked: 0
Recovered after uncertain create: 0
Failed records: 3
Manual review required: 0
Baserow update failures: 0
```

## How each row is handled

Rows are processed in this order; the first rule that applies wins.

1. **Status is not `Approved`** → skipped, left untouched.
2. **Sync Status is `Synced`** → skipped (already done).
3. **Sync Error starts with "Manual review required"** → skipped until a person clears the Sync Error field.
4. **No Company Name** → marked *Failed*: "Company Name is required." Only approved rows are checked, so a draft row with a blank name is never touched.
5. **Look for an existing Odoo customer** (prevents duplicates):
   - Email matches **exactly one** Odoo contact **with the same company name** → that contact is linked.
   - Email matches exactly one contact but the **company name is different** → *Manual review required* (a shared email does not prove it is the same company).
   - Email matches **several** contacts → *Manual review required*.
   - Otherwise, company name matches exactly one top-level Odoo contact → linked, **unless** both records have an email address (then *Manual review required*, because they may be different companies).
   - Company name matches several contacts → *Manual review required*.
   - Matching ignores upper/lower case but is otherwise exact.
6. **No match** → a new Odoo contact is created with name, email, phone, street, city, postal code, and country/state when given. It is requested as a company; on Odoo 20 it is created as an individual unless it has a VAT number (see *Known limitations*).
   - Country and State must match the **Odoo name** (e.g. `India`, `United States`). Upper/lower case does not matter, but spelling does. Otherwise the row is marked *Failed* and nothing is created.
7. **Success** → Baserow gets the Odoo ID, Sync Status = *Synced*, Sync Error cleared.

### If Odoo stops responding while creating a customer

Odoo may have created the customer even though no reply came back. The script **never retries the creation blindly**. It searches Odoo for the customer instead:

- Found exactly → linked and counted as "Recovered after uncertain create".
- Not found or ambiguous → *Manual review required*. Check Odoo by hand, then clear the Sync Error field to let the next run retry.

Read-only lookups (searches) are retried automatically with increasing delays on timeouts, connection errors, HTTP 429 and HTTP 5xx.

## Fixing failed rows

| Sync Error says | What to do |
|---|---|
| `Company Name is required.` | Fill in Company Name. Next run retries automatically. |
| `Country 'X' was not found in Odoo.` | Use the country's Odoo name, spelled the same way. Next run retries. |
| `State 'X' was not found for country 'Y'.` | Use the Odoo state name for that country, spelled the same way. |
| `Manual review required: multiple Odoo customers match …` | Merge or correct the duplicate contacts in Odoo, then **clear Sync Error**. |
| `Manual review required: email matches an Odoo customer with a different company name` | Same company, different spelling → correct the name in Baserow or Odoo so they match. Different companies → give the row its own email. Then clear Sync Error. |
| `Manual review required: company name matches … both records have email addresses` | Decide whether it is the same company. If yes, enter the Odoo ID and set Sync Status to *Synced*; if no, rename one. Then clear Sync Error. |
| `Manual review required: Odoo customer creation outcome is uncertain …` | Search Odoo for the customer. If it exists, enter its ID and set *Synced*. If not, clear Sync Error to retry. |
| `Customer duplicate lookup failed` / `Country lookup failed` | Temporary Odoo problem. Next run retries automatically. |
| `Odoo customer creation failed: …` | Odoo rejected the data (message says why). Fix the row; next run retries. |

Rows marked *Failed* (other than manual review) are retried on every run.

## Scheduling (optional)

`register_scheduled_task.ps1` creates a Windows Task Scheduler job that runs the sync from this folder. Do a successful manual run first.

```powershell
# Daily at 07:00
.\register_scheduled_task.ps1 -At 07:00

# Every 2 hours, starting 07:00
.\register_scheduled_task.ps1 -At 07:00 -EveryHours 2

# Trial schedule that only does dry runs
.\register_scheduled_task.ps1 -At 07:00 -DryRun
```

If PowerShell blocks the script, run it once with `powershell -ExecutionPolicy Bypass -File .\register_scheduled_task.ps1 -At 07:00`.

If a scheduled run does not complete (exit code 1), a Windows notification appears. Failed rows (exit code 2) do not trigger it; those are shown in Baserow. For a manual run, add `--notify` to get the same notification.

The task runs **only while you are logged in**. To run when logged out, open Task Scheduler → *Customer Sync* → Properties → *Run whether user is logged on or not*.

Only one sync can run at a time. A second copy started while one is running exits immediately with code 1 and the message "Cannot acquire lock".

### Exit codes

Task Scheduler shows these as **Last Run Result**:

| Code | Meaning |
|---|---|
| `0` (0x0) | Run completed, every processed row succeeded. |
| `2` (0x2) | Run completed, but at least one row failed or needs manual review — check Baserow. |
| `1` (0x1) | Run did not complete (Odoo login failed, Baserow unreachable, table not set up correctly, lock held, or unexpected error) — check the log. |

## Logs

`logs\sync.log`, next to the script. It rotates at 5 MB and keeps 5 old files (`LOG_MAX_BYTES`, `LOG_BACKUP_COUNT`). Set `LOG_LEVEL=DEBUG` for more detail.

The log contains company names and email addresses — treat it as business data. It never contains the token, API key or password.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Exit 1, log says "Odoo authentication failed" | Wrong `ODOO_DATABASE`, `ODOO_USERNAME` or `ODOO_API_KEY`, or the API key has expired. The log line gives the reason. If it worked before, create a new API key in Odoo and update `.env`. |
| Exit 1, "Baserow request failed … 401" | `BASEROW_TOKEN` is wrong or has no access to the table. |
| Exit 1, "Baserow request failed … 404" | Wrong `BASEROW_TABLE_ID`. |
| "Cannot acquire lock" | Another sync is still running. Wait, or check Task Manager for a stuck `python.exe`. |
| "Cannot open lock file" | No write permission to the script folder. |
| Exit 1, "The Baserow table is not set up correctly" | A column or option is missing, renamed or of the wrong type. The message names it; see *Prepare the Baserow table*. |
| No log file appears | The task's working folder is wrong, or `LOG_DIR` points elsewhere. |

## Known limitations

- **One-way and create-only.** Changes made in Baserow after a row is *Synced* are not copied to Odoo, and existing Odoo customers are never modified. Deleting a row in Baserow does not touch Odoo.
- **Contact people are not synced.** Only the customer record is created.
- **Baserow cloud only.** The script uses `api.baserow.io`, not self-hosted Baserow.
- **Company vs. individual on Odoo 20:** the script asks Odoo to create each customer as a company (`is_company = True`). Older Odoo versions honour this. In Odoo 20, *Is a Company* is read-only and is set automatically from the **Tax ID (VAT)**: a contact with a VAT number is a company, one without is an individual. The Baserow table has no VAT field, so on Odoo 20 customers are created as individuals. Adding a VAT number to the contact in Odoo makes it a company.
- Windows only (because of the lock file).
