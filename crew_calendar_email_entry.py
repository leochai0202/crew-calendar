"""Thin production entry: existing session recovery, email first, original phone fallback."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import crew_calendar_main as calendar
from crew_auth_session import AuthObservation, AuthSignals, AuthStatus
from password_email_auth import attempt_password_email_login


_ORIGINAL_DYNAMIC_PHONE_LOGIN = calendar.attempt_cloud_dynamic_password_login


def email_first_then_original_phone(
    page: Any, *, auth_control_path: Path | None = None, now: datetime | None = None,
) -> AuthObservation:
    def guard() -> AuthStatus | None:
        if auth_control_path is not None and auth_control_path.exists():
            state = calendar._read_auth_control_state(auth_control_path)
            if calendar._parse_utc_timestamp(state.get("last_otp_request_at")) is None:
                print("OTP_CONTROL_INVALID")
                return AuthStatus.PAGE_CHANGED_OR_UNKNOWN
        if calendar._otp_cooldown_active(auth_control_path, now=now):
            print("OTP_COOLDOWN_ACTIVE")
            return AuthStatus.AUTH_DEFERRED_OTP_COOLDOWN
        return None

    blocked = guard()
    if blocked:
        print("EMAIL_OTP_REQUESTS=0\nEMAIL_IMAP_READS=0\nOTP_REQUESTS=0\nIMAP_READS=0")
        return AuthObservation(blocked, AuthSignals())

    reserved_at = None

    def reserve_email() -> None:
        nonlocal reserved_at, blocked
        blocked = guard()
        if blocked:
            raise RuntimeError("OTP_BLOCKED")
        # Persist before click: even an interrupted click may have sent a code.
        blocked = AuthStatus.PAGE_CHANGED_OR_UNKNOWN
        timestamp = now or calendar._utc_now()
        calendar._write_auth_control_state(
            auth_control_path, requested_at=timestamp, result="REQUESTED",
        )
        reserved_at = timestamp
        blocked = None

    observation = attempt_password_email_login(page, before_request=reserve_email)
    if blocked:
        return AuthObservation(blocked, AuthSignals())
    if reserved_at is not None:
        ok = observation.status == AuthStatus.AUTHENTICATED
        try:
            calendar._write_auth_control_state(
                auth_control_path, requested_at=reserved_at,
                result="AUTHENTICATED" if ok else "FAILED",
                failure_reason="" if ok else observation.status.value,
            )
        except OSError:
            print("OTP_CONTROL_UPDATE_FAILED")
    if observation.status == AuthStatus.AUTHENTICATED:
        # Email returns through run()'s unchanged profile/backup persistence.
        print("OTP_REQUESTS=0")
        print("IMAP_READS=0")
        return observation
    if reserved_at is not None or observation.status == AuthStatus.ADDITIONAL_VERIFICATION_REQUIRED:
        print("OTP_REQUESTS=0\nIMAP_READS=0")
        return observation
    print("EMAIL_LOGIN_FALLBACK=EXISTING_DYNAMIC_PASSWORD_PHONE")
    try:
        # Discard the password tab's state. Never select its phone radio.
        page.goto(calendar.LOGIN_URL, wait_until="domcontentloaded", timeout=30_000)
    except Exception:
        print("EMAIL_LOGIN_FALLBACK_NAVIGATION=NETWORK_OR_SITE_ERROR")
        return AuthObservation(AuthStatus.NETWORK_OR_SITE_ERROR, AuthSignals())
    return _ORIGINAL_DYNAMIC_PHONE_LOGIN(
        page, auth_control_path=auth_control_path, now=now,
    )


def run() -> int:
    original = calendar.attempt_cloud_dynamic_password_login
    calendar.attempt_cloud_dynamic_password_login = email_first_then_original_phone
    try:
        return calendar.run()
    finally:
        calendar.attempt_cloud_dynamic_password_login = original


if __name__ == "__main__":
    raise SystemExit(run())
