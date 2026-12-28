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

## Run on the main computer

```bash
./run-monitor
```

The launcher creates `.venv`, installs `requirements.txt`, downloads Chrome for Testing 157 for your OS/CPU into `tmp/chrome-for-testing-157`, and opens the dashboard at **http://127.0.0.1:8766**. On Linux, start it from a graphical desktop session (X11 or Wayland, `DISPLAY`/`WAYLAND_DISPLAY` set); use Xvfb on a headless server.

Useful commands:

```bash
./run-monitor --check          # verify setup, Chrome libraries and configuration
./run-monitor --browser /path/to/chrome   # use an existing Chrome/Chromium instead
python3 -u proxy_monitor.py --interval 30   # standalone CLI runner
python3 proxy_monitor.py --status --runtime-dir tmp/proxy-monitor-madrid
```

Set `ICP_BROWSER_BINARY` instead of `--browser` to choose a browser path permanently.

Dashboard pages:

- **http://127.0.0.1:8766** — start/stop the monitor, live proxy progress and results
- **http://127.0.0.1:8766/proxies** — add, edit and enable/disable proxies
- **http://127.0.0.1:8766/clients** — client NIE, name, birth year, nationality, phone and email
- **http://127.0.0.1:8766/booking** — slot preferences and optional one-use booking preparation
- **http://127.0.0.1:8766/settings** — worker count, check gap and email settings

## Run on another computer

Works the same way on macOS or Linux.

1. Clone the repository and copy `firestore-service-account.json` from the main computer into the project root (keep it private, mode `600`).
2. Run `./run-monitor` and open http://127.0.0.1:8766.
3. Choose the check location, click **Apply location**, then **Start monitor**.

Both computers share the same data through Firestore (project `spain-cita-monitor`):

- Firestore: proxies, clients (with rotation cursor), booking preferences
- Local SQLite (`tmp/spain-monitor.sqlite3`): scheduler state, cooldowns, logs

Missing Firestore data is seeded once from local files. Restart runners after changing proxies or credentials.

## Notes

- `firestore-service-account.json`, `smtp.json` and personal data files are Git-ignored.
- Without `firestore-service-account.json` the monitor runs on local SQLite only.
- Settings (location, workers, gap, proxies, clients, booking) are changed in the dashboard; no config file is needed.
- `SPAIN_FIRESTORE_CREDENTIALS` overrides the Firestore key path; `SPAIN_SQLITE_PATH` forces local SQLite only.
- A possible slot pauses the shared pool until you release it from the Booking page on the computer that found it.
- See [docs/shared-firestore.md](docs/shared-firestore.md) for shared setup details.

## Tests

```bash
for test_file in ./*.test.py; do python3 "$test_file" || exit 1; done
node --test chrome-monitor/*.test.cjs dashboard/*.test.cjs
```
