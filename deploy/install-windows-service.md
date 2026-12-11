# Run the tracker as a Windows service

Use Waitress behind the Caddy HTTPS reverse proxy on WTS01 (10.0.0.9). Install the required
dependencies with `setup_windows.bat` (or `.venv\Scripts\python.exe -m pip install -r requirements.txt`).
`serve` requires Waitress and fails clearly when it is unavailable; it never starts Flask's
development server. Set these values in the active `config.yaml` before sharing with staff:

```yaml
environment: production
auth:
  microsoft: true
  password_login: false
dashboard:
  host: 127.0.0.1
  port: 5000
  public_url: https://tasks.intranet-avemel.com
  behind_proxy: true
  secret_key_env: TRACKER_SECRET
  session_lifetime_minutes: 480
```

Generate a session signing key once using
`.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"`, store it in
the protected `TRACKER_SECRET` service environment, and reuse it across restarts and restores.
Never commit the value. Production rejects absent, short, low-diversity, repeated or recognised
placeholder keys; no automatic random fallback is allowed. Key rotation signs everyone out.
`secret_key_env` may name another protected environment variable. There is no inline key in YAML.

Session cookies use distinct versioned HMAC signing namespaces for production, development
and demo. Cookies from one environment are rejected in the others even if the same underlying
key, cookie name and hostname were accidentally configured. The `demo` command explicitly
selects the demo namespace; `serve --development` selects a non-production namespace even
when given a production config. This isolation applies to every Flask session read and write,
including OAuth state and CSRF session data. Use different secrets for each environment as
well: namespace separation prevents cookie replay, not compromise of a shared underlying key.
Deploying this change invalidates earlier session cookies and in-progress sign-ins once;
users must sign in again. Subsequent restarts with the same environment/key preserve sessions.

The production `serve` command enforces this policy even if the config says development.
Selected Microsoft login requires real non-zero tenant/client GUIDs and the environment
credential named by `graph.client_secret_env`. Missing settings fail startup; they never
enable password login. Local passwords in production require explicit `auth.password_login: true`;
production config does not inherit the development password-login default. Configure at
least one login method. Startup diagnostics name fields without printing keys or credentials.

HTTPS `dashboard.public_url` must be the public origin only (no credentials, path, query or
fragment) and match Caddy and the registered callback. Production requires `behind_proxy: true`.
Session cookies are Secure, HttpOnly and SameSite=Lax, preserving the Microsoft top-level
GET callback. Successful logins use permanent cookies with an explicit idle timeout (default
480 minutes, configurable from 1 to 1440); activity refreshes that timeout. Logout clears the
session. CSRF form tokens retain their separate one-hour lifetime. Keep the same session key
through a restore only if policy allows existing sessions to continue; otherwise rotate it.

For local development, use a separate config with `environment: development`,
`auth: {microsoft: false, password_login: true}`, an empty public URL and `behind_proxy: false`,
then run `serve --development --no-poll`. This still uses loopback Waitress. `demo` explicitly
uses the local development policy, sample database and demo passwords, even when supplied a
production config. Neither development switch belongs in the NSSM service command.

`serve` accepts loopback IP addresses only (`localhost` maps to `127.0.0.1`). Keep the
default IPv4 address so it matches the supplied Caddy upstream. If deliberately using `::1`,
update Caddy's upstream to `[::1]:5000` too. Do not expose the Waitress port directly.

Edit `deploy\Caddyfile` to use the same hostname. The template uses `tls internal`; distribute
the root CA from the **Caddy service account's** data directory to managed clients before use.
Alternatively remove `tls internal` and enable the documented DNS-provider TLS block using
the matching Caddy build and a protected DNS token. Keep the Caddy service identity and its
data directory stable so certificates and the internal CA survive restarts.

The Caddyfile overwrites `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host` with
values from the incoming connection. With `behind_proxy: true`, Waitress trusts those headers
from exactly one proxy on the configured loopback address and clears untrusted forwarding
headers. The existing Flask proxy middleware uses that single hop. Enable this setting only
behind the local Caddy proxy; do not chain another proxy without reviewing trust settings.

Run Python and Caddy directly through [NSSM](https://nssm.cc/download), rather than wrapping
the interactive `start_tracker.bat`. From an elevated administration console:

```bat
nssm install AvemelTracker "C:\Apps\AvemelTaskTracker\.venv\Scripts\python.exe" -m mailtracker --config C:\Apps\AvemelTaskTracker\config.yaml serve
nssm set AvemelTracker AppDirectory C:\Apps\AvemelTaskTracker
nssm set AvemelTracker AppEnvironmentExtra GRAPH_CLIENT_SECRET=... ANTHROPIC_API_KEY=... TRACKER_SECRET=... TRACKER_HEALTH_TOKEN=...
nssm set AvemelTracker Start SERVICE_AUTO_START
nssm set AvemelTracker AppExit Default Restart
nssm set AvemelTracker AppRestartDelay 5000

nssm install AvemelTrackerCaddy "C:\Apps\AvemelTaskTracker\caddy.exe" run --config C:\Apps\AvemelTaskTracker\deploy\Caddyfile
nssm set AvemelTrackerCaddy AppDirectory C:\Apps\AvemelTaskTracker
nssm set AvemelTrackerCaddy Start SERVICE_AUTO_START
nssm set AvemelTrackerCaddy AppExit Default Restart
nssm set AvemelTrackerCaddy AppRestartDelay 5000
```

Before starting either service, set dedicated restricted accounts in each service's **Log On**
tab; NSSM's installation defaults must not leave them running as LocalSystem. Grant **Log on
as a service**, read/execute access to the application, and write access only where needed:
tracker database/WAL, staff import files, backups and logs; Caddy certificate/data storage and
logs. Protect configuration and service secrets with NTFS ACLs. Configure NSSM stdout/stderr
files and rotation in its I/O/File rotation tabs, and monitor repeated startup failures.

Windows Defender Firewall should allow TCP 443 to Caddy only from office/VPN ranges. Allow
TCP 80 from those ranges for Caddy's HTTPS redirect; do not serve application pages over HTTP.
Remove any inbound allow rules for TCP 5000/Python and keep remote access to port 5000 blocked
on all profiles. Do not port-forward the server from the internet. Allow required outbound
HTTPS for mail/AI and certificate issuance as appropriate to the chosen TLS mode.

Start and inspect both services:

```bat
nssm start AvemelTrackerCaddy
nssm start AvemelTracker
nssm status AvemelTrackerCaddy
nssm status AvemelTracker
```

Secrets set with `AppEnvironmentExtra` are stored in the registry, readable by administrators only.
Keep placeholders out of the actual service settings and grant access only to the intended
administrators/service identities. Test deployment under the configured accounts: trusted
HTTPS from a staff PC; HTTP redirects to HTTPS; direct port 5000 is unreachable remotely;
generated redirects keep the public HTTPS host; certificates persist; services survive logoff
and reboot and restart after a controlled process failure. These checks require a real server
and are separate from the offline startup tests. Local development can use `demo`; offline
tests require no installed Windows service, Caddy, DNS or certificates.

## Application logs and worker monitoring

`serve` writes UTC-timestamped JSON lines to `C:\Apps\AvemelTaskTracker\data\logs\application.jsonl`
by default, and the same safe format to stderr for NSSM capture. Configure a different local
directory with `logging.directory`; relative paths resolve against `C:\Apps\AvemelTaskTracker`. Defaults
are `logging.max_bytes: 5242880` (5 MiB) and `logging.backup_count: 5`: one active file and
five older generations, approximately 30 MiB total. Retention must be positive and bounded;
startup fails clearly when log files cannot be opened. Use one tracker service per log directory;
the rotating handler is thread-safe, not a multiprocess shared-file writer.

Events cover application startup/shutdown, worker lifecycle, poll start/completion/failure,
message failures, source access failures and health transitions. Fields contain timestamp,
severity, component, an allowlisted event, numeric counts/timings and safe exception type/code
location where available. Arbitrary messages, exception text, tracebacks, request URLs,
headers, mailbox addresses, employee names and message bodies are omitted. `--verbose` adds
safe DEBUG events without enabling HTTP payload logging. Interactive administration commands
can still intentionally display staff data; protect their console output separately.

Grant the tracker account write/modify access to the log directory; restrict read access
to authorised administrators and monitoring accounts. Preserve restrictive ACLs on rotated
files, protect collected/off-server logs, and monitor disk capacity. A runtime write failure
emits the static JSON `logging_failed` event to stderr and marks health degraded; fix storage
and restart the service to clear this sticky failure indicator. Keep the documented NSSM
stdout/stderr rotation enabled too; application rotation does not bound NSSM capture files.
Apply a separate enforced retention/quota policy to NSSM captures (for example retain five
generations with scheduled housekeeping); do not leave unlimited rotated captures on disk.

`GET /health` returns minimal JSON containing `web`, `logging` and `worker` status, UTC last
activity/success/failure timestamps and cycle/failure counts. It makes no database or Microsoft
calls and returns `Cache-Control: no-store`. Every request requires a dedicated monitoring
credential in `Authorization: Bearer <credential>`. Generate it once using
`.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"` and provision
the same value securely to the tracker service and authorised monitoring account. The service
reads the environment variable named by `health.token_env` (default `TRACKER_HEALTH_TOKEN`)
at startup. Keep this credential distinct from session/Microsoft keys and out of YAML/source
control. It must contain 32 to 256 random ASCII characters without whitespace. Rotation requires
updating both ends and restarting the tracker. Production startup requires a valid credential:
missing, empty or invalid values fail before the database, web server or polling worker starts,
with a safe diagnostic naming the setting rather than its value. `health.token_env` may select
another protected environment variable. Development/demo behavior is unchanged: an absent
credential denies all health access with HTTP 401; an invalid configured value fails startup.

The application compares fixed-length SHA-256 credential digests in constant time. Browser
sessions, admin roles, loopback addresses and all forwarded/alternate authentication headers
grant no exception. Caddy passes the original Authorization header unchanged and strips
shadow authorization headers; it must never inject a shared credential for anonymous callers.
Missing/invalid credentials return HTTP 401 with only a generic Unauthorized error. No worker
state is inspected or exposed before authorization. Query strings are rejected; never put a
credential in URLs, command arguments, transcripts, proxy debug/header logs or diagnostics.
The existing safe JSON formatter omits credentials/headers even in verbose mode. Keep the
office/VPN firewall restrictions as additional defence, not as the health access-control policy.

Successful authenticated responses expose no configuration, paths, exception messages or
staff data. This machine-to-machine GET needs no employee login or CSRF token and does not
change existing browser authentication or CSRF protection.

HTTP 200 means polling has completed successfully, is fresh, is enabled, and logging is working.
All other authenticated readiness states return HTTP 503, with the explicit state in JSON:
`starting` before the first success; `disabled` for intentionally disabled polling; `stopped`
after expected shutdown; `terminated` for unexpected worker death; `stale` for overdue activity;
`degraded` after a poll failure; and `logging_failed` when log writes fail. There is no HTTP 200
startup grace or web-only fallback. `web: ok` only means the web process answered the request.

`serve --no-poll` and app factories without an attached worker explicitly report
`worker.enabled: false`, `worker.status: disabled` and HTTP 503. For planned maintenance or
an intentional web-only deployment, explicitly configure the monitor to expect that disabled
state and suspend email-readiness alerts; never interpret it as healthy email polling.

From an authorised Windows monitoring account, query `https://tasks.intranet-avemel.com/health`
every minute using the trusted Caddy certificate and a credential from the account's protected
secret store/environment. For example, without putting its value in a URL or argument:

```powershell
$monitorHeaders = @{ Authorization = 'Bearer ' + $env:TRACKER_HEALTH_TOKEN }
Invoke-RestMethod -Uri 'https://tasks.intranet-avemel.com/health' -Headers $monitorHeaders
```

Handle HTTP 401 as a credential/configuration failure without retrying with browser cookies
or bypassing access checks. Alert on connection/TLS failures, HTTP 503 outside an explicitly
planned startup/maintenance window, unexpectedly disabled polling, or missing fresh results.
During startup, allow at most the configured stale threshold, while recording it as not ready.
By default the
threshold is `max(300, 3 * poll_seconds)` seconds; override `health.stale_seconds` only with an
integer greater than `poll_seconds`, allowing enough time for the largest expected batch.
Staleness uses a monotonic clock and detects stalled work even when the worker thread lives.
Health and counters are process-local and reset on restart; retain monitoring history off-server.

For an alert, inspect recent safe events and the last success timestamp. Check disk space,
log ACLs, service credentials/permissions, network reachability and the Microsoft/AI service
status without copying credentials, message payloads or tokens into diagnostics. A failed
poll is retried on the existing interval; message acknowledgement and cursor advancement
still depend on successful processing. Correct persistent failures, then restart the tracker
with NSSM if required and confirm a new successful cycle. A dead worker leaves the web process
running with HTTP 503; external monitoring must alert and arrange a controlled service restart.
A stale cycle is not forcibly killed: an in-flight network call can delay normal shutdown/join.
If a service cannot stop, collect the safe health/log timestamps and escalate before forcing
termination; retry/deduplication and the verified-backup procedures protect recovery.

## Back up the running service

Use the online backup command; copying the live `tracker.db` can omit committed WAL data.
From `C:\Apps\AvemelTaskTracker`, run:

```powershell
.\.venv\Scripts\python.exe -m mailtracker --config C:\Apps\AvemelTaskTracker\config.yaml backup --destination <approved-off-server-backup-path>
```

The destination is a directory, created if needed. Alternatively set
`backup_directory: <approved-off-server-backup-path>` in `config.yaml` and omit `--destination`.
Relative destination paths resolve against the project directory. Destinations must be
ordinary directories: files, live database/sidecar paths (including absent `-wal`, `-shm`,
and `-journal` paths), and symlinks/junctions anywhere in their ancestry are rejected.
Existing ordinary backup directories and new nested directories are supported. Keep the
destination and its parents writable only by trusted accounts; do not change their paths
while a backup runs.

Each run writes a unique `.tracker-*.partial` staging file in the destination. After all
verification and connection closure, an atomic hard link publishes the UTC-timestamped
`tracker-*.db` without replacing an existing file, even under concurrent attempts.
Use a filesystem supporting hard links (such as NTFS); unsupported filesystems fail safely.
The command opens the source read-only, uses SQLite `Connection.backup()`, and
requires the current application ID, schema version 3 and exact current schema
fingerprint. It checks `PRAGMA integrity_check`, `PRAGMA foreign_key_check`, and
stored cursor state. Unmarked, historical, damaged, incomplete and unsupported
databases are rejected; matching a historical fingerprint does not make a
damaged current database eligible. It does not load staff, poll mail, migrate
the database or change authentication. A missing source fails.

Only use a backup after the command exits successfully and prints `Verified backup:`.
A normal error removes staging files. A machine/process crash before publication can leave
only `.partial` staging files, never an incomplete final `tracker-*.db`; discard abandoned
staging files only when no backup job is running. A crash after publication can leave both
a verified final file and its staging link. Completed backups
are standalone databases; do not copy live `-wal`/`-shm` files into the backup set.

The production configuration sets `backup_retention: 30`. Each successful CLI run verifies
the new snapshot, then prunes only older, verified files matching the exact
`tracker-YYYYMMDDTHHMMSSffffffZ.db` naming pattern. A cross-process lock serializes backup
and retention operations. Nonmatching files, corrupt matching files, and snapshots with
SQLite sidecars are preserved. The operation refuses to start when free space is below the
greater of 50 MiB or twice the database file size.

On DEV01, install the daily 02:00 local-time task from an elevated PowerShell prompt with:

```powershell
Set-Location C:\Apps\AvemelTaskTracker
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deploy\install-daily-backup-task.ps1
```

The task uses the built-in `NT AUTHORITY\LOCAL SERVICE` scheduled-task service-account
logon because the dedicated tracker account lacks batch-logon rights. It needs read-only
access to the data directory/files and Modify access only to `data\backups`. No password is
stored. The task starts after missed runs, retries failures three times at 15-minute
intervals, and ignores overlapping instances. Task Scheduler Operational history records
result codes. The runner appends CLI output and exit status to
`data\backups\backup-task.log`. The one-time `-ExecutionPolicy Bypass` applies only to that
installer process and does not change the machine policy; the scheduled action uses `cmd.exe`
and a `.cmd` runner, so recurring runs do not bypass PowerShell policy.

Inspect the task's `LastTaskResult`, Operational history, and daily log after registration.
Never start the web service as part of a backup test.

Keep dated, matching copies of the active `staff.yaml` (or `TRACKER_STAFF`/`--staff` file),
`config.yaml`, and deployment/Caddy configuration alongside each verified snapshot.
Avoid organogram/configuration edits while taking this set so the files match the database.
Protect these files and the database with restrictive NTFS ACLs and encryption: they contain
staff details, email content and password hashes. Securely preserve service environment
secrets, including `TRACKER_SECRET`, separately in the organisation's secret store.

After successful completion, replicate the verified snapshot and configuration set to
protected off-server storage. Retain multiple generations (for example 7 daily and 4 weekly),
including an offline or immutable copy. Confirm copies by checksum and periodically perform
an isolated restore drill. A nightly schedule targets up to 24 hours of data loss; agree that
recovery point objective and a measured recovery time objective with the business owner.
On the inspected DEV01 host, only C: storage was available and no SMB destination was configured.
Off-server replication is pending; do not describe local snapshots as disaster recovery.

## Restore a verified backup

1. Choose a completed snapshot and its matching staff/configuration set. First validate it
   independently; any exception means stop and select another generation:

   ```powershell
   .\.venv\Scripts\python.exe -c "from mailtracker.backup import verify_backup; verify_backup(r'<approved-off-server-backup-path>\tracker-REPLACE-WITH-TIMESTAMP.db'); print('Integrity and foreign keys: OK')"
   ```

2. Stop `AvemelTracker` and any manually started tracker/poller processes. Keep them stopped
   until configuration and database restoration are complete:

   ```powershell
   nssm stop AvemelTracker
   ```

3. Prepare the verified snapshot at a **new, unused** database path with the offline restore
   helper. The destination directory must already exist. The helper re-verifies the source,
   copies it to a sibling staging file, checks the staged and published database, and uses an
   atomic create-only publication. It never overwrites an existing database and never changes
   the active configuration or starts the service. Preserve the old database and its sidecars
   for investigation; never reuse their sidecars with the restored database.

   ```powershell
   .\.venv\Scripts\python.exe -c "from mailtracker.restore import prepare_restore; prepare_restore(r'<approved-off-server-backup-path>\tracker-REPLACE-WITH-TIMESTAMP.db', r'C:\Apps\AvemelTaskTracker\data\restored-REPLACE-WITH-TIMESTAMP.db')"
   .\.venv\Scripts\python.exe -c "from mailtracker.backup import verify_backup; verify_backup(r'C:\Apps\AvemelTaskTracker\data\restored-REPLACE-WITH-TIMESTAMP.db'); print('Restored integrity and foreign keys: OK')"
   ```

   Historical or unmarked databases are not accepted by backup or restore preparation. The
   private staging transformation primitives are for synthetic development tests only;
   operational historical migration remains disabled pending approved provenance and operator
   authorization.

4. After reviewing the restored records and matching recovery point, restore the matching
   staff/configuration files and protected environment secrets. Only then set `database` in
   the active `config.yaml` to the new restored path. Confirm service account
   permissions and the intended `TRACKER_CONFIG`/`TRACKER_STAFF` settings. Startup synchronises
   staff from YAML, so restoring the matching staff file matters.
5. Start `AvemelTracker`, check service logs, and verify representative tasks, audit events,
   staff access and mailbox progress. During a restore drill, use an isolated installation
   with polling disabled (`serve --no-poll`) and no production credentials. Record the selected
   recovery point and elapsed restore time. Changes after that recovery point are not included;
   mailbox replay may recreate work from that interval and should be reviewed.
