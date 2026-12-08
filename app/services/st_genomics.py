"""Download the ST Strategy GBR female genomic workbook.

Login is a Blazor form, so the session cookie is collected in a headless
browser. The workbook itself comes from ``POST /DairyGBR/ExportFemalesAll``,
which returns the same ``Herd GBR Females`` sheet the OneDrive importer reads.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from app.config import ST_STRATEGY_EMAIL, ST_STRATEGY_PASSWORD, st_strategy_is_configured
from app.services.genomic_import import GENOMIC_FOLDER
from app.services.graph_onedrive import upload_herd_file

ST_BASE = "https://strategy.stgen.com"
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_EXPORT_BODY_PATH = Path(__file__).with_name("st_gbr_females_export.json")
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MFA_HINTS = (
    "two-factor",
    "two factor",
    "multi-factor",
    "mfa",
    "one-time",
    "verification code",
    "authenticator",
)


class StGenomicsError(Exception):
    """ST Strategy request failed."""


class StGenomicsConfigError(StGenomicsError):
    """ST Strategy credentials are not configured."""


class StGenomicsAuthError(StGenomicsError):
    """ST Strategy rejected the login."""


def export_body() -> dict[str, Any]:
    """Column selection captured from the Animal Data GBR 'export all' action."""
    return json.loads(_EXPORT_BODY_PATH.read_text(encoding="utf-8"))


def safe_workbook_name(name: str) -> str:
    """Keep the ST file name and drop any path or OneDrive-illegal characters."""
    cleaned = re.sub(r'[<>:"/\\|?*]', "-", Path(name).name).strip().strip(".")
    if not cleaned.lower().endswith(".xlsx"):
        raise StGenomicsError(f"ST export file name is not an Excel workbook: {name!r}")
    return cleaned


def login_error_from_url(url: str) -> str | None:
    """Return the ST login ErrorMessage query value when present."""
    values = parse_qs(urlparse(url).query).get("ErrorMessage") or []
    if not values:
        return None
    message = unquote(str(values[0])).strip()
    return message or None


def looks_like_mfa_challenge(text: str) -> bool:
    """Heuristic for an MFA / verification step after password submit."""
    lowered = text.lower()
    return any(hint in lowered for hint in _MFA_HINTS)


def workbook_from_export_payload(payload: dict[str, Any]) -> tuple[str, bytes]:
    """Decode the JSON envelope around the base64 xlsx."""
    if not payload.get("success"):
        raise StGenomicsError("ST female export did not succeed.")
    result = payload.get("resultData") or {}
    encoded = result.get("content") or ""
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise StGenomicsError("ST female export did not include a workbook.") from exc
    if not content.startswith(b"PK"):
        raise StGenomicsError("ST female export was not an Excel workbook.")
    return safe_workbook_name(str(result.get("fileName") or "")), content


def store_gbr_females_workbook() -> dict[str, Any]:
    """Log in, download the GBR female workbook, and save it under Genomic Results."""
    file_name, content = download_gbr_females_workbook()
    relative_path = f"{GENOMIC_FOLDER}/{file_name}"
    upload_herd_file(relative_path, content, content_type=XLSX_CONTENT_TYPE)
    return {
        "relative_path": relative_path,
        "file_name": file_name,
        "bytes": len(content),
    }


def download_gbr_females_workbook() -> tuple[str, bytes]:
    """Return ``(file_name, xlsx_bytes)`` for the signed-in herd."""
    if not st_strategy_is_configured():
        raise StGenomicsConfigError(
            "ST Strategy is not configured. Set ST_STRATEGY_EMAIL and ST_STRATEGY_PASSWORD."
        )
    cookies = _login_cookies()
    with httpx.Client(timeout=180.0, follow_redirects=False) as client:
        response = client.post(
            f"{ST_BASE}/DairyGBR/ExportFemalesAll",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Origin": ST_BASE,
                "Referer": f"{ST_BASE}/animal-data-gbr",
                "User-Agent": _USER_AGENT,
                "Cookie": cookies,
            },
            json=export_body(),
        )
    if response.status_code in (401, 403):
        raise StGenomicsAuthError("ST Strategy rejected the session after login.")
    if response.status_code >= 400:
        raise StGenomicsError(f"ST female export failed ({response.status_code}).")
    return workbook_from_export_payload(response.json())


def _login_cookies() -> str:
    """Sign in through the browser form and return a Cookie header value."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise StGenomicsError(
            "Playwright is not installed. The ST fetch cron image installs it."
        ) from exc

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            # Tall enough that the cookie banner does not cover LOGIN.
            context = browser.new_context(
                user_agent=_USER_AGENT,
                viewport={"width": 1280, "height": 900},
            )
            page = context.new_page()
            page.goto(f"{ST_BASE}/", wait_until="domcontentloaded", timeout=60_000)
            page.locator("#Email").wait_for(timeout=60_000)
            accept = page.locator("button.cookie-consent-btn-primary")
            if accept.count() and accept.first.is_visible():
                accept.first.click()
            page.locator("#Email").fill(ST_STRATEGY_EMAIL)
            page.locator("#Password").fill(ST_STRATEGY_PASSWORD)
            page.locator("button.login-submit").click()
            try:
                page.wait_for_url("**/herd-list**", timeout=60_000)
            except PlaywrightTimeoutError as exc:
                raise StGenomicsAuthError(_login_failure_message(page)) from exc
            pairs = [
                f"{cookie['name']}={cookie['value']}"
                for cookie in context.cookies()
                if cookie.get("name") and cookie.get("value")
            ]
        finally:
            browser.close()

    if not any(pair.startswith("StrategyPortal=") for pair in pairs):
        raise StGenomicsAuthError("ST Strategy login did not return a session cookie.")
    return "; ".join(pairs)


def _login_failure_message(page: Any) -> str:
    """Build an actionable auth error without including credentials."""
    url = str(getattr(page, "url", "") or "")
    path = urlparse(url).path or "/"
    from_url = login_error_from_url(url)
    if from_url:
        return f"ST Strategy login failed: {from_url}"

    alert_text = ""
    try:
        alert = page.locator(".rz-alert-message")
        if alert.count():
            alert_text = (alert.first.inner_text() or "").strip()
    except Exception:  # noqa: BLE001 - best-effort page scrape for diagnostics
        alert_text = ""
    if alert_text:
        return f"ST Strategy login failed: {alert_text}"

    body_text = ""
    try:
        body_text = (page.locator("body").inner_text(timeout=2_000) or "").strip()
    except Exception:  # noqa: BLE001 - best-effort page scrape for diagnostics
        body_text = ""
    if looks_like_mfa_challenge(f"{url}\n{body_text}"):
        return (
            "ST Strategy login appears to require multi-factor authentication; "
            "headless cron login cannot complete MFA."
        )

    return (
        "ST Strategy did not accept the email and password "
        f"(stayed on {path})."
    )
