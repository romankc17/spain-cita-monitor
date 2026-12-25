# Spain TIE appointment monitor

Checks the Spanish ICP+ site for TIE fingerprint appointments in Barcelona and Madrid. The monitor alerts you when a possible slot appears. You complete verification and confirm the appointment on ICP.

### Prepare one appointment without Cl@ve

On the [Booking page](http://127.0.0.1:8766/booking), set your city and acceptable dates and times. Leave a bound blank for flexibility. Enter one office name per line in preference order, or leave offices blank to use the first offered office.

Expand **Prepare the next slot automatically**, enter the monitored applicant’s Spanish mobile and booking email, and select **Save and prepare once**. This requires the shared Supabase runner and a single applicant. Supabase stores the contact details with the preferences until one runner claims the setup or you turn it off. Saving preferences alone also turns it off. Start the monitor from the dashboard when ready.

The winning tab can advance through recognized office and contact forms, then select the earliest matching offered time. It stops on unfamiliar controls, ambiguous offers, or a verification prompt. Use the original ICP tab on the computer that detected the opportunity to review the selection, complete verification, and confirm. An office offer alone does not guarantee an available time. Preparation is consumed once, even if the form changes or no suitable time is offered. The flow has been tested with simulated forms.

## Shared monitor

For multiple computers, follow the [shared Supabase setup](docs/shared-supabase.md).
Run `./run-monitor` and paste the restricted database URL at the first-run prompt. The shared runner loads the applicant and proxy list from Supabase.
The setup command verifies the database before starting the monitor.

## Standalone monitor

The standalone runner uses `cita_monitor.py`. In continuous mode it opens one Chrome window per proxy, checks in all of them in parallel on a uniform schedule, and alerts you when a possible slot appears. Alerts are logged in the terminal and also sent as desktop notifications when available.

When `smtp.json` is present, a possible slot also triggers an email in both one-shot and continuous mode. This private, Git-ignored file contains `host`, `port`, `username`, `password`, and `recipient`; set the recipient to your email address. SMTP uses STARTTLS with certificate verification. No-slot results and browser login prompts do not send email. Delivery failures are logged and do not suppress the appointment result or desktop notification. Keep this file private when moving the monitor to another machine.

## Run the automation

With `applicants.json` and `proxies.txt` in place (see Setup), one command:

```bash
python3 -u cita_monitor.py --interval 300
```

Continuous mode automatically reads `proxies.txt` when present (or use `--proxies PATH` to choose another file). With five active proxies and `--interval 300`, check starts are A=0s, B=60s, C=120s, D=180s, E=240s, A=300s, B=360s. Each proxy has its own browser and at least 300 seconds between check starts; starts across all proxies are also kept at least 60 seconds apart. Browser startup and slow responses can delay a start, but cannot compress the following gap. The terminal logs `check started` separately from the later result. Unavailable proxies keep their turns unused and never make a working proxy run faster. If a Chrome window asks for the proxy username/password, enter it in that window. To stop: Ctrl-C. To stop leftover windows after an unclean exit: `pkill -f "user-data-dir=$PWD/.chrome-profile"`.

## Setup

Requires Python 3 and Google Chrome or Chromium on macOS or Linux. Linux browser mode needs a graphical desktop session (`DISPLAY` or `WAYLAND_DISPLAY`); on a remote server, use a remote desktop so you can complete proxy logins and site challenges. Run Chrome as your normal desktop user.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp applicants.example.json applicants.json
```

Edit `applicants.json` with the applicant's real details. Keep one entry per province (`8` for Barcelona, `28` for Madrid). This file is Git-ignored because it contains personal data.

On Linux, install Google Chrome or Chromium and make sure `google-chrome`, `google-chrome-stable`, `chromium`, or `chromium-browser` is on `PATH`. On Debian/Ubuntu, `python3-venv` supplies virtual-environment support and the optional `libnotify-bin` package supplies `notify-send` for desktop notifications. If notifications are unavailable, alerts stay in the terminal and monitoring continues.

For a custom browser installation, set `CHROME_BINARY` to the executable path or command name. The monitor uses it for both launching the browser and selecting the matching Selenium driver:

```bash
CHROME_BINARY=/usr/bin/chromium python3 -u cita_monitor.py --interval 300
```

Capture fresh sessions on Linux using your local applicant and proxy files; browser profiles and saved cookies should not be copied from the Mac.

## Capture a session

ICP+ sits behind F5 bot protection. `--capture` opens or attaches to Chrome, waits for the office list, saves its cookies, and checks appointments in that same browser. Complete any authentication or challenge manually in the window; capture detects the office list automatically within five minutes. No terminal input is needed.

Direct connection — start Chrome yourself on macOS:

```bash
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
  --remote-debugging-port=9222 \
  --user-data-dir="$PWD/.chrome-profile"
python3 cita_monitor.py --capture
```

On Linux, start Chrome with the same flags (use `chromium` if that is your installed browser), then run capture from another terminal:

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir="$PWD/.chrome-profile"
# In another terminal, with the virtual environment activated:
python3 cita_monitor.py --capture
```

Through proxies — one Chrome per proxy, each with its own profile (`.chrome-profile-<hash>`) routed through its proxy on a port Chrome picks itself. Create `proxies.txt` (see `proxies.example.txt`), then:

```bash
python3 cita_monitor.py --proxies proxies.txt --capture
```

If a proxy needs a username and password, Chrome asks for them in its window. Each proxy's cookies and profile are named after a hash of the proxy URL, so reordering `proxies.txt` preserves the pairing. A rejected page is never saved as a successful capture. Chrome windows launched by the script close when it exits; a Chrome you attached yourself stays open.

## Check for appointments

Once, in parallel across all sessions over HTTP (exits non-zero if any session fails — safe for cron):

```bash
python3 cita_monitor.py --proxies proxies.txt
```

The site's “Solicitar Cita” button runs JavaScript that HTTP replay cannot execute. If HTTP checks redirect to the public information page, use `--capture` for a complete one-shot browser check. Chrome checks click the actual button so its current handler runs.

Continuously in Chrome, with five minutes between starts for each proxy and evenly staggered turns:

```bash
python3 -u cita_monitor.py --interval 300
```

`--interval N` sets the per-proxy interval; minimum spacing between check starts across proxies is `N ÷ (number of proxies)`. Alternatively, `--every N` sets that cross-proxy spacing and makes the per-proxy interval `N × (number of proxies)`, so `--every 60` is equivalent to `--interval 300` with five proxies. The per-proxy interval must be at least 300 seconds. Checks on one proxy never overlap; failed checks still consume its cooldown, and longer failure backoff remains in place. `--jitter S` adds up to S seconds of random delay; leave it at zero for uniform target spacing. These times apply to whole availability checks, each of which navigates several form steps.

Interval mode always checks inside Chrome (HTTP replay is not used there): startup captures open one window at a time (ten simultaneous F5 challenges can stall renderers), wait for the office list, and reuse that verified page for the first check. The flow paces itself with human-like delays between form steps to keep the F5 bot score low. A session that completes a check keeps its cookies — they pin it to a healthy backend node; cookies are fully reset only after a failure or a bounce to the app's index/infogenerica interstitials, which the flow retries automatically. If F5 rejects a request, the session waits at least its per-proxy interval and retries in the same window before escalating; a persistent block or repeated failure closes the browser and re-captures a fresh session — that also handles a sticky proxy rotating its exit IP. If the proxies themselves fail (e.g. traffic exhausted), sessions back off and keep retrying, so the monitor resumes by itself once they work again. When a possible slot appears, the script logs an alert, attempts a desktop notification, and stops. Ctrl-C cancels challenge waiting without needing Enter.

A slow check can miss its next scheduled turn. The monitor delays or skips that turn instead of overlapping checks or shortening the per-proxy cooldown.

Recovery waits before reopening Chrome and captures one browser at a time. Only a completed availability check resets the failure backoff. A rejected or redirected session does not blacklist a backend for other sessions.

`ERR_TUNNEL_CONNECTION_FAILED` means the proxy tunnel could not be established; it is not an availability result. If a proxy repeatedly fails for ICP+, comment out its line in `proxies.txt`. Restart after editing the proxy list. Restore the line once its connection works again.

## Rejected requests

`Request Rejected` can arrive with HTTP 200. It is an access rejection, not proof that Chrome failed to execute JavaScript. The monitor reports the support ID and treats HTTP 403/429 as blocked too. HTTP responses cannot run JavaScript, so they are inspected immediately instead of waiting for the page to change.

Copying cookies from a working Chrome window does not guarantee that plain HTTP requests will be accepted — that is why interval mode checks in Chrome throughout. If Chrome itself is rejected, the session cools down and retries in the same window before re-capturing; the script cannot guarantee clearance of a site-side block.

The proxy URL also does not guarantee a permanent exit IP. Decodo lists `es.decodo.com:10001–19999` as [sticky ports](https://help.decodo.com/docs/residential-proxy-endpoints-and-ports), but its [default sticky session lasts 10 minutes](https://help.decodo.com/docs/residential-proxy-custom-sticky-sessions) and can rotate earlier if the residential device goes offline. A saved cookie file can outlive that network session.

Run the built-in checks after changing the code:

```bash
python3 cita_monitor.py --self-test
```

SOCKS proxies (`socks5://…`) are supported via the `requests[socks]` extra in `requirements.txt`. `proxies.txt` is Git-ignored because it can contain credentials.

The manual Barcelona booking guide is in [`docs/barcelona-tie-appointment.md`](docs/barcelona-tie-appointment.md).
