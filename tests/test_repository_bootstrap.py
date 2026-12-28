from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "bootstrap_repository.ps1"
WORKFLOW = ROOT / ".github" / "workflows" / "schedule.yml"
SYNC_WORKFLOW = ROOT / ".github" / "workflows" / "sync-airport-manual.yml"
TARGET_SHA = "a" * 40


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.comment = TARGET_SHA.encode("ascii")
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class ArchiveServer:
    def __init__(
        self, body: bytes, *, failures_before_success: int = 0,
        body_delay: float = 0, archive_host: str = "127.0.0.1",
        delayed_archive_requests: int = 99,
    ) -> None:
        self.body = body
        self.failures_before_success = failures_before_success
        self.api_requests = 0
        self.archive_requests = 0
        self.tree_files = {}
        self.tree_sha = TARGET_SHA
        self.blob_requests = []
        self.corrupt_blob = False
        self.body_delay = body_delay
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                path = urllib.parse.urlsplit(self.path).path
                if self.path == f"/repos/owner/repo/git/trees/{owner.tree_sha}?recursive=1":
                    tree = [{"type": "blob", "path": name,
                             "sha": hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()}
                            for name, data in owner.tree_files.items()]
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"sha": owner.tree_sha, "tree": tree, "truncated": False}).encode())
                    return
                if path.startswith("/repos/owner/repo/git/blobs/"):
                    sha = path.split("/")[-1]
                    owner.blob_requests.append(sha)
                    data = next(d for d in owner.tree_files.values()
                                if hashlib.sha1(f"blob {len(d)}\0".encode() + d).hexdigest() == sha)
                    self.send_response(200)
                    self.end_headers()
                    content = base64.b64encode(b"bad" if owner.corrupt_blob else data)
                    self.wfile.write(json.dumps({"encoding": "base64", "content": content.decode()}).encode())
                    return
                if path == f"/repos/owner/repo/zipball/{TARGET_SHA}":
                    owner.api_requests += 1
                    if owner.api_requests <= owner.failures_before_success:
                        self.send_response(503)
                        self.end_headers()
                        return
                    self.send_response(302)
                    self.send_header(
                        "Location",
                        f"http://{archive_host}:{owner.port}/archive.zip",
                    )
                    self.end_headers()
                    return
                if path == "/archive.zip":
                    owner.archive_requests += 1
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(len(owner.body)))
                    self.end_headers()
                    try:
                        self.wfile.write(owner.body[:8])
                        self.wfile.flush()
                        time.sleep(owner.body_delay if owner.archive_requests <= delayed_archive_requests else 0)
                        self.wfile.write(owner.body[8:])
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # Expected when the client's bounded timeout cancels.
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _quote_pwsh(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _run_bootstrap(
    tmp_path: Path,
    server: ArchiveServer,
    *,
    workspace: Path | None = None,
    timeout_seconds: int = 90,
    archive_timeout_seconds: int | None = None,
    api_host: str = "127.0.0.1",
    archive_host: str = "127.0.0.1",
    env_overrides: dict[str, str] | None = None,
    cache: Path | None = None,
    target: str = TARGET_SHA,
) -> subprocess.CompletedProcess[str]:
    workspace = workspace or tmp_path / "workspace"
    runner_temp = tmp_path / "runner-temp"
    workspace.mkdir(parents=True, exist_ok=True)
    runner_temp.mkdir(parents=True, exist_ok=True)
    command_parts = [
        f"& {_quote_pwsh(SCRIPT)}",
        "-Repository 'owner/repo'",
        f"-TargetSha '{target}'",
        f"-Workspace {_quote_pwsh(workspace)}",
        f"-RunnerTemp {_quote_pwsh(runner_temp)}",
        f"-ApiBase 'http://{api_host}:{server.port}'",
        f"-AllowedArchiveHost '{archive_host}'",
        "-MaxAttempts 3",
        "-RetryDelaysSeconds @(0,0,0)",
        f"-RequestTimeoutSeconds {timeout_seconds}",
    ]
    if archive_timeout_seconds is not None:
        command_parts.append(f"-ArchiveTimeoutSeconds {archive_timeout_seconds}")
    if cache is not None:
        command_parts.append(f"-CacheDirectory {_quote_pwsh(cache)}")
    command = " ".join(command_parts)
    env = os.environ.copy()
    env.pop("CREW_ARCHIVE_CACHE", None)
    env["GITHUB_OUTPUT"] = str(tmp_path / "step-output")
    env["GITHUB_TOKEN"] = "test-token-not-logged"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    if env_overrides:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            env.pop(name, None)
            env.pop(name.lower(), None)
        env.update(env_overrides)
    return subprocess.run(
        ["pwsh", "-NoLogo", "-NoProfile", "-Command", command],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def test_bootstrap_downloads_fixed_sha_and_cleans_then_copies_workspace(
    tmp_path: Path,
) -> None:
    body = _zip_bytes(
        {
            "owner-repo-aaaaaaa/crew_calendar_main.py": b"print('safe')\n",
            "owner-repo-aaaaaaa/.github/workflows/schedule.yml": b"name: test\n",
        }
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "stale.txt").write_text("remove me", encoding="utf-8")

    with ArchiveServer(body) as server:
        result = _run_bootstrap(tmp_path, server, workspace=workspace)

    assert result.returncode == 0, result.stderr
    assert f"BOOTSTRAP_MAIN_SHA={TARGET_SHA}" in result.stdout
    assert "ARCHIVE_TIMEOUT_SECONDS=240" in result.stdout
    assert "ARCHIVE_DOWNLOAD=SUCCESS" in result.stdout
    assert server.api_requests == 1
    assert server.archive_requests == 1
    assert not (workspace / "stale.txt").exists()
    assert (workspace / "crew_calendar_main.py").read_bytes() == b"print('safe')\n"
    assert (workspace / ".github" / "workflows" / "schedule.yml").is_file()
    assert not (workspace / ".git").exists()


@pytest.mark.parametrize(
    "body",
    [
        b"not a zip",
        _zip_bytes({"repo-one/file.txt": b"one", "repo-two/file.txt": b"two"}),
    ],
)
def test_invalid_archive_fails_before_cleaning_workspace(
    tmp_path: Path,
    body: bytes,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sentinel = workspace / "last-good.txt"
    sentinel.write_text("preserve", encoding="utf-8")

    with ArchiveServer(body) as server:
        result = _run_bootstrap(tmp_path, server, workspace=workspace)

    assert result.returncode != 0
    assert sentinel.read_text(encoding="utf-8") == "preserve"


def test_archive_network_action_retries_at_most_three_times(
    tmp_path: Path,
) -> None:
    body = _zip_bytes({"owner-repo-aaaaaaa/file.txt": b"ok"})
    with ArchiveServer(body, failures_before_success=2) as server:
        result = _run_bootstrap(tmp_path, server)

    assert result.returncode == 0, result.stderr
    assert server.api_requests == 3
    assert server.archive_requests == 1
    assert "attempt 1/3 failed" in result.stdout
    assert "attempt 2/3 failed" in result.stdout


def test_archive_network_action_stops_after_third_failure(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sentinel = workspace / "last-good.txt"
    sentinel.write_text("preserve", encoding="utf-8")
    body = _zip_bytes({"owner-repo-aaaaaaa/file.txt": b"not reached"})

    with ArchiveServer(body, failures_before_success=3) as server:
        result = _run_bootstrap(tmp_path, server, workspace=workspace)

    assert result.returncode != 0
    assert server.api_requests == 3
    assert server.archive_requests == 0
    assert sentinel.read_text(encoding="utf-8") == "preserve"


def test_bootstrap_inherits_proxy_and_uses_safe_temporary_storage() -> None:
    script = SCRIPT.read_text(encoding="utf-8")

    assert "UseProxy = $false" not in script
    assert "New-GitHubHttpClient" in script
    assert "CancellationTokenSource" in script
    assert "CopyToAsync(" in script
    assert "$outputStream, 81920, $archiveTimeout.Token" in script
    assert "ReadAsStreamAsync(" in script
    assert "[ValidateRange(1, 90)]" in script
    assert "[int]$RequestTimeoutSeconds = 90" in script
    assert "[int]$ArchiveTimeoutSeconds = 240" in script
    assert (
        "$apiClient = New-GitHubHttpClient -TimeoutSeconds $RequestTimeoutSeconds"
        in script
    )
    assert (
        "$archiveClient = New-GitHubHttpClient -TimeoutSeconds $ArchiveTimeoutSeconds"
        in script
    )
    assert "[TimeSpan]::FromSeconds($ArchiveTimeoutSeconds)" in script
    assert "[int]$MaxAttempts = 3" in script
    assert "[int[]]$RetryDelaysSeconds = @(5, 15)" in script
    assert "$handler.AllowAutoRedirect = $false" in script
    assert '"/zipball/" + $TargetSha' in script
    assert "127.0.0.1:7890" not in script
    assert "MaxAttempts must be between 1 and 3" in script
    assert "Archive file is empty" in script
    assert "Archive must contain exactly one top-level repository directory" in script
    assert "Archive top-level directory did not match the repository" in script
    assert "Get-ChildItem -LiteralPath $workspaceFull -Force" in script
    assert "Remove-Item -LiteralPath $_.FullName -Recurse -Force" in script


def test_workflow_resolves_main_once_and_bootstraps_before_scraper() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "/git/ref/heads/main" in workflow
    assert "BOOTSTRAP_MAIN_SHA=$bootstrapSha" in workflow
    assert "scripts/bootstrap_repository.ps1?ref=$bootstrapSha" in workflow
    assert "-TargetSha $bootstrapSha" in workflow
    assert workflow.index("Bootstrap repository from GitHub API") < workflow.index(
        "Run scraper"
    )
    bootstrap_step = workflow.split("- name: Bootstrap repository", 1)[1].split(
        "- name: Verify self-hosted runtime", 1
    )[0]
    assert "if: ${{ always() }}" not in bootstrap_step
    assert "UseProxy = $false" not in bootstrap_step
    assert "New-GitHubHttpClient" in bootstrap_step


def test_both_workflows_use_fixed_sha_helper_before_production_steps() -> None:
    for path, next_step in (
        (WORKFLOW, "Run scraper"),
        (SYNC_WORKFLOW, "Validate and synchronize airport manual"),
    ):
        workflow = path.read_text(encoding="utf-8")
        assert "scripts/bootstrap_repository.ps1?ref=$bootstrapSha" in workflow
        assert "-TargetSha $bootstrapSha" in workflow
        assert workflow.index("Bootstrap repository from GitHub API") < workflow.index(
            next_step
        )
        bootstrap_step = workflow.split("- name: Bootstrap repository", 1)[1].split(
            "- name: Verify self-hosted runtime", 1
        )[0]
        assert "if: ${{ always() }}" not in bootstrap_step


def test_archive_body_timeout_is_independent_of_api_timeout(tmp_path: Path) -> None:
    body = _zip_bytes({"owner-repo-aaaaaaa/file.txt": b"complete"})
    with ArchiveServer(body, body_delay=2) as server:
        result = _run_bootstrap(
            tmp_path, server, timeout_seconds=1, archive_timeout_seconds=4
        )
    assert result.returncode == 0, result.stderr
    assert "ARCHIVE_TIMEOUT_SECONDS=4" in result.stdout
    assert server.api_requests == server.archive_requests == 1


def test_body_download_times_out_retries_and_removes_partial_zip(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sentinel = workspace / "last-good.txt"
    sentinel.write_bytes(b"preserve")
    body = _zip_bytes({"owner-repo-aaaaaaa/file.txt": b"complete"})
    with ArchiveServer(body, body_delay=2) as server:
        result = _run_bootstrap(
            tmp_path,
            server,
            workspace=workspace,
            timeout_seconds=1,
            archive_timeout_seconds=1,
        )
    assert result.returncode != 0
    assert server.api_requests == server.archive_requests == 3
    assert "attempt 3/3 failed" in result.stdout
    assert sentinel.read_bytes() == b"preserve"
    assert "archive_error=NETWORK" in (tmp_path / "step-output").read_text()
    assert not list((tmp_path / "runner-temp").rglob("*.zip"))
    assert not list((tmp_path / "runner-temp").glob("crew-calendar-bootstrap-*"))
    assert "test-token-not-logged" not in result.stdout + result.stderr


def test_bootstrap_uses_environment_proxy_for_api_and_archive(tmp_path: Path) -> None:
    # Distinct loopback hosts use a local forward proxy for both
    # absolute-URI requests, proving HttpClient inherits the child environment.
    body = _zip_bytes({"owner-repo-aaaaaaa/file.txt": b"proxied"})
    with ArchiveServer(body, archive_host="127.0.0.3") as server:
        proxy = f"http://127.0.0.1:{server.port}"
        result = _run_bootstrap(
            tmp_path, server, api_host="127.0.0.2",
            archive_host="127.0.0.3",
            env_overrides={"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "NO_PROXY": ""},
        )
    assert result.returncode == 0, result.stderr
    assert server.api_requests == server.archive_requests == 1
    assert (tmp_path / "workspace/file.txt").read_bytes() == b"proxied"


def test_stalled_archive_recovers_once_direct_without_disabling_api_proxy(tmp_path):
    body = _zip_bytes({'owner-repo-aaaaaaa/file.txt': b'complete'})
    with ArchiveServer(body, body_delay=2, delayed_archive_requests=1) as server:
        result = _run_bootstrap(tmp_path, server, archive_timeout_seconds=1)
    assert result.returncode == 0, result.stderr
    assert server.api_requests == server.archive_requests == 2
    assert 'ARCHIVE_NETWORK_PATH=ENVIRONMENT_DEFAULT' in result.stdout
    assert 'ARCHIVE_NETWORK_PATH=DIRECT_RECOVERY' in result.stdout
    assert 'ARCHIVE_STAGE=ARCHIVE_BODY' in result.stdout
    assert 'ARCHIVE_DOWNLOAD=SUCCESS' in result.stdout
    assert 'test-token-not-logged' not in result.stdout + result.stderr


@pytest.mark.parametrize('entries', [
    {'owner-repo-bbbbbbb/file.txt': b'wrong SHA'},
    {'owner-repo-aaaaaaa/../../escape.txt': b'escape'},
    {'owner-repo-aaaaaaa/.git/config': b'unexpected'},
])
def test_archive_identity_and_paths_are_verified_before_replacement(tmp_path, entries):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'last-good.txt').write_text('LAST_GOOD')
    with ArchiveServer(_zip_bytes(entries)) as server:
        result = _run_bootstrap(tmp_path, server, workspace=workspace)
    assert result.returncode != 0
    assert (workspace / 'last-good.txt').read_text() == 'LAST_GOOD'
    assert not (tmp_path / 'escape.txt').exists()
    assert not list((tmp_path / 'runner-temp').rglob('*.zip'))


def test_zip_crc_failure_never_replaces_workspace(tmp_path):
    body = bytearray(_zip_bytes({'owner-repo-aaaaaaa/file.txt': b'CRC protected contents'}))
    # Corrupt the expected CRC in the central directory, leaving a valid ZIP
    # directory and deflate stream that header-only validation would accept.
    central = body.index(b'PK\x01\x02')
    body[central + 16] ^= 1
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'last-good.txt').write_text('LAST_GOOD')
    with ArchiveServer(bytes(body)) as server:
        result = _run_bootstrap(tmp_path, server, workspace=workspace)
    assert result.returncode != 0
    assert (workspace / 'last-good.txt').read_text() == 'LAST_GOOD'
    assert server.archive_requests == 3


def test_redirect_to_other_host_is_not_downloaded(tmp_path):
    with ArchiveServer(b'unused', archive_host='untrusted.example') as server:
        result = _run_bootstrap(tmp_path, server)
    assert result.returncode != 0 and server.archive_requests == 0


def test_cache_reuses_only_verified_exact_commit_and_not_mutable_workspace(tmp_path):
    cache = tmp_path / "cache"
    body = _zip_bytes({"owner-repo-aaaaaaa/source.txt": b"original"})
    workspace = tmp_path / "workspace"
    with ArchiveServer(body) as server:
        server.tree_files = {"source.txt": b"original"}
        first = _run_bootstrap(tmp_path, server, cache=cache)
        assert first.returncode == 0, first.stderr
        (workspace / "source.txt").write_text("mutated")
        second = _run_bootstrap(tmp_path, server, cache=cache)
        assert second.returncode == 0 and "ARCHIVE_CACHE=HIT" in second.stdout
        assert server.archive_requests == 1
        assert (workspace / "source.txt").read_bytes() == b"original"
        # Same seven-character archive prefix is not sufficient proof.
        stale = _run_bootstrap(tmp_path, server, cache=cache, target="a"*7 + "b"*33)
        assert stale.returncode != 0 and "ARCHIVE_CACHE=HIT" not in stale.stdout
        assert (workspace / "source.txt").read_bytes() == b"original"
        next(cache.glob("*.zip")).write_bytes(_zip_bytes({"owner-repo-aaaaaaa/source.txt": b"other"}))
        recovered = _run_bootstrap(tmp_path, server, cache=cache)
        assert recovered.returncode == 0 and server.archive_requests == 2
        assert (workspace / "source.txt").read_bytes() == b"original"
        assert "test-token-not-logged" not in recovered.stdout + recovered.stderr


def test_bad_cache_and_network_failure_leave_last_good(tmp_path):
    cache = tmp_path / "cache"
    with ArchiveServer(_zip_bytes({"owner-repo-aaaaaaa/history.ics": b"good"})) as server:
        server.tree_files = {"history.ics": b"good"}
        first = _run_bootstrap(tmp_path, server, cache=cache)
        assert first.returncode == 0, first.stderr
        next(cache.glob("*.zip")).write_bytes(b"broken")
        server.body = b"incomplete"
        failed = _run_bootstrap(tmp_path, server, cache=cache)
        assert failed.returncode != 0 and "ARCHIVE_CACHE=HIT" not in failed.stdout
        assert server.archive_requests == 4
        assert (tmp_path / "workspace/history.ics").read_bytes() == b"good"


@pytest.mark.parametrize("comment", [b"", b"a" * 7 + b"b" * 33])
def test_full_zip_commit_comment_must_match_even_when_prefix_matches(tmp_path, comment):
    buf = io.BytesIO(_zip_bytes({"owner-repo-aaaaaaa/file.txt": b"stale"}))
    with zipfile.ZipFile(buf, "a") as z:
        z.comment = comment
    with ArchiveServer(buf.getvalue()) as server:
        result = _run_bootstrap(tmp_path, server, cache=tmp_path / "cache")
    assert result.returncode != 0
    assert not (tmp_path / "workspace/file.txt").exists()
    assert not (tmp_path / "cache/repository.zip").exists()


def test_incremental_update_fetches_only_changed_blobs_and_rejects_bad_data(tmp_path):
    cache = tmp_path / "cache"
    workspace = tmp_path / "workspace"
    old = {"unchanged.pdf": b"large", "old": b"remove", "file": b"previous"}
    with ArchiveServer(_zip_bytes({"owner-repo-aaaaaaa/" + k: v for k, v in old.items()})) as server:
        server.tree_files = old
        assert _run_bootstrap(tmp_path, server, cache=cache).returncode == 0
        server.tree_sha = "b" * 40
        server.tree_files = {"unchanged.pdf": b"large", "file": b"current", "nested/new": b"new"}
        updated = _run_bootstrap(tmp_path, server, cache=cache, target=server.tree_sha)
        assert updated.returncode == 0 and "ARCHIVE_CACHE=INCREMENTAL" in updated.stdout
        assert len(server.blob_requests) == 2 and server.archive_requests == 1
        assert not (workspace / "old").exists()
        assert (workspace / "nested/new").read_bytes() == b"new"
        assert (workspace / "unchanged.pdf").read_bytes() == b"large"
        hit = _run_bootstrap(tmp_path, server, cache=cache, target=server.tree_sha)
        assert hit.returncode == 0 and "ARCHIVE_CACHE=HIT" in hit.stdout
        assert len(server.blob_requests) == 2
        server.corrupt_blob = True
        server.tree_sha = "c" * 40
        server.tree_files["file"] = b"next"
        failed = _run_bootstrap(tmp_path, server, cache=cache, target=server.tree_sha)
        assert failed.returncode != 0
        assert "test-token-not-logged" not in failed.stdout + failed.stderr
        assert (workspace / "file").read_bytes() == b"current"
        assert (cache / "repository.version").read_text() == "owner/repo@" + "b" * 40
