"""One disposable browser, no account input, mailbox, code request or submission."""
import os
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

import password_email_auth as login
from crew_auth_session import is_login_required_status, navigate_and_probe


def on_cas(page):
    origin = urlsplit(page.url)
    return origin.scheme == "https" and origin.netloc == "cas.9cair.com"


def inspect_entry(page):
    if not on_cas(page):
        return "UNEXPECTED_ORIGIN"
    observation = login.prepare_login_page_for_auth_method(page)
    if not is_login_required_status(observation.status):
        return observation.status.value
    if not on_cas(page):
        return "UNEXPECTED_ORIGIN"
    restriction = login._visible_restriction(page)
    if restriction:
        return restriction
    login._unique_visible(page.locator(login.PASSWORD_LOGIN_TAB_SELECTOR)).click(timeout=5000)
    form = page.locator(login.PASSWORD_FORM_SELECTOR)
    form.wait_for(state="visible", timeout=10000)
    form = login._unique_visible(form)
    if not on_cas(page):
        return "UNEXPECTED_ORIGIN"
    for selector in (login.PASSWORD_USERNAME_SELECTOR, login.PASSWORD_INPUT_SELECTOR,
                     login.EMAIL_CODE_SELECTOR, login.EMAIL_REQUEST_SELECTOR,
                     login.EMAIL_SUBMIT_SELECTOR):
        login._unique_visible(form.locator(selector))
    login._select_email_verification(form)
    return login._visible_restriction(page) or "EMAIL_FORM_VISIBLE"


def check():
    if any(os.getenv(key) for key in (
        "CREW_USERNAME", "CREW_PASSWORD", "CREW_PHONE", "CREW_STORAGE_STATE_B64",
        "IMAP_EMAIL", "IMAP_AUTH_CODE", "CREW_PERSISTENT_PROFILE_DIR",
    )):
        return "UNEXPECTED_CONFIGURATION"
    with sync_playwright() as engine:
        browser = engine.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            status = navigate_and_probe(page).status
            print("ENTRY_PAGE=" + status.value)
            if not is_login_required_status(status):
                return status.value
            return inspect_entry(page)
        finally:
            browser.close()


if __name__ == "__main__":
    try:
        result = check()
    except Exception as exc:
        result = type(exc).__name__
    print("ENTRY_CHECK=" + result)
    raise SystemExit(0 if result == "EMAIL_FORM_VISIBLE" else 1)
