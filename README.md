# Avemel Mail Task Tracker

A program that runs on one office PC, reads every email that arrives in the company **catch-all mailbox**, turns the requests in those emails into tasks on each staff member's **personal project tracker**, gives each task a **timeline** (start-by date and due date), and shows managers an **oversight dashboard** on productivity.

```
 catch-all mailbox ──► poller (IMAP / Microsoft 365) ──► classifier ──► scheduler ──► SQLite
                                                        (Claude AI,     (deadline from
                                                         rules backup)   email or workload)
                                                                              │
                         browser on any PC in the office  ◄── dashboard ◄─────┘
```

## What it does

| Requirement | How it works |
|---|---|
| Read staff mail | Reads every staff member's own Microsoft 365 mailbox (Inbox and Sent Items, read-only), or one catch-all mailbox. |
| Parse all staff mail via a catch-all (alternative) | Polls the mailbox every 2 minutes (configurable) over IMAP, or Microsoft Graph for Microsoft 365. Reads `To`, `Cc`, `Delivered-To`, `X-Original-To` so mail to aliases like `accounts@` reaches the right person. Each message is processed once (de-duplicated by Message-ID). |
| Populate a tracker for each staff member based on job description and function | `staff.yaml` lists each person's title, job description, function keywords, aliases and manager. Claude reads each email together with that directory and decides whether it contains work, splits it into tasks, and assigns each one to the person whose job fits. Mail to a shared or unknown address is routed by job function. Newsletters, notifications and FYI mail are ignored. |
| Allocate timelines from the email | A deadline written in the email ("by Friday", "before 20 November", "within 3 working days", "ASAP", "end of month") becomes the due date. With no deadline, the due date comes from priority (urgent 1 day, high 2, normal 5, low 10 working days), pushed out when the person's existing workload won't fit. Each task also gets a **start-by** date from its estimated hours, and is flagged **at risk** when the person's open work is more than the hours left before the due date. Weekends and the public holidays you list are skipped. |
| Company organogram | Import the organogram as a CSV or Excel file (Organogram page, or `import-org`). The "reports to" column builds every team and reporting line; anyone with direct reports becomes a manager automatically. The Organogram page shows the company tree with each person's open task count. |
| Work goes to the manager first, who allocates it without clashes | By default (`routing.mode: manager`) each main task from email lands with the manager of the person whose job fits it. It shows at the top of the manager's **Oversight dashboard** (and their tracker) under **Awaiting allocation**. Every team member is listed with their free hours before the due date (✓ has room, ⚠ would be overloaded), and someone with room is recommended. Allocating to someone who is full stops at a **Workload clash** screen. From there the manager can give the task to a teammate who has room, keep that person and move the due date to when they're free, or override on purpose. If the person an email points at is fully booked, it goes to their manager even in `direct` mode. |
| Assign to a manager, who brings in the team | Any task can be given to a manager. From there the manager can **delegate** it to someone in their reporting line (optionally staying on the task), or keep it and **add team members**. Team members see the task under "Team tasks" on their own tracker and on their timeline. With `routing.mode: manager`, email work goes to the right person's manager first, marked **awaiting delegation**, with that person suggested. |
| Managers monitor tasks | Managers see everyone below them in the organogram (all levels). They can change due dates, priority and estimates, delegate, reassign, add team members and notes, and create tasks for anyone in their reporting line. A team filter on the dashboard narrows the view to one manager's team. Every change is recorded in the task history. |
| Admin rights | The admin sees and edits every task in the company: title, details, priority, due date, estimate, lead and team members. The admin can create tasks for and assign them to anyone, and is the only role that can import the organogram and see the mail log. |
| Productivity dashboard | Per person: open / in progress / blocked / overdue / at risk, completed in the last 30 days, on-time rate, average days from email to completion, and workload against the next 10 working days of capacity, with a red/amber/green status. Plus weekly created-vs-completed throughput, a "needs attention" list and a CSV export. |
| Task completion | Staff update status on their tracker. A reply from the assignee in the same email thread saying the work is done ("done", "sorted", "completed", "has been sent") closes the task automatically. |

Staff sign in and see **only their own** tracker, plus tasks they've been added to as a team member. Managers see their whole reporting line. The admin sees and can change everything.

### Who can do what

| | Staff | Manager | Admin |
|---|---|---|---|
| See own tasks and team tasks they're on; update status; add notes | ✓ | ✓ | ✓ |
| See trackers and dashboard for their reporting line | | ✓ | everyone |
| Create tasks; edit title, details, due date, priority, estimate | | own team | anyone |
| Delegate, reassign, add or remove team members | | own team | anyone |
| Import organogram, see mail log | | | ✓ |

## Try it in two minutes (no mailbox needed)

```bash
pip install -r requirements.txt
python -m mailtracker --staff staff.demo.example.yaml demo
```

Open http://localhost:5000 and sign in as `alex@northstar.demo.test` / `demo1234` (any staff email in `staff.demo.example.yaml` works with that password, so you can see the manager and staff views too). The demo feeds twelve fictional sample emails through the real pipeline and adds eight weeks of synthetic history for the charts.

To see the delegation workflow, run `python -m mailtracker demo --route-via-manager`. Then sign in as `blair@northstar.demo.test` or `casey@northstar.demo.test` to find tasks awaiting delegation.

## Importing the organogram

Use one row per person. `organogram.example.csv` is a full example, and the Organogram page has a blank template to download. Column headings can be in any common form ("Reports to", "Line Manager", "Position", "E-mail" and so on):

| Column | Required | Notes |
|---|---|---|
| name | yes | |
| email | yes | work email; used to sign in |
| title, department | | shown on trackers and the dashboard |
| reports to | | manager's email **or** full name; leave blank for the top of the company |
| job description, functions | | what work belongs to this person; drives email routing (functions are keywords separated by `;`) |
| aliases | | shared mailboxes that land on this person, e.g. `accounts@` (separate with `;`) |
| role | | `admin` for people who should see and edit everything. Anyone with direct reports becomes `manager` automatically. |
| active | | Set true for current employees; omitted new rows default to inactive. |

Import it either way:
- **Organogram page** (admin): upload the file, check the preview (new and changed people are highlighted), then click **Apply import**. It takes effect immediately for routing and access, with no restart needed.
- **Command line:** `python -m mailtracker import-org organogram.xlsx --dry-run` to check, then run it again without `--dry-run`.

People with no work email (yard staff, general workers and so on) can stay in the file with the email cell left blank. They're listed in the import notes and get no tracker. If one of them has direct reports, those reports move up to the next manager.

Set active: true for every current employee in a new import. New rows with active omitted remain inactive, so they cannot sign in or be assigned work.

Your real organogram file and `staff.yaml` contain staff details, so they're in `.gitignore` and stay on the tracker PC, not in the repository.

Importing writes `staff.yaml` and keeps a timestamped backup of the old one. Details left blank in the file keep their current values. People missing from the file are deactivated, but their task history is kept. The import stops on mistakes: an unknown manager, a duplicate email, or a reporting loop.

## Leave and out of office

People who are away get no new work:
- **Outlook automatic replies:** these are picked up every 30 minutes and recorded as leave. This needs the Graph application permission `MailboxSettings.Read`.
- **Booked leave:** staff and their managers can also book leave on the person's tracker page, under *Leave & out of office*.
- **While someone is away:** they count as having no working time. Email work for them goes to their manager to allocate, with a suggested teammate who has room, even when the email came straight from their boss.
- **Cover needed:** open tasks whose lead is away before the due date are listed under *Cover needed* on the manager's dashboard, ready to reassign.
- **Team board:** people on leave show "on leave until…".

## How workload is checked

Each person's capacity between today and a task's due date is the number of working days × `workday_hours`, with weekends and holidays skipped. Their commitment in that window is their share of every open task they're on, as lead or team member. A task's hours are split evenly across its team and pro-rated by how much of its start-to-due span falls in the window, and overdue work counts in full. A person "has room" when the free hours cover the new task's estimate. The same check drives:
- the suggestion on tasks routed from email
- the ✓/⚠ labels and recommendation in every allocation drop-down
- the clash screen for allocating, reassigning, or creating a task by hand
- the "Free (10 days)" column on the dashboard

Keep estimates realistic, because they're what the check uses. Managers can correct the hours on any task.

## Delegation workflow

1. A task lands with a manager. This happens when the AI judges the email is for the manager (approvals, team-wide work, unclear owner), when someone assigns it by hand, or for all email work when `routing.mode: manager` is set.
2. The manager sees it under **Awaiting delegation** on their tracker, with the suggested person pre-selected.
3. They click **Delegate**. They can hand it to someone in their team (keeping themselves on the task team if they like), add more team members, or keep it themselves.
4. The lead and team members all see the task on their trackers and timelines. A "done" reply from any of them in the email thread closes it. If the suggested person replies "done" before the manager delegates, they get the credit.

In `manager` routing mode, work that a manager in the person's reporting line (or an admin) emails to them directly goes straight to that person, because the manager has already chosen who does it.

## Install on the office PC (Windows)

1. Install Python 3.10 or newer from python.org (tick **Add python.exe to PATH**).
2. Copy this folder to the PC, e.g. `C:\MailTracker`, and double-click **`setup_windows.bat`**.
3. Import your organogram: `.venv\Scripts\python -m mailtracker import-org organogram.xlsx` (see [Importing the organogram](#importing-the-organogram)). Alternatively, edit **`staff.yaml`** by hand. The job descriptions and functions are what drive routing, so be specific about what each person handles.
4. Edit **`config.yaml`**: mailbox connection, work hours, holidays, and `routing.mode` (`direct` or `manager`).
5. Set the secrets as Windows environment variables (Start → "Edit environment variables for your account"):
   - `CATCHALL_PASSWORD` (IMAP) or `GRAPH_CLIENT_SECRET` (Microsoft 365)
   - `ANTHROPIC_API_KEY` to enable AI reading (recommended; get one at console.anthropic.com). Without it the program uses keyword rules.
   - `TRACKER_SECRET`: generate once with `python -c "import secrets; print(secrets.token_hex(32))"`, store securely, and reuse across restarts. Production rejects missing, weak or placeholder keys.
6. Give each person a dashboard password:
   ```
   .venv\Scripts\python -m mailtracker set-password casey@northstar.demo.test
   ```
7. After completing production settings, double-click **`start_tracker.bat`** for a local console launch of the production command. With Secure cookies, use the configured Caddy HTTPS address to sign in. The `serve` command requires Waitress and exits with an installation message if it is missing; it never falls back to Flask's development server.

For Windows production startup, use the [Windows service instructions](deploy/install-windows-service.md) to run Waitress and Caddy automatically under restricted service accounts, with restart recovery and persistent logs. Keep the console script for local checks.

For staff access, follow [Sharing with staff](#sharing-with-staff-office-server--vpn-sites): use Caddy HTTPS on port 443 with Waitress bound to `127.0.0.1:5000`. The production `serve` command rejects wildcard and non-loopback bindings. Keep port 5000 closed to remote hosts.

On macOS/Linux the same steps work with `python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt` and `python -m mailtracker serve`.

## Hosting alongside the Avemel intranet (recommended)

The Avemel intranet (`https://intranet-avemel.com`) is built and hosted by LBC-Evolve IT. The tracker can run on the same hosting at its own address, e.g. `https://tasks.intranet-avemel.com`, with a **Tasks** link in the intranet menu. Staff can then use it from any site or from home, not only over the VPN.
- **Sign-in:** if both apps use *Sign in with Microsoft*, one Microsoft session covers both.
- **Hosting requirements:** Python 3.10+, Waitress behind Caddy HTTPS on the chosen address, outbound HTTPS to `graph.microsoft.com`, `login.microsoftonline.com` and `api.anthropic.com`, and [verified online backups](deploy/install-windows-service.md#back-up-the-running-service).
- **Organogram:** the intranet already holds employees and their managers, so the tracker's organogram can be exported from there (CSV/Excel with name, email, title, department, manager) and imported here.

## Sharing with staff (office server + VPN sites)

Avemel's setup is one office network, with Pinetown and Johannesburg joined over VPN. The tracker runs on one always-on Windows PC or server at the office, and everyone opens it in a browser. Nothing is installed on staff PCs.

```
 Staff PC (Durban / Pinetown / JHB) --VPN--> https://tasks.intranet-avemel.com --> office server
                                                                             |-- Caddy (HTTPS, port 443)
                                                                             |-- tracker (127.0.0.1:5000)
                                                                             '-- reads each staff mailbox via Microsoft 365
```

1. **Pick the server.** Use a PC that stays on, with a fixed internal IP, e.g. `192.168.1.20`. Install the tracker as in [Install on the office PC](#install-on-the-office-pc-windows).
2. **Give it a name.** In your internal DNS (the router or Windows DNS server that all three sites use), point `tasks.intranet-avemel.com` at that IP. Check from Pinetown and JHB that `ping tasks.intranet-avemel.com` reaches it over the VPN.
3. **HTTPS is required** for Microsoft sign-in, because Microsoft only redirects back to `https://` addresses. Run [Caddy](https://caddyserver.com) in front of the tracker with `deploy/Caddyfile`. Either:
   - use a real certificate for `tasks.intranet-avemel.com` through your DNS provider (Option A in the file; no warnings anywhere), or
   - use the template's default `tls internal` and push the Caddy service account's root certificate to staff PCs with Group Policy (Option B). For Option A, remove `tls internal` when enabling the DNS-provider TLS block.
4. **Firewall:** allow inbound TCP 443 from office/VPN ranges; allow TCP 80 from those ranges only for Caddy's HTTP-to-HTTPS redirect. Keep port 5000 closed to remote hosts and remove existing allow rules for it. Caddy talks to Waitress on `127.0.0.1`.
5. **config.yaml:** keep `dashboard.host: 127.0.0.1`, `dashboard.port: 5000`, set `dashboard.public_url: https://tasks.intranet-avemel.com`, and `dashboard.behind_proxy: true`. The Caddyfile overwrites `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host`; Waitress trusts one local proxy hop and clears untrusted forwarding headers. Keep both processes on this server and match the upstream port.
6. **Run both as services** so they start with the server (`deploy/install-windows-service.md`).
7. **Tell staff:** "Open https://tasks.intranet-avemel.com and click Sign in with Microsoft." Add it as a browser favourite or Teams tab. Anyone on the organogram can sign in with their normal Avemel account.

It is reachable only on the office network and VPN. Do not port-forward it to the internet.

Production requires `environment: production`, a persistent random `TRACKER_SECRET`, a valid
`TRACKER_HEALTH_TOKEN` (or the credential selected by `health.token_env`), an HTTPS public URL,
and `behind_proxy: true`. Missing, empty or invalid monitoring credentials prevent production
startup. Microsoft login requires complete real tenant/client
configuration and its client-secret environment variable; incomplete settings never enable
password login. Password login in production is explicit opt-in. See the [production session
and configuration policy](deploy/install-windows-service.md) for secret handling and the
default eight-hour idle session timeout. Cookies are Secure, HttpOnly and SameSite=Lax.

Local development remains available through `demo` (Flask's local development server) and
`demo --no-serve` (seed only), which explicitly select the demo database and local password login.
For other local work, use a separate development config with `environment: development`,
`auth: {microsoft: false, password_login: true}`, empty `dashboard.public_url`, and
`dashboard.behind_proxy: false`, then run `serve --development --no-poll`.
`serve --no-poll` without that development flag still enforces production settings.
Offline tests use Flask's test client or a mocked server and require no running proxy or network.

Production `serve` writes bounded JSON logs to `data/logs/application.jsonl` and exposes
`/health` for web, logging and poller monitoring. It requires a dedicated monitoring Bearer
credential from `health.token_env`; unauthorized requests return detail-free HTTP 401.
Only successful fresh polling returns HTTP 200. Starting, disabled, failed/stale polling,
stopped workers and logging failures return HTTP 503; planned web-only operation must be
explicitly reflected in the monitor's maintenance policy. See the [Windows monitoring
and recovery instructions](deploy/install-windows-service.md#application-logs-and-worker-monitoring)
for retention, access permissions, alerting and restart procedures. Logs omit employee data,
message content, credentials, HTTP URLs and arbitrary exception text.

## Microsoft 365 setup (CRM catch-all + Sign in with Microsoft)

Production reads only the central CRM@avemel.com catch-all. Configure Exchange mail flow or journaling so copies of both incoming and outgoing company correspondence arrive in the monitored CRM Inbox. The tracker interprets the original From, To and CC headers; it does not treat CRM as an employee.

1. Register a single-tenant application and configure the HTTPS web redirect URI used by Microsoft sign-in.
2. Store its client secret in the service environment as GRAPH_CLIENT_SECRET.
3. For mailbox ingestion, use read-only application Mail.Read, scoped only to CRM with Exchange Online RBAC for Applications. Do not leave a tenant-wide Entra Mail.Read grant alongside the scoped assignment. Do not grant Mail.ReadWrite, Mail.Send or MailboxSettings.Read for CRM ingestion. Microsoft User.Read delegated permission is separate and is used only by staff sign-in.
4. Configure:
   ```yaml
   environment: production
   mail_source: graph_delta
   graph:
     tenant_id: <tenant-guid>
     client_id: <application-guid>
     client_secret_env: GRAPH_CLIENT_SECRET
     exclusive_mailboxes: [CRM@avemel.com]
     folders: [inbox]
     backfill_days: 1
     domains: [avemel.com]
     extra_mailboxes: []
     sync_out_of_office: false
   auth:
     microsoft: true
     password_login: false
   ```
   Choose the initial backfill window deliberately. Messages older than the persisted initial cutoff are ignored, including during delta resynchronization.
5. Verify the Exchange scope contains only CRM. Keep the mail-flow rule and configured folder aligned: this example assumes both incoming and outgoing copies appear in CRM Inbox.

Read behavior: graph_delta uses Graph delta cursors and GET-only mailbox requests. Staff mailbox discovery and extra_mailboxes expansion are disabled in this mode. Legacy graph_mailboxes and graph modes remain for compatibility; they do not provide the CRM-only read-only delta configuration above.

Sign-in and assignment: Microsoft sign-in maps a user's email, UPN or alias to an active organogram entry. Staff records supply job descriptions, functions, roles and reporting links for assignment and authorization; they are not mailbox discovery inputs in graph_delta mode. Keep the directory current and set active status explicitly.

Operational note: a poll also processes stored pending emails. Validate routing with synthetic messages in an isolated development database before enabling production polling. Claude classification remains gated on approved billing and credential setup.

## Commands

```
python -m mailtracker init                    # create database, load staff.yaml
python -m mailtracker set-password EMAIL      # dashboard login
python -m mailtracker serve                   # dashboard + continuous polling
python -m mailtracker serve --no-poll         # dashboard only
python -m mailtracker import-org FILE [--dry-run]   # organogram CSV/Excel -> staff.yaml
python -m mailtracker check                   # go-live check: Microsoft 365 access per mailbox
python -m mailtracker poll                    # read the mailbox once
python -m mailtracker import mails/*.eml      # process saved .eml files (testing / backfill)
python -m mailtracker demo [--route-via-manager]   # sample data
```

Re-import the organogram whenever people join, leave or move teams. If you edit `staff.yaml` by hand, restart afterwards. People removed are deactivated, but their history is kept. Existing databases are upgraded automatically on start.

## About the AI

With `ANTHROPIC_API_KEY` set, each email goes to Claude (`claude-opus-5-5`, configurable in `config.yaml`) along with the staff directory. Claude returns structured JSON: whether the email is actionable, the tasks, the assignee (always one of your staff), priority, deadline, the words in the email that set the deadline, and an hours estimate. The staff directory part of the prompt is cached, which keeps cost down. Effort defaults to `low`, which is enough for triage. If the API is unreachable or declines a message, that email falls back to the keyword rules, so nothing is lost. The engine used for each email is shown in the Mail log.

Email content is sent to Anthropic's API for this. Check that fits your data-protection obligations. Set `ai.enabled: false` to keep everything on the PC (rules only).

## Privacy and staff notice

This program reads all staff email. Before switching it on, tell staff in writing what is monitored and why, and check your obligations under local law (in South Africa: POPIA and RICA; elsewhere GDPR or similar). Limit admin accounts to people who need them. The database (`data/tracker.db`) holds email bodies, so keep the PC encrypted (BitLocker) and backed up.

## Project layout

```
mailtracker/
  sources.py      IMAP and Microsoft Graph connectors
  mailparse.py    MIME parsing, recipient headers, quoted-reply stripping, bulk-mail detection
  classifier.py   Claude classifier + keyword rules fallback, staff directory routing
  org.py          organogram CSV/Excel import, validation, reporting-line helpers
  scheduling.py   deadline extraction, working-day calendar, due/start-by/at-risk allocation
  pipeline.py     store email -> classify -> route (direct / via manager) -> create tasks -> close finished ones;
                  delegation and team-member helpers
  web.py          dashboard, trackers, task pages, permissions, CSV export
  templates/      HTML
  demo.py         sample emails
tests/            pytest suite (python -m pytest)
```
