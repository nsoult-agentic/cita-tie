"""
Vendored from https://github.com/cita-bot/cita-bot (AGPL-3.0)
Modified for PAI: headless Docker, ntfy notifications, no os._exit, SMS HTTP endpoint.
All PAI modifications marked with # PAI: comments.
Resilience layer: selectors.py + resilience.py for fallback strategies and page state detection.
"""
import hashlib
import io
import json
import logging
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime as dt
from enum import Enum
from json.decoder import JSONDecodeError
from typing import Any, Dict, Optional

import asyncio

import backoff
import requests
from capmonstercloudclient import CapMonsterClient, ClientOptions
from capmonstercloudclient.requests import RecaptchaV3ProxylessRequest, ImageToTextRequest
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select
from selenium.webdriver.support.wait import WebDriverWait

from .speaker import new_speaker
from .resilience import (
    find_element_resilient,
    find_elements_resilient,
    detect_page_state,
    submit_form_resilient,
    clear_icp_cookies,
    reset_icp_session,
    _record_fallback,
    PageState,
    StepError,
    get_fallback_report,
    reset_fallback_tracking,
    save_page,
    url_no_query,
)
from .selectors import *

__all__ = [
    "try_cita",
    "start_with",
    "init_wedriver",
    "CustomerProfile",
    "DocType",
    "OperationType",
    "Office",
    "Province",
]

CYCLES = 144
REFRESH_PAGE_CYCLES = 12
DELAY = 30

speaker = new_speaker()


# acCitar: how long to re-check a not-yet-recognised page.
ACCITAR_SETTLE_S = float(os.environ.get("ACCITAR_SETTLE_S", "10"))
# acValidarEntrada: how long to wait for it after the acEntrada envia().
ACVALIDAR_SETTLE_S = float(os.environ.get("ACVALIDAR_SETTLE_S", "10"))
# Possible-offer park (run.py): leave the browser on the page this long, with
# no driver calls (a WebDriver call would dismiss an open ICP+ confirm dialog
# under a human booking on noVNC). PAUSE keeps it parked for longer.
ACCITAR_OFFER_HOLD_S = float(os.environ.get("ACCITAR_OFFER_HOLD_S", "1800"))
# At most one push of each kind (urgent possible offer, unexpected page) per this many seconds.
ALERT_DEDUPE_S = float(os.environ.get("ALERT_DEDUPE_S", "600"))
_OFFER_STATES = (PageState.SLOT_SELECTION_TABLE, PageState.SLOT_SELECTION_5MIN)
_ACCITAR_KNOWN_STATES = (PageState.RATE_LIMITED, PageState.SESSION_EXPIRED,
                         PageState.NO_APPOINTMENTS, PageState.OFFICE_SELECTION,
                         *_OFFER_STATES)
# Pages that end the wait for acValidarEntrada. NO_APPOINTMENTS is not one: the
# acEntrada page still on screen reads as it (only the acCitar URL counts).
_ACVALIDAR_SETTLED_STATES = (PageState.VALIDATION_PAGE, PageState.RATE_LIMITED,
                             PageState.SESSION_EXPIRED, PageState.ERROR, *_OFFER_STATES)
# Element ids that only appear when citas are offered (office list, slot table).
_OFFER_ELEMENT_IDS = ("idSede", "CitaMAP_HORAS")
_last_alert: Dict[str, float] = {}


# PAI: classify cycle result for metrics logging
def _classify_result(result, driver):
    """Return a short label for the cycle outcome based on result and last log."""
    if result is True:
        return "SUCCESS"
    # Check recent page state for more detail
    try:
        ps = detect_page_state(driver)
        # The first page (citar?p=8) contains "no hay citas" in its info text, so
        # a cycle that stalled there would read as NO_APPOINTMENTS. Only acCitar
        # proves there were no citas.
        if ps == PageState.NO_APPOINTMENTS and "acCitar" not in (driver.current_url or ""):
            return "INCOMPLETE"
        return ps.name
    except Exception:
        return "ERROR"


# PAI: fingerprint test mode — navigates to bot detection sites, screenshots, exits
def fingerprint_test():
    """Run fingerprint audit against detection sites. Set FINGERPRINT_TEST=1 to activate."""
    logging.info("=== FINGERPRINT TEST MODE ===")
    # PAI: use the SAME hardened options + WebExtension as the booking flow,
    # so this test actually validates the production fingerprint.
    options = _stealth_options()
    browser = webdriver.Firefox(options=options)
    _install_stealth_addon(browser)

    try:
        # Test 1: CreepJS
        logging.info("Navigating to CreepJS...")
        browser.get("https://abrahamjuliot.github.io/creepjs/")
        time.sleep(15)
        browser.save_screenshot("/app/data/fingerprint-creepjs.png")
        logging.info("CreepJS screenshot saved")

        # Test 2: SannyBot
        logging.info("Navigating to bot.sannysoft.com...")
        browser.get("https://bot.sannysoft.com/")
        time.sleep(5)
        browser.save_screenshot("/app/data/fingerprint-sannysoft.png")
        logging.info("SannyBot screenshot saved")

        # Log key signals
        webdriver_val = browser.execute_script("return navigator.webdriver")
        plugins_count = browser.execute_script("return navigator.plugins.length")
        ua = browser.execute_script("return navigator.userAgent")
        logging.info(f"[FINGERPRINT] navigator.webdriver={webdriver_val}")
        logging.info(f"[FINGERPRINT] navigator.plugins.length={plugins_count}")
        logging.info(f"[FINGERPRINT] userAgent={ua}")

        # Test 3: the REAL F5-protected site — the only test that proves the WAF
        # accepts us. PASS = booking page renders; FAIL = "requested URL was rejected".
        logging.info("Navigating to the live ICP+ site (F5 check)...")
        browser.get("https://icp.administracionelectronica.gob.es/icpplus/citar?p=43&locale=es")
        time.sleep(8)
        browser.save_screenshot("/app/data/fingerprint-icp-f5.png")
        state = detect_page_state(browser)
        if state == PageState.RATE_LIMITED:
            logging.error("[FINGERPRINT] F5 CHECK FAILED — still served the WAF rejection page")
        else:
            logging.info(f"[FINGERPRINT] F5 CHECK PASSED — page state={state.name} (not RATE_LIMITED)")
    finally:
        browser.quit()
    logging.info("=== FINGERPRINT TEST COMPLETE ===")


# PAI: diagnostic capture on any failure — screenshot + page state + context
def _capture_diagnostics(driver: webdriver, label: str, save_artifacts: bool = True):
    """Log URL (no query), title and page state; save screenshot + HTML.
    Body text and page source are not logged (pages show the NIE/name); they
    are in the saved .html, which cleanup ages out."""
    try:
        logging.error(f"[DIAG:{label}] URL: {url_no_query(driver.current_url)}")
        logging.error(f"[DIAG:{label}] Title: {driver.title}")
        logging.error(f"[DIAG:{label}] PageState: {detect_page_state(driver)}")
        try:
            logging.error(f"[DIAG:{label}] page_source_len: {len(driver.page_source or '')}")
        except Exception:
            pass
        if save_artifacts:
            save_page(driver, f"diag-{label}")
    except Exception as e:
        logging.error(f"[DIAG:{label}] Diagnostic capture failed: {e}")


# PAI: evidence log — every "no hay citas" result is kept as a date/time-stamped
# screenshot plus one line in index.jsonl (time, check, URL, file, sha256), as a
# record of each failed attempt. It lives in its own subdirectory, which
# cleanup_old_screenshots() in run.py (top-level /app/data/*.png only) never
# touches, so the record is never auto-deleted.
EVIDENCE_DIR = os.environ.get("EVIDENCE_DIR", "/app/data/evidence/no-citas")


# Stamp shown ON the screenshot, so the capture time is visible in the image
# itself, not only in the file name. Added by the bot (fixed to the bottom edge,
# clearly labelled) and removed right after the capture. Time = NUC clock.
_EVIDENCE_STAMP_JS = """
var d = document.createElement('div');
d.id = '__cita_evidence_stamp';
d.textContent = arguments[0];
d.style.cssText = 'position:fixed;left:0;right:0;bottom:0;z-index:2147483647;'
  + 'background:#000;color:#fff;font:16px/1.4 monospace;padding:6px 10px;'
  + 'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;';
(document.body || document.documentElement).appendChild(d);
"""
_EVIDENCE_UNSTAMP_JS = (
    "var d = document.getElementById('__cita_evidence_stamp'); if (d) d.remove();"
)


def _shrink_png(png: bytes) -> bytes:
    """Re-encode as a 16-level greyscale PNG. These are mostly white text pages:
    greyscale keeps text legible (incl. coloured text a 1-bit threshold could
    drop) at a fraction of the size. Returns the original bytes if Pillow is
    unavailable or fails."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(png)).convert("L")
        img = img.point(lambda v: (v // 17) * 17)  # 16 grey levels
        out = io.BytesIO()
        img.save(out, format="PNG", optimize=True)
        small = out.getvalue()
        return small if len(small) < len(png) else png
    except Exception as e:
        logging.warning(f"[evidence] PNG shrink skipped: {e}")
        return png


# Screenshots per day, spread out: the day is split into EVIDENCE_PER_DAY equal
# slots and only the first no-citas page in each slot is photographed. Every
# check is still appended to index.jsonl (file=null when skipped), so
# attempt counts stay complete.
EVIDENCE_PER_DAY = int(os.environ.get("EVIDENCE_PER_DAY", "10"))
_evidence_slots_taken = set()


def _evidence_slot(now) -> str:
    minutes = now.hour * 60 + now.minute
    return f"{now:%Y-%m-%d}/{minutes * EVIDENCE_PER_DAY // 1440}"


def _capture_no_citas_evidence(driver: webdriver, label: str):
    """Index every "no hay citas" result; screenshot (date/time-stamped) only the
    first one in each of the day's EVIDENCE_PER_DAY slots. Never raises — a
    failed capture must not break the cycle."""
    try:
        now = dt.now().astimezone()
        day = now.strftime("%Y-%m-%d")
        slot = f"{label}:{_evidence_slot(now)}"
        if EVIDENCE_PER_DAY > 0 and slot not in _evidence_slots_taken:
            # After a redeploy the in-memory set is empty: rebuild it from today's files.
            try:
                for fn in os.listdir(os.path.join(EVIDENCE_DIR, day)):
                    m = re.match(r"(\d{8})-(\d{2})(\d{2})\d{2}-(.+)\.png$", fn)
                    if m:
                        t = dt.strptime(m[1] + m[2] + m[3], "%Y%m%d%H%M")
                        _evidence_slots_taken.add(f"{m[4]}:{_evidence_slot(t)}")
            except FileNotFoundError:
                pass
        if EVIDENCE_PER_DAY > 0 and slot in _evidence_slots_taken:
            entry = {"time": now.isoformat(timespec="seconds"), "check": label,
                     "url": driver.current_url, "file": None}
            with open(os.path.join(EVIDENCE_DIR, "index.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
            return
        day_dir = os.path.join(EVIDENCE_DIR, day)
        os.makedirs(day_dir, exist_ok=True)
        name = f"{now.strftime('%Y%m%d-%H%M%S')}-{label}.png"
        url = driver.current_url
        stamp = (
            f"Captured by cita-tie: {now.strftime('%Y-%m-%d %H:%M:%S %Z')} "
            f"(UTC{now.strftime('%z')}) | {label} | {url}"
        )
        try:
            driver.execute_script(_EVIDENCE_STAMP_JS, stamp)
        except Exception as e:
            logging.warning(f"[evidence] stamp overlay failed: {e}")
        try:
            png = driver.get_screenshot_as_png()
        finally:
            try:
                driver.execute_script(_EVIDENCE_UNSTAMP_JS)
            except Exception:
                pass
        png = _shrink_png(png)
        with open(os.path.join(day_dir, name), "wb") as f:
            f.write(png)
        entry = {
            "time": now.isoformat(timespec="seconds"),
            "check": label,
            "url": url,
            "file": f"{day}/{name}",
            "sha256": hashlib.sha256(png).hexdigest(),
        }
        with open(os.path.join(EVIDENCE_DIR, "index.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        _evidence_slots_taken.add(slot)
        logging.info(f"[evidence] no-citas screenshot saved: {entry['file']}")
    except Exception as e:
        logging.error(f"[evidence] no-citas capture failed: {e}")


# PAI: ntfy notification helper — reads config from /secrets/ntfy.json
_ntfy_config = None


def _load_ntfy_config():
    global _ntfy_config
    if _ntfy_config is not None:
        return _ntfy_config
    secrets_dir = os.environ.get("SECRETS_DIR", "/secrets")
    path = os.path.join(secrets_dir, "ntfy.json")
    try:
        with open(path) as f:
            _ntfy_config = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        _ntfy_config = {}
    return _ntfy_config


def _ntfy(title, message, priority="default", tags=""):
    config = _load_ntfy_config()
    url = config.get("url", "")
    topic = config.get("topic", "")
    token = config.get("token", "")
    if not url or not topic:
        logging.warning("ntfy: url/topic not configured in ntfy.json; skipping push")
        return
    # ntfy HTTP headers are encoded latin-1 by requests, so emoji in the Title
    # (e.g. "🎯 CITA") raises UnicodeEncodeError. Strip non-latin-1 from header
    # values (Spanish accents survive; emoji is dropped — use Tags for emoji).
    def _hdr(v):
        return str(v).encode("latin-1", "ignore").decode("latin-1")
    headers = {"Title": _hdr(title), "Priority": str(priority), "Tags": _hdr(tags)}
    # The self-hosted ntfy server requires auth to publish (anonymous = HTTP 403).
    # Send the token from ntfy.json; without it pushes are silently rejected.
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.post(
            f"{url}/{topic}",
            data=message.encode("utf-8"),
            headers=headers,
            timeout=10,
        )
        # Don't swallow non-2xx — a 403 (missing/expired token) used to look like success.
        if resp.status_code >= 300:
            logging.error(f"ntfy push rejected: HTTP {resp.status_code} {resp.text[:200]}")
        else:
            logging.info(f"[NTFY] sent title={title!r} priority={priority}")
            _clave_event("push_sent", title=title, priority=priority)
    except Exception as e:
        logging.error(f"ntfy send failed: {e}")


# PAI: Cl@ve QR handling + "no successful check" watchdog.
# The Cl@ve Móvil IdP lands on agenciatributaria.gob.es (ObtenerClaveMovilQR).
# That QR page comes about once an hour while the login is still good and clears
# with no scan. HOW LONG it lasts is set by the bot, not by Cl@ve
# (clave-events.jsonl 10-09..10-17): with a 240 s hold on every QR it cleared in
# ~6 min (1 QR visit); each short-hold PR (19/20/22/23: 15 s until a window or the
# stale alert) stretched it to that window + ~7 min — 20, 47, then ~127 min with
# 36-61 QR visits — and every stretch ended within one or two 240 s holds of the
# switch. Re-requesting the QR every ~1.5 min keeps the prompt alive. So the hold
# is ALWAYS the full CLAVE_QR_WAIT_S. Do not shorten it.
# The only push is the outcome: no cycle reached acCitar for STALE_ALERT_S.
CLAVE_QR_WAIT_S = int(os.environ.get("CLAVE_QR_WAIT_S", "240"))
# A QR stretch longer than this (with full holds) is logged as a WARNING:
# either the login is really lost or the self-clear behaviour changed.
CLAVE_QR_STRETCH_WARN_S = int(os.environ.get("CLAVE_QR_STRETCH_WARN_S", "1800"))
STALE_ALERT_S = int(os.environ.get("STALE_ALERT_S", "7200"))
NOVNC_URL = os.environ.get("NOVNC_URL", "http://172.16.10.25:7900")

# Quiet hours (container local time, TZ=Europe/Madrid): no stale/recovery pushes
# from ALERT_QUIET_START to ALERT_QUIET_END. Checks keep running; the alert
# fires after quiet hours end if the problem is still there.
ALERT_QUIET_START = int(os.environ.get("ALERT_QUIET_START", "0"))
ALERT_QUIET_END = int(os.environ.get("ALERT_QUIET_END", "11"))
CLAVE_EVENTS_FILE = os.environ.get("CLAVE_EVENTS_FILE", "/app/data/clave-events.jsonl")

# Persisted so a redeploy/restart does not restart the 2 h stale timer.
LAST_GOOD_FILE = os.environ.get("LAST_GOOD_FILE", "/app/data/last-good-check")


def _load_last_good() -> float:
    try:
        with open(LAST_GOOD_FILE, encoding="utf-8") as f:
            return min(float(f.read().strip()), time.time())
    except Exception:
        return time.time()  # no record: container start counts as the baseline


_last_good_check = _load_last_good()
_stale_alert_at = 0.0  # 0 = no outstanding stale alert
_stale_alert_cause = ""  # "clave" / "site" / "paused" for the outstanding alert
_last_qr_left = 0.0  # when the bot last left the QR page (= a scan or silent re-auth)
# One "QR stretch" = first QR page after a good check up to the next good check.
_qr_stretch_start = 0.0  # 0 = no QR since the last good check
_qr_stretch_visits = 0
_qr_stretch_warned = False
# True when the latest attempt stopped at Cl@ve (QR page or stuck gateway);
# reset at the start of every attempt. Picks the stale alert's wording.
_clave_blocked = False


def _in_quiet_hours() -> bool:
    h = dt.now().hour
    if ALERT_QUIET_START <= ALERT_QUIET_END:
        return ALERT_QUIET_START <= h < ALERT_QUIET_END
    return h >= ALERT_QUIET_START or h < ALERT_QUIET_END


def _clave_event(event: str, driver=None, **fields):
    """Append one Cl@ve login event to CLAVE_EVENTS_FILE (persists across redeploys).

    Records cookie NAMES and expiry times for the current domain only — never values.
    """
    rec = {"time": dt.now().astimezone().isoformat(timespec="seconds"), "event": event}
    rec.update(fields)
    if _last_qr_left:
        rec["s_since_qr_left"] = int(time.time() - _last_qr_left)
    if driver is not None:
        try:
            rec["url_host"] = urllib.parse.urlparse(driver.current_url or "").hostname
            rec["cookies"] = [
                {
                    "name": c.get("name"),
                    "domain": c.get("domain"),
                    "expires": (
                        dt.fromtimestamp(c["expiry"]).astimezone().isoformat(timespec="seconds")
                        if c.get("expiry") else "session"
                    ),
                }
                for c in driver.get_cookies()
            ]
        except Exception:
            pass
    logging.info(f"[CLAVE] {event} " + " ".join(f"{k}={v}" for k, v in fields.items()))
    try:
        with open(CLAVE_EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        logging.error(f"[CLAVE] event log write failed: {e}")


def _on_clave_qr_page(driver) -> bool:
    try:
        url = driver.current_url or ""
        title = driver.title or ""
    except Exception:
        return False
    return "ObtenerClaveMovilQR" in url or "/MOVI-" in url or "Cl@ve Móvil" in title


def _wait_idp_button_or_sso(driver, timeout: float):
    """On pasarela.clave.gob.es: return the Cl@ve Móvil button once it shows, or None
    as soon as a warm SSO has carried the browser off the gateway (or on timeout).

    A plain element wait sat out the full timeout (~30 s) on every SSO pass,
    because the chooser never renders then (12:15:24 -> 12:15:56, 2026-10-13).
    """
    def _button_or_left(d):
        if "pasarela.clave.gob.es" not in (d.current_url or ""):
            return "left"
        for idx, (by, value) in enumerate(IDP_MOVIL_BUTTON.strategies):
            found = d.find_elements(by, value)
            if found:
                return idx, by, value, found[0]
        return False

    try:
        result = WebDriverWait(driver, timeout, poll_frequency=0.5).until(_button_or_left)
    except Exception:
        return None
    if isinstance(result, str):
        return None
    idx, by, value, button = result
    if idx > 0:
        _record_fallback(IDP_MOVIL_BUTTON.name, by, value, driver)
    return button


def _mark_good_check():
    """Called when a cycle reaches the real cita result page (Cl@ve worked end to end)."""
    global _last_good_check, _stale_alert_at, _stale_alert_cause, _clave_blocked
    global _qr_stretch_start, _qr_stretch_visits, _qr_stretch_warned
    _last_good_check = time.time()
    _clave_blocked = False
    if _qr_stretch_start:
        _clave_event("qr_stretch_end",
                     minutes=round((_last_good_check - _qr_stretch_start) / 60, 1),
                     qr_visits=_qr_stretch_visits, alert_was_out=bool(_stale_alert_at))
        _qr_stretch_start, _qr_stretch_visits, _qr_stretch_warned = 0.0, 0, False
    try:
        with open(LAST_GOOD_FILE, "w", encoding="utf-8") as f:
            f.write(str(_last_good_check))
    except Exception as e:
        logging.error(f"last-good-check write failed: {e}")
    if _stale_alert_at and not _in_quiet_hours():
        _ntfy("Cita checks working again", "The bot reached the cita page again.",
              priority="default", tags="white_check_mark")
    _stale_alert_at = 0.0
    _stale_alert_cause = ""


def restart_stale_clock():
    """Start the stale timer now (after a scheduled pause) without a good check."""
    global _last_good_check, _stale_alert_at, _stale_alert_cause, _clave_blocked
    global _qr_stretch_start, _qr_stretch_visits, _qr_stretch_warned
    _last_good_check = time.time()
    _stale_alert_at, _stale_alert_cause, _clave_blocked = 0.0, "", False
    _qr_stretch_start, _qr_stretch_visits, _qr_stretch_warned = 0.0, 0, False
    try:
        with open(LAST_GOOD_FILE, "w", encoding="utf-8") as f:
            f.write(str(_last_good_check))
    except Exception as e:
        logging.error(f"last-good-check write failed: {e}")


def check_stale_and_alert():
    """Push once if no cycle has reached the cita result page for STALE_ALERT_S.

    One more push only if the cause later turns into Cl@ve (the one cause Neil
    must act on), e.g. the site was down and then the login lapsed.
    """
    global _stale_alert_at, _stale_alert_cause
    idle = time.time() - _last_good_check
    if idle < STALE_ALERT_S or _in_quiet_hours():
        return
    cause = "paused" if PAUSE.is_set() else ("clave" if _clave_blocked else "site")
    if _stale_alert_at and (cause != "clave" or _stale_alert_cause == "clave"):
        return
    _stale_alert_at = time.time()
    _stale_alert_cause = cause
    since = dt.fromtimestamp(_last_good_check).strftime("%d/%m %H:%M")
    head = f"No check has reached the cita page for {idle / 3600:.1f}h (last good: {since}). "
    if cause == "paused":
        _ntfy("No cita checks working",
              head + "The bot is PAUSED via /control/probe?cmd=pause; resume it with cmd=resume.",
              priority="urgent", tags="rotating_light")
    elif cause == "clave":
        _ntfy("Cl@ve re-scan needed",
              head + f"The last attempt stopped at the Cl@ve Móvil QR. "
              f"Open {NOVNC_URL} and scan it; "
              f"the bot holds the QR on screen {CLAVE_QR_WAIT_S // 60} min each attempt.",
              priority="urgent", tags="lock")
    else:
        _ntfy("No cita checks working",
              head + "Cl@ve is not the blocker (the ICP site is failing). No action needed "
              "unless this lasts; the bot keeps trying.",
              priority="high", tags="rotating_light")


# PAI: SMS code HTTP endpoint for manual code entry
_sms_code_value = None
_sms_code_event = threading.Event()




class DocType(str, Enum):
    DNI = "dni"
    NIE = "nie"
    PASSPORT = "passport"


class OperationType(str, Enum):
    AUTORIZACION_DE_REGRESO = "20"
    BREXIT = "4094"
    CARTA_INVITACION = "4037"
    CERTIFICADOS_NIE = "4096"
    CERTIFICADOS_NIE_NO_COMUN = "4079"
    CERTIFICADOS_RESIDENCIA = "4049"
    CERTIFICADOS_UE = "4038"
    RECOGIDA_DE_TARJETA = "4036"
    SOLICITUD_ASILO = "4078"
    TOMA_HUELLAS = "4010"
    ASIGNACION_NIE = "4031"
    FINGERP_RINT = "4047"


class Office(str, Enum):
    BADALONA = "18"
    BARCELONA = "16"
    BARCELONA_MALLORCA = "14"
    CASTELLDEFELS = "19"
    CERDANYOLA = "20"
    CORNELLA = "21"
    ELPRAT = "23"
    GRANOLLERS = "28"
    HOSPITALET = "17"
    IGUALADA = "26"
    MANRESA = "38"
    MATARO = "27"
    MONTCADA = "31"
    RIPOLLET = "32"
    RUBI = "29"
    SABADELL = "30"
    SANTACOLOMA = "35"
    SANTADRIA = "33"
    SANTBOI = "24"
    SANTCUGAT = "34"
    SANTFELIU = "22"
    TERRASSA = "36"
    VIC = "37"
    VILADECANS = "25"
    VILAFRANCA = "46"
    VILANOVA = "39"
    OUE_SANTA_CRUZ = "1"
    PLAYA_AMERICAS = "2"
    PUERTO_CRUZ = "3"


class Province(str, Enum):
    A_CORUÑA = "15"
    ALBACETE = "2"
    ALICANTE = "3"
    ALMERÍA = "4"
    ARABA = "1"
    ASTURIAS = "33"
    ÁVILA = "5"
    BADAJOZ = "6"
    BARCELONA = "8"
    BIZKAIA = "48"
    BURGOS = "9"
    CÁCERES = "10"
    CÁDIZ = "11"
    CANTABRIA = "39"
    CASTELLÓN = "12"
    CEUTA = "51"
    CIUDAD_REAL = "13"
    CÓRDOBA = "14"
    CUENCA = "16"
    GIPUZKOA = "20"
    GIRONA = "17"
    GRANADA = "18"
    GUADALAJARA = "19"
    HUELVA = "21"
    HUESCA = "22"
    ILLES_BALEARS = "7"
    JAÉN = "23"
    LA_RIOJA = "26"
    LAS_PALMAS = "35"
    LEÓN = "24"
    LLEIDA = "25"
    LUGO = "27"
    MADRID = "28"
    MÁLAGA = "29"
    MELILLA = "52"
    MURCIA = "30"
    NAVARRA = "31"
    ORENSE = "32"
    PALENCIA = "34"
    PONTEVEDRA = "36"
    SALAMANCA = "37"
    S_CRUZ_TENERIFE = "38"
    SEGOVIA = "40"
    SEVILLA = "41"
    SORIA = "42"
    TARRAGONA = "43"
    TERUEL = "44"
    TOLEDO = "45"
    VALENCIA = "46"
    VALLADOLID = "47"
    ZAMORA = "49"
    ZARAGOZA = "50"


@dataclass
class CustomerProfile:
    name: str
    doc_type: DocType
    doc_value: str
    phone: str
    email: str
    province: Province = Province.BARCELONA
    operation_code: OperationType = OperationType.TOMA_HUELLAS
    country: str = "RUSIA"
    year_of_birth: Optional[str] = None
    offices: Optional[list] = field(default_factory=list)
    except_offices: Optional[list] = field(default_factory=list)
    capmonster_api_key: Optional[str] = None  # PAI: CapMonster Cloud API key
    auto_captcha: bool = True
    auto_office: bool = True
    min_date: Optional[str] = None
    max_date: Optional[str] = None
    min_time: Optional[str] = None
    max_time: Optional[str] = None
    save_artifacts: bool = False
    sms_webhook_token: Optional[str] = None
    wait_exact_time: Optional[list] = None
    reason_or_type: str = "solicitud de asilo"
    bot_result: bool = False
    first_load: Optional[bool] = True
    log_settings: Optional[dict] = field(default_factory=lambda: {"stream": sys.stdout})
    capmonster_client: Any = None  # PAI: CapMonster Cloud client instance
    current_solver: Any = None
    sms_code_port: int = 8080  # PAI: port for SMS code HTTP endpoint

    def __post_init__(self):
        if self.operation_code == OperationType.RECOGIDA_DE_TARJETA:
            assert len(self.offices) == 1, "Indicate office for card pickup"


def _stealth_options() -> "webdriver.FirefoxOptions":
    """Shared Firefox options for both the booking flow and fingerprint test.

    Runs HEADFUL under Xvfb (see Dockerfile xvfb-run wrapper) — headless Firefox
    is a detectable signal class for WAF bot-defense. navigator.webdriver hiding
    is handled by a document_start WebExtension (install_addon below), NOT by the
    dom.webdriver.enabled pref (geckodriver overrides it) or a one-shot
    execute_script (wiped on every navigation, loses the race vs inline detection).
    """
    options = webdriver.FirefoxOptions()

    # PAI: PERSISTENT profile on the /app/data volume (a host bind mount) so
    # cookies — including the long-lived Cl@ve gateway SSO — survive container
    # restarts. Avoids re-scanning the QR after every redeploy.
    try:
        os.makedirs("/app/data/ffprofile", exist_ok=True)
    except Exception:
        pass
    options.add_argument("-profile")
    options.add_argument("/app/data/ffprofile")

    # PAI: NO --headless. Process runs under xvfb-run, so Firefox is headful
    # against a virtual display — eliminates the headless-detection category.
    options.add_argument("--width=1920")
    options.add_argument("--height=1080")

    # Language preferences — Spanish (consistent with a Spain-based applicant)
    options.set_preference("intl.accept_languages", "es-ES,es,en")
    options.set_preference("general.useragent.locale", "es-ES")

    # PAI: present a current desktop Firefox UA instead of leaking the Debian
    # firefox-esr build string. Platform kept Linux for internal consistency.
    options.set_preference(
        "general.useragent.override",
        "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
    )

    # Download directory
    options.set_preference("browser.download.dir", "/app/data")
    options.set_preference("browser.download.folderList", 2)

    # Auto-accept POST resubmission dialogs on page refresh
    options.set_preference("dom.confirm_repost.testing.always_accept", True)

    # Disable telemetry/update checks
    options.set_preference("toolkit.telemetry.enabled", False)
    options.set_preference("app.update.enabled", False)
    options.set_preference("browser.shell.checkDefaultBrowser", False)

    # PAI: removed dom.webdriver.enabled (geckodriver overrides it) and
    # useAutomationExtension (Chrome-only no-op). webdriver hiding is via the
    # WebExtension installed in init_wedriver / fingerprint_test.
    options.set_preference("privacy.resistFingerprinting", False)

    return options


def _install_stealth_addon(browser: webdriver) -> None:
    """Load the document_start WebExtension that persistently hides webdriver."""
    ext_path = os.path.join(os.path.dirname(__file__), "stealth_ext")
    try:
        browser.install_addon(ext_path, temporary=True)
    except Exception as e:
        logging.warning(f"stealth extension failed to load: {e}")


SESSION_FILE = "/app/data/session.json"


def _remote_fx_options():
    """FirefoxOptions for a REMOTE (Grid) session — same anti-detection prefs/UA
    as the local build, minus the local -profile path (profile lives in the
    browser container)."""
    o = webdriver.FirefoxOptions()
    o.add_argument("--width=1920")
    o.add_argument("--height=1080")
    o.set_preference("intl.accept_languages", "es-ES,es,en")
    o.set_preference("general.useragent.locale", "es-ES")
    o.set_preference(
        "general.useragent.override",
        "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
    )
    o.set_preference("dom.confirm_repost.testing.always_accept", True)
    o.set_preference("toolkit.telemetry.enabled", False)
    o.set_preference("app.update.enabled", False)
    o.set_preference("browser.shell.checkDefaultBrowser", False)
    o.set_preference("privacy.resistFingerprinting", False)
    return o


def _attached_driver(executor, session_id):
    """Bind to an EXISTING geckodriver session WITHOUT issuing newSession —
    so we never spawn a second browser (which would destroy the in-memory Cl@ve
    session)."""
    from selenium.webdriver.remote.webdriver import WebDriver as _RWD

    class _Attached(_RWD):
        def start_session(self, capabilities):  # noqa: override — do NOT POST /session
            self.session_id = session_id
            self.caps = {}

    return _Attached(command_executor=executor, options=_remote_fx_options())


def _session_alive(executor, session_id):
    try:
        d = _attached_driver(executor, session_id)
        _ = d.current_url  # cheap round-trip to the live session
        return d
    except Exception as e:
        logging.warning(f"Saved session not alive: {str(e).splitlines()[0]}")
        return None


def _read_session_file():
    try:
        with open(SESSION_FILE) as f:
            return json.load(f)
    except Exception:
        return None


def _write_session_file(executor, session_id):
    try:
        with open(SESSION_FILE, "w") as f:
            json.dump({"executor": executor, "session_id": session_id}, f)
    except Exception as e:
        logging.error(f"session file write failed: {e}")


def _install_stealth_addon_remote(driver, ext_dir):
    """Install the webdriver-hide WebExtension over Remote via geckodriver's
    moz/addon/install endpoint (the local install_addon helper isn't on Remote)."""
    import base64
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _dirs, files in os.walk(ext_dir):
            for fn in files:
                p = os.path.join(root, fn)
                z.write(p, os.path.relpath(p, ext_dir))
    b64 = base64.b64encode(buf.getvalue()).decode()
    try:
        driver.command_executor._commands["INSTALL_ADDON"] = (
            "POST", "/session/$sessionId/moz/addon/install")
        driver.execute("INSTALL_ADDON", {"addon": b64, "temporary": True})
        logging.info("Remote stealth addon installed")
    except Exception as e:
        logging.warning(f"remote addon install failed: {str(e).splitlines()[0]}")


def init_wedriver(context: CustomerProfile):
    """Remote WebDriver against the long-lived cita-browser when WEBDRIVER_URL is
    set: reattach the saved session (preserving the Cl@ve login across code
    redeploys) or create a fresh one. Falls back to local headful Firefox otherwise."""
    url = os.environ.get("WEBDRIVER_URL")
    if url:
        saved = _read_session_file()
        if saved and saved.get("executor") == url and saved.get("session_id"):
            d = _session_alive(url, saved["session_id"])
            if d is not None:
                logging.info(f"Reattached live browser session {saved['session_id']}")
                return d
            logging.warning("Saved session dead — creating a fresh remote session")
        d = webdriver.Remote(command_executor=url, options=_remote_fx_options())
        _install_stealth_addon_remote(d, os.path.join(os.path.dirname(__file__), "stealth_ext"))
        _write_session_file(url, d.session_id)
        logging.info(f"Created fresh remote session {d.session_id} — Cl@ve QR re-scan needed")
        try:
            _ntfy("Cl@ve re-scan needed",
                  "Fresh browser session created — scan the QR (noVNC :7900 or the control flow).",
                  priority="high", tags="warning")
        except Exception:
            pass
        return d

    # Local fallback (no WEBDRIVER_URL): headful Xvfb Firefox in this container
    options = _stealth_options()
    browser = webdriver.Firefox(options=options)
    _install_stealth_addon(browser)
    return browser


# Set True by start_with when the once-per-run 4047 sin-Cl@ve probe reaches an
# offer; run.py's active polling loop reads it to hold the browser on the offer
# page long enough for a human to finish the booking via /control.
LAST_4047_OFFER = False

# Set True by the acCitar step when the page is or may be an offer and was not
# booked; start_with stops its cycles and run.py parks the browser on it.
# _parked_driver is kept so a local (non-remote) Firefox can be quit afterwards.
LAST_4010_OFFER = False
_parked_driver = None

# Set/cleared by run.py's /control/probe?cmd=pause|resume. While set, no cycle
# starts and the inter-cycle wait ends early, so a human on the shared browser
# is not navigated away (a walk already in progress still finishes).
PAUSE = threading.Event()


def try_cita(context: CustomerProfile, cycles: int = CYCLES):
    driver = init_wedriver(context)
    return start_with(driver, context, cycles)  # PAI: return result


def start_with(driver: webdriver, context: CustomerProfile, cycles: int = CYCLES):
    if not logging.getLogger().handlers:
        logging.basicConfig(
            format="%(asctime)s - %(message)s", level=logging.INFO, **context.log_settings
        )
    if context.sms_webhook_token:
        delete_message(context.sms_webhook_token)
    # Also reset here: the end-of-run reset is skipped if a run raises.
    reset_fallback_tracking()

    operation_category = "icpplus"
    operation_param = "tramiteGrupo[1]"

    if context.province == Province.BARCELONA:
        operation_category = "icpplustieb"
        operation_param = "tramiteGrupo[0]"
    elif context.province in [
        Province.ALICANTE,
        Province.ILLES_BALEARS,
        Province.LAS_PALMAS,
        Province.S_CRUZ_TENERIFE,
    ]:
        operation_category = "icpco"
    elif context.province == Province.MADRID:
        operation_category = "icpplustiem"
    elif context.province == Province.MÁLAGA:
        operation_category = "icpco"
        operation_param = "tramiteGrupo[0]"
    elif context.province in [Province.MELILLA, Province.SEVILLA]:
        operation_param = "tramiteGrupo[0]"

    fast_forward_url = (
        f"https://icp.administracionelectronica.gob.es/{operation_category}/citar?p={context.province.value}&locale=es"
    )
    fast_forward_url2 = (
        f"https://icp.administracionelectronica.gob.es/{operation_category}/acInfo?{operation_param}={context.operation_code.value}"
    )

    success = False
    result = None
    for i in range(cycles):
        if LAST_4010_OFFER or PAUSE.is_set():
            break
        result = None  # reset per iteration — a TimeoutException must not reuse a stale result
        try:
            _ = driver.title
        except Exception:
            logging.warning("Browser session dead — recreating")
            try:
                driver.quit()
            except Exception:
                pass
            driver = init_wedriver(context)
        try:
            logging.info(f"\033[33m[Attempt {i + 1}/{cycles}]\033[0m")
            _cycle_start = time.time()
            result = cycle_cita(driver, context, fast_forward_url, fast_forward_url2)
            _cycle_dur = time.time() - _cycle_start
            _rl_count = getattr(context, '_rate_limit_count', 0)
            _fl = getattr(context, 'first_load', True)
            _label = 'POSSIBLE_OFFER' if LAST_4010_OFFER else _classify_result(result, driver)
            # Any cycle that did not end cleanly may leave a dropped ICP session
            # behind; the next initial_page starts a fresh one.
            if _label not in ("NO_APPOINTMENTS", "SUCCESS", "POSSIBLE_OFFER"):
                context._icp_session_dirty = True
            # PAI: structured metrics for experiment analysis
            logging.info(
                f"[METRICS] cycle={i+1} "
                f"result={_label} "
                f"duration_s={_cycle_dur:.1f} rate_limit_count={_rl_count} first_load={_fl}"
            )
            # Watchdog per cycle too: an expired login holds ~4 min per cycle, so a
            # long HOT run would otherwise delay the between-runs stale check by hours.
            check_stale_and_alert()
        except KeyboardInterrupt:
            raise
        except TimeoutException:
            logging.error("Timeout exception")
            context._icp_session_dirty = True
        except Exception as e:
            # Log only the error message, not the full Selenium/Chrome stacktrace
            msg = str(e).split("\n")[0] if str(e) else type(e).__name__
            logging.error(f"Error: {msg}")
            context._icp_session_dirty = True
            if LAST_4010_OFFER:
                # An offer/office page is parked for Neil on noVNC: do not
                # start the next cycle from the portada over it.
                logging.warning("Error with an offer parked — stopping cycles; browser stays parked")
                break
            continue

        if result:
            success = True
            logging.info("WIN")
            # PAI: ntfy success notification
            _ntfy(
                "TIE APPOINTMENT BOOKED!",
                "Cita confirmada y grabada. Check screenshots in /app/data/",
                priority="urgent",
                tags="white_check_mark,calendar",
            )
            break

        if LAST_4010_OFFER:
            logging.warning("Possible offer on acCitar — stopping cycles; run.py parks the browser")
            break

        # PAI: gentle inter-cycle pacing. Back-to-back con-Cl@ve walks (~8 gov
        # requests each) trip the F5 "Request Rejected" WAF; ~60-90s spacing kept
        # the host poller clean for hours. Skip after the last cycle.
        if i < cycles - 1 and PAUSE.wait(timeout=random.uniform(55, 90)):
            logging.info("Paused via /control — stopping cycles")
            break

    if not success:
        logging.error("FAIL - all cycles exhausted")
        # PAI: no ntfy here — the scheduler in run.py handles retry notifications

    # PROBE_4047: after the 4010 con-Cl@ve cycles, poll the sin-Cl@ve 4047
    # (DGGM-resolved cards) queue once, reusing this same warm reattached driver
    # in the same single thread — so no lock is needed vs. the 4010 walk. 4047
    # needs no Cl@ve (no QR), so it runs unattended in the active loop. It is
    # detect-only and never books. On an offer it sets LAST_4047_OFFER so run.py
    # parks the browser on the offer page.
    if (not success and not LAST_4010_OFFER and not PAUSE.is_set() and os.environ.get("PROBE_4047", "").lower() == "true"
            and context.province == Province.BARCELONA):
        # Space out from the last con-Cl@ve walk so the extra ~6 requests don't
        # trip the F5 "Request Rejected" WAF — match the proven inter-cycle
        # window (~60-90s kept the host poller clean for hours; see above).
        time.sleep(random.uniform(60, 90))
        try:
            outcome = probe_4047_sinclave(driver, context)
            logging.info(f"[4047 probe] outcome: {outcome}")
            if outcome == "OFFER":
                globals()["LAST_4047_OFFER"] = True
                _ntfy(
                    "cita-tie: 4047 slot?",
                    "4047 sin-Clave acCitar shows a SLOT table. Book now via "
                    "/control (captcha + SMS); this queue needs no QR. Browser "
                    "is parked on the offer.",
                    priority="urgent",
                    tags="rotating_light,passport_control",
                )
        except Exception as e:
            logging.warning(f"[4047 probe] {str(e).split(chr(10))[0]}")

    # PAI: fallback report after cycle loop
    report = get_fallback_report()
    if report:
        logging.warning(f"Session fallback report:\n{report}")
        _ntfy("Fallback selectors used", report, priority="low", tags="mag")
    reset_fallback_tracking()

    # PAI: do NOT quit a reattached REMOTE session — quit() ends the Selenium
    # session and kills the warm Cl@ve browser, forcing a QR re-scan. Only quit a
    # locally-spawned Firefox. In remote/reattach mode (WEBDRIVER_URL set) the
    # long-lived cita-browser session must persist across try_cita() calls.
    # Also keep a local browser parked on a possible offer (run.py holds it).
    if not os.environ.get("WEBDRIVER_URL") and not LAST_4010_OFFER:
        try:
            driver.quit()
        except Exception:
            pass

    return success


# ── Operations that need country select ────────────────────────────
_OPS_NEED_COUNTRY = {
    OperationType.TOMA_HUELLAS,
    OperationType.SOLICITUD_ASILO,
    OperationType.ASIGNACION_NIE,
}

# ── Operations that need year_of_birth ─────────────────────────────
_OPS_NEED_YEAR_OF_BIRTH = {
    OperationType.SOLICITUD_ASILO,
    OperationType.ASIGNACION_NIE,
}


def fill_personal_info(driver: webdriver, context: CustomerProfile):
    """Unified personal info form — replaces 8 duplicated step2 functions."""
    needs_country = context.operation_code in _OPS_NEED_COUNTRY
    needs_year = context.operation_code in _OPS_NEED_YEAR_OF_BIRTH

    # For TOMA_HUELLAS: country select appears first, wait on it
    if context.operation_code == OperationType.TOMA_HUELLAS:
        el = find_element_resilient(driver, COUNTRY_SELECT, timeout=DELAY)
        if not el:
            logging.error("Timed out waiting for form to load")
            _capture_diagnostics(driver, "country-select-missing")
            return None
        select = Select(el)
        select.select_by_visible_text(context.country)
    else:
        # All other ops: wait for the doc number input to appear
        el = find_element_resilient(driver, DOC_NUMBER_INPUT, timeout=DELAY)
        if not el:
            logging.error("Timed out waiting for form to load")
            _capture_diagnostics(driver, "doc-input-missing")
            return None

    # Select document type radio button
    if context.doc_type == DocType.PASSPORT:
        radio = find_element_resilient(driver, DOC_TYPE_PASSPORT)
        if radio:
            radio.send_keys(Keys.SPACE)
    elif context.doc_type == DocType.NIE:
        radio = find_element_resilient(driver, DOC_TYPE_NIE)
        if radio:
            radio.send_keys(Keys.SPACE)
    elif context.doc_type == DocType.DNI:
        # Only carta_invitacion and certificados support DNI in the original
        radio = find_element_resilient(driver, DOC_TYPE_DNI)
        if radio:
            radio.send_keys(Keys.SPACE)

    # Fill in doc number + name (+ year_of_birth if needed)
    element = find_element_resilient(driver, DOC_NUMBER_INPUT)
    if not element:
        logging.error("Could not find document number input")
        _capture_diagnostics(driver, "doc-input-missing-2nd")
        return None

    if needs_year and context.year_of_birth:
        element.send_keys(
            context.doc_value, Keys.TAB, context.name, Keys.TAB, context.year_of_birth
        )
    else:
        element.send_keys(context.doc_value, Keys.TAB, context.name)

    # Country select for ops that need it AFTER doc fields (SOLICITUD_ASILO, ASIGNACION_NIE)
    if needs_country and context.operation_code != OperationType.TOMA_HUELLAS:
        country_el = find_element_resilient(driver, COUNTRY_SELECT)
        if country_el:
            select = Select(country_el)
            select.select_by_visible_text(context.country)

    return True


def wait_exact_time(driver: webdriver, context: CustomerProfile):
    if context.wait_exact_time:
        WebDriverWait(driver, 1200).until(
            lambda _x: [dt.now().minute, dt.now().second] in context.wait_exact_time
        )


def body_text(driver: webdriver):
    try:
        WebDriverWait(driver, DELAY).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        return driver.find_element(By.TAG_NAME, "body").text
    except TimeoutException:
        logging.info("Timed out waiting for body to load")
        return ""


def process_captcha(driver: webdriver, context: CustomerProfile):
    if context.auto_captcha:
        if not context.capmonster_api_key:
            logging.error("CapMonster API key is empty")
            return None
        recaptcha_key = find_element_resilient(driver, RECAPTCHA_SITE_KEY, timeout=2)
        captcha_imgs = find_elements_resilient(driver, CAPTCHA_IMAGE, timeout=2)
        if recaptcha_key:
            captcha_result = solve_recaptcha(driver, context)
        elif captcha_imgs:
            captcha_result = solve_image_captcha(driver, context)
        else:
            captcha_result = True
        if not captcha_result:
            return None
    else:
        # PAI: in headless mode, send ntfy instead of audio alarm
        logging.info("CAPTCHA detected — manual solving required")
        _ntfy(
            "CAPTCHA needs manual solving",
            "auto_captcha is disabled. Enable it with CAPMONSTER_API_KEY.",
            priority="high",
            tags="warning",
        )
        return None  # PAI: can't do input() in Docker
    return True


def _get_capmonster_client(context: CustomerProfile) -> CapMonsterClient:
    """Create a fresh CapMonster Cloud client per call — no caching."""
    return CapMonsterClient(options=ClientOptions(api_key=context.capmonster_api_key))


def solve_recaptcha(driver: webdriver, context: CustomerProfile):
    site_key_el = find_element_resilient(driver, RECAPTCHA_SITE_KEY)
    action_el = find_element_resilient(driver, RECAPTCHA_ACTION)
    if not site_key_el or not action_el:
        logging.error("Could not find reCAPTCHA elements")
        return None
    site_key = site_key_el.get_attribute("value")
    page_action = action_el.get_attribute("value")
    logging.info(f"CapMonster: reCAPTCHA v3 — site_key={site_key}, action={page_action}")

    client = _get_capmonster_client(context)
    context.current_solver = "recaptcha_v3"

    request = RecaptchaV3ProxylessRequest(
        websiteUrl="https://icp.administracionelectronica.gob.es",
        websiteKey=site_key,
        pageAction=page_action,
        minScore=0.9,
    )

    try:
        responses = asyncio.run(client.solve_captcha(request))
        g_response = responses.get("gRecaptchaResponse", "")
        if g_response:
            logging.info(f"CapMonster: solved reCAPTCHA v3 ({len(g_response)} chars)")
            recaptcha_resp = find_element_resilient(driver, RECAPTCHA_RESPONSE, timeout=2)
            if recaptcha_resp:
                driver.execute_script(
                    f"arguments[0].value = '{g_response}'", recaptcha_resp
                )
            else:
                # Fallback to direct ID approach
                driver.execute_script(
                    f"document.getElementById('g-recaptcha-response').value = '{g_response}'"
                )
            return True
        else:
            logging.error(f"CapMonster: empty response — {responses}")
            return None
    except Exception as e:
        logging.error(f"CapMonster reCAPTCHA error: {str(e).split(chr(10))[0]}")
        return None


def solve_image_captcha(driver: webdriver, context: CustomerProfile):
    context.current_solver = "image_to_text"

    try:
        imgs = find_elements_resilient(driver, CAPTCHA_IMAGE)
        if not imgs:
            logging.error("No captcha images found")
            return None
        img = imgs[0]
        src = img.get_attribute("src")
        if src.startswith("data:"):
            img_data = src.split(",", 1)[1].strip()
        else:
            import base64 as b64module
            resp = requests.get(src, timeout=10)
            img_data = b64module.b64encode(resp.content).decode()
        logging.info("CapMonster: solving image CAPTCHA...")

        client = _get_capmonster_client(context)
        request = ImageToTextRequest(body=img_data)

        responses = asyncio.run(client.solve_captcha(request))
        captcha_text = responses.get("text", "")
        if captcha_text:
            logging.info(f"CapMonster: image CAPTCHA text: {captcha_text}")
            element = find_element_resilient(driver, CAPTCHA_TEXT_INPUT)
            if element:
                element.send_keys(captcha_text)
            else:
                logging.error("Could not find captcha text input")
                return None
            return True
        else:
            logging.error(f"CapMonster: empty image response — {responses}")
            return None
    except Exception as e:
        logging.error(f"CapMonster image CAPTCHA error: {str(e).split(chr(10))[0]}")
        return None


def find_best_date_slots(driver: webdriver, context: CustomerProfile):
    try:
        els = find_elements_resilient(driver, SLOT_DATES)
        dates = sorted([*map(lambda x: x.text, els)])
        best_date = find_best_date(dates, context)
        if best_date:
            return dates.index(best_date) + 1
    except Exception as e:
        logging.error(e)
    return None


def find_best_date(dates, context: CustomerProfile):
    if not context.min_date and not context.max_date:
        return dates[0]
    pattern = re.compile(r"\d{2}/\d{2}/\d{4}")
    date_format = "%d/%m/%Y"
    for date in dates:
        try:
            found = pattern.findall(date)[0]
            if found:
                appt_date = dt.strptime(found, date_format)
                if context.min_date:
                    if appt_date < dt.strptime(context.min_date, date_format):
                        continue
                if context.max_date:
                    if appt_date > dt.strptime(context.max_date, date_format):
                        continue
                return date
        except Exception as e:
            logging.error(e)
            continue
    logging.info(f"Nothing found for dates {context.min_date} - {context.max_date}")
    return None


# PAI: office-proximity ranking for the con-Cl@ve offer page. When multiple citas
# share the same (earliest) date+time, prefer the office geographically closest to
# Sant Joan Despí (Baix Llobregat). Lower rank index = closer.
_OFFICE_PROXIMITY = [
    "CORNELLA", "SANT FELIU", "SANT JOAN DESPI", "ESPLUGUES", "SANT JUST",
    "EL PRAT", "HOSPITALET", "SANT BOI", "VILADECANS", "BARCELONA",
    "BADALONA", "SANTA COLOMA", "CASTELLDEFELS", "CERDANYOLA", "MATARO",
    "GRANOLLERS",
]


def office_proximity_rank(office_label: str) -> int:
    """Return a proximity rank for an office label (lower = closer to Sant Joan
    Despí). Case-insensitive substring match against _OFFICE_PROXIMITY; unknown
    offices get a large rank so they sort last."""
    if not office_label:
        return 9999
    up = office_label.upper()
    for idx, kw in enumerate(_OFFICE_PROXIMITY):
        if kw in up:
            return idx
    return 9999


def select_office(driver: webdriver, context: CustomerProfile):
    if not context.auto_office:
        logging.info("auto_office disabled — skipping office selection")
        return None  # PAI: can't do input() in Docker
    else:
        el = find_element_resilient(driver, OFFICE_SELECT)
        if not el:
            logging.error("Could not find office select element")
            _capture_diagnostics(driver, "office-select-missing")
            return None
        select = Select(el)
        if context.save_artifacts:
            offices_path = os.path.join(
                "/app/data", f"offices-{dt.now()}.html".replace(":", "-")
            )
            with io.open(offices_path, "w", encoding="utf-8") as f:
                f.write(el.get_attribute("innerHTML"))
        if context.offices:
            for office in context.offices:
                try:
                    select.select_by_value(office.value)
                    return True
                except Exception as e:
                    logging.error(e)
                    if context.operation_code == OperationType.RECOGIDA_DE_TARJETA:
                        return None
        # No OFFICES configured: pick the listed office closest to Sant Joan
        # Despí (_OFFICE_PROXIMITY), not a random one. Ties keep page order.
        choices = []
        for pos, o in enumerate(select.options):
            val = (o.get_attribute("value") or "").strip()
            if not val or val in ("-1", "0") or val in context.except_offices:
                continue
            choices.append((office_proximity_rank(o.text), pos, val, o.text.strip()))
        if not choices:
            logging.error("Office list has no selectable office")
            _capture_diagnostics(driver, "office-list-empty")
            return None
        rank, _pos, val, label = min(choices)
        select.select_by_value(val)
        logging.info(f"Office chosen: {label} (rank {rank}, {len(choices)} listed)")
        return True


def handle_validation_page(driver: webdriver, context: CustomerProfile):
    """Handle the acValidarEntrada intermediate validation page (ICP+ Step 4/8).

    After personal info submission, the server sometimes returns this page
    with a btnEnviar button that must be clicked to proceed. If the page
    is blank (F5 WAF challenge), wait and retry once.
    """
    page_state = detect_page_state(driver)

    if page_state != PageState.VALIDATION_PAGE:
        return True

    logging.info("[Step 1.5/6] Validation page (acValidarEntrada) detected")

    # Log page source for F5 challenge diagnosis
    try:
        page_source = driver.page_source
        source_len = len(page_source) if page_source else 0
        logging.info(f"[DIAG:validation-page] page_source length: {source_len}")
        if source_len < 1000:
            logging.info(f"[DIAG:validation-page] page_source: {page_source}")
        else:
            logging.info(f"[DIAG:validation-page] page_source (first 1000): {page_source[:1000]}")
    except Exception:
        pass

    # Try to find and click btnEnviar
    btn = find_element_resilient(driver, BTN_ENVIAR, timeout=5)
    if btn:
        logging.info("[Step 1.5/6] Clicking btnEnviar on validation page")
        try:
            driver.execute_script("arguments[0].scrollIntoView(true);", btn)
            time.sleep(0.3)
            btn.click()
        except Exception:
            driver.execute_script("arguments[0].click();", btn)
        time.sleep(1)
        return True

    # Blank page — likely F5 JS challenge. Wait and check again.
    logging.warning("[Step 1.5/6] Blank validation page (no btnEnviar) — possible F5 challenge")
    _capture_diagnostics(driver, "validation-page-blank")

    time.sleep(5)

    # Re-check: did the challenge resolve and expose btnEnviar?
    btn = find_element_resilient(driver, BTN_ENVIAR, timeout=5)
    if btn:
        logging.info("[Step 1.5/6] btnEnviar appeared after wait — clicking")
        try:
            driver.execute_script("arguments[0].scrollIntoView(true);", btn)
            time.sleep(0.3)
            btn.click()
        except Exception:
            driver.execute_script("arguments[0].click();", btn)
        time.sleep(1)
        return True

    # Check if page state changed (F5 may have redirected)
    new_state = detect_page_state(driver)
    if new_state != PageState.VALIDATION_PAGE and new_state != PageState.UNKNOWN:
        logging.info(f"[Step 1.5/6] Page transitioned to {new_state.name} after wait")
        return True

    logging.error("[Step 1.5/6] Validation page stuck — aborting cycle")
    _capture_diagnostics(driver, "validation-page-stuck")
    return None


def office_selection(driver: webdriver, context: CustomerProfile):
    # Only submit if we're not already on a recognized flow page
    # (handle_validation_page may have already advanced us past the submit step)
    pre_state = detect_page_state(driver)
    if pre_state not in (PageState.OFFICE_SELECTION, PageState.NO_APPOINTMENTS,
                         PageState.RATE_LIMITED, PageState.INITIAL_LANDING):
        submit_form_resilient(driver, "enviar('solicitud');", BTN_ENVIAR)
    for i in range(REFRESH_PAGE_CYCLES):
        resp_text = body_text(driver)
        page_state = detect_page_state(driver, resp_text)

        if page_state == PageState.OFFICE_SELECTION:
            logging.info("[Step 2/6] Office selection")
            time.sleep(0.3)
            btn = find_element_resilient(driver, BTN_SIGUIENTE, timeout=DELAY)
            if not btn:
                logging.error("Timed out waiting for offices to load")
                _capture_diagnostics(driver, "offices-siguiente-missing")
                return None
            res = select_office(driver, context)
            if res is None:
                time.sleep(5)
                driver.refresh()
                continue
            btn = find_element_resilient(driver, BTN_SIGUIENTE)
            if btn:
                try:
                    driver.execute_script("arguments[0].scrollIntoView(true);", btn)
                    time.sleep(0.3)
                    btn.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", btn)
            return True
        elif page_state == PageState.NO_APPOINTMENTS:
            logging.info("No appointments available — starting fresh cycle")
            # PAI DIAG: capture the EXACT page (screenshot + full rendered HTML +
            # URL) to settle whether this is a genuine no-citas page (trámite not
            # registered) or a real availability page being misread.
            saved = save_page(driver, "no-appointments")
            logging.info(f"[DIAG:no-appointments] saved={saved}")
            return None
        elif page_state == PageState.RATE_LIMITED:
            logging.warning("Rate limited during office selection — aborting cycle")
            _capture_diagnostics(driver, "rate-limited-office-selection")
            _rate_limit_count = getattr(context, '_rate_limit_count', 0) + 1
            context._rate_limit_count = _rate_limit_count
            wait_min = min(5 * _rate_limit_count, 20)
            wait_sec = int(wait_min * 60 + random.uniform(0, 60))
            logging.warning(f"Rate limited (hit #{_rate_limit_count}) — sleeping {wait_sec}s ({wait_min}+ min)")
            time.sleep(wait_sec)
            context.first_load = True
            return None
        elif page_state == PageState.INITIAL_LANDING:
            logging.warning("Session reset — bounced back to province selection")
            _capture_diagnostics(driver, "session-reset-office")
            return None
        else:
            logging.info("[Step 2/6] Office selection -> unexpected state")
            _capture_diagnostics(driver, "office-unexpected-state")
            return None


def phone_mail(driver: webdriver, context: CustomerProfile):
    element = find_element_resilient(driver, PHONE_INPUT, timeout=DELAY)
    if not element:
        logging.error("Timed out waiting for contact info page to load")
        _capture_diagnostics(driver, "phone-input-missing")
        return None
    logging.info("[Step 3/6] Contact info")
    element.send_keys(context.phone)
    try:
        email_one = find_element_resilient(driver, EMAIL_ONE)
        if email_one:
            email_one.send_keys(context.email)
        email_two = find_element_resilient(driver, EMAIL_TWO)
        if email_two:
            email_two.send_keys(context.email)
    except Exception:
        pass
    add_reason(driver, context)
    submit_form_resilient(driver, "enviar();", BTN_ENVIAR)
    # The contact page already has a <body>, so cita_selection could read it
    # before the slot page loads. Wait until the page is no longer CONTACT_INFO.
    deadline = time.time() + max(ACCITAR_SETTLE_S, 30)
    while time.time() < deadline:
        try:
            # Stop only on a recognised next page: a half-loaded page reads
            # UNKNOWN and must not end the wait.
            if detect_page_state(driver) in (*_OFFER_STATES, PageState.CONFIRMATION,
                                             PageState.SUCCESS, PageState.RATE_LIMITED,
                                             PageState.NO_APPOINTMENTS, PageState.ERROR,
                                             PageState.SESSION_EXPIRED):
                break
        except Exception:
            pass
        time.sleep(1)
    return cita_selection(driver, context)


def confirm_appointment(driver: webdriver, context: CustomerProfile):
    chk = find_element_resilient(driver, CHK_TOTAL)
    if chk:
        chk.send_keys(Keys.SPACE)
    chk_email = find_element_resilient(driver, CHK_EMAIL)
    if chk_email:
        chk_email.send_keys(Keys.SPACE)
    btn = find_element_resilient(driver, BTN_CONFIRMAR)
    if btn:
        try:
            driver.execute_script("arguments[0].scrollIntoView(true);", btn)
            time.sleep(0.3)
            btn.click()
        except Exception:
            driver.execute_script("arguments[0].click();", btn)
    resp_text = body_text(driver)
    ctime = dt.now()

    page_state = detect_page_state(driver, resp_text)

    if page_state == PageState.SUCCESS:
        context.bot_result = True
        code_el = find_element_resilient(driver, JUSTIFICANTE)
        code = code_el.text if code_el else "UNKNOWN"
        logging.info(f"[Step 6/6] Justificante cita: {code}")
        # PAI: save screenshot and notify
        if context.save_artifacts:
            image_name = f"/app/data/CONFIRMED-CITA-{ctime}.png".replace(":", "-")
            driver.save_screenshot(image_name)
        _ntfy(
            "CITA CONFIRMADA!",
            f"Justificante: {code}",
            priority="urgent",
            tags="white_check_mark,tada",
        )
        return True
    elif page_state == PageState.SMS_CODE_WRONG:
        logging.error("Incorrect code entered")
        _ntfy("SMS code incorrect", "The SMS code was wrong. Will retry.", priority="high", tags="x")
    else:
        if context.save_artifacts:
            error_name = f"/app/data/error-{ctime}.png".replace(":", "-")
            driver.save_screenshot(error_name)
        _ntfy("Booking error", f"Unexpected page at confirmation step (state={page_state.name}). Check screenshots.", priority="high", tags="warning")
    return None


def log_backoff(details):
    logging.error(
        f"Unable to load initial page, backing off {details['wait']:0.1f} seconds"
    )


# _select_and_submit_tramite result when envia() never loaded on the portada.
PORTADA_NO_JS = "NO_JS"


def _tramite_group_for(driver: webdriver, op_param, op_val):
    """Name of the trámite <select> on the portada that offers op_val.
    The site moves trámites between its dropdowns: on 2026-12-01 Barcelona's
    4010 and 4047 moved from tramiteGrupo[0] to tramiteGrupo[1], and every
    cycle failed with "Cannot locate option with value: 4010". Look the value
    up in every tramiteGrupo[N] select; fall back to op_param if none has it."""
    try:
        found = driver.find_elements(
            By.XPATH,
            f"//select[starts-with(@name, 'tramiteGrupo')][option[@value='{op_val}']]",
        )
        if found:
            name = found[0].get_attribute("name")
            if name and name != op_param:
                logging.info(f"Trámite {op_val} is in {name}, not {op_param}")
            return name or op_param
    except Exception:
        pass
    return op_param


def _select_and_submit_tramite(driver: webdriver, context: CustomerProfile, op_param, op_val):
    """Replicate the REAL human portada flow: pick the office (sede) + trámite on
    the form and submit via envia() — instead of GET-ing the acInfo deep-link,
    which omits the office and the per-session form token and makes the server
    return 'no hay citas'. The site re-renders the selection page (selectSede)
    once with the trámite reset, so re-select and re-submit (loop).
    Returns True (advanced), False (did not advance) or PORTADA_NO_JS (envia()
    never loaded — the caller backs off)."""
    # Select office (sede) + trámite and submit via envia() — the JS submit the
    # page's own Aceptar button calls. This version advanced cleanly past the
    # selection page; real-click attempts got intercepted by the header overlay.
    for attempt in range(4):
        tramite = driver.find_elements(By.NAME, op_param)
        if not tramite:
            # Still on the portada if any trámite dropdown remains.
            tramite = driver.find_elements(By.XPATH, "//select[starts-with(@name, 'tramiteGrupo')]")
        if tramite:
            op_param = _tramite_group_for(driver, op_param, op_val)
            tramite = driver.find_elements(By.NAME, op_param)
        if not tramite:
            logging.info(f"Trámite+office submitted (attempt {attempt}); advanced")
            return True
        try:
            sede = driver.find_elements(By.NAME, "sede")
            if sede:
                try:
                    Select(sede[0]).select_by_value("99")  # "Cualquier oficina"
                except Exception:
                    pass
            Select(tramite[0]).select_by_value(op_val)
        except Exception as e:
            logging.error(f"sede/trámite selection failed: {e}")
            return False
        time.sleep(random.uniform(0.8, 1.8))
        # envia() lives in icp-*.min.js, which loads after the F5 TSPD scripts.
        # Calling it early raised "envia is not defined"; the old fallback then
        # clicked the portada's own Aceptar button (#btnAceptar, onclick=envia()),
        # which fails the same way (fallback-btn_entrar capture, 2026-10-12).
        # If it never loads, the page scripts are being withheld (seen right
        # before a 429, 2026-10-12 14:05): stop and let the caller back off
        # instead of hitting the portada again.
        try:
            WebDriverWait(driver, 15).until(
                lambda d: d.execute_script("return typeof envia === 'function'")
            )
        except TimeoutException:
            logging.warning("portada: envia() not loaded after 15 s — page scripts withheld, backing off")
            return PORTADA_NO_JS
        try:
            driver.execute_script("envia();")
        except Exception as e:
            logging.warning(f"portada: envia() not available/failed (attempt {attempt + 1}): "
                            f"{str(e).splitlines()[0] if str(e) else type(e).__name__}")
            continue
        time.sleep(random.uniform(2, 4))
        # Dismiss the "Por favor, selecciona un trámite" modal if it appears
        try:
            mbtns = driver.find_elements(By.CSS_SELECTOR, ".jconfirm-buttons button")
            if mbtns:
                mbtns[0].click()
                time.sleep(0.6)
        except Exception:
            pass
        if not driver.find_elements(By.XPATH, "//select[starts-with(@name, 'tramiteGrupo')]"):
            logging.info(f"Trámite+office submitted (attempt {attempt + 1}); advanced")
            return True
    logging.warning("Still on selection page after 4 submit attempts")
    return False


@backoff.on_exception(
    backoff.expo,
    TimeoutException,
    base=2,
    factor=30,
    max_value=600,
    max_tries=(10 if os.environ.get("CITA_TEST") else 5),
    on_backoff=log_backoff,
    logger=None,
)
def initial_page(
    driver: webdriver, context: CustomerProfile, fast_forward_url, fast_forward_url2
):
    # PAI: do NOT wipe cookies. F5 BIG-IP ASM sets trust cookies (TSPD/TS01...)
    # after its JS challenge. Wiping them every cycle makes each attempt look like
    # a cold, untrusted client — which is exactly what triggers the
    # "requested URL was rejected" block on the FIRST attempt.
    # After a failure (a failed cycle, or a failed attempt of this function that the
    # backoff decorator retries: those set first_load) the ICP server has usually
    # dropped the session, and reusing its JSESSIONID lands on "sesión caducada".
    # Start a fresh ICP app session, like a fresh browser: only JSESSIONID goes.
    # After a clean cycle the session is kept, so the warm path skips the Cl@ve gateway.
    if context.first_load or getattr(context, "_icp_session_dirty", False):
        reset_icp_session(driver)
        context._icp_session_dirty = False
    driver.set_page_load_timeout(300 if context.first_load else 50)
    time.sleep(1)
    driver.get(fast_forward_url)
    time.sleep(random.uniform(1.5, 4))  # PAI: randomize wait to look more human

    # PAI: check first page for rate limiting using detect_page_state
    page_state = detect_page_state(driver)
    if page_state == PageState.RATE_LIMITED:
        _rate_limit_count = getattr(context, '_rate_limit_count', 0) + 1
        context._rate_limit_count = _rate_limit_count
        # Exponential: 5min, 10min, 15min, cap 20min
        wait_min = min(5 * _rate_limit_count, 20)
        wait_sec = int(wait_min * 60 + random.uniform(0, 60))
        logging.warning(f"Rate limited (hit #{_rate_limit_count}) — sleeping {wait_sec}s ({wait_min}+ min)")
        time.sleep(wait_sec)
        context.first_load = True
        raise TimeoutException

    # PAI: do NOT clear localStorage/sessionStorage either — F5 ASM challenge
    # state can live there; clearing it forces a fresh (untrusted) challenge.

    time.sleep(random.uniform(1, 3))  # PAI: pause between navigations
    # PAI: instead of GET-ing the acInfo deep-link (which skips the office and the
    # per-session form token → "no hay citas"), select office + trámite on the
    # portada form and submit via envia(), like a human.
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(fast_forward_url2).query)
    op_param = next(iter(qs.keys()), "tramiteGrupo[1]")
    op_val = qs.get(op_param, [context.operation_code.value])[0]
    # Returned, not raised, so the backoff decorator does not reload the portada.
    if _select_and_submit_tramite(driver, context, op_param, op_val) == PORTADA_NO_JS:
        return PORTADA_NO_JS
    time.sleep(random.uniform(1.5, 4))

    # PAI: detect page state after second navigation
    page_state = detect_page_state(driver)

    if page_state == PageState.SESSION_EXPIRED:
        context.first_load = True  # keep _rate_limit_count: a 429 usually caused it
        return PageState.SESSION_EXPIRED

    if page_state == PageState.RATE_LIMITED:
        _rate_limit_count = getattr(context, '_rate_limit_count', 0) + 1
        context._rate_limit_count = _rate_limit_count
        wait_min = min(5 * _rate_limit_count, 20)
        wait_sec = int(wait_min * 60 + random.uniform(0, 60))
        logging.warning(f"Rate limited (hit #{_rate_limit_count}) — sleeping {wait_sec}s ({wait_min}+ min)")
        time.sleep(wait_sec)
        context.first_load = True
        raise TimeoutException

    if page_state == PageState.ERROR:
        logging.error(f"System error detected. Page title: {driver.title}")
        logging.error(f"Current URL: {driver.current_url}")
        if context.save_artifacts:
            driver.save_screenshot(f"/app/data/initial-fail-{dt.now()}.png".replace(":", "-"))
        context.first_load = True
        raise TimeoutException

    # Accept INITIAL_LANDING or known flow states as success
    if page_state in (PageState.INITIAL_LANDING, PageState.INSTRUCTIONS,
                      PageState.PERSONAL_INFO, PageState.OFFICE_SELECTION):
        context.first_load = False
        return

    if page_state == PageState.UNKNOWN:
        logging.warning(f"Unknown page state after navigation. Title: {driver.title}, URL: {driver.current_url}")
        if context.save_artifacts:
            driver.save_screenshot(f"/app/data/unknown-state-{dt.now()}.png".replace(":", "-"))
        context.first_load = True
        raise TimeoutException

    # Fallback: verify body text contains expected content
    resp_text = body_text(driver)
    if "CITA PREVIA" not in resp_text:
        logging.error(f"Expected 'CITA PREVIA' not found. Page title: {driver.title}")
        logging.error(f"Current URL: {driver.current_url}")
        logging.error(f"Body text (first 500 chars): {resp_text[:500]}")
        if context.save_artifacts:
            driver.save_screenshot(f"/app/data/initial-fail-{dt.now()}.png".replace(":", "-"))
        context.first_load = True
        raise TimeoutException
    context.first_load = False
    context._rate_limit_count = 0  # Reset on success


def _real_click(driver: webdriver, el) -> None:
    """Scroll into view + real Selenium .click(); fall back to JS click only on failure.
    Several con-Cl@ve buttons (btnAccesoClave, btnCopiar, IdP-Móvil) are JS-bound
    divs/buttons with NO inline onclick — JS-submit (envia()) does NOT trigger them,
    so a REAL element click is required."""
    try:
        driver.execute_script("arguments[0].scrollIntoView(true);", el)
        time.sleep(0.3)
        el.click()
    except Exception:
        driver.execute_script("arguments[0].click();", el)


def _handle_rate_limit(driver: webdriver, context: CustomerProfile, resp_text: str, where: str,
                       reason: str = "429 Too Many Requests"):
    """Self-heal for the two distinct block pages detect_page_state lumps into
    RATE_LIMITED. Returns None always (caller should return it to retry next cycle).
      - F5 ("Request Rejected" / "support id"): block is cookie-pinned on the icp
        domain. Delete ONLY icp cookies (preserves the Cl@ve SSO on clave.gob.es)
        and retry immediately — do NOT long-sleep.
      - HTTP 429 ("Too Many Requests"): genuine throttle → exponential backoff sleep.
    """
    low = (resp_text or "").lower()
    if ("request rejected" in low) or ("support id" in low) or ("requested url was rejected" in low):
        logging.warning(f"F5 block detected ({where}) — clearing icp-domain cookies, retry next cycle")
        _capture_diagnostics(driver, f"f5-block-{where}", context.save_artifacts)
        clear_icp_cookies(driver)
        return None
    # Otherwise treat as HTTP 429 throttle — exponential backoff (base ~120s, cap ~600s).
    _rate_limit_count = getattr(context, "_rate_limit_count", 0) + 1
    context._rate_limit_count = _rate_limit_count
    wait_sec = int(min(120 * (2 ** (_rate_limit_count - 1)), 600) + random.uniform(0, 60))
    logging.warning(f"{reason} ({where}) — hit #{_rate_limit_count}, sleeping {wait_sec}s")
    _capture_diagnostics(driver, f"rate-limited-{where}", context.save_artifacts)
    time.sleep(wait_sec)
    context.first_load = True
    return None


def cycle_cita(
    driver: webdriver, context: CustomerProfile, fast_forward_url, fast_forward_url2
):
    """con-Cl@ve (authenticated) flow. The sin-Cl@ve path (btnEntrar →
    fill_personal_info → office_selection → phone_mail) is always empty, so we use
    the warm Cl@ve SSO session held by the long-lived cita-browser instead.

    Flow (every selector verified live on the Barcelona TOMA_HUELLAS trámite):
      portada → acInfo → [btnAccesoClave] → (pasarela.clave.gob.es?) → acEntrada
      → [btnCopiar] + set country → [btnEnviar] → acValidarEntrada → [btnEnviar]
      → acCitar → classify (no citas / offer page → cita_selection).
    """
    global _clave_blocked, _last_qr_left, _qr_stretch_start, _qr_stretch_visits, _qr_stretch_warned
    _clave_blocked = False
    # initial_page navigates the portada (sede=99 + the tramiteGrupo[N] that offers 4010, envia())
    # and lands on acInfo (PageState.INSTRUCTIONS — has btnEntrar + btnAccesoClave).
    start = initial_page(driver, context, fast_forward_url, fast_forward_url2)
    if start == PORTADA_NO_JS:
        # Treated like a throttle: F5 page → clear icp cookies; else backoff.
        return _handle_rate_limit(driver, context, body_text(driver), "portada-nojs",
                                  reason="portada scripts withheld")
    if start == PageState.SESSION_EXPIRED:
        logging.warning("ICP session expired at the portada — retry next cycle")
        return None

    # ── Step 3: acInfo — click "Presentación con Cl@ve" (NOT btnEntrar/sin-Cl@ve) ──
    clave_btn = find_element_resilient(driver, BTN_ACCESO_CLAVE, timeout=DELAY)
    if not clave_btn:
        logging.error("Timed out waiting for acInfo (btnAccesoClave) to load")
        _capture_diagnostics(driver, "acceso-clave-not-found", context.save_artifacts)
        return None

    if os.environ.get("CITA_TEST") and context.operation_code == OperationType.TOMA_HUELLAS:
        logging.info("acInfo page loaded (con-Cl@ve button present)")
        return True

    logging.info("[con-Cl@ve 1] acInfo — clicking 'Presentación con Cl@ve'")
    # Real click required: btnAccesoClave is a JS-bound div with no inline onclick.
    _real_click(driver, clave_btn)
    time.sleep(random.uniform(1.5, 3))

    # ── Step 4: Cl@ve gateway (pasarela.clave.gob.es) — may be skipped on warm SSO ──
    try:
        cur_url = driver.current_url or ""
    except Exception:
        cur_url = ""
    post_clave_text = None
    if "pasarela.clave.gob.es" in cur_url:
        logging.info("[con-Cl@ve 2] On Cl@ve gateway — selecting Cl@ve Móvil (IDP_MOVIL)")
        _clave_event("gateway", driver)
        idp_btn = _wait_idp_button_or_sso(driver, DELAY)
        if idp_btn:
            _real_click(driver, idp_btn)

        # A VALID SSO re-auths SILENTLY via the clave.gob.es cookie: gateway → IdP →
        # redirect back to ICP. That SAML round-trip routinely takes >3s. WAIT for the
        # URL to actually LEAVE the gateway before judging — the old fixed 1.5–3s sleep
        # + one-shot check fired false "re-scan needed" pushes when the redirect just
        # hadn't landed yet. Catch ANY exception: current_url can raise (not only
        # TimeoutException) mid-redirect; the bare except keeps this cycle's anti-F5
        # pacing intact instead of bubbling to start_with's `continue` (which skips it).
        try:
            WebDriverWait(driver, 20).until(
                lambda d: "pasarela.clave.gob.es" not in (d.current_url or "")
            )
        except Exception:
            pass
        try:
            cur_url = driver.current_url or ""
        except Exception:
            cur_url = ""

        # Judge whether Cl@ve actually carried us through. Two RETRYABLE stuck signals:
        #   (a) still on pasarela.clave.gob.es after the wait, or
        #   (b) the gateway's SAML error page ("no coincide el RelayState" /
        #       "Error al validar el certificado").
        # A single stuck cycle (slow redirect / one-off hiccup) must NOT page; but a
        # PERSISTENTLY broken/expired gateway MUST — so count CONSECUTIVE stuck cycles
        # across BOTH signals and alert at the threshold. (post_clave_text is reused by
        # the F5/429 check below to avoid a redundant body_text read.)
        post_clave_text = body_text(driver)
        low = (post_clave_text or "").lower()
        on_gateway = "pasarela.clave.gob.es" in cur_url
        saml_error = ("relaystate" in low) or ("error al validar el certificado" in low)
        if on_gateway or saml_error:
            stuck = getattr(context, "_clave_stuck_count", 0) + 1
            context._clave_stuck_count = stuck
            reason = "still on gateway" if on_gateway else "gateway SAML/cert error"
            logging.warning(f"Cl@ve not through ({reason}) — stuck #{stuck}, retry next cycle")
            _capture_diagnostics(driver, "clave-auth-needed", context.save_artifacts)
            _clave_blocked = True
            return None
        # Cl@ve carried through → SSO is alive; clear the stuck counter.
        context._clave_stuck_count = 0
        if not _on_clave_qr_page(driver):
            _clave_event("gateway_passed_no_qr", driver)

    # ── F5 / 429 self-heal check after the Cl@ve hop ──
    # Reuse the body already read after the Cl@ve hop (avoids a redundant body_text +
    # its WebDriverWait); fall back to a fresh read on the warm-SSO path that skipped
    # the gateway block entirely.
    resp_text = post_clave_text if post_clave_text is not None else body_text(driver)
    if detect_page_state(driver, resp_text) == PageState.RATE_LIMITED:
        return _handle_rate_limit(driver, context, resp_text, "post-clave")

    # ── Step 4b: Cl@ve Móvil QR page. Usually the hourly prompt that clears by
    # itself; no push from here (check_stale_and_alert owns alerting). ──
    if _on_clave_qr_page(driver):
        _clave_blocked = True
        # ALWAYS the full hold: a short hold re-requests the QR every ~1.5 min and
        # keeps the prompt alive for hours (see CLAVE_QR_WAIT_S above).
        hold_s = CLAVE_QR_WAIT_S
        now = time.time()
        first_in_stretch = not _qr_stretch_start
        if first_in_stretch:
            _qr_stretch_start = now
        _qr_stretch_visits += 1
        stretch_s = int(now - _qr_stretch_start)
        logging.info(f"[con-Cl@ve 2b] on the Cl@ve QR page; holding {hold_s}s "
                     f"(visit {_qr_stretch_visits}, stretch {stretch_s // 60} min)")
        _clave_event("qr_shown", driver, hold_s=hold_s,
                     stretch_visit=_qr_stretch_visits, stretch_s=stretch_s)
        if first_in_stretch:
            # One screenshot per hourly prompt: evidence of what the page showed.
            _capture_diagnostics(driver, "clave-qr-first", context.save_artifacts)
        if stretch_s > CLAVE_QR_STRETCH_WARN_S and not _qr_stretch_warned:
            _qr_stretch_warned = True
            logging.warning(f"[con-Cl@ve 2b] QR prompt has lasted {stretch_s // 60} min with "
                            f"full holds ({_qr_stretch_visits} visits) — login may be lost")
            _capture_diagnostics(driver, "clave-qr-long", context.save_artifacts)
        _qr_start = time.time()
        deadline = _qr_start + hold_s
        while time.time() < deadline and _on_clave_qr_page(driver):
            time.sleep(min(5, hold_s))
        if _on_clave_qr_page(driver):
            logging.warning("[con-Cl@ve 2b] no scan within the hold window — retry next cycle")
            _clave_event("qr_timeout", waited_s=int(time.time() - _qr_start))
            if _stale_alert_at:
                _capture_diagnostics(driver, "clave-qr-timeout", context.save_artifacts)
            return None
        try:
            _ = driver.current_url  # a dropped WebDriver also reads as "left the QR page"
        except Exception:
            logging.warning("[con-Cl@ve 2b] browser unreachable during the QR hold — retry next cycle")
            return None
        logging.info("[con-Cl@ve 2b] left the QR page — scan accepted, continuing")
        _clave_event("qr_left", waited_s=int(time.time() - _qr_start), quiet=_in_quiet_hours())
        _last_qr_left = time.time()
        time.sleep(random.uniform(2, 4))

    # ── Step 5: acEntrada — copy identity, set country, submit ──
    # acEntrada is PageState.PERSONAL_INFO (title "Rellene los campos...", #txtIdCitado).
    copiar_btn = find_element_resilient(driver, BTN_COPIAR, timeout=DELAY)
    if not copiar_btn:
        logging.error("Timed out waiting for acEntrada (btnCopiar) to load")
        _capture_diagnostics(driver, "copiar-not-found", context.save_artifacts)
        # ICP "Su sesión ha caducado por permanecer demasiado tiempo inactiva" (infogenerica):
        # a stale icp-domain session cookie (e.g. left over from a long QR wait) makes every
        # Cl@ve return land here. Drop ONLY icp cookies (Cl@ve SSO on clave.gob.es survives).
        try:
            on_icp = "administracionelectronica" in (driver.current_url or "")
        except Exception:
            on_icp = False
        if on_icp and "ha caducado" in (body_text(driver) or "").lower():
            logging.warning("ICP session expired page — clearing icp-domain cookies, retry next cycle")
            clear_icp_cookies(driver)
        return None
    # Reached acEntrada → the Cl@ve SSO worked this cycle; clear any stuck counter
    # (covers the warm-SSO path that skips the gateway block entirely).
    context._clave_stuck_count = 0
    # ...and the login is alive, so a later failure before acCitar (WAF /
    # caducada) is not a Cl@ve problem.
    _clave_blocked = False
    logging.info("[con-Cl@ve 3] acEntrada — clicking Copiar (autofill NIE + name)")
    _real_click(driver, copiar_btn)  # real click — autofills from the Cl@ve identity
    time.sleep(random.uniform(2.5, 4.5))  # human pause: review the autofilled form

    # txtPaisNac is a <select> hidden behind a custom span → set via JS + change event.
    # Use the context country code if it maps to a value; default 224 (EEUU).
    country_value = "224"
    try:
        country_el = find_element_resilient(driver, COUNTRY_SELECT, timeout=5)
        if country_el:
            driver.execute_script(
                "arguments[0].value = arguments[1];"
                "arguments[0].dispatchEvent(new Event('change',{bubbles:true}));",
                country_el, country_value,
            )
            logging.info(f"[con-Cl@ve 3] Country set via JS to value={country_value}")
        else:
            logging.warning("acEntrada country select not found — proceeding without it")
    except Exception as e:
        logging.warning(f"Country set failed: {str(e).split(chr(10))[0]}")

    # Human pause before submitting. Filling + submitting acEntrada in <2s is the
    # signature that trips the F5 WAF at the next page (acValidarEntrada) — every
    # cycle that machine-gunned this transition got "Request Rejected".
    time.sleep(random.uniform(2.5, 4.5))
    enviar_btn = find_element_resilient(driver, BTN_ENVIAR, timeout=DELAY)
    if not enviar_btn:
        logging.error("Could not find Enviar button on acEntrada")
        _capture_diagnostics(driver, "acentrada-enviar-missing", context.save_artifacts)
        return None
    logging.info("[con-Cl@ve 3] acEntrada — submitting via envia() JS")
    # Submit via the page's own JS function, NOT a Selenium .click(). A synthetic
    # click carries isTrusted=false, which F5's client-side f5_cspm flags → the
    # "Request Rejected" at acValidarEntrada. The host poller used envia() and never
    # got blocked here. Fall back to a real click only if the JS call fails.
    try:
        driver.execute_script("envia();")
    except Exception:
        _real_click(driver, enviar_btn)
    time.sleep(random.uniform(1, 2.5))

    # ── Step 6: acValidarEntrada — "Solicitar Cita" (btnEnviar → enviar('solicitud')) ──
    # Re-check until acValidarEntrada (or a terminal page) has loaded: a single check
    # 1-2.5 s after envia() read the not-yet-replaced acEntrada as NO_APPOINTMENTS,
    # so Solicitar Cita was never clicked (2026-10-13 12:08, 14:06, 14:13).
    # NO_APPOINTMENTS only ends the wait on the acCitar URL itself; on the
    # acValidarEntrada URL it is that page (NO_APPOINTMENTS outranks it by text).
    deadline = time.time() + ACVALIDAR_SETTLE_S
    while True:
        resp_text = body_text(driver)
        page_state = detect_page_state(driver, resp_text)
        url = driver.current_url or ""
        if page_state == PageState.NO_APPOINTMENTS and "acValidarEntrada" in url:
            page_state = PageState.VALIDATION_PAGE
        if page_state in _ACVALIDAR_SETTLED_STATES or "acCitar" in url or time.time() >= deadline:
            break
        time.sleep(1)
    if page_state == PageState.RATE_LIMITED:
        return _handle_rate_limit(driver, context, resp_text, "acvalidar")
    if page_state == PageState.VALIDATION_PAGE:
        logging.info("[con-Cl@ve 4] acValidarEntrada — clicking Solicitar Cita")
        valid_btn = find_element_resilient(driver, BTN_ENVIAR, timeout=DELAY)
        if not valid_btn:
            logging.error("Could not find Solicitar Cita button on acValidarEntrada")
            _capture_diagnostics(driver, "acvalidar-enviar-missing", context.save_artifacts)
            return None
        try:
            driver.execute_script("enviar('solicitud');")  # JS, not a synthetic click (see above)
        except Exception:
            _real_click(driver, valid_btn)
        time.sleep(random.uniform(1, 2.5))
    else:
        logging.warning(f"Expected acValidarEntrada, got {page_state.name} — continuing to classify acCitar")

    # ── Step 7: acCitar — classify outcome ──
    # Re-check until the page is recognised: a single check 1-2.5 s after the
    # click has judged a still-loading acCitar as UNKNOWN (2026-10-12 00:29).
    # "no hay citas" also appears in the first page's info text, so it only
    # counts on the acCitar URL with no office list or slot table on the page.
    deadline = time.time() + ACCITAR_SETTLE_S
    while True:
        resp_text = body_text(driver)
        page_state = detect_page_state(driver, resp_text)
        if page_state == PageState.NO_APPOINTMENTS and not _is_accitar_no_citas(driver):
            page_state = PageState.UNKNOWN
        # Text is matched before elements, so a visible office list / slot table
        # with "sesión ha caducado" text must still go to the possible-offer path.
        if page_state == PageState.SESSION_EXPIRED and _offer_elements_visible(driver):
            page_state = PageState.UNKNOWN
        if page_state in _ACCITAR_KNOWN_STATES or time.time() >= deadline:
            break
        time.sleep(1)

    if page_state == PageState.RATE_LIMITED:
        return _handle_rate_limit(driver, context, resp_text, "accitar")
    if page_state == PageState.SESSION_EXPIRED:
        logging.warning("[con-Cl@ve 5] ICP session expired (infogenerica) — retry next cycle")
        return None
    if page_state == PageState.NO_APPOINTMENTS:
        logging.info("[con-Cl@ve 5] acCitar — no hay citas disponibles this cycle")
        _capture_no_citas_evidence(driver, "4010-clave")
        _mark_good_check()
        _clave_event("good_check")
        context._rate_limit_count = 0  # clean cycle reached the citas page
        return None
    if page_state == PageState.OFFICE_SELECTION:
        # Citas exist: ICP shows "Opciones de la cita" (office list, idSede)
        # before the contact page (phone + email) and the slot page. Until
        # 2026-12-01 this page fell through to "unexpected" and parked the
        # browser, so phone and email were never filled.
        logging.info("[con-Cl@ve 5] acCitar — OFFICE PAGE: citas offered; selecting office")
        context._rate_limit_count = 0
        _mark_offer_parked(driver)
        result = None
        try:
            if office_selection(driver, context):
                logging.info("[con-Cl@ve 6] office chosen — filling phone + email")
                result = phone_mail(driver, context)
            return result
        finally:
            if result:
                _clear_offer_park()
            else:
                try:
                    url = url_no_query(driver.current_url)
                except Exception:
                    url = ""
                _urgent_offer_push(
                    "Office page seen but automatic booking did not finish.",
                    url, "",
                )

    if page_state in _OFFER_STATES:
        logging.info(f"[con-Cl@ve 5] acCitar — OFFER PAGE ({page_state.name})! Handing off to cita_selection")
        context._rate_limit_count = 0
        # Park unless the booking completes — also if cita_selection raises.
        _mark_offer_parked(driver)
        result = None
        try:
            result = cita_selection(driver, context)
            return result
        finally:
            if result:
                _clear_offer_park()
            else:
                try:
                    url = url_no_query(driver.current_url)
                except Exception:
                    url = ""
                _urgent_offer_push(
                    f"Slot page seen ({page_state.name}) but automatic booking did not finish.",
                    url, "",
                )

    # Anything else is unexpected. The slot parser has never seen a real offer
    # page from the automatic run, so an unrecognised acCitar may be an offer.
    logging.warning(f"[con-Cl@ve 5] acCitar — unexpected state {page_state.name}")
    _handle_unexpected_accitar(driver, page_state)
    return None


def _offer_elements_visible(driver: webdriver) -> bool:
    """True if an office list / slot table is visible. Visible only: a hidden
    form field with the same id must not turn every clean check into a park
    (the acCitar markup is unverified). True on error, so callers fail toward
    treating the page as a possible offer."""
    try:
        return any(e.is_displayed() for i in _OFFER_ELEMENT_IDS
                   for e in driver.find_elements(By.ID, i))
    except Exception as e:
        logging.warning(f"[con-Cl@ve 5] offer-element check failed: {str(e).splitlines()[0] if str(e) else e!r}")
        return True


def _is_accitar_no_citas(driver: webdriver) -> bool:
    """True only on the real acCitar page with no office list / slot table."""
    try:
        if "acCitar" not in (driver.current_url or ""):
            return False
    except Exception:
        return False
    return not _offer_elements_visible(driver)


def _mark_offer_parked(driver: webdriver):
    global LAST_4010_OFFER, _parked_driver
    LAST_4010_OFFER, _parked_driver = True, driver


def _clear_offer_park():
    global LAST_4010_OFFER, _parked_driver
    LAST_4010_OFFER, _parked_driver = False, None


def release_offer_park():
    """Called by run.py when the park ends: clear the flag; quit a local
    Firefox (never the remote cita-browser session, which holds the Cl@ve login)."""
    driver = _parked_driver
    _clear_offer_park()
    if driver is not None and not os.environ.get("WEBDRIVER_URL") and not PAUSE.is_set():
        try:
            driver.quit()
        except Exception:
            pass


def _alert_allowed(kind: str) -> bool:
    """At most one push per kind per ALERT_DEDUPE_S."""
    now = time.time()
    if now - _last_alert.get(kind, 0.0) < ALERT_DEDUPE_S:
        return False
    _last_alert[kind] = now
    return True


def _urgent_offer_push(reason: str, url: str, title: str, screenshot: str = ""):
    if not _alert_allowed("urgent"):
        logging.warning(f"[con-Cl@ve 5] urgent alert suppressed (one sent in the last {ALERT_DEDUPE_S:.0f}s); browser still parked")
        return
    _ntfy(
        "POSSIBLE CITA - check now",
        f"{reason} Browser parked on noVNC :7900 for {ACCITAR_OFFER_HOLD_S / 60:.0f} min. "
        f"To keep it longer, ask the cita-tie agent to pause the bot (/control/probe?cmd=pause).\n"
        f"Title: {title}\nURL: {url}" + (f"\nSaved: {screenshot}" if screenshot else ""),
        priority="urgent",
        tags="rotating_light",
    )


def _handle_unexpected_accitar(driver: webdriver, page_state):
    """Unexpected page after Solicitar Cita. Save it and alert.
    On the acCitar URL (and not an error page) it may be an offer: park the
    browser and send an urgent push. Anywhere else: normal push, no park.
    No page text goes into the push or the log (it shows the NIE and name)."""
    try:
        url, title = driver.current_url or "", driver.title or ""
    except Exception:
        url, title = "", ""
    on_accitar = "acCitar" in url
    possible_offer = on_accitar and page_state not in (PageState.ERROR, PageState.RATE_LIMITED)
    saved = save_page(driver, "accitar-unknown" if on_accitar else "after-solicitar-unknown")
    logging.warning(
        f"[con-Cl@ve 5] unexpected page: state={page_state.name} title={title!r} "
        f"url={url_no_query(url)} saved={saved} possible_offer={possible_offer}"
    )
    if possible_offer:
        _mark_offer_parked(driver)
        _urgent_offer_push(
            f"acCitar page not recognised (state={page_state.name}). It may be an offer.",
            url_no_query(url), title, saved or "",
        )
    elif _alert_allowed("unexpected"):
        _ntfy(
            "cita-tie: unexpected page",
            f"After Solicitar Cita: state={page_state.name}, title={title!r}, "
            f"url={url_no_query(url)}. Not treated as an offer. Saved: {saved}",
            priority="default",
            tags="warning",
        )


def _save_offer_page(driver: webdriver):
    """PAI: we have NEVER captured a populated offer page. Save it (screenshot +
    HTML, aged out by cleanup) so the slot/office parser can be refined against
    real markup. Not logged: the page shows the NIE/name."""
    logging.info(f"[OFFER-DOM] offer page saved: {save_page(driver, 'offer-dom')}")


def cita_selection(driver: webdriver, context: CustomerProfile):
    resp_text = body_text(driver)
    page_state = detect_page_state(driver, resp_text)

    # PAI: save the raw offer page before selecting (offer page is unverified).
    if page_state in _OFFER_STATES:
        _save_offer_page(driver)

    if page_state == PageState.SLOT_SELECTION_5MIN:
        logging.info("[Step 4/6] Cita attempt -> selection hit!")
        # PAI: notify that we found a slot
        _ntfy(
            "SLOT FOUND!",
            "Appointment slot detected! Attempting to book...",
            priority="urgent",
            tags="rotating_light",
        )
        if context.save_artifacts:
            driver.save_screenshot(
                f"/app/data/citas-{dt.now()}.png".replace(":", "-")
            )
        position = find_best_date_slots(driver, context)
        if not position:
            _ntfy(
                "Step 4 — slot seen, no bookable date",
                "Reached the slot page but no date matched filters / slot already taken (likely external).",
                priority="high",
                tags="warning",
            )
            return None
        time.sleep(0.5)
        success = process_captcha(driver, context)
        if not success:
            return None
        try:
            radios = find_elements_resilient(driver, SLOT_RADIOS)
            if radios and position - 1 < len(radios):
                radios[position - 1].send_keys(Keys.SPACE)
            else:
                logging.error(f"Radio button at position {position} not found")
        except Exception as e:
            logging.error(e)
        submit_form_resilient(driver, "envia();")
        time.sleep(0.5)
        try:
            WebDriverWait(driver, 3).until(EC.alert_is_present())
            driver.switch_to.alert.accept()
        except (TimeoutException, Exception):
            pass
    elif page_state == PageState.SLOT_SELECTION_TABLE:
        logging.info("[Step 4/6] Cita attempt -> selection hit!")
        _ntfy(
            "SLOT FOUND!",
            "Appointment slot detected! Attempting to book...",
            priority="urgent",
            tags="rotating_light",
        )
        if context.save_artifacts:
            driver.save_screenshot(
                f"/app/data/citas-{dt.now()}.png".replace(":", "-")
            )
        try:
            date_els = find_elements_resilient(driver, SLOT_TABLE_HEADERS)
            dates = sorted([*map(lambda x: x.text, date_els)])
            # slots: date -> first hueco id (kept for date selection, as before).
            slots: Dict[str, list] = {}
            # candidates: list of dicts for soonest-then-closest ranking. Each entry
            # carries the date/time and any office text we can scrape per slot so the
            # same date+time tiebreak can prefer the office nearest Sant Joan Despí.
            candidates: list = []
            slot_table_el = find_element_resilient(driver, SLOT_TABLE)
            if not slot_table_el:
                logging.error("Could not find slot table")
                return None
            slot_tbody = slot_table_el.find_element(By.CSS_SELECTOR, "tbody")
            for row in slot_tbody.find_elements(By.CSS_SELECTOR, "tr"):
                appt_time = row.find_elements(By.TAG_NAME, "th")[0].text
                if context.min_time:
                    if appt_time < context.min_time:
                        continue
                if context.max_time:
                    if appt_time > context.max_time:
                        break
                for idx, cell in enumerate(row.find_elements(By.TAG_NAME, "td")):
                    try:
                        hueco_els = cell.find_elements(By.CSS_SELECTOR, "[id^=HUECO]")
                        if not hueco_els:
                            continue
                        slot = hueco_els[0].get_attribute("id")
                        slot_date = dates[idx]
                        # Office text is UNVERIFIED on the live offer page. Best-effort:
                        # the hueco element's title/text often carries the office name.
                        office_text = ""
                        try:
                            office_text = (
                                hueco_els[0].get_attribute("title")
                                or hueco_els[0].text
                                or cell.text
                                or ""
                            )
                        except Exception:
                            office_text = ""
                        candidates.append({
                            "date": slot_date,
                            "time": appt_time,
                            "slot": slot,
                            "office": office_text,
                        })
                        # Preserve prior behaviour: first hueco per date for find_best_date.
                        if not slots.get(slot_date):
                            slots[slot_date] = [slot]
                    except Exception:
                        pass
            best_date = find_best_date(sorted(slots), context)
            if not best_date:
                _ntfy(
                    "Step 4 — slot seen, no bookable date",
                    "Reached the slot table but no date matched filters / slot already taken (likely external).",
                    priority="high",
                    tags="warning",
                )
                return None
            # PAI: rank the candidates ON the chosen (soonest) date.
            # PRIMARY = earliest time; TIEBREAK = office closest to Sant Joan Despí.
            day_cands = [c for c in candidates if c["date"] == best_date]
            slot = slots[best_date][0]  # safe default
            if day_cands:
                offices_seen = any(office_proximity_rank(c["office"]) != 9999 for c in day_cands)
                if not offices_seen:
                    logging.info(
                        "[RANK] No parseable office text per slot — office tiebreak SKIPPED, "
                        "falling back to soonest-time on soonest-date."
                    )
                day_cands.sort(key=lambda c: (c["time"], office_proximity_rank(c["office"])))
                chosen = day_cands[0]
                slot = chosen["slot"]
                logging.info(
                    f"[RANK] Chosen slot: date={chosen['date']} time={chosen['time']} "
                    f"office='{chosen['office']}' (rank={office_proximity_rank(chosen['office'])}) "
                    f"id={slot}"
                )
            time.sleep(0.5)
            success = process_captcha(driver, context)
            if not success:
                return None
            submit_form_resilient(
                driver,
                f"confirmarHueco({{id: '{slot}'}}, {slot[5:]});"
            )
            try:
                WebDriverWait(driver, 3).until(EC.alert_is_present())
                driver.switch_to.alert.accept()
            except (TimeoutException, Exception):
                pass
        except Exception as e:
            logging.error(e)
            return None
    else:
        logging.info("[Step 4/6] Cita attempt -> missed selection")
        _capture_diagnostics(driver, "cita-missed-selection")
        # PAI: telemetry — make the (rare) live attempt diagnosable.
        # NO_APPOINTMENTS / RATE_LIMITED = external (slot gone / WAF).
        # UNKNOWN = internal (page changed / stale selectors — check the screenshot).
        _ntfy(
            "Step 4 — no slot booked",
            f"Reached cita page, state={page_state.name}. See diag-cita-missed-selection screenshot.",
            priority="high",
            tags="warning",
        )
        return None

    resp_text = body_text(driver)
    page_state = detect_page_state(driver, resp_text)

    if page_state == PageState.CONFIRMATION:
        logging.info("[Step 5/6] Cita attempt -> confirmation hit!")
        # PAI: CapMonster Cloud doesn't have report_correct, skip
        sms_verification = find_element_resilient(driver, SMS_CODE_INPUT, timeout=3)

        if context.sms_webhook_token:
            # Path A: webhook.site SMS automation
            if sms_verification:
                code = get_code(context)
                if code:
                    logging.info("Received SMS code")
                    sms_verification = find_element_resilient(driver, SMS_CODE_INPUT)
                    if sms_verification:
                        sms_verification.send_keys(code)
            confirm_appointment(driver, context)
            if context.save_artifacts:
                driver.save_screenshot(
                    f"/app/data/FINAL-SCREEN-{dt.now()}.png".replace(":", "-")
                )
            # PAI: return result instead of os._exit
            return context.bot_result or None
        else:
            # Path B: no webhook — use HTTP endpoint for SMS code
            if not sms_verification:
                # No SMS needed — auto-confirm
                confirm_appointment(driver, context)
                return context.bot_result or None
            else:
                # PAI: SMS needed — wait for code via unified health server in run.py
                global _sms_code_value
                sms_port = context.sms_code_port
                # PAI: the in-container port (sms_port) is NOT the host-published port.
                # Use SMS_PUBLIC_URL (set in compose) so the link is reachable from a
                # phone on the LAN, not just localhost on the NUC.
                sms_url = os.environ.get("SMS_PUBLIC_URL", "http://172.16.10.25:8085").rstrip("/")
                _ntfy(
                    "SMS CODE NEEDED!",
                    f"Open {sms_url}/code to enter the SMS code. You have 5 minutes.",
                    priority="urgent",
                    tags="rotating_light,iphone",
                )
                logging.info(f"Waiting for SMS code via health server on port {sms_port}...")
                _sms_code_event.clear()
                _sms_code_value = None
                _sms_code_event.wait(timeout=300)
                code = _sms_code_value
                if code:
                    logging.info("Received SMS code via HTTP")
                    sms_el = find_element_resilient(driver, SMS_CODE_INPUT, timeout=5)
                    if sms_el:
                        sms_el.send_keys(code)
                    confirm_appointment(driver, context)
                    return context.bot_result or None
                else:
                    logging.error("SMS code timeout — no code received in 5 minutes")
                    _ntfy(
                        "SMS code expired",
                        "No SMS code entered within 5 minutes. Appointment lost.",
                        priority="high",
                        tags="x",
                    )
                    return None
    else:
        logging.info("[Step 5/6] Cita attempt -> missed confirmation")
        _capture_diagnostics(driver, "missed-confirmation")
        # PAI: CapMonster Cloud doesn't have report_incorrect, skip
        if context.save_artifacts:
            driver.save_screenshot(
                f"/app/data/failed-confirmation-{dt.now()}.png".replace(":", "-")
            )
        # PAI: telemetry — slot was submitted but confirmation page not reached.
        # Slot taken (external) or page changed (internal). State tells which.
        _ntfy(
            "Step 5 — confirmation not reached",
            f"Submitted slot, landed on state={page_state.name}. See diag-missed-confirmation screenshot.",
            priority="high",
            tags="warning",
        )
        return None


def get_messages(sms_webhook_token):
    try:
        url = f"https://webhook.site/token/{sms_webhook_token}/requests?page=1&sorting=newest"
        return requests.get(url).json()["data"]
    except JSONDecodeError:
        raise Exception("sms_webhook_token is incorrect")


def delete_message(sms_webhook_token, message_id=""):
    url = f"https://webhook.site/token/{sms_webhook_token}/request/{message_id}"
    requests.delete(url)


def get_code(context: CustomerProfile):
    for i in range(60):
        messages = get_messages(context.sms_webhook_token)
        if not messages:
            time.sleep(5)
            continue
        content = messages[0].get("text_content")
        match = re.search("CODIGO (.*), DE", content)
        if match:
            delete_message(context.sms_webhook_token, messages[0].get("uuid"))
            return match.group(1)
    return None


def add_reason(driver: webdriver, context: CustomerProfile):
    try:
        if context.operation_code == OperationType.SOLICITUD_ASILO:
            element = find_element_resilient(driver, OBSERVATIONS_INPUT)
            if element:
                element.send_keys(context.reason_or_type)
    except Exception as e:
        logging.error(e)


def probe_4047_sinclave(driver: webdriver, context: CustomerProfile) -> str:
    """Poll the Barcelona 4047 queue ("POLICÍA-EXPEDICIÓN DE TARJETAS CUYA
    AUTORIZACIÓN RESUELVE LA DIRECCIÓN GENERAL DE GESTIÓN MIGRATORIA") via its
    sin-Cl@ve path.

    4047 exposes no con-Cl@ve button and needs NO Cl@ve login (no QR), so this
    can run unattended. It walks to acCitar — the real availability gate — and
    DETECTS only. It never books: finalizing a 4047 slot still needs a CAPTCHA +
    SMS + a human. On a hit it returns "OFFER" and leaves the browser on the
    offer page for step-by-step /control booking.

    Classification uses the shared detect_page_state(): the mere absence of "no
    hay citas" is NOT a slot — F5/429/error pages also lack that phrase, so those
    are reported as ERROR (retry), never OFFER.

    Returns "EMPTY", "OFFER", or "ERROR".
    """
    base = "https://icp.administracionelectronica.gob.es/icpplustieb"
    try:
        try:
            driver.set_page_load_timeout(30)  # bound the walk so it can't wedge the shared driver
        except Exception:
            pass
        driver.get(f"{base}/citar?p=8&locale=es")
        time.sleep(2)
        # Office + trámite via the proven retry loop (the site re-renders the
        # selection page once with the trámite reset).
        # The portada's own banner says "no hay citas", so a failed submit must
        # not fall through to the EMPTY check below.
        if _select_and_submit_tramite(driver, context, "tramiteGrupo[0]", "4047") is not True:
            logging.warning("[4047 probe] portada submit did not advance")
            return "ERROR"
        time.sleep(1)
        # acInfo — "Entrar" (sin-Cl@ve; 4047 offers no con-Cl@ve button).
        entrar = driver.find_elements(By.ID, "btnEntrar")
        if not entrar:
            state = detect_page_state(driver)
            if state == PageState.NO_APPOINTMENTS:
                _capture_no_citas_evidence(driver, "4047-sinclave")
                return "EMPTY"
            logging.warning(f"[4047 probe] no btnEntrar on acInfo (state={state.name})")
            return "ERROR"
        _real_click(driver, entrar[0])
        time.sleep(2)
        # Availability can be gated here (before identity) when the cupo is 0.
        state = detect_page_state(driver)
        if state == PageState.NO_APPOINTMENTS:
            _capture_no_citas_evidence(driver, "4047-sinclave")
            return "EMPTY"
        if state != PageState.PERSONAL_INFO:
            logging.warning(f"[4047 probe] unexpected state after Entrar: {state.name}")
            return "ERROR"
        # acEntrada identity form: NIE doc type + doc number + name.
        try:
            radio = driver.find_element(By.ID, "rdbTipoDocNie")
            if not radio.is_selected():
                _real_click(driver, radio)
        except Exception:
            pass
        doc = driver.find_element(By.ID, "txtIdCitado")
        doc.clear()
        doc.send_keys(context.doc_value)
        nom = driver.find_element(By.ID, "txtDesCitado")
        nom.clear()
        nom.send_keys(context.name)
        time.sleep(random.uniform(0.8, 1.6))
        # Submit via envia() (NOT a native click): a click at this transition
        # trips the F5 WAF at acValidarEntrada (see cycle_cita's acEntrada step).
        driver.execute_script("envia();")
        time.sleep(2)
        # acValidarEntrada — request the cita (server-side availability check).
        driver.execute_script("enviar('solicitud');")
        time.sleep(2)
        # acCitar — classify with the shared detector.
        state = detect_page_state(driver)
        if state in (PageState.SLOT_SELECTION_TABLE, PageState.SLOT_SELECTION_5MIN):
            logging.warning(f"[4047 probe] OFFER at acCitar ({state.name})")
            return "OFFER"
        if state == PageState.NO_APPOINTMENTS:
            _capture_no_citas_evidence(driver, "4047-sinclave")
            return "EMPTY"
        logging.warning(f"[4047 probe] acCitar non-slot state {state.name} — treating as ERROR")
        return "ERROR"
    except Exception as e:
        logging.warning(f"[4047 probe] walk error: {str(e).splitlines()[0]}")
        return "ERROR"
    finally:
        try:
            driver.set_page_load_timeout(300)  # restore a sane default for /control
        except Exception:
            pass
