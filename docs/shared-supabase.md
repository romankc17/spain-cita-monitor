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

1. Extract the setup archive or copy the updated checkout, including the
   [Supabase CA certificate](../supabase/prod-ca-2021.crt).
2. Transfer `.spain-database-url` and `applicants.json` privately
   from the Mac into a folder on the new computer. The first file is hidden.
   Use the restricted runner connection file from the project root.
3. In the extracted directory, run the command below with the private folder's path.

```bash
python3 setup_monitor.py --config-dir ~/spain-private
```

The script copies missing private files with mode `600`, creates `.venv`, installs
the Python dependencies and downloads Chrome for Testing 157 if needed. It verifies
the Supabase connection before launching the foreground monitor. Press Ctrl+C to
stop. After setup, run `python3 setup_monitor.py` to restart.

Use `--check` to verify setup without starting checks, `--province Madrid` for
Madrid instead of the default Barcelona, or `--browser /path/to/chromium` to use
an existing browser. Saved location settings take precedence for that runtime.
If both files are already in the project root, omit `--config-dir`. The
script can also read the URL from `SPAIN_DATABASE_URL` or a hidden prompt.
When the database is unavailable, the runner pauses check dispatch.

Supabase stores booking preferences, proxy credentials and enabled settings.
The monitor reads the list on startup and checks that a proxy is enabled before
granting a job. Restart the runners after adding proxies, changing credentials
or enabling a previously disabled proxy. Applicant records, browser sessions,
dashboard categories and logs stay on each computer.
