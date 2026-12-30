# Spain TIE appointment monitor

Checks the Spanish ICP site for TIE fingerprint appointments and alerts you when a possible slot appears. You complete the CAPTCHA and confirm the appointment.

## Requirements

- macOS or Linux with Python 3.10+ and a graphical desktop
- Linux needs `unzip` and the Chromium system libraries. Run `./run-monitor --check` once: it tells you which are missing and prints the install command for your package manager (`apt-get`, `dnf` or `pacman`).

Linux quick install (Debian/Ubuntu):

```bash
sudo apt-get install -y unzip libnss3 libatk1.0-0 libatk-bridge2.0-0 libgbm1 libasound2 \
  libxkbcommon0 libxcomposite1 libxdamage1 libxrandr2 libcups2 libpango-1.0-0 libcairo2 libatspi2.0-0 libxfixes3
```

## Run

1. Clone the repository and go to the project folder.
2. Put `firestore-service-account.json` in the project root if you have it (private, mode `600`). Without it the monitor runs on local SQLite only.
3. Run:

```bash
./run-monitor
```

The launcher creates `.venv`, installs `requirements.txt`, downloads Chrome for Testing 157 for your OS/CPU into `tmp/chrome-for-testing-157`, and opens the dashboard at **http://127.0.0.1:8766**. On Linux, start it from a graphical desktop session (X11 or Wayland, `DISPLAY`/`WAYLAND_DISPLAY` set); use Xvfb on a headless server.

4. In the dashboard, choose the check location, click **Apply location**, then **Start monitor**.

### Install dependencies manually (including Playwright)

`./run-monitor` installs `requirements.txt` automatically, and **Start monitor** re-installs them if `requirements.txt` changes. To install them by hand (for example, when the dashboard was already running before `playwright` was added to `requirements.txt`):

```bash
./run-monitor --check   # creates .venv and installs requirements.txt without opening the dashboard
# or directly:
.venv/bin/pip install -r requirements.txt
# or install Playwright on its own:
.venv/bin/pip install 'playwright>=1.55,<2'
```

Playwright uses the Chrome for Testing binary downloaded to `tmp/chrome-for-testing-157`, so `playwright install chromium` is not required. Restart the dashboard if you installed packages while it was running.

**Start monitor** uses the shared Chrome pool. Each worker opens the selected province directly, fills the official forms as soon as the controls are ready, and waits at **Solicitar Cita** until the scheduler grants a check. If ICP already shows that no appointments are available after identity validation, the worker records that result and stops the flow.

The pool keeps one Chrome process open. Each check gets a fresh Playwright context with its own proxy, cookies and storage. The next worker takes the least recently used eligible proxy, skipping disabled, busy, cooling down and quarantined entries. The **Settings** gap applies across the pool. ICP responses with HTTP 403 pause new checks for five minutes, or 30 minutes after a repeat rejection. HTTP 429 pauses the pool for 30 minutes. Cooldowns survive restarts.

**Schedule → Reset pool** zeros the check counts and clears local proxy cooldowns, failure streaks and quarantines. The monitor retains history, active checks, the configured check gap and ICP pauses. **Reset round** clears waiting failure cooldowns and schedules the next round after 30 seconds.

Useful commands:

```bash
./run-monitor --check          # install requirements.txt and verify setup, Chrome libraries and configuration
./run-monitor --browser /path/to/chrome   # use an existing Chrome/Chromium instead
.venv/bin/pip install -r requirements.txt # install Python dependencies including Playwright
python3 -u proxy_monitor.py --shared-browser  # same form flow and rotation as Start monitor
python3 -u proxy_monitor.py --interval 30   # standalone CLI runner
python3 proxy_monitor.py --status --runtime-dir tmp/proxy-monitor-madrid
```

Set `ICP_BROWSER_BINARY` instead of `--browser` to choose a browser path permanently.

## Installable desktop app

Download installers from the [latest GitHub release](https://github.com/romankc17/spain-cita-monitor/releases/latest) (`.dmg` for macOS arm64 or x64, `.deb` / `.AppImage` for Linux). These installers do not include the Firestore key, so after installing open **Settings → Shared data (Firestore)** and upload your `firestore-service-account.json`, then restart the app. The app downloads Chrome for Testing on first run.

Build an installer on macOS or Linux (needs Rust, Node and the Python requirements):

```bash
./build-desktop
```

The installer is written under `desktop/target/release/bundle/` (`.dmg` on macOS, `.deb` / `.AppImage` on Linux). Install it and open **Spain Cita Monitor**; it starts the dashboard in its own window and downloads Chrome for Testing on first run, so the target computer needs neither Python nor Chrome.

The build bundles `firestore-service-account.json` when it exists in the project root, so a privately built installer connects to Firestore immediately — do not upload a key-bundled installer to a public release. Installers built without the key start in local SQLite mode: open **Settings → Shared data (Firestore)** and upload the key file, then restart the app.

`./run-desktop` runs the app from source without building an installer. Linux needs WebKitGTK (`libwebkit2gtk-4.1-dev`, `libgtk-3-dev`, `libayatana-appindicator3-dev`, `librsvg2-dev`) plus the Chrome libraries above. GitHub Actions builds keyless installers for macOS arm64/x64 and Linux x64 (`.github/workflows/desktop.yml`).

## Dashboard pages

- **http://127.0.0.1:8766** — start/stop the monitor, live proxy progress and results
- **http://127.0.0.1:8766/proxies** — add, edit and enable/disable proxies
- **http://127.0.0.1:8766/clients** — client NIE, name, birth year, nationality, phone and email
- **http://127.0.0.1:8766/booking** — slot preferences and optional one-use booking preparation
- **http://127.0.0.1:8766/settings** — worker count, check gap and email settings

## Data

Computers using the same `firestore-service-account.json` share data through Firestore (project `spain-cita-monitor`):

- Firestore: proxies, clients (with rotation cursor), booking preferences, email settings
- Local SQLite (`tmp/spain-monitor.sqlite3`): scheduler state, cooldowns, logs

Missing Firestore data is seeded once from local files. Restart the monitor after changing proxies or credentials.

## Notes

- `firestore-service-account.json`, `smtp.json` and personal data files are Git-ignored. Email settings entered on the Settings page are stored in Firestore (with a local `smtp.json` mirror), so any computer with the same service-account key sends the same alerts.
- Settings (location, workers, gap, proxies, clients, booking) are changed in the dashboard; no config file is needed.
- `SPAIN_FIRESTORE_CREDENTIALS` overrides the Firestore key path; `SPAIN_SQLITE_PATH` forces local SQLite only.
- A possible slot pauses the shared pool until you release it from the Booking page.
- See [docs/shared-firestore.md](docs/shared-firestore.md) for shared setup details.

## Tests

```bash
for test_file in ./*.test.py; do python3 "$test_file" || exit 1; done
node --test chrome-monitor/*.test.cjs dashboard/*.test.cjs
```
