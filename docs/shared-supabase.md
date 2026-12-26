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

The Spain Monitor project
already has the [scheduler](../supabase/migrations/202612240001_shared_monitor.sql),
[proxy list](../supabase/migrations/202612240002_shared_proxies.sql),
[applicant roster](../supabase/migrations/202612240003_shared_applicants.sql)
and a restricted `spain_runner` login. The runner can read the roster but cannot change it.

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

Choose Barcelona or Madrid. The interval is in seconds per proxy, with a
minimum of 30. Leave `browser` as `null` for automatic Chrome for Testing setup,
or supply an executable path. The default runtime directory is
`tmp/proxy-monitor-barcelona` or `tmp/proxy-monitor-madrid`. Use a separate
directory for each province. Relative paths start at the project root.

Start or restart the monitor with

```bash
./run-monitor
```

The first run creates the config from the example if it is missing. The launcher
installs dependencies, verifies Supabase and starts the monitor. Press Ctrl+C
to stop. Use `./run-monitor --check` for verification without appointment checks.
Restart after editing the config. When the database is unavailable, the runner
pauses check dispatch.

Supabase stores the applicant roster, booking preferences, proxy credentials
and enabled settings. The monitor loads the applicant into memory at startup.
Restart after changing the roster in Supabase.
The monitor reads the list on startup and checks that a proxy is enabled before
granting a job. Restart the runners after adding proxies, changing credentials
or enabling a previously disabled proxy. Browser sessions,
dashboard categories and logs stay on each computer.
