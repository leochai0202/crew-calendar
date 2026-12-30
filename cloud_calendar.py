"""Isolated Linux candidate. Default: verify published inputs, no login or writes."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import generate_flighty_subscription_ics as subscription
import sync_flighty_google_calendar as flighty

ROOT = Path(__file__).resolve().parent
FLIGHTY = "flighty.ics"
CATEGORIES = ("flight.ics", "ferry.ics", "other.ics", "positioning.ics", "training.ics")
FEEDS = ("crew_schedule.ics", *CATEGORIES, FLIGHTY)
LOGIN_KEYS = ("CREW_USERNAME", "CREW_PASSWORD", "IMAP_EMAIL", "IMAP_AUTH_CODE")
CONFIG = ("airport_aliases.json", "config/airport_iata.json", "crew_calendar_main.py")


class StageError(RuntimeError):
    def __init__(self, stage, code=1):
        self.code = code
        super().__init__(stage)


def child_env(source, *, login):
    env = {key: source[key] for key in ("PATH", "HOME", "LANG", "SYSTEMROOT",
                                         "PLAYWRIGHT_BROWSERS_PATH") if key in source}
    env.update(TZ="Asia/Shanghai", HEADLESS="1", PYTHONUTF8="1")
    if login:
        if any(not source.get(k, "").strip() for k in LOGIN_KEYS):
            raise ValueError("Missing login settings")
        env.update({key: source[key] for key in LOGIN_KEYS})
        env["CREW_EMAIL_ONLY"] = "1"
    return env


def report_auth(output: str) -> None:
    """Forward only known categorical evidence, never arbitrary scraper lines."""
    from crew_auth_session import AuthStatus

    allowed = {
        "AUTH_STATUS": {s.value for s in AuthStatus},
        "EMAIL_RESTRICTION_EVIDENCE": {"VISIBLE_DIALOG", "EXPLICIT_MESSAGE"},
        "EMAIL_OTP_REQUESTS": {"0", "1"},
        "EMAIL_IMAP_READS": {"0", "1"},
        "EMAIL_OTP_REQUEST_ACCEPTED": {"true", "false"},
        "EMAIL_LOGIN_FAILURE_REASON": {
            "ADDITIONAL_VERIFICATION_REQUIRED", "EMAIL_SERVER_RATE_LIMIT",
            "EMAIL_SERVER_REJECTED", "EMAIL_SEND_FAILED", "EMAIL_COUNTDOWN_NOT_CONFIRMED",
            "EMAIL_LOGIN_PAGE_NOT_READY", "EMAIL_LOGIN_ELEMENT_UNRESOLVED",
            "EMAIL_LOGIN_NOT_AUTHENTICATED", "EMAIL_LOGIN_SAFE_FAILURE",
        },
    }
    for line in output.splitlines():
        name, _, value = line.partition("=")
        if value in allowed.get(name, ()):
            print(f"{name}={value}")


def run_child(work, script, *, login=False):
    # Never forward third-party messages, page contents or roster text to Actions.
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / script)], cwd=work,
        env=child_env(os.environ, login=login), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=720,
        encoding="utf8", errors="replace",
    )
    if login:
        report_auth(result.stdout)
    if result.returncode:
        raise StageError("SCRAPER" if login else "CLEAN", result.returncode)
    return result.stdout


def task_count(output):
    counts = re.findall(r"\| INFO\s+\| 本次抓到 (\d+) 个任务；", output)
    if len(counts) != 1 or int(counts[0]) == 0:
        raise StageError("NO_VERIFIED_ROSTER")
    return int(counts[0])


def inventory(path, previous, *, today):
    result = {}
    for event in flighty.read_events(path):
        uid = event["UID"][1].strip()
        start = flighty.parse_time(*event["DTSTART"])
        if not uid or uid in result or flighty.parse_time(*event["DTEND"]) <= start:
            raise StageError("INVALID_EVENT")
        result[uid] = start.strftime("%Y%m%d")
    if any(day < today and result.get(uid) != day for uid, day in previous.items()):
        raise StageError("HISTORY_CHANGED")
    return result


def build(root: Path, destination: Path | None):
    """None = no company access. A successful live stage exports only seven ICS."""
    recorded = (root / FLIGHTY).read_bytes()
    stamp = re.search(rb"(?m)^DTSTAMP:(\d{8}T\d{6}Z)\r?$", recorded)
    if not stamp or not recorded.rstrip().endswith(b"END:VCALENDAR"):
        raise StageError("INVALID_FLIGHTY_BASE")
    live = destination is not None
    now = datetime.now(flighty.BEIJING) if live else datetime.strptime(
        stamp[1].decode("ascii"), "%Y%m%dT%H%M%S%z"
    ).astimezone(flighty.BEIJING)
    today = now.strftime("%Y%m%d")
    with TemporaryDirectory(prefix="calendar-") as folder:
        work = Path(folder)
        for name in (*FEEDS, *CONFIG, "airports.csv"):
            if name == "airports.csv" and not (root / name).exists():
                continue
            (work / name).parent.mkdir(exist_ok=True)
            shutil.copyfile(root / name, work / name)
        before = {name: inventory(work / name, {}, today=today) for name in FEEDS[:-1]}
        if live:
            output = run_child(work, "crew_calendar_email_entry.py", login=True)
            count = task_count(output)
            print(f"ROSTER_TASKS={count}")
            run_child(work, "clean_ics_people.py")
        after = {name: inventory(work / name, old, today=today)
                 for name, old in before.items()}
        if not after["crew_schedule.ics"]:
            raise StageError("EMPTY_CALENDAR")
        # The shared builder warns about individual historic routes. Keep
        # business data out of public logs; fatal validation still propagates.
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            total = subscription.generate(work, now=now)
        if not total:
            raise StageError("EMPTY_FLIGHTY")
        if not live:
            if (work / FLIGHTY).read_bytes() != recorded:
                raise StageError("REPLAY_MISMATCH")
        else:
            destination.mkdir(mode=0o700, exist_ok=False)
            for name in FEEDS:
                shutil.copyfile(work / name, destination / name)
        return {**{name: len(items) for name, items in after.items()}, FLIGHTY: total}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", type=Path, help="explicit live scrape to a new isolated folder")
    args = parser.parse_args()
    if args.stage is not None and (sys.platform != "linux" or args.stage.exists()):
        raise StageError("UNSAFE_STAGE")
    counts = build(ROOT, args.stage)
    print("CLOUD_STAGE=READY" if args.stage else "OFFLINE_REPLAY=MATCH")
    for name, count in counts.items():
        print(f"{name} events={count}")


if __name__ == "__main__":
    try:
        main()
    except StageError as error:
        print(f"CLOUD_STOP={error} exit={error.code}")
        sys.exit(1)
    except Exception as error:
        print(f"CLOUD_STOP={type(error).__name__}")
        sys.exit(1)
