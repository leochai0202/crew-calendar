"""Cloud validation never authenticates, sends codes or publishes."""
import shutil
import sys

import pytest


def test_unattended_child_is_email_only_without_windows_state_or_publish_access():
    import cloud_calendar as cloud

    source = dict.fromkeys(cloud.LOGIN_KEYS, "example-only")
    source.update(CREW_STORAGE_STATE_B64="unused", CREW_PHONE="unused",
                  CREW_PERSISTENT_PROFILE_DIR="unused", GITHUB_TOKEN="unused",
                  FLIGHTY_GOOGLE_SERVICE_ACCOUNT_JSON="unused", HEADLESS="0")
    child = cloud.child_env(source, login=True)
    assert child["HEADLESS"] == child["CREW_EMAIL_ONLY"] == "1"
    assert all(child[k] == "example-only" for k in cloud.LOGIN_KEYS)
    assert not any(v == "unused" for v in child.values())
    assert not set(cloud.LOGIN_KEYS).intersection(cloud.child_env(source, login=False))
    del source["IMAP_EMAIL"]
    with pytest.raises(ValueError):
        cloud.child_env(source, login=True)


@pytest.mark.parametrize("code", [3, 4, 5, 6, 7, 8, 9, 10])
def test_no_retry_or_candidate_on_failed_login(code, tmp_path, monkeypatch, capsys):
    import cloud_calendar as cloud

    for key in cloud.LOGIN_KEYS:
        monkeypatch.setenv(key, "example-only")
    attempts = []

    def unavailable(*args, **kwargs):
        attempts.append(True)
        raise cloud.StageError("SCRAPER", code)

    monkeypatch.setattr(cloud, "run_child", unavailable)
    dest = tmp_path / "candidate"
    with pytest.raises(cloud.StageError) as err:
        cloud.build(cloud.ROOT, dest)
    assert err.value.code == code
    assert len(attempts) == 1
    assert not dest.exists()
    assert "example-only" not in str(capsys.readouterr())


def test_failure_summary_does_not_forward_untrusted_auth_text(capsys):
    import cloud_calendar as cloud

    cloud.report_auth("EMAIL_RESTRICTION_EVIDENCE=VISIBLE_DIALOG\n"
                      "EMAIL_OTP_REQUESTS=1\nEMAIL_IMAP_READS=0\n"
                      "AUTH_STATUS=ADDITIONAL_VERIFICATION_REQUIRED\n"
                      "EMAIL_RESTRICTION_EVIDENCE=private\n"
                      "AUTH_STATUS=private\nEMAIL_OTP_REQUESTS=123456\n"
                      "EMAIL_LOGIN_FAILURE_REASON=private\n")
    assert capsys.readouterr().out.splitlines() == [
        "EMAIL_RESTRICTION_EVIDENCE=VISIBLE_DIALOG", "EMAIL_OTP_REQUESTS=1",
        "EMAIL_IMAP_READS=0", "AUTH_STATUS=ADDITIONAL_VERIFICATION_REQUIRED",
    ]


def test_reject_empty_run_with_old_files():
    import cloud_calendar as cloud

    for output in ("", "AUTH_STATUS=AUTHENTICATED", "本次抓到 0 个任务；"):
        with pytest.raises(cloud.StageError):
            cloud.task_count(output)


def test_removal_of_historical_events_or_duplicate_uids_blocks_staging(tmp_path):
    import cloud_calendar as cloud

    path = tmp_path / "flight.ics"
    event = "BEGIN:VEVENT\nUID:a\nDTSTART:20230101T000000Z\nDTEND:20230101T010000Z\nEND:VEVENT\n"
    for content in ("", event + event, event.replace("UID:a", "UID:b")):
        path.write_text("BEGIN:VCALENDAR\n" + content + "END:VCALENDAR\n", encoding="utf8")
        with pytest.raises(cloud.StageError):
            cloud.inventory(path, {"a": "20230101"}, today="20261229")


def test_real_snapshot_replay_preserves_all_inputs_and_flighty(tmp_path, capsys):
    import cloud_calendar as cloud

    original = {f: (cloud.ROOT / f).read_bytes() for f in cloud.FEEDS}
    result = cloud.build(cloud.ROOT, None)
    assert not capsys.readouterr().out
    assert set(result) == set(original)
    assert result["crew_schedule.ics"] > 0
    assert result["flighty.ics"] > 0
    assert original == {f: (cloud.ROOT / f).read_bytes() for f in cloud.FEEDS}
    for name in cloud.FEEDS:
        shutil.copyfile(cloud.ROOT / name, tmp_path / name)
    (tmp_path / "flighty.ics").write_bytes(b"BEGIN:VCALENDAR\r\n")
    with pytest.raises(cloud.StageError):
        cloud.build(tmp_path, None)


def test_staged_result_exports_seven_feeds_only(tmp_path, monkeypatch):
    import cloud_calendar as cloud

    # Stand in only for the external login and fetch. Exercise the real
    # sanitizer, historical merge inputs and subscription builder.
    def fetch(work, script, *, login=False):
        if not login:
            return original(work, script)
        (work / "private.log").write_text("not for export", encoding="utf8")
        return "12:00:00 | INFO     | 本次抓到 2 个任务；保留历史"

    original = cloud.run_child
    monkeypatch.setattr(cloud, "run_child", fetch)
    out = tmp_path / "candidate"
    cloud.build(cloud.ROOT, out)
    assert sorted(p.name for p in out.iterdir()) == sorted(cloud.FEEDS)
    assert (out / "flighty.ics").read_bytes().startswith(b"BEGIN:VCALENDAR")


def test_browser_smoke_uses_offline_document():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        channel = "chrome" if sys.platform == "linux" else "msedge"
        browser = p.chromium.launch(channel=channel, headless=True)
        try:
            page = browser.new_page(offline=True)
            page.set_content("<main>calendar isolated</main>")
            assert page.locator("main").inner_text() == "calendar isolated"
        finally:
            browser.close()
