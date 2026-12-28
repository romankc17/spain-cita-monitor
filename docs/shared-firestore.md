# Shared monitor database

Every participating computer connects to the same Firestore project
(`spain-cita-monitor`) for shared proxies, clients and booking preferences.
Scheduler claims, leases and the slot pause stay in each computer's local SQLite
file (`tmp/spain-monitor.sqlite3`), so the shared scheduler runs on one host.

The scheduled runner and dashboard **Check** action use the same local claim.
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

Copy `firestore-service-account.json` from the main Mac into the project root
(Git-ignored, mode `600`). The runner reads the service-account key from there,
or from the path in `SPAIN_FIRESTORE_CREDENTIALS`. The Firestore project is
`spain-cita-monitor` in `eur3` with the Spark free tier.

The service account `spain-monitor@spain-cita-monitor.iam.gserviceaccount.com`
has `roles/datastore.user` on the project. Firestore documents (collection
`monitor`) hold:

- `proxies` — proxy inventory (tag, url, enabled)
- `applicants` — client roster and its rotation cursor
- `preferences` — booking preferences and the one-use preparation approval
- `email` — Gmail sender, app password and alert recipient entered on the Settings page

Missing documents are seeded once from the local SQLite data and
`applicants.json`/`proxies.txt`.

No configuration file is needed. The dashboard stores the check location in
`location-settings.json`, worker count and gap in `schedule-settings.json`, and
all shared data in Firestore.

The first dashboard launch defaults to `Barcelona` as the initial location.
Choose `Barcelona`, `Madrid` or `alternate` in **Check location** and apply it.
The per-proxy interval defaults to the 30-second minimum; pacing is controlled
by the worker count and gap in the dashboard Settings page. Chrome for Testing
157 is installed automatically into `tmp/chrome-for-testing-157`; pass
`--browser` or set `ICP_BROWSER_BINARY` for a custom executable. New
installations use `tmp/monitor` for both cities. Existing installations reuse
their `tmp/proxy-monitor-madrid` or `tmp/proxy-monitor-barcelona` directory to
preserve sessions and history; pass `--runtime-dir` to choose another pool.

Open the dashboard with

```bash
./run-monitor
```

The launcher opens the existing dashboard or sets up a local dashboard at
http://127.0.0.1:8766. Use `./run-monitor --check` to verify setup and see the
saved location. Choose **Check location** and click **Apply location** to
change cities. Use **Start monitor** and **Stop monitor** to control checks.
Restart the dashboard after editing the config. When Firestore is unavailable,
the runner pauses check dispatch.

Firestore stores the applicant roster, booking preferences and proxy credentials
with enabled settings. The monitor reads the current roster for each new identity
form. The monitor reads the list on startup and checks that a proxy is enabled before
granting a job. Restart the runners after adding proxies, changing credentials
or enabling a previously disabled proxy. Reads are cached for 15 seconds; writes
use Firestore transactions. Set `SPAIN_SQLITE_PATH` to use local SQLite only,
without Firestore. Browser sessions, dashboard categories and logs stay on each
computer.
