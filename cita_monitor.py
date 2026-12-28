#!/usr/bin/env python3
"""Monitor ICP+ for TIE appointments with saved HTTP cookies or a live Chrome session.

One script, two modes:
  (default)            check every session once, in parallel, over HTTP
  --capture            open Chrome and check in that browser session
  --interval N         keep checking in parallel Chrome windows on a uniform grid
  --headless           run an owned browser without a visible window
  --every N            like --interval, but target N seconds between requests
                       across all sessions (interval = N x session count)

The script reads responses and alerts a human. It never books an appointment.
"""

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import smtplib
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin, urlparse

import certifi
import requests
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.support.ui import Select, WebDriverWait
from proxy_relay import AuthenticatedProxyRelay
from proxy_ownership import ProxyOwnership
from monitor_settings import SESSION_PROXY_HOSTS


DEFAULT_URL = "https://icp.administracionelectronica.gob.es/icpplustieb/citar?p={code}&locale=es"
MADRID_URL = "https://icp.administracionelectronica.gob.es/icpplustiem/citar?p={code}&locale=es"
PROVINCES = {8: "Barcelona", 28: "Madrid"}
MIN_CHECK_GAP = 60
BLOCK_COOLDOWN = 300
NO_SLOTS = ("EN ESTE MOMENTO NO HAY CITAS DISPONIBLES", "NO HAY CITAS DISPONIBLES")
CLAVE_ONLY = "DISPONIBLES PARA LA RESERVA SIN CL@VE"
BLOCKED = (
    "INTRUSION PREVENTION VIOLATION",
    "INTRUSION PREVENTION TRIGGERED",
    "REQUEST REJECTED",
    "REQUESTED URL WAS REJECTED",
)
CHALLENGE_TEXT = ("PLEASE ENABLE JAVASCRIPT", "YOUR SUPPORT ID IS")
BOOKING_IDS = ("txtFecha", "txtHora", "btnSiguiente")
BOOKING_TEXT = ("SELECCIONE LA CITA", "SELECCIONE LA FECHA")
CONFIRM_BUTTON = "SOLICITAR CITA"
ERROR_TEXT = (
    "NO SE HA PODIDO",
    "INTENTELO DE NUEVO",
    "DATOS INCORRECTOS",
    "DATOS NO ENCONTRADOS",
    "SESION EXPIRADA",
)

POST_SCRIPT = r"""
const [url, data] = arguments;
const form = document.createElement("form");
form.method = "POST";
form.action = url;
for (const [name, value] of Object.entries(data)) {
  const input = document.createElement("input");
  input.type = "hidden";
  input.name = name;
  input.value = value;
  form.appendChild(input);
}
document.body.appendChild(form);
form.submit();
"""


class AccessBlocked(RuntimeError):
    pass


class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    CYAN = "\033[36m"


USE_COLOR = sys.stdout.isatty()


def log(tag, message, color=""):
    """One clean status line: dim timestamp, cyan tag, colored message."""
    stamp = datetime.now().strftime("%H:%M:%S")
    if USE_COLOR:
        print(f"{C.DIM}{stamp}{C.RESET} {C.CYAN}[{tag}]{C.RESET} "
              f"{color}{message}{C.RESET if color else ''}", flush=True)
    else:
        print(f"{stamp} [{tag}] {message}", flush=True)


class IndexRedirect(RuntimeError):
    """ICP+ bounced the flow to its index page; restart from the entry URL."""


def flow_error(url, message):
    # index.html and infogenerica are transient interstitials: ICP+ bounces the
    # flow there on app hiccups; restart from the entry URL instead of failing.
    if urlparse(url).path.endswith(("index.html", "infogenerica")):
        raise IndexRedirect(url)
    raise RuntimeError(message)


def human_pause(driver):
    # Chrome mode only: HTTP replay stays fast. Pacing between form steps keeps
    # the request pattern closer to a human and gives F5's telemetry beacons
    # time to fire — POSTing right after the office list renders gets rejected.
    if not isinstance(driver, RequestsDriver):
        time.sleep(random.uniform(4, 9))


# ---------------------------------------------------------------------------
# ICP+ page flow
# ---------------------------------------------------------------------------

def normalized(text):
    return "".join(
        char for char in unicodedata.normalize("NFKD", text).upper()
        if not unicodedata.combining(char)
    )


def challenge_present(page):
    page = normalized(page)
    return all(marker in page for marker in CHALLENGE_TEXT) or (
        "REQUEST REJECTED" in page and "YOUR SUPPORT ID IS" in page
    )


SUPPORT_ID_PATTERN = r"(?=[0-9A-Z-]*[0-9])[0-9A-Z-]{1,64}(?![0-9A-Z-])"


def support_id(page):
    match = re.search(rf"SUPPORT ID IS[:\s<]*({SUPPORT_ID_PATTERN})", normalized(page))
    return match.group(1) if match else None


def classify_page(title, body, booking_form_present, confirm_prompt=False):
    page = normalized(f"{title}\n{body}")
    if CLAVE_ONLY in page:
        return "clave_only"
    if any(marker in page for marker in NO_SLOTS):
        return "no_slots"
    if booking_form_present or any(marker in page for marker in BOOKING_TEXT):
        return "available"
    if confirm_prompt:
        return "confirm"
    if any(marker in page for marker in ERROR_TEXT):
        return "error"
    return None


def current_page(driver, method, url, timeout=45, expected=None, stop=None):
    deadline = time.monotonic() + timeout
    http = isinstance(driver, RequestsDriver)
    source = "HTTP" if http else "Chrome"
    context = f"{source} during {method} {urlparse(url).path}"
    while True:
        if stop and stop.is_set():
            raise InterruptedError("Session capture cancelled")
        try:
            source = driver.page_source
        except WebDriverException:
            source = None
        if source is None:
            # The renderer can stall under load (e.g. ten F5 challenges at
            # once); keep polling until the deadline instead of aborting.
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Chrome stopped responding during {context}")
            if stop:
                stop.wait(2)
            else:
                time.sleep(2)
            continue
        soup = BeautifulSoup(source, "html.parser")
        text = soup.get_text(" ", strip=True)
        page = normalized(f"{soup.title.get_text(' ', strip=True) if soup.title else ''}\n{text}")
        identifier = support_id(page)
        detail = f" Support ID: {identifier}." if identifier else ""
        if not http and re.search(r"THIS SITE CAN.T BE REACHED", page):
            # Chrome's own network-error page: the proxy tunnel failed (e.g.
            # the provider's exit node cannot reach the site). Fail fast
            # instead of polling until the deadline.
            match = re.search(r"ERR_[A-Z0-9_]+", page)
            raise RuntimeError(
                f"Chrome could not reach the site ({match.group(0) if match else 'network error'}; "
                f"{context})")
        if any(marker in page for marker in BLOCKED) or (
            "REQUEST REJECTED" in page and "YOUR SUPPORT ID IS" in page
        ):
            raise AccessBlocked(f"ICP+ rejected access ({context}). Wait before retrying." + detail)
        challenged = challenge_present(page)
        if http:
            if driver.response.status_code in {403, 429}:
                raise AccessBlocked(
                    f"ICP+ denied access ({driver.response.status_code}; {context}). "
                    "Wait before retrying." + detail
                )
            if challenged:
                raise AccessBlocked(
                    f"JavaScript challenge received by {context}; HTTP cannot execute it. "
                    "Use --capture to continue in Chrome." + detail
                )
            driver.response.raise_for_status()
        try:
            ready = driver.execute_script("return document.readyState") == "complete"
        except WebDriverException:
            # The renderer can stall for tens of seconds under load (e.g. while
            # several F5 challenges run at once); poll until the deadline
            # instead of aborting the whole capture.
            ready = False
        if not challenged and ready and (not expected or soup.select_one(expected)):
            return {"url": driver.current_url, "soup": soup, "text": text}
        if http or time.monotonic() >= deadline:
            if challenged:
                raise AccessBlocked(
                    f"The challenge is still present in {context}. "
                    "Complete it manually before retrying." + detail
                )
            flow_error(driver.current_url,
                       f"Expected page content did not load at {driver.current_url}")
        if stop:
            stop.wait(1)
        else:
            time.sleep(1)


def navigate_page(driver, url, method="GET", data=None, expected=None, timeout=45, stop=None,
                  button=None):
    if method == "GET":
        try:
            driver.get(url)
        except TimeoutException:
            # Let a slow navigation finish while current_page polls its deadline.
            pass
    else:
        previous = (driver.current_url, driver.page_source)
        if button and not isinstance(driver, RequestsDriver):
            driver.find_element("css selector", button).click()
        else:
            driver.execute_script(POST_SCRIPT, url, data or {})
        if not isinstance(driver, RequestsDriver):
            try:
                WebDriverWait(driver, 120).until(
                    lambda current: (current.current_url, current.page_source) != previous
                )
            except TimeoutException as error:
                raise RuntimeError(f"Chrome did not complete POST {urlparse(url).path}") from error
    return current_page(driver, method, url, timeout=timeout, expected=expected, stop=stop)


def form_values(form):
    values = {}
    for field in form.select("input[name], select[name], textarea[name]"):
        field_type = (field.get("type") or "").lower()
        if field.has_attr("disabled") or field_type in {
            "button", "submit", "reset", "image", "file"
        }:
            continue
        if field_type in {"checkbox", "radio"} and not field.has_attr("checked"):
            continue
        if field.name == "select":
            option = field.find("option", selected=True) or field.find("option")
            value = option.get("value", "") if option else ""
        elif field.name == "textarea":
            value = field.get_text()
        else:
            value = field.get("value", "")
        values[field["name"]] = value
    return values


def option_matching(select, wanted):
    needle = normalized(wanted)
    for option in select.find_all("option"):
        label = option.get_text(" ", strip=True)
        if needle in normalized(label):
            return option.get("value", ""), label
    choices = ", ".join(
        option.get_text(" ", strip=True)
        for option in select.find_all("option")
        if option.get_text(" ", strip=True)
    )
    raise RuntimeError(f"No option matching {wanted!r}. Available: {choices}")


def submit_form(driver, page, form, updates=None, action=None, button=None):
    if not isinstance(driver, RequestsDriver):
        if not button:
            raise RuntimeError("Chrome must submit through the page's own button")
        for consent in driver.find_elements("css selector", "#cookie_action_close_header"):
            if consent.is_displayed():
                consent.click()
        for name, value in (updates or {}).items():
            fields = form.find_all(attrs={"name": name})
            field = next((field for field in fields if field.get("value") == str(value)),
                         fields[0] if fields else None)
            if field is None:
                raise RuntimeError(f"Form field {name!r} was not present")
            element = driver.find_element("id", field["id"]) if field.get("id") else \
                driver.find_element("name", name)
            if field.name == "select":
                Select(element).select_by_value(str(value))
                WebDriverWait(driver, 30).until(
                    lambda current: current.execute_script(
                        "return !window.jQuery || window.jQuery.active === 0"))
            elif field.get("type", "").lower() == "radio":
                if not element.is_selected():
                    element.click()
            else:
                element.clear()
                element.send_keys(str(value))
    data = form_values(form)
    data.update(updates or {})
    target = urljoin(page["url"], action or form.get("action", ""))
    return navigate_page(driver, target, "POST", data, button=button)


def classify_document(page):
    soup = page["soup"]
    # The selection page has a general no-appointments notice unrelated to this check.
    if soup.select_one('#sede') and soup.select_one('[id="tramiteGrupo[0]"]'):
        return None
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    booking = any(soup.select_one(f"#{element_id}") for element_id in BOOKING_IDS)
    confirm = any(
        CONFIRM_BUTTON in normalized(button.get("value", ""))
        for button in soup.select("#btnEnviar")
    )
    return classify_page(title, page["text"], booking, confirm)


def parent_form(soup, selector, description):
    element = soup.select_one(selector)
    form = element.find_parent("form") if element else None
    if not form:
        raise RuntimeError(f"{description} was not present in the ICP+ response")
    return form


def field_update(soup, selector, value, description):
    field = soup.select_one(selector)
    if not field or not field.get("name"):
        raise RuntimeError(f"{description} was not present in the ICP+ response")
    return field["name"], str(value)


def offices_for(applicant, args):
    chosen = applicant.get("office", args.office)
    return [chosen] if isinstance(chosen, str) else list(chosen)


def entry_url(applicant, args):
    code = applicant.get("province_code", args.province_code)
    return applicant.get("url", MADRID_URL if code == 28 else args.url).format(code=code)


def reset_app_session(driver, full=False):
    # Reset only this session after a failure. Otherwise preserve its F5
    # cookies while starting a new app session.
    if full:
        try:
            driver.delete_all_cookies()
            return
        except AttributeError:  # lightweight drivers expose only delete_cookie
            pass
    driver.delete_cookie("JSESSIONID")


def check(driver, args, applicant, office_name):
    """Run one ICP+ flow, retrying when ICP+ bounces to its index page.

    A freshly captured browser already sits on the office list; reuse that
    page instead of repeating the entry request, which F5 often rejects.
    Cookies survive a successful check (they pin the session to the healthy
    backend node) and are only reset once a check fails.
    """
    last_bounce = None
    reuse_entry = getattr(driver, "reuse_entry", False)
    driver.reuse_entry = False
    for attempt in range(3):
        try:
            return _check_flow(driver, args, applicant, office_name,
                               reuse_entry and attempt == 0,
                               force_reset=attempt > 0)
        except IndexRedirect as bounce:
            last_bounce = bounce
            human_pause(driver)  # space out the retry
    raise RuntimeError(f"ICP+ redirected this session to {last_bounce} after 3 attempts")


def _check_flow(driver, args, applicant, office_name, reuse_entry=False, force_reset=False):
    entry = entry_url(applicant, args)
    if reuse_entry and not isinstance(driver, RequestsDriver):
        soup = BeautifulSoup(driver.page_source, "html.parser")
        if driver.current_url == entry and soup.select_one("#sede"):
            page = {"url": driver.current_url, "soup": soup,
                    "text": soup.get_text(" ", strip=True)}
        else:
            reuse_entry = False
    if not reuse_entry:
        # A completed JSESSIONID cannot be reused, so the flow always starts
        # with a fresh app session. A full cookie reset (new backend node) only
        # happens after failures — a working session stays pinned to the node
        # that just proved healthy.
        reset_app_session(driver, full=force_reset or getattr(driver, "needs_reset", False))
        page = navigate_page(driver, entry, expected="#sede", timeout=90)
    soup = page["soup"]
    office = soup.select_one("#sede")
    if not office:
        flow_error(page["url"], f"Office list did not load at {page['url']}")
    office_value, _ = option_matching(office, office_name)
    current_office = office.find("option", selected=True) or office.find("option")

    if not current_office or current_office.get("value", "") != office_value:
        form = office.find_parent("form")
        human_pause(driver)
        if isinstance(driver, RequestsDriver):
            page = submit_form(
                driver, page, form, {office["name"]: office_value}, action="selectSede")
        else:
            Select(driver.find_element("id", "sede")).select_by_value(office_value)
            WebDriverWait(driver, 30).until(
                lambda current: current.execute_script(
                    "return !window.jQuery || window.jQuery.active === 0"))
            page = current_page(driver, "POST", urljoin(page["url"], "selectSede"),
                                expected='[id="tramiteGrupo[0]"]')
        soup = page["soup"]

    procedure = soup.select_one('[id="tramiteGrupo[0]"]')
    if not procedure:
        flow_error(page["url"], f"Procedure list did not load at {page['url']}")
    procedure_value, procedure_label = option_matching(
        procedure, applicant.get("procedure", args.procedure)
    )
    form = procedure.find_parent("form")
    human_pause(driver)
    page = submit_form(driver, page, form, {procedure["name"]: procedure_value},
                       button="#btnAceptar")

    if page["soup"].select_one('#sede') and page["soup"].select_one('[id="tramiteGrupo[0]"]'):
        raise RuntimeError("ICP+ returned to office/procedure selection; availability was not checked")

    enter = page["soup"].select_one("#btnEntrar")
    if not enter:
        state = classify_document(page)
        if state in {"no_slots", "clave_only"}:
            return state, procedure_label
        if state == "error":
            # Let the scheduler back off instead of immediately repeating a server error.
            raise RuntimeError("ICP+ returned a system error before the applicant form; retry later")

    form = parent_form(page["soup"], "#btnEntrar", "Information page")
    human_pause(driver)
    page = submit_form(driver, page, form, button="#btnEntrar")
    soup = page["soup"]
    if not soup.select_one("#txtIdCitado"):
        flow_error(page["url"], "Identity form was not present in the ICP+ response")
    form = parent_form(soup, "#txtIdCitado", "Identity form")

    updates = dict([
        field_update(soup, "#txtIdCitado", applicant["nie"], "NIE field"),
        field_update(soup, "#txtDesCitado", applicant["name"], "Name field"),
    ])
    nie_radio = soup.select_one("#rdbTipoDocNie")
    if nie_radio and nie_radio.get("name"):
        updates[nie_radio["name"]] = nie_radio.get("value", "")
    country = soup.select_one("#txtPaisNac")
    if country:
        updates[country["name"]] = option_matching(country, applicant["nationality"])[0]
    birth_year = soup.select_one("#txtAnnoNac")
    if birth_year:
        if not applicant.get("birth_year"):
            raise RuntimeError(f"{applicant['name']}: add birth_year to the applicant entry")
        updates[birth_year["name"]] = str(applicant["birth_year"])

    human_pause(driver)
    page = submit_form(driver, page, form, updates, button="#btnEnviar")
    for _ in range(2):
        state = classify_document(page)
        if state in {"available", "no_slots", "clave_only"}:
            return state, procedure_label
        if state == "error":
            raise RuntimeError("ICP+ returned an error after applicant validation")
        if state != "confirm":
            flow_error(page["url"], f"Unrecognized ICP+ response at {page['url']}")
        form = parent_form(page["soup"], "#btnEnviar", "Confirmation page")
        human_pause(driver)
        # Chrome must run the site's handler: it sets the current action and tokens.
        page = submit_form(driver, page, form, action="acCitar", button="#btnEnviar")
    raise RuntimeError("ICP+ kept asking for confirmation; its flow may have changed")


def load_roster(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise SystemExit(f"{path} must contain a non-empty JSON list of applicants")
    for entry in data:
        missing = {"nie", "name", "nationality"} - entry.keys()
        if missing:
            raise SystemExit(f"{path}: applicant is missing {sorted(missing)}")
    return data


from monitor_paths import ROOT as _APP_ROOT

SMTP_CONFIG_PATH = _APP_ROOT / "smtp.json"
EMAIL_ADDRESS_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


def email_settings_path(config_path=None):
    return Path(config_path) if config_path is not None else SMTP_CONFIG_PATH


def _shared_email_store(config_path=None):
    """Firestore backs the shared email settings when the default file is used."""
    if email_settings_path(config_path) != SMTP_CONFIG_PATH or os.environ.get("SPAIN_SQLITE_PATH"):
        return None
    try:
        from firestore_database import FirestoreStore, configured
    except ImportError:
        return None
    return FirestoreStore() if configured() else None


def _email_config_data(config_path=None):
    path = email_settings_path(config_path)
    store = _shared_email_store(config_path)
    if store is not None:
        try:
            shared = store.read("email")
        except OSError:
            shared = None
        if isinstance(shared, dict) and shared:
            return shared
        if shared is None:
            try:
                local = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                local = None
            if isinstance(local, dict) and local:
                try:
                    store.seed("email", local)
                except OSError:
                    pass
                return local
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_email_settings(config_path=None):
    config = _email_config_data(config_path)
    sender = config.get("username") if isinstance(config.get("username"), str) else ""
    recipient = config.get("recipient") if isinstance(config.get("recipient"), str) else ""
    host = config.get("host") if isinstance(config.get("host"), str) and config.get("host") else "smtp.gmail.com"
    port = config.get("port") if type(config.get("port")) is int and 1 <= config.get("port") <= 65535 else 587
    password = config.get("password") if isinstance(config.get("password"), str) else ""
    return {"sender": sender, "recipient": recipient, "host": host, "port": port,
            "hasPassword": bool(password.strip()),
            "configured": bool(sender.strip() and recipient.strip() and password.strip())}


def save_email_settings(sender, password, recipient, config_path=None):
    path = email_settings_path(config_path)
    sender = sender.strip() if isinstance(sender, str) else ""
    recipient = recipient.strip() if isinstance(recipient, str) else ""
    supplied = "".join(password.split()) if isinstance(password, str) else ""
    for label, value in (("Gmail sender address", sender), ("Recipient email address", recipient)):
        if len(value) > 254 or not EMAIL_ADDRESS_PATTERN.fullmatch(value):
            raise ValueError(f"Enter a valid {label}.")
    if supplied and (not 8 <= len(supplied) <= 128 or not supplied.isprintable()):
        raise ValueError("Enter a valid Gmail app password.")
    existing = _email_config_data(config_path)
    if not supplied:
        previous = existing.get("password")
        supplied = previous.strip() if isinstance(previous, str) else ""
        if not supplied:
            raise ValueError("Enter the Gmail app password.")
    config = {"host": "smtp.gmail.com", "port": 587, "username": sender,
              "password": supplied, "recipient": recipient}
    shared = _shared_email_store(config_path)
    if shared is not None:
        shared.mutate("email", lambda _current, _active: config)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".smtp-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(config, stream, indent=2)
            stream.write("\n")
        Path(temporary).chmod(0o600)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return load_email_settings(path)


def send_slot_email(message, config_path=None, *,
                    subject="Possible Spain TIE appointment available"):
    config = _email_config_data(config_path)
    if not config:
        log("email", "Email alerts disabled: smtp.json is missing.", C.YELLOW)
        return False
    try:
        if any(
            not isinstance(config.get(key), str) or not config[key].strip()
            for key in ("host", "username", "password", "recipient")
        ):
            raise ValueError("Missing SMTP settings")
        mail = EmailMessage()
        mail["Subject"] = subject
        mail["From"] = config["username"]
        mail["To"] = config["recipient"]
        mail.set_content(message)
        context = ssl.create_default_context()
        # Some Python installs ship without a populated default CA store.
        context.load_verify_locations(cafile=certifi.where())
        with smtplib.SMTP(config["host"], int(config["port"]), timeout=30) as server:
            server.starttls(context=context)
            server.login(config["username"], config["password"])
            server.send_message(mail)
        log("email", f"Slot alert sent to {config['recipient']}", C.GREEN)
        return True
    except (OSError, smtplib.SMTPException, ValueError, KeyError, TypeError) as error:
        # SMTP responses can contain account details; log only the error type.
        log("email", f"Slot email failed ({type(error).__name__}); "
                     "the appointment alert is still logged.", C.RED)
        return False


def notify(message):
    # Keep alerts visible even without a desktop notification service.
    log("notification", message)
    if sys.platform == "darwin":
        script = 'on run argv\ndisplay notification (item 1 of argv) with title "Cita monitor"\nend run'
        command = ["osascript", "-e", script, message]
    elif sys.platform.startswith("linux"):
        command = ["notify-send", "--", "Cita monitor", message]
    else:
        return
    if not shutil.which(command[0]):
        return
    try:
        result = subprocess.run(command, check=False, timeout=10,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            log("notification", "Desktop notification unavailable; alert logged above.", C.YELLOW)
    except (OSError, subprocess.TimeoutExpired):
        log("notification", "Desktop notification failed; alert logged above.", C.YELLOW)


# ---------------------------------------------------------------------------
# Chrome and proxies
# ---------------------------------------------------------------------------

def chrome_binary():
    override = os.environ.get("CHROME_BINARY")
    candidates = [override] if override else (
        (["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"] if sys.platform == "darwin" else [])
        + ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"]
    )
    for candidate in candidates:
        binary = shutil.which(candidate)
        if binary:
            return binary
    raise RuntimeError("Chrome/Chromium not found. Install it or set CHROME_BINARY to its executable.")


def select_icp_tab(driver):
    for handle in driver.window_handles:
        driver.switch_to.window(handle)
        if urlparse(driver.current_url).hostname == "icp.administracionelectronica.gob.es":
            return
    driver.switch_to.new_window("tab")


def load_proxies(path):
    proxies = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "://" not in line:
            line = f"http://{line}"
        scheme, _, address = line.partition("://")
        if "@" not in address and address.count(":") == 3:
            # Provider-style host:port:user:password.
            host, port, user, password = address.split(":")
            line = f"{scheme}://{user}:{password}@{host}:{port}"
        proxies.append(line)
    if not proxies:
        raise SystemExit(f"{path} lists no proxies")
    return proxies


# Once a shared endpoint loses its original session, no survivor may inherit
# the bare endpoint's history, queue, or disabled state.
SESSION_TAG_PREFIX = '# session-ids: '


def proxy_tags(proxies, path=None, *, session_only=()):
    if path is not None and Path(path).exists():
        session_only = {line.removeprefix(SESSION_TAG_PREFIX).strip()
                        for line in Path(path).read_text(encoding='utf-8').splitlines()
                        if line.startswith(SESSION_TAG_PREFIX)}
    parsed = [urlparse(proxy) for proxy in proxies]
    endpoints = [f'{item.hostname}:{item.port or (443 if item.scheme == "https" else 80)}' for item in parsed]
    seen = set()
    tags = []
    for proxy, item, endpoint in zip(proxies, parsed, endpoints):
        if item.hostname in SESSION_PROXY_HOSTS and (endpoint in session_only or endpoint in seen):
            digest = hashlib.sha256((item.username or proxy).encode()).hexdigest()[:10]
            tags.append(f'{endpoint}#{digest}')
        else:
            tags.append(endpoint)
        seen.add(endpoint)
    return tags


def chrome_proxy(proxy):
    # Chrome rejects credentials inside --proxy-server; it asks in the window instead.
    parsed = urlparse(proxy)
    if not parsed.hostname:
        raise SystemExit(f"Cannot parse proxy {proxy!r}")
    address = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
    return f"{parsed.scheme}://{address}"


def lock_owner_alive(lock):
    """True if the Chrome that owns SingletonLock is still running."""
    try:
        pid = int(os.readlink(lock).rsplit("-", 1)[1])
    except (OSError, ValueError, IndexError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def launch_chrome(proxy, profile_dir, url, headless=False):
    binary = chrome_binary()
    if not headless and sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise RuntimeError("Chrome needs a Linux desktop session (DISPLAY or WAYLAND_DISPLAY); "
                           "use a desktop or remote desktop to complete site challenges.")
    # Port 0 lets Chrome pick a free debugging port itself; the chosen port is
    # read back from DevToolsActivePort, so there is no bind/close race.
    profile_dir = profile_dir.resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    # SIGKILLed Chrome leaves SingletonLock behind; only refuse to start when
    # the process recorded in the lock is actually still alive.
    lock = profile_dir / "SingletonLock"
    if (lock.is_symlink() or lock.exists()) and lock_owner_alive(lock):
        raise RuntimeError(f"Chrome profile {profile_dir.name} is already in use; close its window first")
    lock.unlink(missing_ok=True)
    (profile_dir / "DevToolsActivePort").unlink(missing_ok=True)
    command = [
        binary,
        "--remote-debugging-port=0",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        command.extend(["--headless", "--window-size=1365,900"])
    if proxy:
        command.append(f"--proxy-server={chrome_proxy(proxy)}")
    command.append(url)
    return subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launched_debug_port(profile_dir, attempts=30, process=None):
    marker = Path(profile_dir) / "DevToolsActivePort"
    for _ in range(attempts):
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"Chrome in {profile_dir} exited before its debugging port was ready")
        try:
            return int(marker.read_text().splitlines()[0])
        except (FileNotFoundError, ValueError, IndexError):
            time.sleep(1)
    raise RuntimeError(f"Chrome in {profile_dir} did not report its debugging port")


def attach_chrome(port, attempts=30):
    options = webdriver.ChromeOptions()
    options.binary_location = chrome_binary()
    options.debugger_address = f"127.0.0.1:{port}"
    for _ in range(attempts):
        try:
            browser = webdriver.Chrome(options=options)
            browser.set_page_load_timeout(60)
            browser.set_script_timeout(60)
            return browser
        except WebDriverException:
            time.sleep(1)
    raise RuntimeError(f"Chrome on remote-debugging port {port} did not start")


# ---------------------------------------------------------------------------
# Session capture and persistence
# ---------------------------------------------------------------------------

INTERMEDIATE_CA = "http://cacerts.rapidssl.com/RapidSSLTLSRSACAG1.crt"
DEFAULT_SESSION = ".icp-session.json"


def ca_bundle():
    response = requests.get(INTERMEDIATE_CA, timeout=30)
    response.raise_for_status()
    intermediate = ssl.DER_cert_to_PEM_cert(response.content)
    bundle = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
    with bundle:
        bundle.write(Path(certifi.where()).read_text())
        bundle.write(intermediate)
    return bundle.name


def save_snapshot(path, user_agent, cookies):
    data = {
        "user_agent": user_agent,
        "cookies": [
            {
                "name": cookie["name"],
                "value": cookie["value"],
                "domain": cookie.get("domain"),
                "path": cookie.get("path", "/"),
            }
            for cookie in cookies
            if cookie["name"] != "JSESSIONID"
        ],
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    return data


def capture_snapshot(path, browser, entry, stop=None, timeout=300):
    select_icp_tab(browser)
    if browser.current_url != entry:
        navigate_page(browser, entry, expected="#sede", timeout=timeout, stop=stop)
    else:
        current_page(browser, "GET", entry, expected="#sede", timeout=timeout, stop=stop)
    return save_snapshot(
        path,
        browser.execute_script("return navigator.userAgent"),
        browser.get_cookies(),
    )


def load_snapshot(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not data["user_agent"] or not isinstance(data["cookies"], list):
            raise ValueError
        return data
    except (FileNotFoundError, KeyError, ValueError, json.JSONDecodeError) as error:
        raise SystemExit(f"No valid saved session at {path}; run once with --capture") from error


def session_path(base, proxy):
    # Keep cookies and Chrome profiles paired with the configured proxy when
    # the file is reordered. A provider may still rotate that proxy's exit IP.
    digest = hashlib.sha256(proxy.encode("utf-8")).hexdigest()[:12]
    return base.with_name(f"{base.stem}-{digest}{base.suffix}")


def build_session(snapshot, proxy):
    session = requests.Session()
    # Environment proxies must not silently change the captured network route.
    session.trust_env = False
    session.headers.update({
        "User-Agent": snapshot["user_agent"],
        "Referer": "https://icp.administracionelectronica.gob.es/",
    })
    for cookie in snapshot["cookies"]:
        session.cookies.set(cookie["name"], cookie["value"],
                            domain=cookie.get("domain"), path=cookie.get("path", "/"))
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    return session


class RequestsDriver:
    """The tiny Selenium-shaped surface used by check()."""

    def __init__(self, session, verify):
        self.session = session
        self.verify = verify
        self.current_url = ""
        self.page_source = ""
        self.response = None

    def _load(self, response):
        # Inspect block pages before raising HTTP errors, including HTTP 200
        # rejections and challenges served as HTTP 403/429.
        self.response = response
        self.current_url = response.url
        self.page_source = response.text

    def get(self, url):
        self._load(self.session.get(url, timeout=60, verify=self.verify))

    def execute_script(self, script, *args):
        if script == "return document.readyState":
            return "complete"
        url, data = args
        self._load(self.session.post(url, data=data, timeout=60, verify=self.verify))

    def delete_cookie(self, name):
        for cookie in list(self.session.cookies):
            if cookie.name == name:
                self.session.cookies.clear(cookie.domain, cookie.path, cookie.name)


# ---------------------------------------------------------------------------
# Sessions and scheduling
# ---------------------------------------------------------------------------

class ProxySession:
    """One proxy's cookies, checks, and recapture flow."""

    def __init__(self, proxy, path, profile=None, headless=False):
        self.proxy = proxy
        self.path = path
        self.headless = headless
        base_profile = Path(".chrome-profile-headless" if headless else ".chrome-profile")
        self.profile = profile or (
            session_path(base_profile, proxy) if proxy else base_profile
        )
        if proxy:
            parsed = urlparse(proxy)
            self.tag = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
        else:
            self.tag = "direct"
        self.session = None
        self.user_agent = ""
        self.browser = None
        self.process = None
        self.fresh_capture = False
        self.available = False
        self.relay = None
        self.ownership = ProxyOwnership(proxy, self.profile) if proxy else None

    def load(self):
        snapshot = load_snapshot(self.path)
        self.user_agent = snapshot["user_agent"]
        self.session = build_session(snapshot, self.proxy)

    def save(self):
        if self.browser:
            save_snapshot(self.path, self.user_agent, self.browser.get_cookies())
            return
        save_snapshot(self.path, self.user_agent, [
            {"name": cookie.name, "value": cookie.value,
             "domain": cookie.domain, "path": cookie.path}
            for cookie in self.session.cookies
        ])

    def check_all(self, bundle, roster, runtime):
        """Check every applicant/office through this session.

        Returns "available", "blocked", None (network failure), or "ok".
        """
        driver = self.browser or RequestsDriver(self.session, bundle)
        # The first check after a capture can reuse the verified office-list
        # page instead of repeating the entry request.
        driver.reuse_entry = self.fresh_capture
        self.fresh_capture = False
        for applicant in roster:
            if not applicant.get("enabled", True):
                continue
            for office_name in offices_for(applicant, runtime):
                province = applicant.get("province_code", runtime.province_code)
                location = PROVINCES.get(province, f"province {province}")
                label = f"{applicant['name']} · {location}"
                try:
                    state, procedure = check(driver, runtime, applicant, office_name)
                    driver.needs_reset = False  # flow completed; session pins a healthy node
                    self.save()
                except AccessBlocked as error:
                    # Keep verification cookies while the scheduler cools down.
                    driver.needs_reset = False
                    detail = str(error).splitlines()[0]
                    if self.proxy:
                        detail = detail.replace(self.proxy, self.tag)
                    log(self.tag, detail, C.YELLOW)
                    return "blocked"
                except (requests.RequestException, RuntimeError, WebDriverException, OSError) as error:
                    driver.needs_reset = True
                    detail = str(error).splitlines()[0]
                    if self.proxy:
                        detail = detail.replace(self.proxy, self.tag)
                    log(self.tag, f"error: {detail}", C.RED)
                    return None
                if state == "available":
                    self.available = True
                    log(self.tag, f"\aSLOTS AVAILABLE — {label} at {office_name} — {procedure}",
                        C.BOLD + C.GREEN)
                    notify(f"Possible appointment via {self.tag}. Check ICP+ now.")
                    send_slot_email(
                        f"Possible appointment available in {location} at {office_name}.\n"
                        f"Procedure: {procedure}\nCheck ICP+ now: {entry_url(applicant, runtime)}\n"
                        "No appointment has been booked.")
                    return "available"
                color = C.DIM + C.GREEN if state == "no_slots" else C.YELLOW
                log(self.tag, f"{state} · {label} · {urlparse(driver.current_url).path}", color)
        return "ok"

    def recapture(self, entry, stop=None, attach=None):
        """Open Chrome, wait for the office list, and keep that browser as the
        transport. Captures run unlocked so every session's window can come up
        in parallel; each session has its own profile and cookie file."""
        if stop and stop.is_set():
            return False
        try:
            if attach is None:
                if self.ownership:
                    self.ownership.acquire()
                browser_proxy = self.proxy
                if self.headless and self.proxy and urlparse(self.proxy).username is not None:
                    self.relay = AuthenticatedProxyRelay(self.proxy)
                    browser_proxy = self.relay.url
                self.process = launch_chrome(browser_proxy, self.profile, entry, headless=self.headless)
                attach = launched_debug_port(self.profile, process=self.process)
            self.browser = attach_chrome(attach)
            if self.headless:
                log(self.tag, "capturing in background — interactive challenges cannot be completed here", C.CYAN)
            else:
                log(self.tag, "capturing — solve any proxy login or challenge in the window", C.CYAN)
                notify(f"Session {self.tag}: complete any authentication or challenge in Chrome.")
            snapshot = capture_snapshot(self.path, self.browser, entry, stop=stop,
                                        timeout=60 if self.headless else 300)
        except (RuntimeError, WebDriverException, OSError, ValueError, subprocess.SubprocessError) as error:
            if not (stop and stop.is_set()):
                log(self.tag, f"capture failed: {str(error).splitlines()[0]}", C.RED)
            self.close_browser()
            return False
        if self.session:
            self.session.close()
        self.session = build_session(snapshot, self.proxy)
        self.user_agent = snapshot["user_agent"]
        self.fresh_capture = True
        log(self.tag, "session ready", C.GREEN)
        # Let the page settle: F5's telemetry beacons must fire before the
        # first POST, or the freshly captured session gets rejected mid-flow.
        if stop:
            stop.wait(12)
        else:
            time.sleep(12)
        return True

    def close_browser(self):
        if self.browser:
            # Disconnect the driver without closing a user-owned attached Chrome.
            self.browser.service.stop()
            self.browser = None
        if self.process:
            # Keep a possible-slot page open so the human can continue immediately.
            if self.available and not self.headless and self.process.poll() is None:
                return
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process = None
        if self.relay:
            self.relay.close()
            self.relay = None
        if self.ownership:
            self.ownership.release()

    def close(self):
        self.close_browser()
        if self.session:
            self.session.close()


class Scheduler:
    """Stagger Chrome checks while enforcing a separate cooldown per proxy."""

    def __init__(self, sessions, interval, bundle, roster, runtime, entry, jitter=0):
        self.sessions = sessions
        self.interval = interval
        self.bundle = bundle
        self.roster = roster
        self.runtime = runtime
        self.entry = entry
        self.jitter = jitter
        self.started_at = None
        self.stop = threading.Event()
        # ponytail: one capture at a time limits Chrome load; bound parallelism if startup is too slow.
        self.capture_lock = threading.Lock()
        self.check_start_lock = threading.Lock()
        self.last_check_started = {}
        self.last_check_started_any = None

    def run_once(self):
        """Check every session in parallel; return one result per session."""
        results = [None] * len(self.sessions)

        def work(index, session):
            results[index] = session.check_all(self.bundle, self.roster, self.runtime)

        threads = [threading.Thread(target=work, args=(index, session))
                   for index, session in enumerate(self.sessions)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return results

    def _next_grid_tick(self, index, after):
        """Next check time for session `index` on the uniform grid."""
        stagger = self.interval / len(self.sessions)
        origin = self.started_at + stagger * index
        return origin + (math.floor((after - origin) / self.interval) + 1) * self.interval

    def _check(self, session):
        """Enforce both the per-proxy cooldown and uniform cross-proxy starts."""
        previous = self.last_check_started.get(session)
        if previous is not None:
            wait = previous + max(MIN_CHECK_GAP, self.interval) - time.monotonic()
            if wait > 0 and self.stop.wait(wait):
                return None
        with self.check_start_lock:
            if self.last_check_started_any is not None:
                wait = (self.last_check_started_any + self.interval / len(self.sessions)
                        - time.monotonic())
                if wait > 0 and self.stop.wait(wait):
                    return None
            if self.stop.is_set():
                return None
            started = time.monotonic()
            self.last_check_started[session] = started
            self.last_check_started_any = started
            log(session.tag, "check started", C.DIM)
        return session.check_all(self.bundle, self.roster, self.runtime)

    def run(self):
        """Start each proxy on its own staggered schedule."""
        self.started_at = time.monotonic()
        threads = [threading.Thread(target=self._loop, args=(index, session))
                   for index, session in enumerate(self.sessions)]
        jitter = f" · jitter ≤{self.jitter}s" if self.jitter else ""
        log("monitor", f"{len(self.sessions)} sessions · target spacing "
                       f"{self.interval / len(self.sessions):g}s · at least {self.interval}s "
                       f"between starts per proxy{jitter} · Ctrl-C to stop", C.CYAN)
        try:
            for thread in threads:
                thread.start()
            while any(thread.is_alive() for thread in threads):
                for thread in threads:
                    thread.join(1)
        except KeyboardInterrupt:
            log("monitor", "stopping…", C.YELLOW)
            self.stop.set()
            for thread in threads:
                thread.join()

    def _loop(self, index, session):
        next_tick = self.started_at + self.interval / len(self.sessions) * index
        failures = 0
        cooloffs = 0
        while not self.stop.is_set():
            # Apply backoff before relaunching Chrome, not just before checking.
            wait = next_tick - time.monotonic()
            if wait > 0 and self.stop.wait(wait + random.uniform(0, self.jitter)):
                return
            if session.browser is None:
                cooloffs = 0
                with self.capture_lock:
                    captured = session.recapture(self.entry, stop=self.stop)
                if self.stop.is_set():
                    return
                if not captured:
                    failures += 1
                    delay = min(300 * 2 ** min(failures - 1, 4), 3600)
                    log(session.tag, f"no session — retry in {delay:.0f}s", C.DIM)
                    next_tick = time.monotonic() + delay
                    continue
            result = self._check(session)
            if self.stop.is_set():
                return
            now = time.monotonic()
            if result == "available":
                self.stop.set()
                return
            if result in ("blocked", None):
                failures += 1
                if result == "blocked" and session.browser is not None and cooloffs < 2:
                    # F5 rejections are often transient: let the score cool down
                    # and retry in the same window before relaunching Chrome.
                    cooloffs += 1
                    delay = max(self.interval, BLOCK_COOLDOWN, 90 * cooloffs)
                    log(session.tag, f"cooldown {delay:.0f}s, retry in same window", C.DIM)
                    next_tick = now + delay
                    continue
                delay = max(self.interval, min(300 * 2 ** min(failures - 1, 4), 3600))
                recapture = result == "blocked" or failures >= 2
                recovery = "fresh capture" if recapture else "same window"
                log(session.tag, f"retry in {delay:.0f}s ({recovery})", C.DIM)
                if session.browser is not None and recapture:
                    # A sticky proxy may have rotated its exit IP, and the F5
                    # cookies are tied to the old one; repeated flow failures
                    # mean the app session is wedged. Either way, drop Chrome
                    # so the next iteration re-captures a completely fresh one.
                    session.close_browser()
                next_tick = now + delay
            else:
                failures = 0
                cooloffs = 0
                next_tick = self._next_grid_tick(index, now)


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

def self_test():
    from unittest.mock import Mock, patch

    # Pacing between form steps is exercised live; keep the self-test fast.
    globals()["human_pause"] = lambda driver: None

    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(smtplib, "SMTP") as smtp, \
            patch.object(ssl, "create_default_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)), \
            patch(f"{__name__}.log"):
        config_path = Path(tmp) / "smtp.json"
        config_path.write_text(json.dumps({
            "host": "smtp.example.com", "port": 587, "username": "sender@example.com",
            "password": "test-secret", "recipient": "romanchhetri02@gmail.com",
        }))
        assert send_slot_email("Possible slot; nothing booked.", config_path)
        smtp.assert_called_once_with("smtp.example.com", 587, timeout=30)
        server = smtp.return_value.__enter__.return_value
        context = server.starttls.call_args.kwargs["context"]
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert context.get_ca_certs()
        server.login.assert_called_once_with("sender@example.com", "test-secret")
        mail = server.send_message.call_args.args[0]
        assert mail["To"] == "romanchhetri02@gmail.com"
        assert "Possible slot; nothing booked." in mail.get_content()
        assert "test-secret" not in mail.as_string()
        server.send_message.side_effect = smtplib.SMTPException("delivery failed")
        assert not send_slot_email("Possible slot", config_path)
        smtp.reset_mock()
        config_path.write_text("{}")
        assert not send_slot_email("Possible slot", config_path)
        config_path.unlink()
        assert not send_slot_email("Possible slot", config_path)
        smtp.assert_not_called()

    # Browser discovery, launch and attachment use the same executable on both OSes.
    for platform, executable in (
        ("darwin", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ("linux", "google-chrome"), ("linux", "google-chrome-stable"),
        ("linux", "chromium"), ("linux", "chromium-browser"),
    ):
        with patch.object(sys, "platform", platform), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(shutil, "which", side_effect=lambda name: name if name == executable else None):
            assert chrome_binary() == executable
            os.environ["CHROME_BINARY"] = "missing-custom-browser"
            try:
                chrome_binary()
            except RuntimeError as error:
                assert "CHROME_BINARY" in str(error)
            else:
                raise AssertionError("Invalid browser override silently fell back")

    with tempfile.TemporaryDirectory() as tmp, \
            patch.dict(os.environ, {"CHROME_BINARY": "/custom/Chrome Browser", "DISPLAY": ":1"}, clear=True), \
            patch.object(sys, "platform", "linux"), \
            patch.object(shutil, "which", return_value="/custom/Chrome Browser"), \
            patch.object(subprocess, "Popen") as launch, \
            patch.object(webdriver, "Chrome") as attach:
        profile = Path(tmp) / "profile with spaces"
        launch_chrome("http://user:secret@proxy.example:8080", profile, "https://example.com")
        command = launch.call_args.args[0]
        assert command[0] == "/custom/Chrome Browser"
        assert f"--user-data-dir={profile.resolve()}" in command
        assert "--proxy-server=http://proxy.example:8080" in command
        assert not any("secret" in arg for arg in command)
        attach_chrome(9222, attempts=1)
        options = attach.call_args.kwargs["options"]
        assert options.binary_location == command[0]
        assert options.debugger_address == "127.0.0.1:9222"
        del os.environ["DISPLAY"]
        try:
            launch_chrome(None, profile, "https://example.com")
        except RuntimeError as error:
            assert "desktop" in str(error)
        else:
            raise AssertionError("Linux without a display attempted a GUI launch")
        assert launch.call_count == 1
        launch_chrome(None, profile, "https://example.com", headless=True)
        assert "--headless" in launch.call_args.args[0]
        assert "--window-size=1365,900" in launch.call_args.args[0]
        assert launch.call_count == 2
        os.environ["WAYLAND_DISPLAY"] = "wayland-0"
        launch_chrome(None, profile, "https://example.com")
        assert launch.call_count == 3
        assert "--headless" not in launch.call_args.args[0]

    for platform, notifier in (("darwin", "osascript"), ("linux", "notify-send")):
        with patch.object(sys, "platform", platform), \
                patch.object(shutil, "which", return_value=f"/usr/bin/{notifier}") as which, \
                patch.object(subprocess, "run", return_value=Mock(returncode=0)) as run, \
                patch(f"{__name__}.log") as logged:
            message = "Possible appointment; $(literal text)"
            notify(message)
            assert run.call_args.args[0][0] == notifier
            assert run.call_args.args[0][-1] == message
            logged.assert_any_call("notification", message)
            # Missing tools, missing D-Bus, or failed commands must not lose the alert or abort capture.
            for error in (OSError("missing notifier"), subprocess.TimeoutExpired(notifier, 10)):
                run.side_effect = error
                notify(message)
            run.side_effect = None
            run.return_value.returncode = 1
            notify(message)
            which.return_value = None
            run.reset_mock()
            notify(message)
            run.assert_not_called()

    assert normalized("POLICÍA - Toma de huellas") == "POLICIA - TOMA DE HUELLAS"
    assert not challenge_present("Please enable JavaScript to use this normal page")
    assert challenge_present("Please enable JavaScript. Your support ID is: 123")
    assert challenge_present("Request Rejected. Your support ID is: 123")
    assert support_id("Please enable JavaScript. Your support ID is: 12345-678") == "12345-678"
    assert support_id("Request Rejected. Your support ID is: <12147379161566229030>") \
        == "12147379161566229030"
    rejected = Mock(
        page_source="The requested URL was rejected. Your support ID is: <6677429521898476351>",
        current_url=DEFAULT_URL.format(code=8),
    )
    rejected.execute_script.return_value = "complete"
    try:
        current_page(rejected, "GET", rejected.current_url, timeout=0)
    except AccessBlocked as error:
        assert "6677429521898476351" in str(error)
    else:
        raise AssertionError("The live ICP+ rejection wording was not detected")
    assert support_id("a normal page without a challenge") is None
    assert classify_page("ICP+", "En este momento no hay citas disponibles", False) == "no_slots"
    assert classify_page(
        "ICP+", "No hay citas disponibles para la reserva sin Cl@ve", False
    ) == "clave_only"
    assert classify_page("ICP+", "Seleccione la cita disponible", False) == "available"
    assert classify_page("ICP+", "Identidad", False, True) == "confirm"
    assert classify_page("ICP+", "unexpected", False) is None
    for transient in ("index.html", "infogenerica"):
        try:
            flow_error(f"https://x/icpplustieb/{transient}", "msg")
        except IndexRedirect:
            pass
        else:
            raise AssertionError(f"{transient} was not treated as a restartable bounce")
    try:
        flow_error("https://x/icpplustieb/acInfo", "msg")
    except RuntimeError as error:
        assert type(error) is RuntimeError and str(error) == "msg"

    soup = BeautifulSoup(
        '<form><input name="token" value="abc"><input type="radio" name="doc" '
        'value="NIE" checked><select id="sede" name="sede"><option value="99" '
        'selected>Cualquier oficina</option></select></form>',
        "html.parser",
    )
    assert form_values(soup.form) == {"token": "abc", "doc": "NIE", "sede": "99"}
    assert option_matching(soup.select_one("#sede"), "cualquier") == (
        "99", "Cualquier oficina"
    )
    args = argparse.Namespace(
        office="Cualquier oficina", procedure="TOMA DE HUELLAS",
        url=DEFAULT_URL, province_code=8,
    )
    assert offices_for({}, args) == ["Cualquier oficina"]
    assert entry_url({}, args).endswith("citar?p=8&locale=es")
    assert "icpplustiem/citar?p=28" in entry_url({"province_code": 28}, args)

    class FakeChrome:
        def __init__(self):
            self.current_url = "https://icp.administracionelectronica.gob.es/"
            self.deleted = []
            self.clicked = []
            self.filled = {}
            self.page_source = ""
            self.responses = iter([
                '<form action="acInfo"><select id="sede" name="sede"><option value="99" '
                'selected>Cualquier oficina</option></select><select id="tramiteGrupo[0]" '
                'name="tramiteGrupo[0]"><option value="4010">Policía-Toma de huellas'
                '</option></select><input id="btnAceptar" type="button"></form>',
                '<form action="acEntrada"><input id="btnEntrar" type="button"></form>'
                '<p>En este momento no hay citas disponibles en esta sede</p>',
                '<form action="acValidarEntrada"><input id="rdbTipoDocNie" type="radio" '
                'name="tipoDoc" value="NIE"><input id="txtIdCitado" name="txtIdCitado">'
                '<input id="txtDesCitado" name="txtDesCitado"><select id="txtPaisNac" '
                'name="txtPaisNac"><option value="145">NEPAL</option></select>'
                '<input id="btnEnviar" type="button"></form>',
                "<html><body>En este momento no hay citas disponibles</body></html>",
            ])

        def get(self, url):
            self.current_url = url
            self.page_source = next(self.responses)

        def execute_script(self, script, *args):
            if script == "return document.readyState":
                return "complete"
            if script == "return !window.jQuery || window.jQuery.active === 0":
                return True
            raise AssertionError("Chrome must use native fields and the original form handler")

        def delete_cookie(self, name):
            self.deleted.append(name)

        def find_element(self, by, selector):
            soup = BeautifulSoup(self.page_source, "html.parser")
            field = soup.select_one(selector) if by == "css selector" else \
                soup.find(attrs={by: selector})
            assert field is not None, (by, selector)
            return FakeField(self, field)

        def find_elements(self, by, selector):
            assert by == "css selector"
            soup = BeautifulSoup(self.page_source, "html.parser")
            return [FakeField(self, field) for field in soup.select(selector)]

    class FakeField:
        def __init__(self, driver, field):
            self.driver = driver
            self.field = field
            self.tag_name = field.name

        def get_dom_attribute(self, name):
            return self.field.get(name)

        def get_attribute(self, name):
            return self.field.get(name)

        def find_elements(self, by, selector):
            assert by == "css selector"
            return [FakeField(self.driver, field) for field in self.field.select(selector)]

        def is_enabled(self):
            return not self.field.has_attr("disabled")

        def is_displayed(self):
            return "display: none" not in self.field.get("style", "")

        def is_selected(self):
            return self.field.has_attr("selected") or self.field.has_attr("checked")

        def clear(self):
            self.driver.filled[self.field["name"]] = ""

        def send_keys(self, value):
            self.driver.filled[self.field["name"]] += value

        def click(self):
            if self.field.get("id") == "cookie_action_close_header":
                soup = BeautifulSoup(self.driver.page_source, "html.parser")
                soup.select_one("#cookie-law-info-bar").decompose()
                self.driver.page_source = str(soup)
                return
            if self.field.name == "option":
                self.field["selected"] = "selected"
                self.driver.filled[self.field.parent["name"]] = self.field["value"]
            elif self.field.get("type") == "radio":
                self.field["checked"] = "checked"
                self.driver.filled[self.field["name"]] = self.field["value"]
            else:
                assert "cookie_action_close_header" not in self.driver.page_source, \
                    "The cookie banner would intercept this button click"
                self.driver.clicked.append(self.field["id"])
                form = self.field.find_parent("form")
                target = ("https://icp.administracionelectronica.gob.es/native-action"
                          if self.field.get("value") == "Solicitar Cita" else form["action"])
                self.driver.current_url = urljoin(self.driver.current_url, target)
                self.driver.page_source = next(self.driver.responses)

    applicant = {"nie": "X0000000T", "name": "TEST", "nationality": "NEPAL"}
    fake = FakeChrome()
    assert check(fake, args, applicant, "Cualquier oficina")[0] == "no_slots"
    assert fake.clicked == ["btnAceptar", "btnEntrar", "btnEnviar"]
    assert fake.filled == {"tramiteGrupo[0]": "4010", "txtIdCitado": "X0000000T",
                           "txtDesCitado": "TEST", "tipoDoc": "NIE", "txtPaisNac": "145"}
    # A steady check drops only the finished JSESSIONID and keeps F5 cookies.
    assert fake.deleted == ["JSESSIONID"]

    selection_notice = list(FakeChrome().responses)[0] + (
        "<p>En este momento no hay citas disponibles en esta sede.</p>"
    )
    notice_soup = BeautifulSoup(selection_notice, "html.parser")
    assert classify_document({"soup": notice_soup, "text": notice_soup.get_text()}) is None
    calendar = BeautifulSoup('<select id="sede"></select><select id="txtFecha"></select>',
                             "html.parser")
    assert classify_document({"soup": calendar, "text": ""}) == "available"
    returned_to_selection = FakeChrome()
    returned_to_selection.responses = iter([
        list(FakeChrome().responses)[0], selection_notice,
    ])
    try:
        check(returned_to_selection, args, applicant, "Cualquier oficina")
    except RuntimeError as error:
        assert "availability was not checked" in str(error)
    else:
        raise AssertionError("The selection-page notice became an availability result")

    system_error = FakeChrome()
    system_error.responses = iter([
        list(FakeChrome().responses)[0],
        "<h3>Error</h3><p>Se ha producido un error en el sistema, por favor inténtelo de nuevo.</p>",
    ])
    try:
        check(system_error, args, applicant, "Cualquier oficina")
    except RuntimeError as error:
        assert "system error before the applicant form" in str(error)
    else:
        raise AssertionError("A system error became an availability result")
    assert system_error.clicked == ["btnAceptar"]

    covered = FakeChrome()
    covered.responses = iter([
        page + ('<div id="cookie-law-info-bar"><a id="cookie_action_close_header">'
                'Acepto</a></div>' if index == 2 else '')
        for index, page in enumerate(covered.responses)
    ])
    assert check(covered, args, applicant, "Cualquier oficina")[0] == "no_slots"

    class BounceChrome(FakeChrome):
        def __init__(self):
            super().__init__()
            self.bounced = False
            self.responses = iter([
                "<html><body>Redirecting</body></html>",
                '<form action="acInfo"><select id="sede" name="sede"><option value="99" '
                'selected>Cualquier oficina</option></select><select id="tramiteGrupo[0]" '
                'name="tramiteGrupo[0]"><option value="4010">Policía-Toma de huellas'
                '</option></select><input id="btnAceptar" type="button"></form>',
                '<form action="acEntrada"><input id="btnEntrar" type="button"></form>'
                '<p>En este momento no hay citas disponibles en esta sede</p>',
                '<form action="acValidarEntrada"><input id="rdbTipoDocNie" type="radio" '
                'name="tipoDoc" value="NIE"><input id="txtIdCitado" name="txtIdCitado">'
                '<input id="txtDesCitado" name="txtDesCitado"><select id="txtPaisNac" '
                'name="txtPaisNac"><option value="145">NEPAL</option></select>'
                '<input id="btnEnviar" type="button"></form>',
                "<html><body>En este momento no hay citas disponibles</body></html>",
            ])

        def get(self, url):
            if not self.bounced:
                # The entry request bounces to the app index interstitial once.
                self.bounced = True
                self.current_url = ("https://icp.administracionelectronica.gob.es/"
                                    "icpplustieb/index.html?appVersion=V+7.52")
            else:
                self.current_url = url
            self.page_source = next(self.responses)

    clock = {"t": 0.0}

    def fake_monotonic():
        clock["t"] += 100.0
        return clock["t"]

    with patch(f"{__name__}.time.monotonic", side_effect=fake_monotonic):
        bounce = BounceChrome()
        assert check(bounce, args, applicant, "Cualquier oficina")[0] == "no_slots"
        # The bounced attempt restarted the flow with a full cookie reset.
        assert bounce.deleted == ["JSESSIONID", "JSESSIONID"]

    reuse = FakeChrome()
    reuse.reuse_entry = True
    reuse.current_url = args.url.format(code=8)
    reuse.page_source = (
        '<form action="acInfo"><select id="sede" name="sede"><option value="99" '
        'selected>Cualquier oficina</option></select><select id="tramiteGrupo[0]" '
        'name="tramiteGrupo[0]"><option value="4010">Policía-Toma de huellas'
        '</option></select><input id="btnAceptar" type="button"></form>'
    )
    # No entry GET happens on reuse, so the mock serves only the POST responses.
    reuse.responses = iter([
        '<form action="acEntrada"><input id="btnEntrar" type="button"></form>'
        '<p>En este momento no hay citas disponibles en esta sede</p>',
        '<form action="acValidarEntrada"><input id="rdbTipoDocNie" type="radio" '
        'name="tipoDoc" value="NIE"><input id="txtIdCitado" name="txtIdCitado">'
        '<input id="txtDesCitado" name="txtDesCitado"><select id="txtPaisNac" '
        'name="txtPaisNac"><option value="145">NEPAL</option></select>'
        '<input id="btnEnviar" type="button"></form>',
        "<html><body>En este momento no hay citas disponibles</body></html>",
    ])
    assert check(reuse, args, applicant, "Cualquier oficina")[0] == "no_slots"
    assert reuse.deleted == []  # the captured office-list page was reused

    with tempfile.TemporaryDirectory() as tmp:
        fixture = Path(tmp) / "proxies.txt"
        fixture.write_text(
            "# comment\n\n198.51.100.10:8080\n"
            "http://user:password@198.51.100.11:3128\n"
            "socks5://198.51.100.12:1080\n"
            "198.51.100.13:10001:some-user:secret\n",
            encoding="utf-8",
        )
        proxies = load_proxies(fixture)
    assert proxies == [
        "http://198.51.100.10:8080",
        "http://user:password@198.51.100.11:3128",
        "socks5://198.51.100.12:1080",
        "http://some-user:secret@198.51.100.13:10001",
    ]
    # Tags shown in logs and Chrome flags must never carry credentials.
    for proxy in proxies:
        redacted = chrome_proxy(proxy)
        assert "password" not in redacted and "secret" not in redacted
        assert "@" not in redacted

    base = Path(".icp-session.json")
    paths = [session_path(base, proxy) for proxy in proxies]
    assert len(set(paths)) == len(paths)
    assert session_path(base, proxies[1]) == paths[1]  # stable regardless of order
    for path in paths:
        assert "password" not in path.name

    # ProxySession derives redacted tags and never exposes credentials.
    session = ProxySession(proxies[1], paths[1])
    assert session.tag == "198.51.100.11:3128"
    assert ProxySession(None, base).tag == "direct"
    assert ProxySession(None, base, headless=True).profile == Path(".chrome-profile-headless")
    assert session.profile == session_path(Path(".chrome-profile"), proxies[1])

    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp)
        (profile / "DevToolsActivePort").write_text("8123\n/devtools/browser/abc\n")
        assert launched_debug_port(profile) == 8123

        # A stale SingletonLock (dead owner) must not block a fresh launch.
        lock = profile / "SingletonLock"
        lock.symlink_to(f"myhost-{os.getpid()}")
        assert lock_owner_alive(lock)
        lock.unlink()
        lock.symlink_to("myhost-999999999")
        assert not lock_owner_alive(lock)

    class StubResponse:
        def __init__(self, url, text, status=200):
            self.url = url
            self.text = text
            self.status_code = status

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(str(self.status_code))

    class StubSession:
        def __init__(self, error=None):
            self.error = error
            self.cookies = []
            self.pages = iter([
                '<form action="acInfo"><select id="sede" name="sede"><option value="99" '
                'selected>Cualquier oficina</option></select><select id="tramiteGrupo[0]" '
                'name="tramiteGrupo[0]"><option value="4010">Policía-Toma de huellas'
                '</option></select><input id="btnAceptar" type="button"></form>',
                '<form action="acEntrada"><input id="btnEntrar" type="button"></form>'
                '<p>En este momento no hay citas disponibles en esta sede</p>',
                '<form action="acValidarEntrada"><input id="rdbTipoDocNie" type="radio" '
                'name="tipoDoc" value="NIE"><input id="txtIdCitado" name="txtIdCitado">'
                '<input id="txtDesCitado" name="txtDesCitado"><select id="txtPaisNac" '
                'name="txtPaisNac"><option value="145">NEPAL</option></select>'
                '<input id="btnEnviar" type="button"></form>',
                "<html><body>En este momento no hay citas disponibles</body></html>",
            ])

        def get(self, url, **kwargs):
            if self.error:
                raise self.error
            return StubResponse(url, next(self.pages))

        def post(self, url, data=None, **kwargs):
            if self.error:
                raise self.error
            return StubResponse(url, next(self.pages))

    # Real ICP+ menu: its default action exits; Solicitar Cita uses acCitar.
    # Exercise the same full flow in Chrome and HTTP, including each outcome.
    for transport in (FakeChrome, lambda: RequestsDriver(StubSession(), True)):
        for result_html, expected_state in (
            ("<p>En este momento no hay citas disponibles</p>", "no_slots"),
            ("<p>En este momento no hay citas disponibles para la reserva sin Cl@ve.</p>",
             "clave_only"),
            ('<select id="txtFecha"></select>', "available"),
        ):
            driver = transport()
            responses = (list(driver.session.pages) if isinstance(driver, RequestsDriver)
                         else list(driver.responses))
            responses[-1:] = [
                '<form action="salirInicio"><input name="token" value="keep-me">'
                '<input id="btnEnviar" type="button" value="Solicitar Cita" '
                'onclick="enviar(\'solicitud\')"></form>',
                result_html,
            ]
            if isinstance(driver, RequestsDriver):
                driver.session.pages = iter(responses)
            else:
                driver.responses = iter(responses)
            with patch(f"{__name__}.navigate_page", wraps=navigate_page) as navigation:
                assert check(driver, args, applicant, "Cualquier oficina")[0] == expected_state
            final_request = navigation.call_args
            assert final_request.args[1].endswith("/acCitar"), final_request
            assert final_request.args[2:] == ("POST", {"token": "keep-me"})
            if not isinstance(driver, RequestsDriver):
                assert driver.current_url.endswith("/native-action")

    def stubbed(path, error=None):
        session = ProxySession(None, path)
        session.session = StubSession(error)
        session.user_agent = "ua"
        return session

    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "session.json"
        assert stubbed(snapshot).check_all(None, [applicant], args) == "ok"
        assert json.loads(snapshot.read_text())["user_agent"] == "ua"

        failed_snapshot = Path(tmp) / "failed.json"
        assert stubbed(failed_snapshot, requests.ConnectionError("proxy refused")) \
            .check_all(None, [applicant], args) is None
        assert not failed_snapshot.exists()

        assert stubbed(Path(tmp) / "blocked.json", AccessBlocked("blocked")) \
            .check_all(None, [applicant], args) == "blocked"
        assert stubbed(Path(tmp) / "changed.json", RuntimeError("form changed")) \
            .check_all(None, [applicant], args) is None

        # The desktop alert must happen before SMTP can delay or fail.
        with patch(f"{__name__}.check") as checked, \
                patch(f"{__name__}.notify") as notified, \
                patch(f"{__name__}.send_slot_email", return_value=False) as emailed:
            checked.return_value = ("no_slots", "Toma de huellas")
            session = stubbed(Path(tmp) / "email.json", None)
            assert session.check_all(None, [applicant], args) == "ok"
            emailed.assert_not_called()
            notified.assert_not_called()
            checked.return_value = ("available", "Toma de huellas")
            emailed.side_effect = lambda *_args: notified.assert_called_once()
            assert session.check_all(None, [applicant], args) == "available"
            emailed.assert_called_once()
            assert entry_url(applicant, args) in emailed.call_args.args[0]
            process = session.process = Mock()
            process.poll.return_value = None
            browser = session.browser = Mock()
            session.close_browser()
            browser.service.stop.assert_called_once()
            process.terminate.assert_not_called()

        # A verified Chrome session must remain the transport for later checks.
        browser_session = ProxySession(proxies[0], Path(tmp) / "browser.json")
        browser_session.browser = FakeChrome()
        browser_session.browser.get_cookies = lambda: []
        browser_session.user_agent = "browser-ua"
        assert browser_session.check_all(None, [applicant], args) == "ok"

        # A cooldown retry must retain verification cookies from the blocked browser.
        retry = ProxySession(None, Path(tmp) / "cooldown.json")
        retry.browser = FakeChrome()
        pages = list(retry.browser.responses)
        retry.browser.responses = iter([
            pages[0], "<title>Request Rejected</title><p>Your support ID is: 123</p>",
            *pages,
        ])
        retry.browser.get_cookies = lambda: []
        retry.browser.delete_all_cookies = Mock()
        assert retry.check_all(None, [applicant], args) == "blocked"
        assert retry.check_all(None, [applicant], args) == "ok"
        retry.browser.delete_all_cookies.assert_not_called()
        assert retry.browser.deleted == ["JSESSIONID", "JSESSIONID"]

        # A rejection on one session must not veto another on the same backend.
        for index, rejected in enumerate((True, False, False)):
            independent = ProxySession(None, Path(tmp) / f"independent-{index}.json")
            independent.browser = FakeChrome()
            independent.browser.get_cookies = lambda: [
                {"name": "JSESSIONID", "value": "session.shared_backend"}]
            if rejected:
                independent.browser.responses = iter([
                    "<title>Request Rejected</title><p>Your support ID is: 123</p>"])
            assert independent.check_all(None, [applicant], args) == (
                "blocked" if rejected else "ok")

        # Failed capture cannot overwrite the last usable snapshot or read stdin.
        original = snapshot.read_text()
        with patch(f"{__name__}.select_icp_tab"), \
                patch(f"{__name__}.navigate_page", side_effect=AccessBlocked("rejected")), \
                patch("builtins.input", side_effect=AssertionError("must not read stdin")):
            try:
                capture_snapshot(snapshot, Mock(), DEFAULT_URL.format(code=8))
            except AccessBlocked:
                pass
            else:
                raise AssertionError("Rejected capture was accepted")
        assert snapshot.read_text() == original

        recovered_session = ProxySession(proxies[0], Path(tmp) / "recovered.json")
        browser = Mock()
        process = Mock()
        process.poll.return_value = None
        with patch(f"{__name__}.launch_chrome", return_value=process), \
                patch(f"{__name__}.launched_debug_port", return_value=1234), \
                patch(f"{__name__}.attach_chrome", return_value=browser), \
                patch(f"{__name__}.notify"), \
                patch(f"{__name__}.time.sleep"), \
                patch(f"{__name__}.capture_snapshot", return_value={"user_agent": "ua", "cookies": []}):
            assert recovered_session.recapture(DEFAULT_URL.format(code=8))
        assert recovered_session.browser is browser and not process.terminate.called
        recovered_session.close()
        assert browser.service.stop.called and process.terminate.called

        background = ProxySession(proxies[1], Path(tmp) / "background.json", headless=True)
        relay = Mock(url="http://127.0.0.1:45678")
        process.reset_mock()
        with patch(f"{__name__}.AuthenticatedProxyRelay", return_value=relay) as authentication, \
                patch(f"{__name__}.launch_chrome", return_value=process) as launch, \
                patch(f"{__name__}.launched_debug_port", return_value=1234), \
                patch(f"{__name__}.attach_chrome", return_value=browser), \
                patch(f"{__name__}.notify") as notification, \
                patch(f"{__name__}.time.sleep"), \
                patch(f"{__name__}.capture_snapshot", return_value={"user_agent": "ua", "cookies": []}):
            assert background.recapture(DEFAULT_URL.format(code=8))
            authentication.assert_called_once_with(proxies[1])
            assert launch.call_args.args[0] == relay.url
            assert launch.call_args.kwargs["headless"] is True
            notification.assert_not_called()
        background.available = True
        background.close()
        process.terminate.assert_called_once()
        relay.close.assert_called_once()

    # HTTP responses are final: never wait for JavaScript or a DOM change.
    http_session = Mock()
    driver = RequestsDriver(http_session, True)
    url = DEFAULT_URL.format(code=8)
    with patch(f"{__name__}.time.sleep", side_effect=AssertionError("HTTP must not wait")), \
            patch(f"{__name__}.WebDriverWait", side_effect=AssertionError("HTTP must not wait")):
        for status, body in (
            (200, "Request Rejected. Your support ID is: &lt;12345&gt;"),
            (403, "Please enable JavaScript. Your support ID is: 12345"),
            (200, "Please enable JavaScript. Your support ID is: 12345"),
            (429, "Too many requests"),
        ):
            http_session.get.return_value = StubResponse(url, body, status)
            try:
                navigate_page(driver, url, expected="#sede")
            except AccessBlocked as error:
                assert "HTTP" in str(error)
                if "support ID" in body:
                    assert "12345" in str(error)
            else:
                raise AssertionError(f"HTTP {status} block was accepted")
        http_session.post.return_value = StubResponse(url, "<p>Same response</p>")
        driver.current_url, driver.page_source = url, "<p>Same response</p>"
        assert navigate_page(driver, url, "POST")["text"] == "Same response"
        http_session.get.return_value = StubResponse(url, "<p>Server error</p>", 500)
        try:
            navigate_page(driver, url)
        except requests.HTTPError:
            pass
        else:
            raise AssertionError("HTTP server error was ignored")

    class NetErrorChrome:
        current_url = url
        page_source = ("<html><body>This site can\u2019t be reached. "
                       "ERR_TUNNEL_CONNECTION_FAILED</body></html>")

        def get(self, _url):
            pass

        def execute_script(self, script, *args):
            return "complete"

    try:
        navigate_page(NetErrorChrome(), url)
    except RuntimeError as error:
        assert "ERR_TUNNEL_CONNECTION_FAILED" in str(error)
    else:
        raise AssertionError("Chrome network error page was accepted")

    class SlowChrome(NetErrorChrome):
        page_source = '<select id="sede"></select>'

        def get(self, _url):
            raise TimeoutException("Navigation is still in progress")

        def execute_script(self, script, *args):
            if script == "window.stop()":
                self.page_source = ""  # cancelling navigation prevents the office list loading
            return "complete"

    assert navigate_page(SlowChrome(), url, expected="#sede", timeout=0)["soup"].select_one("#sede")

    stop = threading.Event()
    stop.set()
    try:
        current_page(Mock(), "GET", url, stop=stop)
    except InterruptedError:
        pass
    else:
        raise AssertionError("Capture ignored cancellation")

    # Loop scheduling: fixed grid, exact per-session period, backoff on failure.
    class FakeClock:
        def __init__(self):
            self.now = 1000.0

        def __call__(self):
            return self.now

    def run_loop(session, results, interval=300, end=None):
        clock = FakeClock()
        session.check_all.side_effect = results
        session.fresh_capture = False
        scheduler = Scheduler([session], interval, None, [], args, url)
        scheduler.started_at = clock.now
        end = clock.now + interval * len(results) if end is None else end

        def wait(seconds):
            clock.now += seconds
            return clock.now >= end

        scheduler.stop = Mock()
        scheduler.stop.is_set.return_value = False
        scheduler.stop.wait.side_effect = wait
        with patch(f"{__name__}.time.monotonic", clock), \
                patch(f"{__name__}.notify"):
            scheduler._loop(0, session)
        return [call.args[0] for call in scheduler.stop.wait.call_args_list]

    # A failed check consumes only its own proxy's cooldown.
    clock = FakeClock()
    checked = Mock()
    checked.check_all.side_effect = [None, "ok"]
    other = Mock()
    other.check_all.return_value = "ok"
    scheduler = Scheduler([checked, other], 300, None, [], args, url)
    scheduler.last_check_started[checked] = clock.now

    def cooldown(seconds):
        clock.now += seconds
        return False

    scheduler.stop = Mock()
    scheduler.stop.is_set.return_value = False
    scheduler.stop.wait.side_effect = cooldown
    with patch(f"{__name__}.time.monotonic", clock):
        assert scheduler._check(checked) is None
        assert scheduler._check(other) == "ok"
        assert clock.now == 1450  # half-interval spacing with two proxies
        assert scheduler._check(checked) == "ok"
    assert [call.args[0] for call in scheduler.stop.wait.call_args_list] == [300, 150, 150]
    assert checked.check_all.call_count == 2

    # Two complete five-proxy cycles: 0,60,120,180,240,300,360,...,540.
    sessions = [Mock(tag=str(index), browser=object()) for index in range(5)]
    scheduler = Scheduler(sessions, 300, None, [], args, url)
    clock = FakeClock()
    starts = []
    for index, session in enumerate(sessions):
        session.check_all.side_effect = lambda *_, index=index: \
            starts.append((clock.now - 1000, index)) or "ok"

    def stagger(seconds):
        clock.now += seconds
        return False

    scheduler.stop = Mock()
    scheduler.stop.is_set.return_value = False
    scheduler.stop.wait.side_effect = stagger
    with patch(f"{__name__}.time.monotonic", clock):
        for session in sessions * 2:
            assert scheduler._check(session) == "ok"
    assert starts == [(offset, (offset // 60) % 5) for offset in range(0, 600, 60)]

    steady = Mock(tag="steady", browser=object())
    assert run_loop(steady, ["ok", "ok"]) == [300, 300]
    assert steady.check_all.call_count == 2
    assert run_loop(Mock(tag="fast", browser=object()), ["ok", "ok"], interval=60) == [60, 60]
    assert run_loop(Mock(tag="fast-blocked", browser=object()), ["blocked", "blocked"],
                    interval=60, end=1600) == [300, 300]

    blocked = Mock(tag="blocked", browser=object())
    blocked.close_browser.side_effect = lambda: setattr(blocked, "browser", None)
    # Even blocked sessions keep the per-proxy minimum before escalating backoff.
    assert run_loop(blocked, ["blocked", "blocked", "blocked"]) == [300, 300, 1200]
    assert blocked.recapture.call_count == 0
    # A blocked Chrome session is dropped so the next iteration re-captures
    # cookies (a sticky proxy may have rotated its exit IP).
    assert blocked.close_browser.call_count == 1

    # Two consecutive plain failures also drop Chrome: the second failure
    # proves the app session is wedged, so a fresh capture is cheaper than
    # retrying in the same window.
    wedged = Mock(tag="wedged", browser=object())
    assert run_loop(wedged, [None, None]) == [300, 600]
    assert wedged.close_browser.call_count == 1

    # Recapturing an office list does not erase repeated availability failures.
    repeated = Mock(tag="repeated", browser=object())
    repeated.close_browser.side_effect = lambda: setattr(repeated, "browser", None)

    def recapture_repeated(*_args, **_kwargs):
        repeated.browser = object()
        return True

    repeated.recapture.side_effect = recapture_repeated
    assert run_loop(repeated, [None, None, None], end=2500) == [300, 600, 1200]
    assert repeated.recapture.call_count == 1

    # A slow check skips its missed turn; it never overlaps another on that proxy.
    clock = FakeClock()
    stalled = Mock(tag="stalled", browser=object())
    stalled.fresh_capture = False
    check_count = {"count": 0}

    def slow_then_fast(*_args):
        check_count["count"] += 1
        if check_count["count"] == 1:
            clock.now += 350
        return "ok"

    stalled.check_all.side_effect = slow_then_fast
    scheduler = Scheduler([stalled], 300, None, [], args, url)
    scheduler.started_at = clock.now
    end = clock.now + 900

    def wait(seconds):
        clock.now += seconds
        return clock.now >= end

    scheduler.stop = Mock()
    scheduler.stop.is_set.return_value = False
    scheduler.stop.wait.side_effect = wait
    with patch(f"{__name__}.time.monotonic", clock), \
            patch(f"{__name__}.notify"):
        scheduler._loop(0, stalled)
    waits = [call.args[0] for call in scheduler.stop.wait.call_args_list]
    assert waits == [250, 300], waits

    # A session without a browser captures first; a failed capture backs off
    # and retries, and a recovered session joins the grid instead of drifting.
    recovering = Mock(tag="recovering", browser=None)
    capture_outcomes = iter([False, True])

    def fake_recapture(*_args, **_kwargs):
        captured = next(capture_outcomes)
        if captured:
            recovering.browser = object()
        return captured

    recovering.recapture.side_effect = fake_recapture
    assert run_loop(recovering, ["ok"], end=1400) == [300, 300]
    assert recovering.recapture.call_count == 2

    # --interval alone picks up proxies.txt; --every 60 gives the same five-proxy cycle.
    for option, value in (("--interval", "300"), ("--every", "60")):
        with patch.object(sys, "argv", ["cita_monitor.py", option, value]), \
                patch.object(Path, "exists", return_value=True), \
                patch.object(Path, "is_file", return_value=True), \
                patch(f"{__name__}.load_roster", return_value=[applicant]), \
                patch(f"{__name__}.load_proxies", return_value=[
                    f"http://proxy.example:{10000 + index}" for index in range(5)
                ]) as loaded, \
                patch(f"{__name__}.Scheduler") as scheduled:
            main()
            loaded.assert_called_once_with("proxies.txt")
            assert len(scheduled.call_args.args[0]) == 5
            assert scheduled.call_args.args[1] == 300
            scheduled.return_value.run.assert_called_once()

    for interval in (60, 300):
        with patch.object(sys, "argv", ["cita_monitor.py", "--direct", "--interval", str(interval)]), \
                patch.object(Path, "exists", return_value=True), \
                patch.object(Path, "is_file", return_value=True), \
                patch(f"{__name__}.load_roster", return_value=[applicant]), \
                patch(f"{__name__}.load_proxies", side_effect=AssertionError("Must ignore proxies.txt")), \
                patch(f"{__name__}.Scheduler") as scheduled:
            main()
            assert len(scheduled.call_args.args[0]) == 1
            assert scheduled.call_args.args[0][0].proxy is None
            assert scheduled.call_args.args[1] == interval
            scheduled.return_value.run.assert_called_once()

    with build_session({"user_agent": "ua", "cookies": []}, proxies[0]) as session:
        with patch.dict("os.environ", {"HTTPS_PROXY": "http://wrong-proxy:1234"}):
            settings = session.merge_environment_settings(url, {}, None, True, None)
            assert settings["proxies"]["https"] == proxies[0]
    print("Self-test passed")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--applicants", default="applicants.json")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--province-code", type=int, default=8, help="8 = Barcelona")
    parser.add_argument("--office", default="Cualquier oficina")
    parser.add_argument("--procedure", default="TOMA DE HUELLAS")
    parser.add_argument("--capture", action="store_true",
                        help="verify the office list in Chrome and keep checking in that "
                             "browser (one-shot mode; --interval always uses Chrome)")
    parser.add_argument("--headless", action="store_true",
                        help="start an owned background Chrome without visible windows; "
                             "implies --capture for a one-shot check; cannot complete interactive challenges")
    parser.add_argument("--attach", type=int, default=9222,
                        help="Chrome remote-debugging port for single-session --capture "
                             "(ignored with --proxies, where Chrome picks its own port)")
    parser.add_argument("--session-file", default=DEFAULT_SESSION)
    connection = parser.add_mutually_exclusive_group()
    connection.add_argument("--direct", action="store_true",
                            help="use the current network/VPN; ignore proxies.txt")
    connection.add_argument("--proxies",
                        help="file with one proxy per line (host:port or "
                             "scheme://user:pass@host:port); continuous mode uses proxies.txt "
                             "automatically when present")
    parser.add_argument("--interval", type=int,
                        help=f"target N seconds between starts per proxy (minimum {MIN_CHECK_GAP}); "
                             "proxies are evenly staggered across that interval; "
                             "without it the script runs once and exits")
    parser.add_argument("--every", type=int,
                        help="target N seconds between checks across all sessions; "
                             "the per-session interval becomes N x session count "
                             "(overrides --interval)")
    parser.add_argument("--jitter", type=int, default=0,
                        help="with --interval, add up to N seconds of random delay before "
                             "each check (default 0 = strict uniform grid)")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return
    if args.headless:
        args.capture = True
        if args.session_file == DEFAULT_SESSION:
            args.session_file = ".icp-session-headless.json"
    if args.jitter < 0:
        parser.error("--jitter must be 0 or positive")
    if not Path(args.applicants).exists():
        parser.error(f"{args.applicants} not found; copy applicants.example.json and edit it")

    roster = load_roster(args.applicants)
    if not all(a["nie"] and a["name"] and a["nationality"] for a in roster):
        parser.error("NIE, name, and nationality are required for every applicant")
    entry = entry_url(roster[0], args)

    if not args.direct and args.proxies is None \
            and (args.interval is not None or args.every is not None) \
            and Path("proxies.txt").is_file():
        args.proxies = "proxies.txt"
    proxies = load_proxies(args.proxies) if args.proxies else [None]
    if args.headless and any(proxy and urlparse(proxy).username is not None and
                             urlparse(proxy).scheme not in {"http", "https"} for proxy in proxies):
        parser.error("--headless supports authenticated HTTP(S) proxies; authenticated SOCKS proxies are unsupported")
    base = Path(args.session_file)
    paths = [session_path(base, proxy) for proxy in proxies] if args.proxies else [base]
    if len(set(paths)) != len(paths):
        parser.error("proxies file contains duplicate entries")

    sessions = [ProxySession(proxy, path, headless=args.headless) for proxy, path in zip(proxies, paths)]

    interval = args.interval
    if args.every is not None:
        if args.every <= 0:
            parser.error("--every must be positive")
        interval = args.every * len(sessions)
    if interval is not None:
        if interval < MIN_CHECK_GAP:
            parser.error(f"per-session interval works out to {interval}s; minimum is "
                         f"{MIN_CHECK_GAP}s")
    if args.jitter and interval is None:
        parser.error("--jitter only applies with --interval/--every")

    bundle = None if (args.capture or interval) else ca_bundle()
    try:
        if interval:
            # Interval mode always checks in Chrome; startup captures open one
            # window at a time, then every session loops on the uniform grid.
            scheduler = Scheduler(sessions, interval, bundle, roster, args, entry,
                                  jitter=args.jitter)
            scheduler.run()
        else:
            for session in sessions:
                if args.capture:
                    if not session.recapture(entry, attach=args.attach if not session.proxy and not args.headless else None):
                        raise SystemExit(f"[{session.tag}] Could not verify a usable Chrome session")
                else:
                    session.load()
                log(session.tag, f"session file: {session.path}", C.DIM)

            results = Scheduler(sessions, None, bundle, roster, args, entry).run_once()
            failed = sum(1 for result in results if result in (None, "blocked"))
            if failed:
                raise SystemExit(f"{failed} of {len(results)} session(s) failed")
    except KeyboardInterrupt:
        log("monitor", "stopping…", C.YELLOW)
    finally:
        for session in sessions:
            session.close()
        if bundle:
            Path(bundle).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
