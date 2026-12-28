# Shared monitor database

Every participating computer connects to the same Supabase Postgres project.
The scheduled runner and dashboard **Check** action use the same database claim.
A recurring job is identified by its proxy endpoint and, for providers with
named sessions, its session username. The scheduler stores a hash of that key.
The shared scheduler allows one active check across the pool, enforces the
configured per-job interval, and preserves the pool's minimum gap.

A granted turn is recorded before the check can start. If a worker crashes or
loses the response to its claim, the claim stays reserved for up to five
minutes. The next eligible turn is a new check. This handles duplicate
dispatch within the monitor. An external site request can still have an unknown
outcome if its connection drops.

## Shared appointment pause

A possible slot pauses checks across the shared pool, even when the booking tab closes. The runner holds the scheduler lease until you release the pause from Booking. Only the computer that detected the result can open its original ICP tab. The extension verifies the current tab and document before focusing it.

After reviewing the appointment, use **Release shared pause** to let other running computers continue. The detecting computer keeps its result and browser for review. Update all computers to use the same runner. The existing scheduler supports the pause without a new migration.

## Configure the computers

The [Spain Monitor project](https://supabase.com/dashboard/project/hsipgvswvoexgszjaowo)
already has the [scheduler](../supabase/migrations/202612240001_shared_monitor.sql),
[proxy list](../supabase/migrations/202612240002_shared_proxies.sql),
[applicant roster](../supabase/migrations/202612240003_shared_applicants.sql)
and a restricted `spain_runner` login.

For multi-client checks, apply the [client rotation migration](../supabase/migrations/202612250001_client_rotation.sql) once as the database owner. It adds the shared cursor and grants the runner permission to update the roster and cursor on the existing row. The dashboard uses these permissions to save client changes. Each new identity form takes its turn under a row lock.

Use macOS or Linux with Python 3.10 or newer, a graphical desktop and internet
access. Linux also needs Python's venv package and `unzip` for the browser download.
Stop any older runner before switching a computer over.

Clone the repository once.

```bash
git clone https://github.com/romankc17/spain-cita-monitor.git
cd spain-cita-monitor
```

To update an existing checkout, stop the runner and run `git switch main`
followed by `git pull --ff-only`.

Run `./run-monitor` and paste the full restricted database URL at the hidden
prompt. After verifying the connection, the launcher saves the URL in the
Git-ignored `monitor.config.json` with mode `600`. Existing installations can
keep using `.spain-database-url` or a configured `database_url`.

```json
{
  "province": "Barcelona",
  "interval": 30,
  "browser": null,
  "runtime_dir": null,
  "database_url": null
}
```

The first dashboard launch uses `province` as the initial location. Choose
`Barcelona`, `Madrid` or `alternate` for both. The dashboard saves later
selections in `location-settings.json`.

The interval is in seconds per proxy, with a minimum of 30. Leave `browser`
as `null` for automatic Chrome for Testing setup, or supply an executable
path. New installations use `tmp/monitor` for both cities. Existing installations
reuse their `tmp/proxy-monitor-madrid` or `tmp/proxy-monitor-barcelona` directory
to preserve sessions and history. Set `runtime_dir` to choose a specific pool.
Relative paths start at the project root.

Open the dashboard with

```bash
./run-monitor
```

The launcher opens the existing dashboard or sets up a local dashboard at
http://127.0.0.1:8766. Use `./run-monitor --check` to verify setup and see the
saved location. Choose **Check location** and click **Apply location** to
change cities. Use **Start monitor** and **Stop monitor** to control checks.
Restart the dashboard after editing the config. When the database is unavailable,
the runner pauses check dispatch.

Supabase stores the applicant roster, booking preferences, proxy credentials
and enabled settings. The monitor reads the current roster for each new identity form.
The monitor reads the list on startup and checks that a proxy is enabled before
granting a job. Restart the runners after adding proxies, changing credentials
or enabling a previously disabled proxy. Browser sessions,
dashboard categories and logs stay on each computer.


## Firestore storage

Shared proxies, clients and booking preferences can live in Firestore (project
`spain-cita-monitor`) instead of Supabase. The runner reads the service-account
key from `firestore-service-account.json` in the project root, or from the path
in `SPAIN_FIRESTORE_CREDENTIALS`. Missing Firestore documents are seeded once
from the local SQLite data. Scheduler claims, leases and slot pause stay in the
local SQLite file (`tmp/spain-monitor.sqlite3`). Set `SPAIN_SQLITE_PATH` to
force local SQLite only.

To set up another computer with Firestore:

1. Clone the repository and install the Python requirements from `requirements.txt` (includes `google-cloud-firestore`).
2. Copy `firestore-service-account.json` into the project root and set mode `600`.
3. Run `./run-monitor`, open http://127.0.0.1:8766, choose the check location and click **Start monitor**.
4. Restart the runner after changing proxies or credentials so it reads the updated Firestore list.
