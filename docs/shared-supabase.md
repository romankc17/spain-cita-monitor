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

## Configure the computers

The Spain Monitor project
already has the [scheduler](../supabase/migrations/202612240001_shared_monitor.sql),
[proxy list](../supabase/migrations/202612240002_shared_proxies.sql) and a restricted
`spain_runner` login. Use the connection file from the computer that already runs the shared monitor.

Use macOS or Linux with Python 3.10 or newer, a graphical desktop and internet
access. Linux also needs Python's venv package and `unzip` for the browser download.
Stop any older runner before switching a computer over.

Clone the shared branch once.

```bash
git clone --branch shared-monitor https://github.com/romankc17/spain-cita-monitor.git
cd spain-cita-monitor
```

For an existing checkout, run `git fetch origin` and `git switch shared-monitor`.
On subsequent updates, stop the runner and run `git pull --ff-only`.

On each computer, set up the private files once.

1. Put your local `applicants.json` in the project folder.
2. Open `.spain-database-url` in the same folder with a text editor. Paste the
   full restricted connection URL from the original Mac's file as a single line
   and save it. The filename starts with a dot, so it may be hidden.
3. From the project folder, run

```bash
./run-monitor
```

The installer creates `.venv`, installs the dependencies and downloads Chrome
for Testing if needed. It verifies the connection before launching the monitor.
Press Ctrl+C to stop. Use `--check` to verify setup without starting checks,
`--province Madrid` to switch from Barcelona, or `--browser /path/to/chromium`
to use an existing browser.

If you already have the dependencies and Chrome for Testing, you can launch
the runner directly with `python3 proxy_monitor.py --require-shared --browser /path/to/chromium`.
When the database is unavailable, the runner pauses check dispatch.

Supabase stores booking preferences, proxy credentials and enabled settings.
The monitor reads the list on startup and checks that a proxy is enabled before
granting a job. Restart the runners after adding proxies, changing credentials
or enabling a previously disabled proxy. Applicant records, browser sessions,
dashboard categories and logs stay on each computer.
