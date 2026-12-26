import os
import subprocess
import textwrap
from pathlib import Path

import pytest


def summary(tmp_path, **changes):
    workflow = (Path(__file__).parents[1] / ".github/workflows/schedule.yml").read_text(encoding="utf8")
    step = workflow.split("      - name: Report calendar outcome", 1)[1].split("\n      - name:", 1)[0]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1])
    env = dict(os.environ)
    env.update(BOOTSTRAP_RESULT="success", AUTH_RESULT="AUTHENTICATED",
               PUBLISH_RESULT="success", ICS_RESULT="PUBLISHED", ICS_SHA="a"*40,
               ICS_FILES="crew_schedule.ics,flight.ics", LAST_UPDATE_FILE=str(tmp_path / "last.json"),
               GITHUB_STEP_SUMMARY=str(tmp_path / "summary"))
    env.update(changes)
    return subprocess.run(["pwsh", "-NoProfile", "-Command", script], env=env,
                          cwd=tmp_path, capture_output=True, text=True, timeout=20, check=True).stdout


@pytest.mark.parametrize("outcome,changes", [
    ("NO_CHANGES", {"ICS_RESULT": "NO_CHANGES"}),
    ("NO_CALENDAR_CHANGES", {"ICS_FILES": "airport_aliases.json"}),
    ("NO_CALENDAR_CHANGES", {"ICS_FILES": "flighty.ics"}),
    ("AUTH_COOLDOWN", {"AUTH_RESULT": "AUTH_DEFERRED_OTP_COOLDOWN"}),
    ("NETWORK_OR_SITE_ERROR", {"AUTH_RESULT": "NETWORK_OR_SITE_ERROR"}),
    ("ADDITIONAL_VERIFICATION_REQUIRED", {"AUTH_RESULT": "ADDITIONAL_VERIFICATION_REQUIRED"}),
    ("PUBLISH_FAILED", {"PUBLISH_RESULT": "failure"}),
    ("MAIN_MOVED", {"PUBLISH_RESULT": "failure", "ICS_RESULT": "MAIN_MOVED"}),
    ("BOOTSTRAP_NETWORK_ERROR", {"BOOTSTRAP_RESULT": "failure", "BOOTSTRAP_ERROR": "NETWORK"}),
    ("BOOTSTRAP_FAILED", {"BOOTSTRAP_RESULT": "failure"}),
])
def test_only_confirmed_calendar_publication_advances_last_update(tmp_path, outcome, changes):
    assert "CALENDAR_RESULT=PUBLISHED" in summary(tmp_path)
    saved = (tmp_path / "last.json").read_bytes()
    assert b"a"*40 in saved
    result = summary(tmp_path, ICS_SHA="b"*40, **changes)
    assert "CALENDAR_RESULT=" + outcome in result
    assert "LAST_CALENDAR_PUBLISHED_UTC=20" in result
    assert (tmp_path / "last.json").read_bytes() == saved
    assert outcome in (tmp_path / "summary").read_text(encoding="utf8")
