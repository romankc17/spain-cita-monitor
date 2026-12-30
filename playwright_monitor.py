"""Run the shared pool in one Chrome process with a private context per check."""
import asyncio
import json
import logging
import os
import re
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.async_api import Error, async_playwright

from cita_monitor import SUPPORT_ID_PATTERN, notify, send_slot_email
from monitor_paths import ROOT
from monitor_settings import disabled_marker
from notification_bridge import fetch_webhook_sms_code, take_sms_code
from proxy_monitor import BOOKING_REFERENCE, SharedBrowserSession, write_health

ORIGIN = 'https://icp.administracionelectronica.gob.es'
ROUTES = {'Barcelona': ('icpplustieb', 8), 'Madrid': ('icpplustiem', 28)}
NEXT_PAGE = {'procedure': 'information', 'information': 'identity', 'identity': 'menu', 'menu': 'result'}
RESULTS = {'no_slots': 'No appointments available.',
           'clave_only': 'No slots without Cl@ve; Cl@ve slots are offered.'}
WORLD = 'ICPMonitor'
# The page cannot call the binding or read applicant data from the isolated world.
# Only the existing content script runs here. Responses go back to the originating document.
BRIDGE = """
const replies = new Map();
let sequence = 0;
const chrome = {runtime: {
  onMessage: {addListener() {}},
  sendMessage: message => new Promise(resolve => {
    const id = ++sequence;
    replies.set(id, resolve);
    sendToMonitor(JSON.stringify({id, message, url: location.href}));
  })
}};
function respond(id, response) {
  const resolve = replies.get(id);
  replies.delete(id);
  resolve?.(response);
}
"""


def content_script():
    directory = ROOT / 'chrome-monitor'
    scripts = '\n'.join((directory / name).read_text() for name in ('classify.js', 'booking.js', 'content.js'))
    return f"""if (window === window.top && location.origin === {json.dumps(ORIGIN)}
        && /^\\/icpplustie[mb]\\//.test(location.pathname)) {{
      {BRIDGE}
      {scripts}
      globalThis.respond = respond;
      // The menu can replace its contents without creating a new document.
      // Inspect the current visible result even if the initial event already ran.
      globalThis.readAvailability = () => {{
        if (!['menu', 'result'].includes(phase)) return null;
        const text = document.body?.innerText || "";
        if (!IcpMonitor.hasNoSlotsResult(normalizedPage(text))) return null;
        const button = document.querySelector(controls.menu);
        if (phase === 'menu' && appointmentButton(button) && !unavailableByMarkup(button)) return null;
        if (navigationEntry?.responseStatus >= 400 || IcpMonitor.forbiddenPage(document.title, text)) return null;
        const kind = IcpMonitor.classify({{
          url: location.href, text, missingControls: phase === 'menu',
          identityForm: !!document.querySelector('#txtIdCitado'),
          procedureForm: !!document.querySelector(PROCEDURES),
          bookingControls: !!bookingEvidence()
        }});
        return ['no_slots', 'clave_only'].includes(kind) ? {{phase, kind, url: location.href}} : null;
      }};
    }}"""


def now_ms():
    return round(time.time() * 1000)


class ContextWorker(SharedBrowserSession):
    """Share proxy selection and the booking plan with the extension runner."""

    def __init__(self, sessions, index=0):
        super().__init__(sessions, index)
        self.context = self.page = self.task = None
        self.messages = asyncio.Queue()
        self.documents = {}
        self.started = None
        self.selection = None

    def browser_alive(self):
        return self.page is not None and not self.page.is_closed()

    def report(self, **changes):
        previous = self.controller.saved_statuses.get(self.tag, {'checks': 0})
        self.report_status({**previous, **changes})

    async def start_flow(self, browser, script):
        self.started = time.monotonic()
        self.selection = None
        self.booking_plan = self.booking_next = None
        self.booking_armed = False
        self.server = SimpleNamespace(current_applicant=None)
        self.messages = asyncio.Queue()
        self.relay = self.create_relay()
        self.context = await browser.new_context(proxy={'server': self.relay.url}, locale='es-ES',
                                                 no_viewport=True)
        self.page = await self.context.new_page()
        self.page.on('close', lambda: self.messages.put_nowait(None))
        self.cdp = await self.context.new_cdp_session(self.page)
        await self.cdp.send('Page.enable')
        self.cdp.on('Runtime.executionContextCreated', self.document_created)
        self.cdp.on('Runtime.executionContextDestroyed', lambda event: self.documents.pop(event['executionContextId'], None))
        self.cdp.on('Runtime.executionContextsCleared', lambda *args: self.documents.clear())
        await self.cdp.send('Runtime.enable')
        await self.cdp.send('Runtime.addBinding', {'name': 'sendToMonitor', 'executionContextName': WORLD})
        self.cdp.on('Runtime.bindingCalled', self.receive)
        await self.cdp.send('Page.addScriptToEvaluateOnNewDocument', {'source': script, 'worldName': WORLD})
        context_seconds = time.monotonic() - self.started
        self.report(running=True, kind='checking', message='Starting the first check.', lastStart=now_ms(),
                    pendingAt=None, preparingAt=None, phase=None, warmUntil=None, nextCheckAt=None)
        while True:
            grant = self.acquire_preparation()
            if grant['granted']:
                break
            if self.paused():
                return
            await self.wait_until(grant['retryAt'])
        self.province = grant['province']
        root, number = ROUTES[self.province]
        self.report(phase='procedure', staticResourceFilter=False,
                    message='Preparing the official forms before the next slot check.')
        self.prepared = time.monotonic()
        logging.info('[%s] Playwright context ready in %.2fs; scheduler wait %.2fs', self.tag,
                     context_seconds, self.prepared - self.started - context_seconds)
        await self.page.goto(f'{ORIGIN}/{root}/citar?p={number}&locale=es', wait_until='commit', timeout=120000)
        await self.follow_pages()

    def document_created(self, event):
        context = event['context']
        if context['name'] == WORLD:
            self.documents[context['id']] = context['uniqueId']

    def receive(self, event):
        document = self.documents.get(event['executionContextId'])
        if event['name'] == 'sendToMonitor' and document:
            self.messages.put_nowait((document, json.loads(event['payload'])))

    async def respond(self, document, request, response):
        # An old document can disappear during a user-initiated navigation.
        await self.cdp.send('Runtime.evaluate', {'uniqueContextId': document,
            'expression': f"respond({request['id']}, {json.dumps(response)})"})

    def paused(self):
        c = self.controller
        return (c.shared_pause or c.found_proxy or c.site_pause_until() > now_ms()
                or disabled_marker(c.directory, self.tag).exists())

    async def wait_until(self, deadline):
        await asyncio.sleep(min(2, max(0.1, (deadline - now_ms()) / 1000)))

    async def next_page(self):
        if self.controller.saved_statuses[self.tag]['phase'] != 'result':
            return await asyncio.wait_for(self.messages.get(), timeout=120)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                return await asyncio.wait_for(self.messages.get(), timeout=1)
            except asyncio.TimeoutError:
                if not self.browser_alive():
                    return None
            for document in list(self.documents.values()):
                try:
                    reply = await self.cdp.send('Runtime.evaluate', {
                        'uniqueContextId': document, 'returnByValue': True,
                        'expression': 'globalThis.readAvailability?.()'
                    })
                except Error:
                    # A navigation may have replaced this document during the read.
                    continue
                result = reply.get('result', {}).get('value')
                if result and result['url'] == self.page.url:
                    return document, {'url': result['url'], 'message': {'type': 'page', **result},
                                      'visibleResult': True}
        raise asyncio.TimeoutError

    async def follow_pages(self):
        submitted_document = None
        while True:
            event = await self.next_page()
            if event is None:
                raise Error('Closed page')
            document, request = event
            message = request['message']
            if message['type'] != 'page':
                continue
            phase, kind = message['phase'], message['kind']
            expected = self.controller.saved_statuses[self.tag]['phase']
            root, _ = ROUTES[self.province]
            if not request['url'].startswith(f'{ORIGIN}/{root}/') or request['url'] != self.page.url:
                raise Error('Unexpected navigation')
            # ICP sometimes returns a negative result on the form's own URL.
            # Require a new document so an old menu cannot complete a check.
            same_form_result = (kind in RESULTS and (document != submitted_document or request.get('visibleResult'))
                                and NEXT_PAGE.get(phase) == expected)
            if phase != expected and not same_form_result:
                raise Error('Unexpected navigation')
            if kind in ('attention', 'blocked'):
                self.fail_page(message)
                return
            if kind in RESULTS or kind == 'possible_slots':
                await self.finish(document, request)
                return
            if kind != 'form' or phase not in NEXT_PAGE:
                raise Error('Unexpected page')
            if self.paused():
                self.report(phase=None, preparingAt=None, pendingAt=None, message='Waiting for ICP site cooldown.')
                return
            action = {'action': phase, 'province': self.province}
            if phase == 'identity':
                try:
                    applicant, _ = await asyncio.to_thread(self.controller.client_roster.next_form)
                except (ValueError, OSError):
                    self.failure('saved applicant access failed.')
                    return
                self.server.current_applicant = applicant
                action['applicant'] = applicant
            if phase == 'menu':
                if not await self.wait_for_turn():
                    return
            else:
                self.report(phase=NEXT_PAGE[phase], message=f'Preparing through the official {phase} form.')
            if self.paused():
                self.report(phase=None, preparingAt=None, pendingAt=None, message='Waiting for ICP site cooldown.')
                return
            submitted_document = document
            await self.respond(document, request, action)

    async def wait_for_turn(self):
        deadline = now_ms() + 60000
        self.report(phase='menu', preparingAt=None, warmUntil=deadline,
                    message='Appointment menu ready; waiting for the scheduled slot check.')
        while now_ms() < deadline and not self.paused() and self.browser_alive():
            turn = self.controller.acquire_turn(self.tag, self.interval, 0, self.province)
            if turn['granted']:
                self.report(phase='result', warmUntil=None, nextCheckAt=None,
                            message='Checking slots from the prepared appointment menu.')
                return True
            if turn.get('province', self.province) != self.province:
                break
            await self.wait_until(turn['retryAt'])
        self.report(phase=None, warmUntil=None, message='Prepared menu expired or superseded.')
        return False

    def fail_page(self, message):
        reason = message.get('reason')
        detail = {'forbidden': 'ICP rejected access (HTTP 403 Forbidden)',
                  'rate_limited': 'ICP returned 429 Too Many Requests',
                  'access_denied': 'ICP returned an access-denied page',
                  'missing_control': 'An expected form control is missing',
                  'empty_document': 'ICP returned an empty document'}.get(reason)
        if not detail:
            detail = 'ICP rejected access' if message['kind'] == 'blocked' else 'ICP returned an unfamiliar form'
        support = message.get('supportId', '')
        suffix = f' Support ID: {support}.' if re.fullmatch(SUPPORT_ID_PATTERN, support) else ''
        self.failure(f"{detail} on the {message['phase']} page.{suffix} Check the tab.",
                     delay=60 if message['kind'] == 'blocked' or reason == 'rate_limited' else 30)

    def failure(self, detail, delay=30):
        self.report(kind='attention', running=True, message=f'Monitoring paused: {detail}',
                    pendingAt=None, preparingAt=None, phase=None, warmUntil=None,
                    failures=self.failures + 1, retryAt=now_ms() + delay * 1000)

    async def finish(self, document, request):
        message = request['message']
        kind = message['kind']
        completed = now_ms()
        changes = dict(kind=kind, checks=self.controller.saved_statuses[self.tag]['checks'] + 1,
                       pendingAt=None, preparingAt=None, phase=None, warmUntil=None, lastCheck=completed,
                       retryAt=None, failures=0, message=RESULTS.get(kind))
        logging.info('[%s] Playwright %s: %.2fs from preparation, %.2fs including context setup and scheduling',
                     self.tag, message['phase'], time.monotonic() - self.prepared, time.monotonic() - self.started)
        if kind in RESULTS:
            self.report(**changes)
            return
        if self.controller.found_proxy:
            return
        evidence = message['bookingEvidence']
        stage = 'times_available' if evidence['times'] else 'dates_available' if evidence['dates'] else 'office_selection_available'
        changes.update(running=False, bookingTabOpen=True, bookingTabCheckedAt=completed,
                       bookingEvidence={**evidence, 'stage': stage, 'observedAt': completed / 1000,
                                        'dashboardAlerts': os.environ.get('ICP_DASHBOARD_ALERTS') == '1'},
                       message=f'Possible appointment found. {self.province}: open the ICP tab now; nothing has been booked.')
        self.report(**changes)
        await self.page.bring_to_front()
        await asyncio.to_thread(notify, changes['message'])
        if not changes['bookingEvidence']['dashboardAlerts']:
            await asyncio.to_thread(send_slot_email, changes['message'])
        await self.booking(document, request)

    def booking_allowed(self, request, step):
        url = urlsplit(request['url'])
        root, _ = ROUTES[self.province]
        if (url.query or url.fragment or request['url'] != self.page.url or
                not request['url'].startswith(f'{ORIGIN}/{root}/')):
            return False
        path = url.path.split(';')[0].split('/')[-1]
        stage = self.controller.saved_statuses[self.tag].get('bookingStage')
        if not stage:
            return path == 'acCitar' and step in ('office', 'offer')
        if step == 'contact':
            return stage == 'office' and path in ('acVerFormulario', 'acVerificaSede')
        if step == 'offer':
            return stage in ('contact', 'selected') and path in ('acCitar', 'acOfertarCita', 'acVerificarCita')
        if step == 'confirm':
            return stage == 'selected' and self.selection and path == 'acVerificarCita'
        if step == 'sms':
            return stage in ('selected', 'sms', 'confirming') and self.selection and path == 'acVerificarCita'
        return step == 'receipt' and stage == 'confirming' and path == 'acGrabarCita'

    async def booking(self, document, request):
        """Keep the original tab and use the existing one-use booking permissions."""
        while self.browser_alive():
            message = request['message']
            step = message.get('bookingStep') or message.get('step')
            response = {}
            stage = self.controller.saved_statuses[self.tag].get('bookingStage')
            if message['type'] == 'booking-outcome' and request['url'] == self.page.url:
                if message.get('selected') is False:
                    self.report(bookingStage='manual')
                elif stage == 'offer' and message.get('selection'):
                    self.selection = message['selection']
                    self.report(bookingStage='selected')
                elif stage == 'receipt' and message.get('booked') and BOOKING_REFERENCE.fullmatch(message.get('reference', '')):
                    self.report(bookingStage='booked', bookingReference=message['reference'])
            elif step and self.controller.shared_database is not None and self.booking_allowed(request, step):
                status = self.controller.saved_statuses[self.tag]
                plan = self.booking_step(step, status['lastCheck'], self.province)
                if plan:
                    if step in ('confirm', 'sms'):
                        plan['selected'] = self.selection
                    booking_stage = step
                    if step == 'sms':
                        code = take_sms_code(self.controller.directory / 'sms-code.json')
                        if not code:
                            code = await asyncio.to_thread(fetch_webhook_sms_code, os.environ.get('SMS_WEBHOOK_TOKEN', ''))
                        if code:
                            plan.update(smsCode=code, typeDelayMs=95)
                            booking_stage = 'confirming'
                        else:
                            plan = {'smsWait': True}
                    if step == 'confirm':
                        booking_stage = 'confirming'
                    if step == 'contact':
                        plan['typeDelayMs'] = 95
                    self.report(bookingStage=booking_stage)
                    response = {'booking': plan}
            await self.respond(document, request, response)
            while self.browser_alive():
                try:
                    event = await asyncio.wait_for(self.messages.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                if event is None:
                    break
                document, request = event
                break
        self.report(bookingTabOpen=False, bookingTabCheckedAt=now_ms())

    async def run(self, browser, script):
        try:
            await self.start_flow(browser, script)
        except (Error, asyncio.TimeoutError, OSError, ValueError) as error:
            if self.controller.found_proxy == self.tag:
                self.report(bookingTabOpen=self.browser_alive(), bookingStage='manual')
                while self.browser_alive():
                    await asyncio.sleep(1)
                self.report(bookingTabOpen=False)
            else:
                phase = self.controller.saved_statuses.get(self.tag, {}).get('phase') or 'procedure'
                logging.warning('[%s] Playwright flow error: %s: %s', self.tag, type(error).__name__, str(error)[:300])
                self.failure(f'Browser navigation failed on the {phase} page. {type(error).__name__}.')
        finally:
            if self.context:
                try:
                    await self.context.close()
                except Error:
                    logging.warning('[%s] Chrome disconnected during context cleanup', self.tag)
            self.page = self.context = self.server = None
            self.documents.clear()
            if self.relay:
                self.relay.close()
                self.relay = None
            self.ownership.release()
            self.controller.ready_tags.discard(self.tag)
            self.active = None


async def monitor(workers, sessions, binary):
    controller = workers[0].controller
    script = content_script()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=str(binary), headless=False,
                                                   args=['--disable-background-timer-throttling'])
        logging.info('Chrome started for the shared Playwright pool with %d workers', len(workers))
        next_health = 0
        try:
            while browser.is_connected():
                controller.sync_shared_pause()
                controller.sync_pool_reset(sessions)
                controller.sync_quarantine_resets(sessions)
                controller.sync_countdown_reset(sessions)
                for worker in workers:
                    if worker.task and worker.task.done():
                        worker.task.result()
                        worker.task = None
                    if worker.task is None and worker.select_proxy() is None:
                        worker.task = asyncio.create_task(worker.run(browser, script))
                    if worker.browser_alive() and controller.requested_browser(worker.tag):
                        try:
                            await worker.page.bring_to_front()
                            worker.report(browserOpenedAt=now_ms())
                        except Error:
                            logging.warning('[%s] The requested page is no longer available', worker.tag)
                if controller.health_dirty or time.monotonic() >= next_health:
                    write_health(controller, sessions, workers[0].province, workers[0].interval, browser=workers)
                    next_health = time.monotonic() + 15
                await asyncio.sleep(0.25)
        finally:
            tasks = [worker.task for worker in workers if worker.task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await browser.close()


def run_pool(workers, sessions, binary):
    asyncio.run(monitor(workers, sessions, binary))
