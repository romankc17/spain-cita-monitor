# Barcelona appointment monitor in regular Chrome

Version 0.8.0 repeats the official Barcelona fingerprint appointment forms without
Cl@ve for each check. It never selects a date, books, cancels or confirms an
appointment. It uses one Chrome tab through the current network, including NordVPN.

The continuous proxy runner additionally prepares forms before a scheduled slot
check, parks at **Solicitar Cita**, and submits only after the shared scheduler
grants the final check. It reuses the same proxy-owned browser throughout. This
preparation mode does not change the regular Chrome extension's manual start flow.

## Current validation

On 9 November 2026, the isolated extension-driven runner in `proxy_monitor.py`
completed two fresh checks through Decodo port 10008. Both returned a Cl@ve-only
offer. Version 0.4.1 subsequently completed fresh Madrid checks through ports
10008 and 10001, each reporting no appointments. The current province selector is matched by its label because its option
value is now a URL. Procedure selection searches all procedure groups, including
Madrid's separate immigration and police dropdowns. Form-selection errors are
reported separately from access rejections. Session restoration checks the tab's
current URL before acting on an older navigation event. Browser restarts discard
old tab IDs while preserving completed checks and retry deadlines. Each runner
launch uses a fresh bundled worker URL: a local Chrome 157 reproduction showed
that changing the manifest version alone retained the previous worker code. The standalone runner adds authenticated proxy
relays, automatic startup, failure backoff and browser recovery; see the root
README for the command and current private status file.

On 27 October 2026, regular Chrome through NordVPN Spain #304 completed two manual
checks. ICP reported no appointments without Cl@ve and appointments with Cl@ve.
Selenium was rejected on the same VPN. Desktop notification tests succeeded and
the SMTP server accepted the explicit test emails.

The installed version 0.1 was stopped: refreshing the final POST result produces
Chrome's form-resubmission confirmation and cannot run unattended. Its displayed
check count does not establish repeated fresh backend checks. A normal GET also
redirected out of the appointment flow. Version 0.4.1 restarts through the official
forms instead. It has passed automated tests but still needs an extension reload
and live validation. A 24-hour unattended run has not been established.

## Setup on this Mac

1. Connect NordVPN to Spain and keep the connection stable.
2. Load `/Users/roman/dev/spain/chrome-monitor` through Chrome's extension manager.
   If already installed, click **Reload** on **ICP appointment monitor** to apply
   version 0.8.0. The installed ID is `gbmmhfdfglcohnhbedffaicfjnggbnjd`.
3. After approving access to the saved applicant, start the local bridge:

   ```bash
   cd /Users/roman/dev/spain
   caffeinate -i python3 -u notification_bridge.py \
     --extension-id gbmmhfdfglcohnhbedffaicfjnggbnjd --allow-applicant
   ```

   Stop an older bridge before starting this one. The optional `--allow-applicant`
   flag enables rotating through enabled clients from this project's private
   `applicants.json`. Access is disabled without that flag. The bridge binds only
   to `127.0.0.1:8765`, restricts browser access to this extension, and requires a
   fresh authentication token. It reuses the private `smtp.json` for email.

4. Open the official ICP start page in regular Chrome. Open the monitor popup,
   choose an interval and click **Start on this tab**. It selects Barcelona,
   fingerprinting, **without Cl@ve**, fills the saved NIE, name and nationality,
   and clicks **Solicitar Cita**. Only a completed availability result counts.
5. Check that several completed-check counts and last-check times advance before
   relying on it unattended. **Test desktop + email alert** sends an explicit
   test message, not an appointment alert.

Applicant details pass from the local file through the extension to the official
ICP identity form only. They are not saved in extension storage or included in
alerts, request logs or status messages. The extension stores only monitoring
state, tab ID, timing and result categories. No applicant details are sent back
from the page to the bridge. Keep the private configuration files private.

The default interval is 60 seconds between scheduled starts. Chrome may delay
alarms; unfinished checks never overlap and time out after 90 seconds. This is
not an established safe ICP rate or an exact scheduling guarantee. More browser
sessions or faster requests do not establish a lower blocking risk.

A rejection, unfamiliar form, failed applicant access, timeout, closed tab or
unexpected navigation pauses monitoring and shows a desktop alert. Restore
the session and start again. A possible slot stops further checks, preserves the
page and triggers desktop and email alerts. Nothing is booked, and availability
can disappear before you act.

Keep Chrome open, the Mac awake, the bridge running and the VPN connected. Idle
sleep prevention does not survive shutdown or a closed laptop lid. No proxy
purchase is needed for this test setup.

## Checks

```bash
node --test chrome-monitor/monitor.test.cjs
python3 proxy_monitor.test.py
python3 notification_bridge.test.py
python3 cita_monitor.py --self-test
```

Tests cover the form sequence, stale results, classification, non-overlapping
checks, pause behavior, alert failures, alarm restoration and local bridge access
controls. They do not establish ICP's rate limits, session lifetime, acceptance
of extension-driven submissions or continuous live availability checking.
