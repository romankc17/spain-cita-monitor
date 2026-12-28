# Spain TIE appointment monitor

Checks the Spanish ICP+ site for TIE fingerprint appointments in Barcelona and Madrid. The monitor alerts you when a possible slot appears. You complete the CAPTCHA on ICP; optional one-use preparation selects and confirms the appointment.

### Manage clients

Open [Clients](http://127.0.0.1:8766/clients) and enter each client's full name, NIE, birth year and nationality as listed on ICP. Use **Edit** to change details, clear **Include in slot checks** to pause a client, or remove a client. Keep at least one enabled client.

The monitor assigns the next enabled client in list order when it fills a new identity form. Both cities and all proxies share the rotation. A prepared form keeps its client until the check finishes. A failed form can use a turn, and parallel preparations may finish out of order. Changes apply to new forms without restarting the monitor.

The local SQLite database (`tmp/spain-monitor.sqlite3`) stores scheduler state (claims, leases and slot pause). When `firestore-service-account.json` is present in the project root, shared data lives in Firestore instead: the proxy inventory (`monitor/proxies`), the client roster with its rotation cursor (`monitor/applicants`), and booking preferences with the one-use preparation approval (`monitor/preferences`). Missing Firestore documents are seeded once from the local SQLite data and `applicants.json`/`proxies.txt`. Set `SPAIN_FIRESTORE_CREDENTIALS` to use another service-account file, or `SPAIN_SQLITE_PATH` to force local SQLite only. Reads are cached for 15 seconds to stay inside the Spark quota; writes use Firestore transactions. Automatic booking preparation requires exactly one enabled client.

### Prepare one appointment without Cl@ve

On the [Booking page](http://127.0.0.1:8766/booking), set your city. All dates and times are eligible. Enter one office name per line in preference order, or leave offices blank to use the first offered office.

On the [Clients page](http://127.0.0.1:8766/clients), each client stores the Spanish mobile number and booking email used on ICP’s contact form along with the identity fields. Expand **Prepare the next slot automatically** on the Booking page and select **Save and prepare once**. This requires the shared runner and a single applicant. The local database stores the contact details with the preferences until one runner claims the setup or you turn it off. Saving preferences alone also turns it off. Start the monitor from the dashboard when ready.

The winning tab can advance through recognized office and contact forms, then select the earliest available time at the chosen office. Even when preparation is not armed, it automatically advances through recognized office and slot pages using the saved booking preferences, then stops before contact details, CAPTCHA submission, or confirmation for manual completion. Runner form steps use human-paced typing with per-character and per-step timing variation. Type the CAPTCHA in the original ICP tab; **Siguiente** submits automatically after typing pauses or pressing Enter, and the extension accepts ICP's **Sí** reservation prompt. On the confirmation page the extension ticks the confirmation boxes and selects **Confirmar** only when the displayed date and time match the selected slot. If ICP asks for an SMS verification code, the Booking page shows an **SMS verification code** field: enter the code from your phone there, or set the private `SMS_WEBHOOK_TOKEN` environment variable (for example an IFTTT/webhook.site forwarder) and the bridge polls for the code automatically. The extension fills the code and confirms. It then reads the justificante number and shows the booked status on the Booking page. A wrong CAPTCHA reloads the offer page; its notice is dismissed, the old code is cleared, and automatic preparation retries there. It stops on unfamiliar controls, ambiguous offers, or a verification prompt. An office offer alone does not guarantee an available time, and a confirmation submission is never retried after an unknown outcome. Preparation is consumed once, even if the form changes or no suitable time is offered. The flow has been tested with simulated forms.

Private Madrid booking requests are saved locally in `applicants.madrid-booking.json`
(Git-ignored, owner-readable/writable only). Consult that file for the two applicants,
their contact details, and the user's notify-first instructions recorded on 16 November
2026. Notify on availability and wait for an explicit booking request before reserving.
These records are separate from the shared runner, which
uses the local database roster or local `applicants.json` in standalone mode. See `docs/booking-design.md` before continuing
an authorized booking through the live official forms.

Runner checks end an attempt if the next expected ICP page does not arrive within
120 seconds. The failed unattended browser closes, its profile and failure cooldown
are preserved, and the next eligible proxy follows the existing shared schedule.
Errors and preparation do not count as completed availability checks. Browsers opened for manual
inspection and possible-slot results remain protected.

Use the dashboard's **Start monitor** button for continuous Barcelona or Madrid
checks through the enabled proxies. It uses one Chrome for Testing tab and submits
fresh forms through the browser. The standalone `proxy_monitor.py` runner defaults
to isolated browser profiles. On 9 November 2026, Decodo port 10008 completed two fresh
availability checks, both reporting no appointments without Cl@ve and offering
the Cl@ve route. The Selenium-driven flow was rejected at the procedure POST.

For the optional extension in your existing Chrome profile, see
[`chrome-monitor/README.md`](chrome-monitor/README.md). `cita_monitor.py` retains
the earlier Selenium and HTTP workflows for diagnostics.

When `smtp.json` is present, a possible slot also triggers an email in both one-shot and continuous mode. Configure the Gmail sender account, recipient address and 16-character Google app password from the dashboard's **Settings** page; **Send test email** verifies the account. The Settings page writes this private, Git-ignored file with `host`, `port`, `username`, `password`, and `recipient` (mode 600); the password is never returned to the browser. SMTP uses STARTTLS with certificate verification. No-slot results and browser login prompts do not send email. Delivery failures are logged and do not suppress the appointment result or desktop notification. Keep this file private when moving the monitor to another machine.

## Run the automation

The monitor and dashboard use Firestore for shared proxies, clients and booking preferences when `firestore-service-account.json` exists (project `spain-cita-monitor`), and local SQLite at `tmp/spain-monitor.sqlite3` for runner scheduling state. Override the database path with `SPAIN_SQLITE_PATH` to use local SQLite only. Edit proxies from the [Proxies page](http://127.0.0.1:8766/proxies) and clients from the [Clients page](http://127.0.0.1:8766/clients).

### Local control dashboard

```bash
python3 monitor_dashboard.py
```

Open **http://127.0.0.1:8766**. The dashboard starts and stops the shared
pool, shows live proxy states and countdowns, and filters the last 500 recognized
events by port, error/result category, or search text. The default Successful checks
view is a date-grouped timeline of verified completed checks, showing the port,
time, check number and outcome. Slots found filters it to possible appointments.
Errors, intermediate steps, restored results and duplicate reports are excluded.
The timeline uses recent log history (up to 256 KiB), independently of the
500-event activity limit, so noisy errors do not crowd out recent results.
Starting requires Chrome for Testing 157 under `tmp/chrome-for-testing-157`;
keep that installation when cleaning temporary files. Workers use the same Python
interpreter as the dashboard so its installed dependencies remain available.
Pausing the feed only
freezes its display; it does not stop appointment checks.

The dedicated **Proxies** page at **http://127.0.0.1:8766/proxies** manages the
whole configured pool, including proxies waiting for a monitor restart. **Add
proxy** validates a Decodo, DataImpulse, Oxylabs, FloppyData, SOAX, or IPv4 address, assigns an explicit
category, and saves it disabled by default for review before enabling. The production
runner requires authenticated HTTP(S) proxies. Credentials are accepted in the URL
or separate required fields. Shared mode stores them in the local database. Standalone mode
uses the private `proxies.txt`. Category
metadata is stored separately in the runtime. **Add proxy** also accepts multiple
pasted endpoints: choose `host:port:username:password`,
`username:password@host:port`, or CSV first, then paste one endpoint per line.
The selected format is enforced on the server, and the whole list is rejected
without partial changes if any row is invalid or duplicated. Repeated Oxylabs
and FloppyData rows are assigned unique session IDs automatically; other exact
duplicates are still rejected. File import retains
automatic format detection. The category selector also offers **Create new category…**;
custom names are saved with the proxies and become available in filters, row editors,
and bulk category changes. **Manage categories** creates empty categories and renames
or deletes existing ones. Deleting a category moves its proxies to **Other**, which
cannot be removed. **Delete proxy** in the detail panel and **Delete selected** in
the toolbar show all affected entries before removing their saved credentials.
Stop the monitor before deleting loaded sessions. History is retained. New entries
join checks after a monitor restart. **Update credentials** in a proxy's detail panel
replaces its stored username and password without displaying current values; the
change is recorded without them and takes effect after a monitor restart. Search by port/name/city, filter by category
or status, sort by the proxy/category/checks/result headers or dropdown, and export
the filtered inventory as CSV without
credentials or endpoint addresses. Each row has an enable switch and category
selector. Checkboxes select ports for bulk enable/disable/category changes; the
selection bar shows the exact count and warns when selections are hidden by
filters. All selected IDs are validated before settings change. Management history
records additions and category changes without credentials. Active checks finish
and existing cooldowns remain in place.

FloppyData, Oxylabs, and SOAX rotating connections can share a host and port while using
distinct session usernames. The first keeps its unsuffixed alias; additional sessions
receive a private hash suffix and independent browser ownership locks. Keep their file
order stable to preserve aliases and saved history. Each session still follows the shared
check schedule and any provider-side rotation.

Click a proxy name for individual controls and recent history. History includes
recognized monitor/manual-check events plus enable/disable actions recorded from
this version onward. It is limited to 200 events per proxy from the retained
256 KiB tails of the logs, rather than a complete lifetime audit. Unknown page
text, applicant information and proxy credentials are not exposed. Managing the
pool does not start a stopped monitor.

**Reset round** clears existing failure cooldowns for waiting ports (but preserves
automatic quarantines) and restarts
round-robin order at the first eligible configured port after 30 seconds. Active
checks finish normally, and new failures can create fresh cooldowns. Disabled or
busy ports are skipped. Starts remain at least 30 seconds apart and the same
port respects the configured interval (30 seconds by default). Queue positions replace independent
per-port countdowns; timing depends on readiness and eligible workers. Results,
profiles, queued requests and city rotation are preserved. The reset is persisted.
Older running monitors require one restart to enable the new scheduler.

**Start monitor** runs the enabled pool with parallel shared Chrome workers
(five by default). Each worker selects a different proxy before opening the
procedure form, pre-loads the official forms up to the appointment menu, and
keeps that proxy through the result and any booking steps. When a turn comes,
the prepared menu submits its slot check. Forms for the next proxies prepare
concurrently, so results are not held back by one sequential four-page
preparation. The **Settings** page controls the number of parallel workers
(1–8; changing it restarts the running monitor automatically) and the minimum
gap in seconds between slot checks (5–300, applied immediately). Each flow
gets a fresh Chrome profile and the next proxy IP: after a completed check or
ICP rejection the browser is closed and its profile is discarded, so cookies,
storage, cache and TLS sessions never carry over to the next endpoint (the
CitaYa fresh-session approach combined with proxy rotation). Cookies are also
cleared before each prepared menu as a safety net. The scheduler still keeps at
least 20 seconds after a negative result before granting the next slot check.
In shared mode an ICP rejection or 429 backs off only that proxy (60s and a
fresh browser); the pool never pauses, so the other proxies keep checking.
Repeated failures quarantine just that endpoint.
The runner honors per-proxy cooldowns, quarantines and site-wide pauses.
The log shows the Chrome PID, proxy, attempt number and retry delay.
Use `--shared-browser` with `proxy_monitor.py` for this mode from the terminal.

To monitor just one proxy, stop the monitor, open an enabled proxy's
details and select **Start this proxy only**. The runner uses that proxy's saved
profile and submits fresh forms in the same tab for each check. It keeps the
normal cooldowns, site pauses and recovery for stalled browsers.

From the terminal, use the same runtime directory and province as your dashboard
and pass the configured proxy tag, including any session suffix.

```bash
python3 -u proxy_monitor.py --province Madrid --runtime-dir tmp/proxy-monitor-madrid --single-proxy isp.decodo.com:10004
```

The standalone runner's default mode uses up to 12 Chrome for Testing sessions. Successful sessions
stay open while capacity is available, retaining their cookies and a freshly
prepared menu. When another eligible port needs space, the pool closes a finished
idle browser of lower priority. A weaker incoming proxy cannot evict a healthy
browser, and equal-priority arrivals cannot discard a ready menu. Active checks,
starting browsers and possible-slot browsers are never evicted for space.
Large pools still release failed sessions during their existing cooldowns. Menu
expiry and city checks still apply; keeping Chrome open does not make an expired
form reusable. ICP-rejected sessions instead stay open and prepare fresh forms
after the same cooldown, avoiding an unnecessary Chrome launch. Stalled, timed-out
and locally failed browsers still close and restart. These lifecycle choices do
not change check rate limits, failure backoff or quarantines.

The standalone default runner prepares each proxy's official forms ahead of its slot-check
turn, stopping at the appointment menu one click before the availability result.
Because the scheduler already assigns the city, preparation opens that city's
verified procedure URL directly and skips the province-selection page. This
saves one page request per preparation. A valid parked menu makes no appointment-
site requests while waiting; readiness and scheduling checks remain local.
After each no-slot result it starts preparing fresh forms as soon as the
preparation gate allows. A consumed menu is not reused: live tests showed that
repeating its request returned an expired-session page, even after three seconds.
Up to five proxy browsers can actively progress through preparation or a final
check at once. Browser launches and preparation starts are staggered by five
seconds. Parked menus do not consume an active place, and scheduled final checks
have priority for the last free place. Failed preparations retain their retry
cooldowns. Form steps use a three-second human-paced delay. A live session that
was rejected on the information page completed successfully with this pacing.
Rotating Oxylabs sessions use native browser form submission instead:
live comparisons showed direct API timeouts on sessions that completed successfully
through the native workflow. Their health snapshot labels this `native_browser`.

Only the final direct availability request consumes a scheduled check turn.
Requests remain at least 30 seconds apart across the pool and on the same proxy
(or the configured interval when longer). A ready menu
waits without submitting, and is revalidated before the request. Expired menus are
rebuilt through the official forms. Preparation never counts as a completed
availability check. Manual one-shot checks keep their existing result window. In alternating-city mode,
preparation maintains menus for both cities; a ready menu waits for its city’s
turn instead of rebuilding whenever another proxy finishes.

Version 1.0.0 uses a same-origin browser fetch for regular availability requests.
Chrome prepares a fresh session and submits its current form with its normal
cookies, TLS verification and assigned proxy. The runner persists one attempt per
scheduled grant before dispatch; service-worker retries cannot send that grant
again. An experimental Python transport is available with `ICP_ENABLE_PYTHON_API=1`:
Chrome pauses the native POST before network dispatch, captures its current URL,
fields, headers and cookies, and Python sends it once through the same proxy with
TLS verification. The paused browser request is never continued upstream. Live
verification on 15 December 2026 reached ICP through Python with a verified CA
bundle, but both tested endpoints rejected the request, so browser-context fetch
remains the default.

When the HTML establishes a no-slot or Cl@ve-only result, the worker records it
immediately and starts fresh preparation from the current tab. An approved
possible-slot response pauses the pool and is saved privately in the proxy's
`api-possible-slot/` directory. It is displayed at the real result URL by
intercepting the native form navigation and fulfilling it locally with the
response already received; this display step sends no second availability request.
Its actual interactive browser page is preserved for manual continuation; no
appointment is booked. If display fails, the response remains preserved and the
monitor reports that manual review is needed. An unknown or failed API request
never falls back to a second native POST. Local acknowledgement recovery makes no
appointment-site call. When stylesheets could change visibility, Chrome renders
the captured response through the same guarded handoff and checks the rendered
page before recording availability. Pages that still require review never
increment completed checks.

Each proxy's private `api-last-result.json` records sanitized transport, outcome,
latency and grant metadata. `api-attempt.json` prevents duplicate dispatch across
restarts. The health snapshot labels this transport `direct_api`. Manual checks
and earlier standalone extension workflows retain native submission. The browser
is still needed to establish fresh sessions; this is not a browser-free loop.
If the browser fails to report completion within 75 seconds of a direct check,
the runner recovers that browser and preserves the normal cooldown. It does not
repeat the same availability request.

On 10 November 2026, two consecutive production-path checks in the same
DataImpulse 10029 browser completed successfully: Madrid in 0.849 seconds and
Barcelona in 0.500 seconds, both reporting no slots. Each used fresh preparation,
one direct request, and a confirmed native result document. Local scheduling
waits were waived only for this bounded verification. Sanitized evidence is in
`tmp/proxy-monitor-madrid/regular-api-live-verification.json`. This verifies renewal
between checks, not multi-day stability. Normal monitoring retains its schedule,
failure backoff, stalled-browser recovery and exclusive endpoint lease. The
regular pool subsequently completed a direct Madrid check on Decodo 10002 in
1.057 seconds and confirmed its native result, without the diagnostic controller.
That runtime evidence is in `regular-api-pool-verification.json` in the same folder.

A local Chrome integration fixture verifies exactly one upstream request and, for
possible appointments, the native result URL, response headers, cookies and
interactive result controls. Run it with
`python3 api_handoff_fixture.py`; it maps the official hostname to an isolated
local HTTPS fixture and makes no real appointment-site requests. Its Python scenarios
use the production `ApiCheckBridge.execute()` path and a local CONNECT proxy, so the
captured fields, real Python request, TLS validation, persistence and handoff are
covered together.

Scheduling is strict round-robin across every eligible endpoint (`fair_rotation`).
A persisted cursor advances after each granted turn, and the next grant,
form preparation and browser launch start from the endpoint after it. Recently
successful endpoints do not jump the queue or receive extra turns; per-proxy
cooldowns, failure backoff and quarantine are what remove unhealthy endpoints
from the rotation. No endpoint repeats while another eligible endpoint is queued
ahead of it, so a large pool is exercised evenly instead of concentrating hits on
a few recent successes. In alternating mode, recovery still prefers a healthy
eligible menu in the other city over a weak endpoint in the preferred city;
single-city selection remains strict. A browser must report ready before it can
hold a place in the active scheduling queue.

All browser slots and all five preparation places are shared by proven and
unproven endpoints; there is no separate recovery allowance. When the browser
cap is reached, the idle finished browser farthest back in the rotation yields
its slot to the next endpoint in line; prepared menus are retained unless a
strictly healthier incoming endpoint replaces one. An already-ready menu still
counts as usable coverage regardless of its endpoint's history.
In alternating mode, ready menus also account for their endpoint cooldowns.
When the next city's supply is more than two minutes behind an eligible browser
parked in the other city, one browser prepares the needed city. Menus due sooner
are retained to avoid unnecessary form requests. Slot checks prefer alternating
cities, but an eligible menu in the other city can use a turn when the preferred
city has none ready. The skipped city keeps priority until it can run.
A ready status can reserve priority for at most five seconds after an eligible
worker asks. If that preferred browser does not claim the turn, another
responding eligible browser can use it, subject to the same request limits.

Parked workers recheck local scheduling within five seconds after a denial.
Regular monitoring spaces final requests at least 30 seconds apart across
the pool and per proxy. Browsers can prepare forms in parallel, but only one
final check can be in flight. After a successful check, the scheduler waits
at least 30 seconds from the recorded result before granting another check.
This deadline survives a restart. Browser delays, failed checks, site pauses
and quarantines can make the gap longer.

An explicitly longer `--interval` remains supported. With that configuration,
the target pool spacing adapts to healthy capacity, up to 50 seconds.
Round-robin rotation and the five-second fallback for an unresponsive worker
still apply. The dashboard labels an unanswered final request
as a slow response after 30 seconds, separately from a prepared appointment menu
waiting for its turn.

Three consecutive failed, granted form attempts (preparation or final checks) quarantine that endpoint for
30 minutes. Each subsequent failed recovery increases quarantine to 60, 120,
240 and then at most 360 minutes. Existing repeat failures are upgraded from
their saved failure timestamp; restarting never renews a quarantine by itself.
Heartbeats, background connection warnings, browser startup failures, and local
applicant/API-bridge/debugger/display failures do not add proxy strikes. A verified completed
check clears the streak. Quarantine and strikes survive restarts; resetting the
round or requesting a manual check cannot bypass quarantine. To override one
endpoint deliberately, select its port and use **Reset quarantine** in either
dashboard view. This queues a persistent per-port request that clears its
quarantine, retry cooldown and consecutive-failure streak. It does not interrupt
an active check, enable a disabled port, or bypass the shared scheduling gap.
The request survives a stopped monitor and is applied on the next start. After expiry the
endpoint can receive a limited recovery trial. A successful availability check
clears the streak and quarantine. Manually disabled endpoints stay disabled.
This is an endpoint quarantine, not an exit-IP blacklist: the monitor does not
record which residential exit IP the provider used. The dashboard shows the
quarantine and its remaining time. Browser-recovery backoff also survives runner
restarts.

A project-wide endpoint lock now lasts for the entire browser lifetime, including
manual result windows left open for inspection. Other runners and manual checks
skip an owned proxy. Existing browsers from older runners are detected before
launch, and a browser surviving a runner crash also blocks reuse. Distinct
endpoints can still run concurrently. This protects browsers managed by this
project; it does not identify separate endpoints sharing a provider's exit IP.

**Check location** selects Madrid, Barcelona, or both cities with a preference
for alternating. A missing eligible menu in one city does not hold up the other.
The preference follows the last granted city's saved assignment, including
attempts that later fail. Denied turns do not advance it. Each flow keeps its assigned
city through completion; changing the selector affects subsequent grants only.
The rotation counter, shared rate limits and proxy cooldowns survive restarts.
Both cities use the same pool and client rotation. The launcher and dashboard
share the location saved in `location-settings.json`. The timeline labels
results with their city, and its city filter can show either location separately.

Select a proxy and use **Queue check** to request a complete availability check.
It waits for the proxy's cooldown and shared round-robin turn. During a shared
Chrome run, **Open browser** is available for the proxy currently using the tab.
When the monitor is stopped, **Open browser** opens a separate inspection window.

The worker receives it on its next local report (normally within a minute),
then waits for the existing per-port cooldown and shared scheduling gate. A
check already in progress is not duplicated. Unstarted browsers retain their
startup cooldown. Queued requests survive restarts and clear only when a turn
is granted. Version 0.6.1 of the runner/extension adds this control channel.

The dashboard is a separate process and stays open when the monitor stops.
Start resumes saved profiles and counts; it cannot create a duplicate pool.
Possible-slot results lock the controls to preserve the winning browser.
Controls require a same-origin request and a per-server token, and the server
binds only to loopback. It serves no applicant, proxy or SMTP configuration
files. Unknown raw log lines are omitted instead of exposing arbitrary text.
Closing the dashboard tab does not stop the background monitor.

Open the dashboard locally at http://127.0.0.1:8766. For remote access, connect
the other device to the same Tailscale network and use the private dashboard URL
from `~/Library/Application Support/Spain Monitor/access.md`. Tailscale Serve
forwards requests to the Mac's loopback dashboard. The dashboard LaunchAgent's
`--tailnet-origin` must match the private URL. Keep the service on Tailscale
Serve so access stays restricted to the tailnet.

The `com.spain.monitor-dashboard` and `com.spain.tailscale` LaunchAgents start
at login. The old ngrok LaunchAgent is disabled.

The **Working now** panel shows active proxies first, with their city, last
confirmed form page, next expected page, and report freshness. Its six-step trail
distinguishes confirmed pages from the next page being opened; it is not a claim
that the next page has already loaded. **Include ready browsers** also shows
sessions waiting for their next turn. **Details** opens the same proxy's progress,
browser status, failure count, cooldown/quarantine and controls. Stale or offline
reports are not presented as live progress. Dashboard refreshes run every three
seconds; the runner health snapshot updates every 15 seconds.

**Booking** at http://127.0.0.1:8766/booking saves city and office
preferences. In the shared runner these are stored in the local database, while standalone mode uses private local preferences in
`booking-preferences.json`. The optional one-use preparation
above is available. **Open ICP booking tab** brings the preserved browser
forward without reloading it. Complete verification and save the receipt on ICP.

The diagnostic follow-up recognizes `dashboard-paused.json` as an intentional
stop and pauses itself instead of restarting the monitor. If that follow-up has
paused, resume it in Codex separately after restarting monitoring.

The dashboard retries failed slot emails from a private outbox. The booking page
shows email delivery status for a saved result. Automatic email is reserved for
possible appointments.

Run the Python, JavaScript and isolated Chrome checks explicitly:

```bash
for test_file in ./*.test.py; do python3 "$test_file" || exit 1; done
node --test chrome-monitor/*.test.cjs dashboard/*.test.cjs
python3 cita_monitor.py --self-test
python3 api_handoff_fixture.py --headless
```

### Dashboard launcher

Use `./run-monitor` to open the dashboard or `./run-monitor --check`
to verify the current settings. Select **Check location**, apply the selection
and click **Start monitor**. See the [shared setup](docs/shared-supabase.md).

### Standalone command line

```bash
export ICP_BROWSER_BINARY="$PWD/tmp/chrome-for-testing-157/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
python3 -u proxy_monitor.py --interval 30
```

With the same browser environment variable, check Madrid using its own runtime directory:

```bash
python3 -u proxy_monitor.py --province Madrid --interval 30 --runtime-dir tmp/proxy-monitor-madrid
```

Read current health without starting another pool:

```bash
python3 proxy_monitor.py --status --runtime-dir tmp/proxy-monitor-madrid
```

Version 0.6.0 writes a private `health.json` every 15 seconds, separating live
checking, cooldown, browser startup and stopped states from historical messages.
It includes completed-check totals, proxies that have reached a final result,
current form phase and the next browser alarm (subject to the shared scheduling
gate). The status command flags snapshots older than 60 seconds as stale.
An extension heartbeat reports locally each minute without contacting ICP.
It restores missing check alarms while preserving cooldowns; a running worker
that stops reporting for three minutes is recovered with the existing backoff.
A saved possible-slot result prevents a restarted runner from beginning checks
until that result is reviewed. Tunnel logs label destinations only as `icp` or
`other`, helping distinguish site connectivity from browser background traffic.

Both routes check fingerprinting without Cl@ve using the same Barcelona
applicant entry in `applicants.json`. The selected province controls the official
route. The extension checks for `Cualquier oficina`, verifies NIE is selected and
fills the saved birth year if the site requests it. Keep one active pool at a time.

The direct result records whether ICP exposed office options, parsed date
options, parsed time options, radio appointment cards (`rdbCita` with `Día:` and
`Hora:` labels), free `LIBRE` cells in the `VistaMapa_Datatable` calendar, or a
booking-related page that needs review. The snapshot records the detection time
and the booking page displays it in Madrid time. Office labels are kept in the
private result file. The checker leaves further booking steps in the preserved
browser.

The dashboard and runner default to `--interval 30`. A shared scheduling gate
enforces at least 30 seconds between final slot-check submissions, including
repeat submissions on the same proxy. A longer interval can be requested
explicitly; `--interval 300` still selects five minutes per proxy. Preparation has its own
30-second pool gate and respects failure cooldowns. The dashboard runs one
flow at a time. The standalone default runner prepares forms in parallel
(up to five flows); `--serial-checks` is a diagnostic that limits the pool to one
flow at a time. The grants are persisted before navigation, so simultaneous
alarms and runner restarts cannot compress the gap. Checks never overlap within
a browser. Slow pages and longer failure cooldowns can delay or skip turns. These
gates do not space every HTTP request within a form flow; they are a user-selected
schedule, not a published ICP rate limit.
An ICP **429 Too Many Requests** response pauses the whole monitor for 30 minutes.
An explicit ICP rejection pauses automatic browser launches, form preparation
and appointment checks for five minutes. If another rejection cluster occurs
within 30 minutes after the pause ends, the next pause lasts 30 minutes. The deadline survives a runner restart. Each
rejected proxy's saved message records the rejected page and, when ICP provides
one, its numeric support ID. The same detail appears in `monitor.log` and in
dashboard event history, so a pause can be traced to ICP's reference numbers.

This Mac has Chrome for Testing 157 installed at the path above. A bounded public
form comparison reached the information page in 157, while the cached 151 build
was rejected on the same VPN. This does not yet establish repeated proxy checks.
Without an explicit browser setting, the runner searches the Playwright cache,
which currently selects the older 151 build. Alternatively, pass `--browser /absolute/path/to/browser`
or set `ICP_BROWSER_BINARY` to an installed Chrome for Testing or Chromium
executable. Regular branded Chrome does not support the needed extension-loading
flag; [Chromium's announcement](https://groups.google.com/a/chromium.org/g/chromium-extensions/c/1-g8EFx2BBY/m/S0ET5wPjCAAJ)
documents this distinction. No Selenium session or remote-debugging port is used.

Each proxy gets its own private browser profile, authenticated proxy relay and
loopback applicant/alert bridge. TLS certificate verification remains enabled.
There is no direct-network fallback when a proxy fails. Applicant details go
only to the official ICP identity form; status files and logs exclude them.
Authenticated HTTP(S) proxies are supported. The initial CONNECT response has a
15-second timeout; errors identify the proxy port and connection stage without
logging credentials. Once a tunnel is established, failures close it instead of
inserting an HTTP response into its TLS stream.

Rejected, unfamiliar or failed checks never count as completed availability
checks. They retry after at least the per-proxy interval or five minutes,
whichever is longer, with increasing failure backoff up to 30 minutes. A closed
tab is replaced on its next retry; a stopped or stalled owned browser is
restarted. Persistent failures remain visible in the status and log.

Private runtime files are under `tmp/proxy-monitor/`: `status.json` contains
per-proxy result categories and completed-check counts, and `monitor.pid`
identifies the runner. Only one runner can use that runtime directory. When
running in the background, redirect its output to a private log in this folder.
The runner automatically uses `caffeinate` on this Mac to prevent idle sleep.
Chrome, the runner and the network must remain available; closing the laptop or
shutting it down interrupts checks.

Keep the same `--runtime-dir` across restarts to retain browser sessions and
cooldowns. Browser restarts discard session-scoped tab IDs and attach a new tab;
service-worker restarts within the same browser retain the active tab. Launch
times and failure deadlines survive runner restarts. This Mac's verified session is under
`tmp/vpn-test/runner-verification`. The current Madrid deployment uses
`tmp/proxy-monitor-madrid`; its status and log show which checks actually finish.
The Barcelona deployment is stopped. Version 0.4.1 completed fresh Madrid
availability checks through Decodo ports 10008 and 10001 on 9 November, each
reporting no appointments. Sanitized evidence is in
`tmp/proxy-monitor-madrid/live-verification.json`. These were separate proxy
sessions; a full-day unattended run has not been established.

The deployment fix gives each browser launch a fresh bundled worker URL and a
monotonically increasing extension version. A
local Chrome 157 reproduction showed that changing an unpacked extension's
manifest version while retaining its worker URL still executed the old code.
A fresh worker URL loaded the update, but subsequent launches with that changed
URL and an unchanged manifest version could fail to start the worker. A local
two-launch reproduction confirmed that changing both recovers an existing
profile and loads the new worker on the following restart. Old generated worker
files are removed before launching the replacement browser, so repeated recovery
does not accumulate worker bundles. The updated worker also discards tab IDs
from previous browser processes, and the form selector searches Madrid's
separate police dropdown. Existing browser profiles and cooldowns are retained.

A possible slot triggers the existing desktop/email alerts, stops other proxy
browsers and leaves the winning browser and its relay available while the runner
stays open. Nothing is reserved. Ctrl-C stops the runner and closes its owned
browsers.

A Codex heartbeat named **ICP monitor diagnostics** reviews logs and status every
15 minutes, investigates actionable failures, and applies focused fixes with
relevant tests. It stays quiet for unchanged no-slot results and known cooldowns.
The Python runner performs the scheduled checks independently of these reviews.

### Direct HTTP diagnostic

`direct_probe.py` performs one opt-in availability-request experiment. It pauses
the owned pool, prepares a fresh menu, and intercepts the actual outgoing POST
before Chrome sends it. Chrome then exits while the endpoint lock stays held;
Python submits that request once through the same proxy with TLS verification.
The existing scheduling deadlines remain in force. Normal monitoring resumes
afterward unless a possible slot requires review.

```bash
python3 direct_probe.py --runtime-dir tmp/proxy-monitor-madrid
```

Use `--ca-bundle /absolute/path/to/verified-ca-bundle.pem` if the server omits an
intermediate certificate. Validate that issuer against the trusted root bundle;
TLS verification cannot be disabled. Sanitized evidence is saved privately in
`direct-http-trial.json`; diagnostic results do not change the normal browser's
completed-check counter. A possible-slot response and session are saved privately
for review. This tests the final POST with a browser-prepared session, not a
complete browser-free monitoring loop.

For an explicitly selected diagnostic endpoint, `--ignore-local-cooldown` permits
one preparation and one availability request immediately. This override affects
only the temporary diagnostic; endpoint exclusivity, disabled-proxy controls and
possible-slot protection still apply. Existing production cooldowns remain saved,
and an actual trial check records its new attempt time.

For an explicitly authorized reuse experiment, add `--repeat-checks 1`, `2`, or
`3` together with the selected proxy and timer override. These tests repeat only
the captured availability POST in the same HTTP session after 3, 10, and 300
seconds respectively, with no form preparation or page navigation between them.
They stop on rejection, expiry, unfamiliar content, possible slots, or missing
fresh-document evidence. The operation timestamp, response changes, and cache
headers are compared without exposing operation identifiers. This establishes
response freshness, not whether the server queried its database again. Each
actual repeat records its attempt time so normal cooldowns survive the trial.
Repeats are diagnostic-only and do not enable request replay in production.
Use `--repeat-checks 1 --repeat-interval 300` to test normal-cadence reuse without
first making any rapid repeats. This separates possible timing restrictions from
form/session reuse failures.

`browser_fetch_probe.py` compares a different shortcut: it keeps the prepared
menu open and sends an availability fetch from that page's JavaScript context.
An optional single repeat rebuilds form data from the same document without
navigation. The repeat needs a separate persisted grant after its server-checked
delay; possible slots stop the experiment and are saved privately.

```bash
python3 browser_fetch_probe.py --runtime-dir tmp/proxy-monitor-madrid \
  --proxy HOST:PORT --ignore-local-cooldown \
  --repeat-checks 1 --repeat-delay 3 --timeout 240
```

This is an opt-in diagnostic, not a production transport. It uses the inspected
page's context through [Chrome's Runtime API](https://chromedevtools.github.io/devtools-protocol/tot/Runtime/#method-evaluate)
and records sanitized results in `browser-fetch-trial.json`. The default test
repeat delay is three seconds. Each HTTP response is retained privately as
`browser-fetch-responses/attempt-1.html` or `attempt-2.html` (0600 files in a
0700 directory); these files may contain session data and must not be shared.

On 10 November, DataImpulse 10029 completed the initial same-page fetch in both
Barcelona (0.875 seconds) and Madrid (0.874 seconds). Its Barcelona repeat after
300 seconds and Madrid repeat after three seconds both returned an unfamiliar
result instead of availability. The saved Madrid response explicitly reported
an expired session and required restarting the appointment request. Both repeats
used unchanged form data and returned newly generated documents. This shows that
waiting five minutes did not make this form/session reusable; it does not establish
the site's internal expiry rule. Evidence is in
`browser-fetch-dataimpulse-10029-delayed.json` and
`browser-fetch-dataimpulse-10029-rapid.json` under the Madrid runtime.
DataImpulse 10030 failed preparation before sending an availability request.
Production uses one direct fetch per freshly prepared session and the verified
procedure-page shortcut. Reusing a consumed form remains diagnostic-only.

Add `--http-reprepare` to test fresh HTTP form preparation after a successful
direct request, using the same browser-established cookie jar. This follow-up
does not send a second availability POST and reports its result separately.
Alternatively, `--http-return` tests the current result's observed
`goAc_opc_direct()` return control. It submits fresh result fields to
`acOpcDirect` and parks only a validated request menu. Unknown controls stop
before network activity; there is no root-page fallback. This mode saves the
result HTML privately in `direct-http-return-trial/response.html` for inspection.

On 10 November 2026, the direct trial returned a verified Madrid no-slot page
from `POST /icpplustiem/acCitar` in 2.681 seconds after Chrome had exited. The
first transport attempt exposed an omitted RapidSSL intermediate certificate;
the retry used an issuer verified against the trusted root bundle, with TLS
validation still enabled. Evidence is in
`tmp/proxy-monitor-madrid/direct-http-success-2026-11-10.json`.
This establishes one final POST using a browser-prepared session, not a reusable
HTTP-only monitoring loop.

Further same-session reuse trials on 10 November selected endpoints with
successful checks in their history. Decodo 10002 and DataImpulse 10041 each
returned a valid first Madrid no-slot result, then rejected the identical
availability POST three seconds later. DataImpulse 10003 returned a valid first
result but also rejected its only repeat after 300 seconds. Each repeat used the
current cookie jar with no preparation requests, under the same exclusive proxy
lease; no additional repeats followed a rejection. These observations do not
identify whether form tokens, session state, or another site check caused the
rejection. Sanitized evidence is preserved in
`direct-http-repeat-decodo-10002.json`, `direct-http-repeat-dataimpulse-10041.json`,
and `direct-http-repeat-dataimpulse-10003-delayed.json` under the Madrid runtime.
Request replay remains diagnostic-only.

A later Decodo port 10002 trial also returned a verified Madrid no-slot result
in 1.557 seconds with Chrome closed. Starting the next form sequence at
`/icpplus/index.html` using that same HTTP session returned a JavaScript
challenge. Evidence for both stages is in
`tmp/proxy-monitor-madrid/direct-http-decodo-10002-2026-11-10.json`.

A second Decodo trial returned a verified Barcelona no-slot result in 1.697
seconds. The current result's `Aceptar` control calls `enviar()`, whose literal
destination resolves to `/icpplustieb/index.html`. It does not offer the saved
Cl@ve-only page's `acOpcDirect` menu shortcut. The diagnostic stopped before
posting an unsupported return action; no second availability call was made.
Evidence is in `tmp/proxy-monitor-madrid/direct-http-return-trial.json`.

`http_flow_probe.py` separately tests cold preparation without launching Chrome.
It uses one exclusively owned proxy, fresh form fields and cookies, and the same
preparation/check scheduling gates as the monitor. It stops at a rejection or
challenge, saves sanitized results in `http-flow-trial.json`, applies a failure
cooldown, and resumes the previously running monitor. It does not change normal
browser check counts or enable HTTP transport in production.
The HTTP driver also enters the assigned city's procedure URL directly, requiring
four preparation requests rather than five, followed by one separately scheduled
availability POST.

```bash
python3 http_flow_probe.py --runtime-dir tmp/proxy-monitor-madrid \
  --proxy isp.decodo.com:10002 \
  --ca-bundle /absolute/path/to/verified-ca-bundle.pem
```

An optional `--cycles 2` tests a second scheduled check with fresh forms and the
same cookie jar, only if the first cycle succeeds. Possible-slot responses and
cookies are saved privately, and monitoring stays paused for review; this
diagnostic does not provide a browser booking handoff.

On 10 November 2026, a cold entry test on Decodo port 10002 returned HTTP 200
with an access/JavaScript challenge instead of the province form. Chrome was
stopped and the endpoint lease was held throughout the request. No availability
POST was sent. Evidence is in
`tmp/proxy-monitor-madrid/http-cold-entry-trial.json`. The normal browser monitor
was resumed with five parallel workflows; fully browser-free preparation is
currently blocked on that endpoint.

A later live trial verified direct procedure entry in Chrome on Decodo port
10002: Madrid reached a fresh menu without loading province selection, and its
direct availability POST returned a no-slot page in 1.551 seconds. Repeating
preparation over HTTP from the procedure URL still received a JavaScript
challenge, so production keeps browser-based session preparation. Evidence is in
`tmp/proxy-monitor-madrid/direct-procedure-entry-trial.json`.

Headless Chrome 157 was also tested with the current extension/API flow on
10 November 2026. All six local handoff scenarios passed with `--headless=new`,
including scripts, cookies and interactive results, with one upstream request
per scenario (`python3 api_handoff_fixture.py --headless`). Live trials on
Decodo 10010 with a fresh profile and Decodo 10008 with copied session data both
received an access rejection at the procedure page, before an availability
request. The regular headed browser on 10008 subsequently completed a verified
no-slot check through the normal direct API path.
These trials do not establish dependable headless monitoring; regular monitoring
therefore remains headed. Each trial held the endpoint's exclusive browser
lease, and the temporarily withdrawn regular proxy was restored afterward.
Local evidence is in `output/playwright/api-handoff-headless-evidence.json`;
private live evidence is in `tmp/headless-live-*/evidence.json`.

### Earlier Selenium runner

For a script that owns background browsers and uses multiple proxies:

```bash
python3 -u cita_monitor.py --headless --proxies proxies.txt --interval 360
```

This starts one isolated headless Chrome session per proxy. Your normal Chrome
window and the extension are not required. With six proxies, a 360-second
per-proxy interval staggers target starts by 60 seconds. Slow responses and
backoff can make checks less frequent. The computer running the script must stay
awake and connected; an always-on server is required if your Mac should be off.
This older workflow did not pass the 9 November live verification: seven
headless proxy checks received a security rejection and three had tunnel
failures. A visible Selenium check also received `Request Rejected` with HTTP
200 at the procedure POST. Use the extension-driven runner above; these failed
checks are not evidence that no appointments exist.

Authenticated HTTP and HTTPS proxies use separate loopback CONNECT relays, so
headless Chrome does not require a proxy login dialog. Credentials stay out of
Chrome's command line. Relays do not fall back to a direct connection when an
upstream proxy fails. Authenticated SOCKS proxies are not supported in headless
mode. The relay supports HTTPS tunnels and HTTP GET/HEAD downloads, including
certificate intermediates; certificate verification remains enabled.

`--headless` without an interval runs one browser check per proxy and exits. It
uses separate `.chrome-profile-headless*` profiles and `.icp-session-headless*`
cookie files. It cannot complete an interactive CAPTCHA or login. Existing
failure backoff still applies; headless mode does not guarantee acceptance by
ICP. Alerts use the existing SMTP configuration. A headless slot check closes
its background browser when the script stops, so continue in a normal browser;
nothing has been reserved.

With `applicants.json` and `proxies.txt` in place (see Setup), one command:

```bash
python3 -u cita_monitor.py --interval 300
```

Continuous mode automatically reads `proxies.txt` when present (or use `--proxies PATH` to choose another file). With five active proxies and `--interval 300`, check starts are A=0s, B=60s, C=120s, D=180s, E=240s, A=300s, B=360s. Each proxy has its own browser and at least 300 seconds between check starts; starts across all proxies are also kept at least 60 seconds apart. Browser startup and slow responses can delay a start, but cannot compress the following gap. The terminal logs `check started` separately from the later result. Unavailable proxies keep their turns unused and never make a working proxy run faster. If a Chrome window asks for the proxy username/password, enter it in that window. To stop: Ctrl-C. To stop leftover windows after an unclean exit: `pkill -f "user-data-dir=$PWD/.chrome-profile"`.

## Set up another computer

The shared data lives in Firestore (project `spain-cita-monitor`), so a second Mac or Linux machine only needs the repository, a copy of the Firestore service-account key, Python 3.10+ and a graphical desktop.

1. Clone the repository. `./run-monitor` creates `.venv`, installs `requirements.txt` and downloads Chrome for Testing 157 into `tmp/chrome-for-testing-157` on first run:

```bash
git clone https://github.com/romankc17/spain-cita-monitor.git
cd spain-cita-monitor
```

2. Copy `firestore-service-account.json` from the main Mac into the project root (it is Git-ignored; keep it private and mode `600`):

```bash
chmod 600 firestore-service-account.json
```

3. Start the dashboard and monitor with the launcher:

```bash
./run-monitor
```

4. Open **http://127.0.0.1:8766**, choose the **Check location** and click **Apply location**, then click **Start monitor**. Use `./run-monitor --check` to verify the Firestore connection and saved location without opening the dashboard.

If the launcher asks for a database URL, press Enter to use the Firestore key instead.

Notes for a second computer:
- Firestore holds the proxies, clients and booking preferences; SQLite on each computer holds only its own runner state (claims, leases, slot pause). Changes to proxies or clients on any dashboard apply to all computers (reads are cached for 15 seconds), so restart runners after changing proxies or credentials.
- To use another key file set `SPAIN_FIRESTORE_CREDENTIALS=/path/to/key.json`; to force local SQLite only set `SPAIN_SQLITE_PATH=/path/to/local.sqlite3`.
- `monitor.config.json`, `firestore-service-account.json` and `smtp.json` are Git-ignored; copy them separately if needed. `.spain-database-url` is only for an older Supabase Postgres setup.
- Without `firestore-service-account.json` the computer falls back to local-only SQLite (`tmp/spain-monitor.sqlite3`) and will not share proxies, clients or preferences with the main Mac.
- A possible slot pauses the shared pool for all computers until you release it from the Booking page on the computer that found it.
- Do not commit credentials, applicant data or proxy lists.

## Setup

### Use a VPN or the current connection

Connect the VPN before starting the monitor. With a working route, a single-session
check once per minute is:

```bash
python3 -u cita_monitor.py --direct --interval 60
```

`--direct` explicitly ignores `proxies.txt` and uses one Chrome session through the
current network, including a system VPN. Keep that connection unchanged during a
check; restart the monitor after changing VPN servers. `--direct` and `--proxies`
cannot be combined. The 60-second minimum is a software setting, not a published
ICP+ rate limit or a verified safe rate. Rejected checks wait at least five minutes
before retrying, with longer backoff for repeated failures. Longer intervals such
as `--interval 300` remain supported. Checks on one session never overlap.

Chrome checks fill the site's original controls and click its buttons, preserving
the page's validation, form encoding and current tokens. A possible slot triggers
the desktop alert before SMTP delivery and leaves its Chrome window open for you
to continue. Nothing is booked automatically.

On macOS, prefix the command with `caffeinate -i` to prevent idle system sleep
while the monitor runs. The machine still needs an active internet connection.

Requires Python 3 and Google Chrome or Chromium on macOS or Linux. Visible Linux
browser mode needs a graphical desktop session (`DISPLAY` or `WAYLAND_DISPLAY`).
Headless mode does not require a display. Interactive challenges require a
visible browser or remote desktop. Run Chrome as your normal user.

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

The site's “Solicitar Cita” handler changes the form action to `acCitar`. A direct
client must reproduce that POST with the current hidden fields and session. The
direct diagnostic above has verified one such request; the older full HTTP form
workflow still needs live validation. Chrome checks click the original button
so its current handler runs.

Continuously in Chrome, with five minutes between starts for each proxy and evenly staggered turns:

```bash
python3 -u cita_monitor.py --interval 300
```

`--interval N` sets the per-proxy interval; minimum spacing between check starts across proxies is `N ÷ (number of proxies)`. Alternatively, `--every N` sets that cross-proxy spacing and makes the per-proxy interval `N × (number of proxies)`, so `--every 60` is equivalent to `--interval 300` with five proxies. The per-proxy interval must be at least 60 seconds; this is a software limit, not a published site rate limit. Checks on one proxy never overlap; failed checks still consume its cooldown, and longer failure backoff remains in place. `--jitter S` adds up to S seconds of random delay; leave it at zero for uniform target spacing. These times apply to whole availability checks, each of which navigates several form steps.

Interval mode always checks inside Chrome (HTTP replay is not used there): startup captures open one window at a time (ten simultaneous F5 challenges can stall renderers), wait for the office list, and reuse that verified page for the first check. The flow paces itself with human-like delays between form steps to keep the F5 bot score low. A session that completes a check keeps its cookies — they pin it to a healthy backend node; verification cookies survive access rejections and their cooldown retries. Full cookie resets remain limited to other flow failures or a bounce to the app's index/infogenerica interstitials, which the flow retries automatically. If F5 rejects a request, the session waits at least its per-proxy interval and retries in the same window before escalating; a persistent block or repeated failure closes the browser and re-captures a fresh session — that also handles a sticky proxy rotating its exit IP. If the proxies themselves fail (e.g. traffic exhausted), sessions back off and keep retrying, so the monitor resumes by itself once they work again. When a possible slot appears, the script logs an alert, attempts a desktop notification, and stops. Ctrl-C cancels challenge waiting without needing Enter.

A slow check can miss its next scheduled turn. The monitor delays or skips that turn instead of overlapping checks or shortening the per-proxy cooldown.

Recovery waits before reopening Chrome and captures one browser at a time. Only a completed availability check resets the failure backoff. A rejected or redirected session does not blacklist a backend for other sessions.

`ERR_TUNNEL_CONNECTION_FAILED` means the proxy tunnel could not be established; it is not an availability result. If a proxy repeatedly fails for ICP+, comment out its line in `proxies.txt`. Restart after editing the proxy list. Restore the line once its connection works again.

## Rejected requests

`Request Rejected` can arrive with HTTP 200. It is an access rejection, not proof that Chrome failed to execute JavaScript. The monitor reports the support ID from both extension-driven pages and direct availability responses, and treats HTTP 403/429 as blocked too. Only a bounded identifier containing at least one digit is retained; other page text and applicant details are never sent from the page. HTTP responses cannot run JavaScript, so they are inspected immediately instead of waiting for the page to change.

The office-selection page contains a general “no appointments” notice. This is not
an availability result for the selected procedure. If the flow returns to that
page after accepting a procedure, the monitor reports a failed check instead of
`no_slots`. A system-error page before the applicant form also fails the check and
uses the normal retry backoff instead of immediately repeating the flow.

Copying cookies from a working Chrome window does not guarantee that plain HTTP requests will be accepted — that is why interval mode checks in Chrome throughout. If Chrome itself is rejected, the session cools down and retries in the same window before re-capturing; the script cannot guarantee clearance of a site-side block.

The proxy URL also does not guarantee a permanent exit IP. Decodo lists `es.decodo.com:10001–19999` as [sticky ports](https://help.decodo.com/docs/residential-proxy-endpoints-and-ports), but its [default sticky session lasts 10 minutes](https://help.decodo.com/docs/residential-proxy-custom-sticky-sessions) and can rotate earlier if the residential device goes offline. A saved cookie file can outlive that network session.

Run the built-in checks after changing the code:

```bash
python3 cita_monitor.py --self-test
```

SOCKS proxies (`socks5://…`) are supported via the `requests[socks]` extra in `requirements.txt`. `proxies.txt` is Git-ignored because it can contain credentials.

The manual Barcelona booking guide is in [`docs/barcelona-tie-appointment.md`](docs/barcelona-tie-appointment.md).
