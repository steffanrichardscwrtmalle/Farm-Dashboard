"""Download ABS / Genus customer-portal genomic animal results.

Login is Azure AD B2C on ``customer.absglobal.com``. After session cookies are
collected in a headless browser, animal rows come from the Genomic Sampling
Animals Razor handlers (``TableLayout`` / ``TableData``), which return the same
AHDB trait set shown in the portal grid.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import (
    ABS_EVALUATION_ID,
    ABS_GLOBAL_EMAIL,
    ABS_GLOBAL_PASSWORD,
    abs_global_is_configured,
)

ABS_BASE = "https://customer.absglobal.com"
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

# ABS Animals grid field -> ST "Herd GBR Females" workbook column.
# HBN is derived from FullEarTag (last 12 digits), not VisualId (last 6).
ABS_TO_ST_COLUMNS: dict[str, str] = {
    "FullEarTag": "EarTag Number",
    "SireName": "Sire",
    "SireRegNumber": "Sire Reg No ID",
    "MilkKg": "Milk",
    "FatKg": "Fat",
    "ProtKg": "Protein",
    "FatPc": "Fat %",
    "ProtPc": "Protein %",
    "PLI": "PLI",
    "FertilityIndex": "FI",
    "SCC": "SCC",
    "Lifespan": "Life Span",
    "Mastitis": "Mastitis",
    "EOM": "Milking Speed",
    "TypeMerit": "Type Merit",
    "Mammary": "Mammary",
    "LegsFeet": "Legs and Feet",
    "STAT": "Stature",
    "CW": "Chest Width",
    "BD": "Body Depth",
}

# ST HBN style: digit-only key matching the UK/GB eartag body (12 digits).
_HBN_DIGIT_LEN = 12


def hbn_from_full_ear_tag(full_ear_tag: str | None) -> str | None:
    """Derive ST-style HBN as the last 12 digits of an ABS FullEarTag.

    Genus Visual ID is only the last 6 digits; ST matches on the full 12-digit
    body (e.g. ``GB740651436218`` / ``UK740651436218`` → ``740651436218``).
    Country letter prefixes (GB/UK/…) are ignored via digit extraction.
    """
    if full_ear_tag is None:
        return None
    digits = re.sub(r"\D", "", str(full_ear_tag).strip())
    if not digits:
        return None
    if len(digits) > _HBN_DIGIT_LEN:
        return digits[-_HBN_DIGIT_LEN:]
    return digits


class AbsGenomicsError(Exception):
    """ABS customer portal request failed."""


class AbsGenomicsConfigError(AbsGenomicsError):
    """ABS credentials are not configured."""


class AbsGenomicsAuthError(AbsGenomicsError):
    """ABS rejected the login."""


def looks_like_mfa_challenge(text: str) -> bool:
    """Heuristic for an MFA / verification step after password submit."""
    lowered = text.lower()
    return any(hint in lowered for hint in _MFA_HINTS)


def cells_to_record(row: dict[str, Any]) -> dict[str, str | None]:
    """Flatten a TableData row's ``cells`` list into ``{name: v1}``."""
    out: dict[str, str | None] = {}
    for cell in row.get("cells") or []:
        name = cell.get("name")
        if not name:
            continue
        value = cell.get("v1")
        if value is None:
            out[str(name)] = None
        else:
            text = str(value).strip()
            out[str(name)] = text or None
    return out


def abs_record_to_st_row(record: dict[str, str | None]) -> dict[str, Any]:
    """Map one ABS animal record onto ST workbook column names."""
    row: dict[str, Any] = {}
    for abs_key, st_key in ABS_TO_ST_COLUMNS.items():
        row[st_key] = record.get(abs_key)
    row["HBN"] = hbn_from_full_ear_tag(record.get("FullEarTag"))
    # Prefer official reg number; fall back to NAAB/SireId when blank.
    if not row.get("Sire Reg No ID"):
        row["Sire Reg No ID"] = record.get("SireId")
    return row


def fetch_abs_animal_records(
    *,
    evaluation_id: str | None = None,
    page_size: int = 100,
) -> list[dict[str, str | None]]:
    """Return flattened ABS animal rows for the signed-in evaluation."""
    if not abs_global_is_configured():
        raise AbsGenomicsConfigError(
            "ABS Global is not configured. Set ABS_GLOBAL_EMAIL and ABS_GLOBAL_PASSWORD."
        )
    cookies, antiforgery = _login_session()
    eval_id = (evaluation_id or ABS_EVALUATION_ID or "").strip()
    if not eval_id:
        eval_id = _discover_evaluation_id(cookies)
    return _fetch_table_data(cookies, antiforgery, eval_id, page_size=page_size)


def fetch_abs_st_rows(*, evaluation_id: str | None = None) -> list[dict[str, Any]]:
    """ABS animals mapped to ST ``Herd GBR Females`` column names."""
    return [abs_record_to_st_row(record) for record in fetch_abs_animal_records(evaluation_id=evaluation_id)]


def _login_session() -> tuple[dict[str, str], str]:
    """Sign in through Azure B2C and return cookies plus antiforgery token."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise AbsGenomicsError(
            "Playwright is not installed. The ABS fetch cron image installs it."
        ) from exc

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = None
        try:
            context = browser.new_context(
                user_agent=_USER_AGENT,
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            page.goto(f"{ABS_BASE}/", wait_until="domcontentloaded", timeout=90_000)
            page.locator("#email").wait_for(timeout=60_000)
            page.locator("#email").fill(ABS_GLOBAL_EMAIL)
            page.locator("#password").fill(ABS_GLOBAL_PASSWORD)
            page.locator("button#next").click()
            try:
                page.wait_for_url(re.compile(r"https://customer\.absglobal\.com/"), timeout=120_000)
            except PlaywrightTimeoutError as exc:
                raise AbsGenomicsAuthError(_login_failure_message(page)) from exc

            # Antiforgery token lives on Genomic Sampling pages.
            page.goto(
                f"{ABS_BASE}/GenomicSampling/Index",
                wait_until="domcontentloaded",
                timeout=90_000,
            )
            page.wait_for_timeout(1500)
            html = page.content()
            token_match = re.search(
                r'name="__RequestVerificationToken"[^>]*value="([^"]+)"',
                html,
            )
            if not token_match:
                raise AbsGenomicsAuthError(
                    "ABS login succeeded but no antiforgery token was found."
                )
            cookies = {
                cookie["name"]: cookie["value"]
                for cookie in context.cookies()
                if cookie.get("name") and cookie.get("value")
            }
            if ".AspNetCore.Cookies" not in cookies:
                raise AbsGenomicsAuthError(
                    "ABS login did not return an application session cookie."
                )
            return cookies, token_match.group(1)
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:  # noqa: BLE001 - teardown best-effort
                    pass
            browser.close()


def _login_failure_message(page: Any) -> str:
    """Build an actionable auth error without including credentials."""
    url = str(getattr(page, "url", "") or "")
    path = urlparse(url).path or "/"

    alert_text = ""
    try:
        for selector in (".error", "#claimVerificationServerError", ".alert", "[role=alert]"):
            alert = page.locator(selector)
            if alert.count():
                alert_text = (alert.first.inner_text() or "").strip()
                if alert_text:
                    break
    except Exception:  # noqa: BLE001 - best-effort diagnostics
        alert_text = ""
    if alert_text:
        return f"ABS login failed: {alert_text}"

    body_text = ""
    try:
        body_text = (page.locator("body").inner_text(timeout=2_000) or "").strip()
    except Exception:  # noqa: BLE001 - best-effort diagnostics
        body_text = ""
    if looks_like_mfa_challenge(f"{url}\n{body_text}"):
        return (
            "ABS login appears to require multi-factor authentication; "
            "headless cron login cannot complete MFA."
        )

    return f"ABS did not accept the email and password (stayed on {path})."


def _discover_evaluation_id(cookies: dict[str, str]) -> str:
    """Read the first evaluationId link from Genomic Sampling Index."""
    with httpx.Client(
        timeout=60.0,
        headers={"User-Agent": _USER_AGENT},
        cookies=cookies,
        follow_redirects=True,
    ) as client:
        response = client.get(f"{ABS_BASE}/GenomicSampling/Index")
    if response.status_code >= 400:
        raise AbsGenomicsError(
            f"ABS evaluation discovery failed ({response.status_code})."
        )
    ids = sorted(set(re.findall(r"evaluationId=([0-9a-fA-F-]{36})", response.text)))
    if not ids:
        raise AbsGenomicsError("ABS Index page did not list an evaluationId.")
    return ids[0]


def _fetch_table_data(
    cookies: dict[str, str],
    antiforgery: str,
    evaluation_id: str,
    *,
    page_size: int = 100,
) -> list[dict[str, str | None]]:
    """Page through Animals ``handler=TableData`` until all rows are collected."""
    animals_url = f"{ABS_BASE}/GenomicSampling/Animals?evaluationId={evaluation_id}"
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": ABS_BASE,
        "Referer": animals_url,
        "X-Requested-With": "XMLHttpRequest",
    }
    rows: list[dict[str, str | None]] = []
    start = 0
    total: int | None = None

    with httpx.Client(timeout=180.0, headers=headers, cookies=cookies, follow_redirects=True) as client:
        while True:
            form = {
                "draw": "1",
                "start": str(start),
                "length": str(page_size),
                "search[value]": "",
                "search[regex]": "false",
                "DateOfBirthFrom": "",
                "DateOfBirthTo": "",
                "FailedOnly": "false",
                "Origin": animals_url,
                "__RequestVerificationToken": antiforgery,
                "order[0][column]": "0",
                "order[0][dir]": "desc",
            }
            response = client.post(
                f"{ABS_BASE}/GenomicSampling/Animals?handler=TableData&evaluationId={evaluation_id}",
                data=form,
            )
            if response.status_code in (401, 403):
                raise AbsGenomicsAuthError("ABS rejected the session after login.")
            if response.status_code >= 400:
                raise AbsGenomicsError(
                    f"ABS animal TableData failed ({response.status_code})."
                )
            payload = response.json()
            chunk = payload.get("data") or []
            if total is None:
                total = int(payload.get("recordsFiltered") or payload.get("recordsTotal") or 0)
            rows.extend(cells_to_record(item) for item in chunk)
            start += page_size
            if not chunk or (total is not None and start >= total):
                break

    return rows
