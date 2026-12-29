from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Protocol


API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
ALLOWED_EXACT_PATHS = {
    "airport_aliases.json",
    "flight_preparation/latest_meta.json",
    "state/auth_notification_state.json",
}
FLIGHT_PREP_DATED_META_RE = re.compile(
    r"flight_preparation/\d{4}-\d{2}-\d{2}_meta\.json"
)
AIRPORT_MANUAL_DIRECTORY = PurePosixPath("knowledge/pdf")
AIRPORT_MANUAL_FILENAME_MARKERS = (
    "机场特点汇总",
    "airport information",
)
MAX_GIT_BLOB_BYTES = 100_000_000
AIRPORT_MANUAL_API_TIMEOUT_SECONDS = 180.0
MAX_TRANSPORT_ATTEMPTS = 3
TRANSPORT_RETRY_DELAYS = (5, 15)


class GitHubApiError(RuntimeError):
    """A sanitized GitHub API failure that never includes credentials."""


class GitHubMainMovedError(GitHubApiError):
    """A ref changed while confirming an uncertain transport outcome."""


class JsonClient(Protocol):
    def request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


class GitHubApiClient:
    def __init__(self, token: str, *, timeout: float = 30.0) -> None:
        if not token:
            raise GitHubApiError("GITHUB_TOKEN is required")
        self._token = token
        self._timeout = timeout
        # build_opener installs the default ProxyHandler, inheriting the runner's
        # HTTP_PROXY/HTTPS_PROXY/NO_PROXY (or the platform's default settings).
        self._opener = urllib.request.build_opener(urllib.request.HTTPSHandler())
        self._commit_parents: dict[str, str] = {}

    def request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not path.startswith("/"):
            raise GitHubApiError("GitHub API path must be absolute")
        # Git objects are content-addressed. Freeze commit identity AND date once
        # so a lost response cannot turn the same POST into a different commit.
        if method == "POST" and path.endswith("/git/commits") and payload:
            payload = dict(payload)
            date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            author = dict(payload.get("author") or {
                "name": "github-actions[bot]",
                "email": "41898282+github-actions[bot]@users.noreply.github.com",
            })
            author.setdefault("date", date)
            committer = dict(payload.get("committer") or author)
            committer.setdefault("date", date)
            payload.update(author=author, committer=committer)
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            API_BASE + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "User-Agent": "crew-calendar-github-api-publisher",
                "X-GitHub-Api-Version": API_VERSION,
            },
        )
        for attempt in range(1, MAX_TRANSPORT_ATTEMPTS + 1):
            try:
                parsed = self._request_once(request)
            except urllib.error.HTTPError as exc:
                # An explicit HTTP rejection is not an ambiguous transport loss.
                raise GitHubApiError(
                    f"GitHub API {method} failed with HTTP {exc.code}"
                ) from None
            except (http.client.IncompleteRead, urllib.error.URLError, OSError) as exc:
                if not self._is_transient_transport_error(exc):
                    raise GitHubApiError(
                        f"GitHub API {method} failed: {type(exc).__name__}"
                    ) from None
                if method == "PATCH":
                    recovered = self._recover_ref_update(path, payload)
                    if recovered is not None:
                        return recovered
                elif method != "GET" and not (
                    method == "POST"
                    and re.fullmatch(r"/repos/[^/]+/[^/]+/git/(blobs|trees|commits)", path)
                ):
                    raise GitHubApiError("Uncertain write outcome; not retried") from None
                if attempt == MAX_TRANSPORT_ATTEMPTS:
                    raise GitHubApiError(
                        f"GitHub API {method} transport failure after {attempt} attempts: "
                        f"{type(exc).__name__}"
                    ) from None
                print(
                    f"GITHUB_API_TRANSPORT_RETRY METHOD={method} "
                    f"ATTEMPT={attempt}/{MAX_TRANSPORT_ATTEMPTS} "
                    f"ERROR_TYPE={type(exc).__name__}"
                )
                time.sleep(TRANSPORT_RETRY_DELAYS[attempt - 1])
                continue
            if method == "POST" and path.endswith("/git/commits") and payload:
                parents = payload.get("parents")
                sha = parsed.get("sha")
                if isinstance(sha, str) and isinstance(parents, list) and len(parents) == 1:
                    self._commit_parents[sha] = parents[0]
            return parsed
        raise GitHubApiError("GitHub API transport attempts exhausted")

    @staticmethod
    def _is_transient_transport_error(exc: BaseException) -> bool:
        if isinstance(exc, PermissionError):
            return False
        if isinstance(exc, (http.client.IncompleteRead, urllib.error.URLError, ConnectionError, TimeoutError)):
            return True
        return isinstance(exc, OSError) and exc.errno in {
            None, errno.ECONNRESET, errno.ECONNABORTED, errno.ETIMEDOUT,
            errno.EPIPE, errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH,
        }

    def _recover_ref_update(
        self, path: str, payload: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not payload or payload.get("force") is not False or not re.fullmatch(
            r"/repos/[^/]+/[^/]+/git/refs/heads/.+", path
        ):
            raise GitHubApiError("Uncertain ref update; not retried") from None
        target = payload.get("sha")
        if not isinstance(target, str) or not re.fullmatch(r"[0-9a-f]{40}", target):
            raise GitHubApiError("Uncertain ref update target") from None
        ref = self.request_json("GET", path.replace("/git/refs/", "/git/ref/", 1))
        current = _nested_string(ref, "object", "sha")
        if current == target:
            # The first PATCH succeeded; do not issue another main update.
            return ref
        base = self._commit_parents.get(target)
        if not base:
            prefix = path.split("/git/refs/", 1)[0]
            commit = self.request_json("GET", f"{prefix}/git/commits/{target}")
            parents = commit.get("parents")
            if isinstance(parents, list) and len(parents) == 1:
                base = _nested_string(parents[0], "sha")
        if not base or not current:
            raise GitHubApiError("Unable to confirm uncertain ref update") from None
        if current != base:
            raise GitHubMainMovedError("MAIN_MOVED during transport recovery") from None
        return None

    def _request_once(self, request: urllib.request.Request) -> dict[str, Any]:
        with self._opener.open(request, timeout=self._timeout) as response:
            body = response.read()
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise GitHubApiError(
                "GitHub API returned invalid JSON"
            ) from None
        if not isinstance(parsed, dict):
            raise GitHubApiError(
                "GitHub API returned an unexpected payload"
            )
        return parsed


@dataclass(frozen=True)
class PublishResult:
    status: str
    changed_files: tuple[str, ...] = ()
    commit_sha: str = ""
    base_sha: str = ""


def git_blob_sha(content: bytes) -> str:
    header = f"blob {len(content)}\0".encode("ascii")
    return hashlib.sha1(header + content).hexdigest()


def _validate_repository(repository: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise GitHubApiError("Invalid repository name")


def _normalize_candidate(root: Path, candidate: str | Path) -> tuple[str, Path]:
    root = root.resolve()
    path = Path(candidate)
    if not path.is_absolute():
        path = root / path
    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root)
    except ValueError:
        raise GitHubApiError("Candidate file is outside the repository") from None
    repo_path = PurePosixPath(relative.as_posix()).as_posix()
    if not resolved.is_file():
        raise GitHubApiError(f"Candidate is not a file: {repo_path}")
    if not (
        ("/" not in repo_path and repo_path.lower().endswith(".ics"))
        or repo_path in ALLOWED_EXACT_PATHS
        or FLIGHT_PREP_DATED_META_RE.fullmatch(repo_path)
    ):
        raise GitHubApiError(f"Candidate path is not publishable: {repo_path}")
    return repo_path, resolved


def _normalize_airport_manual_candidate(
    root: Path,
    candidate: str | Path,
) -> tuple[str, Path]:
    root = root.resolve()
    supplied = Path(candidate)
    path = supplied if supplied.is_absolute() else root / supplied
    if path.is_symlink():
        raise GitHubApiError("Airport manual candidate must not be a symlink")
    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root)
    except ValueError:
        raise GitHubApiError(
            "Airport manual candidate is outside the repository"
        ) from None
    repo_path = PurePosixPath(relative.as_posix())
    if (
        not resolved.is_file()
        or repo_path.parent != AIRPORT_MANUAL_DIRECTORY
        or resolved.suffix.casefold() != ".pdf"
    ):
        raise GitHubApiError(
            "Airport manual candidate must be a knowledge/pdf/*.pdf file"
        )
    filename = resolved.name.casefold()
    if not all(
        marker.casefold() in filename
        for marker in AIRPORT_MANUAL_FILENAME_MARKERS
    ):
        raise GitHubApiError(
            "Airport manual filename does not match the approved pattern"
        )
    local_pdfs = [
        item
        for item in resolved.parent.iterdir()
        if item.is_file() and item.suffix.casefold() == ".pdf"
    ]
    if len(local_pdfs) != 1 or local_pdfs[0].resolve() != resolved:
        raise GitHubApiError(
            "knowledge/pdf must contain exactly one airport manual PDF"
        )
    return repo_path.as_posix(), resolved


def _is_airport_manual_repo_path(repo_path: str) -> bool:
    path = PurePosixPath(repo_path)
    if path.parent != AIRPORT_MANUAL_DIRECTORY or path.suffix.casefold() != ".pdf":
        return False
    filename = path.name.casefold()
    return all(
        marker.casefold() in filename
        for marker in AIRPORT_MANUAL_FILENAME_MARKERS
    )


def _api_path(repository: str, suffix: str) -> str:
    return f"/repos/{repository}{suffix}"


def _nested_string(payload: dict[str, Any], *keys: str) -> str:
    current: Any = payload
    for key in keys:
        if not isinstance(current, dict):
            return ""
        current = current.get(key)
    return current if isinstance(current, str) else ""


def publish_files(
    client: JsonClient,
    *,
    repository: str,
    branch: str,
    message: str,
    root: Path,
    candidate_files: Iterable[str | Path],
    expected_main_sha: str | None = None,
) -> PublishResult:
    _validate_repository(repository)
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch) or branch.startswith("/"):
        raise GitHubApiError("Invalid branch name")
    normalized = dict(
        sorted(_normalize_candidate(root, item) for item in candidate_files)
    )
    if not normalized:
        return PublishResult(status="NO_CHANGES")

    quoted_branch = urllib.parse.quote(branch, safe="")
    ref_path = _api_path(repository, f"/git/ref/heads/{quoted_branch}")
    ref = client.request_json("GET", ref_path)
    base_sha = _nested_string(ref, "object", "sha")
    if not base_sha:
        raise GitHubApiError("main ref response did not contain a commit SHA")
    if expected_main_sha is not None and base_sha != expected_main_sha:
        return PublishResult(status="MAIN_MOVED", base_sha=expected_main_sha)
    commit = client.request_json(
        "GET", _api_path(repository, f"/git/commits/{base_sha}")
    )
    base_tree_sha = _nested_string(commit, "tree", "sha")
    if not base_tree_sha:
        raise GitHubApiError("commit response did not contain a tree SHA")
    tree = client.request_json(
        "GET",
        _api_path(repository, f"/git/trees/{base_tree_sha}?recursive=1"),
    )
    if tree.get("truncated") is True:
        raise GitHubApiError("repository tree response was truncated")
    tree_entries = tree.get("tree")
    if not isinstance(tree_entries, list):
        raise GitHubApiError("repository tree response had an invalid shape")
    remote_blobs = {
        str(entry.get("path")): str(entry.get("sha"))
        for entry in tree_entries
        if isinstance(entry, dict) and entry.get("type") == "blob"
    }

    changed: list[tuple[str, bytes]] = []
    for repo_path, local_path in normalized.items():
        content = local_path.read_bytes()
        if git_blob_sha(content) != remote_blobs.get(repo_path):
            changed.append((repo_path, content))
    if not changed:
        return PublishResult(status="NO_CHANGES", base_sha=base_sha)

    tree_entries: list[dict[str, str]] = []
    for repo_path, content in changed:
        blob = client.request_json(
            "POST",
            _api_path(repository, "/git/blobs"),
            {
                "content": base64.b64encode(content).decode("ascii"),
                "encoding": "base64",
            },
        )
        blob_sha = _nested_string(blob, "sha")
        if not blob_sha:
            raise GitHubApiError("create blob response did not contain a SHA")
        tree_entries.append(
            {
                "path": repo_path,
                "mode": "100644",
                "type": "blob",
                "sha": blob_sha,
            }
        )

    new_tree = client.request_json(
        "POST",
        _api_path(repository, "/git/trees"),
        {"base_tree": base_tree_sha, "tree": tree_entries},
    )
    new_tree_sha = _nested_string(new_tree, "sha")
    if not new_tree_sha:
        raise GitHubApiError("create tree response did not contain a SHA")
    new_commit = client.request_json(
        "POST",
        _api_path(repository, "/git/commits"),
        {"message": message, "tree": new_tree_sha, "parents": [base_sha]},
    )
    new_commit_sha = _nested_string(new_commit, "sha")
    if not new_commit_sha:
        raise GitHubApiError("create commit response did not contain a SHA")

    current_ref = client.request_json("GET", ref_path)
    current_sha = _nested_string(current_ref, "object", "sha")
    if current_sha != base_sha:
        return PublishResult(
            status="MAIN_MOVED",
            changed_files=tuple(path for path, _ in changed),
            commit_sha=new_commit_sha,
            base_sha=base_sha,
        )
    try:
        client.request_json(
            "PATCH",
            _api_path(repository, f"/git/refs/heads/{quoted_branch}"),
            {"sha": new_commit_sha, "force": False},
        )
    except GitHubMainMovedError:
        return PublishResult(
            status="MAIN_MOVED", changed_files=tuple(path for path, _ in changed),
            commit_sha=new_commit_sha, base_sha=base_sha,
        )
    return PublishResult(
        status="PUBLISHED",
        changed_files=tuple(path for path, _ in changed),
        commit_sha=new_commit_sha,
        base_sha=base_sha,
    )


def publish_airport_manual(
    client: JsonClient,
    *,
    repository: str,
    branch: str,
    message: str,
    root: Path,
    manual_file: str | Path,
    expected_main_sha: str,
) -> PublishResult:
    """Publish exactly one validated airport manual and delete older manuals."""
    _validate_repository(repository)
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch) or branch.startswith("/"):
        raise GitHubApiError("Invalid branch name")
    if not re.fullmatch(r"[0-9a-fA-F]{40}", expected_main_sha):
        raise GitHubApiError("Expected main SHA must be a full commit SHA")

    repo_path, local_path = _normalize_airport_manual_candidate(root, manual_file)
    content = local_path.read_bytes()
    if len(content) > MAX_GIT_BLOB_BYTES:
        raise GitHubApiError("Airport manual exceeds the Git blob API size limit")
    local_blob_sha = git_blob_sha(content)

    quoted_branch = urllib.parse.quote(branch, safe="")
    ref_path = _api_path(repository, f"/git/ref/heads/{quoted_branch}")
    ref = client.request_json("GET", ref_path)
    base_sha = _nested_string(ref, "object", "sha")
    if not base_sha:
        raise GitHubApiError("main ref response did not contain a commit SHA")
    if base_sha != expected_main_sha:
        return PublishResult(status="MAIN_MOVED", base_sha=expected_main_sha)

    commit = client.request_json(
        "GET", _api_path(repository, f"/git/commits/{base_sha}")
    )
    base_tree_sha = _nested_string(commit, "tree", "sha")
    if not base_tree_sha:
        raise GitHubApiError("commit response did not contain a tree SHA")
    tree = client.request_json(
        "GET",
        _api_path(repository, f"/git/trees/{base_tree_sha}?recursive=1"),
    )
    if tree.get("truncated") is True:
        raise GitHubApiError("repository tree response was truncated")
    raw_tree_entries = tree.get("tree")
    if not isinstance(raw_tree_entries, list):
        raise GitHubApiError("repository tree response had an invalid shape")

    remote_pdf_blobs: dict[str, str] = {}
    for entry in raw_tree_entries:
        if not isinstance(entry, dict) or entry.get("type") != "blob":
            continue
        path = str(entry.get("path") or "")
        parsed = PurePosixPath(path)
        if parsed.parent != AIRPORT_MANUAL_DIRECTORY:
            continue
        if parsed.suffix.casefold() != ".pdf":
            continue
        if not _is_airport_manual_repo_path(path):
            raise GitHubApiError(
                "Remote knowledge/pdf contains an unapproved PDF"
            )
        remote_pdf_blobs[path] = str(entry.get("sha") or "")

    if remote_pdf_blobs == {repo_path: local_blob_sha}:
        return PublishResult(status="NO_CHANGES", base_sha=base_sha)

    changed_paths = tuple(sorted({repo_path, *remote_pdf_blobs}))
    stable_ref = client.request_json("GET", ref_path)
    if _nested_string(stable_ref, "object", "sha") != base_sha:
        return PublishResult(
            status="MAIN_MOVED",
            changed_files=changed_paths,
            base_sha=base_sha,
        )

    blob = client.request_json(
        "POST",
        _api_path(repository, "/git/blobs"),
        {
            "content": base64.b64encode(content).decode("ascii"),
            "encoding": "base64",
        },
    )
    blob_sha = _nested_string(blob, "sha")
    if blob_sha != local_blob_sha:
        raise GitHubApiError("GitHub returned an unexpected airport manual blob SHA")

    new_tree_entries: list[dict[str, Any]] = [
        {
            "path": repo_path,
            "mode": "100644",
            "type": "blob",
            "sha": blob_sha,
        }
    ]
    new_tree_entries.extend(
        {
            "path": old_path,
            "mode": "100644",
            "type": "blob",
            "sha": None,
        }
        for old_path in sorted(remote_pdf_blobs)
        if old_path != repo_path
    )
    new_tree = client.request_json(
        "POST",
        _api_path(repository, "/git/trees"),
        {"base_tree": base_tree_sha, "tree": new_tree_entries},
    )
    new_tree_sha = _nested_string(new_tree, "sha")
    if not new_tree_sha:
        raise GitHubApiError("create tree response did not contain a SHA")
    new_commit = client.request_json(
        "POST",
        _api_path(repository, "/git/commits"),
        {"message": message, "tree": new_tree_sha, "parents": [base_sha]},
    )
    new_commit_sha = _nested_string(new_commit, "sha")
    if not new_commit_sha:
        raise GitHubApiError("create commit response did not contain a SHA")

    current_ref = client.request_json("GET", ref_path)
    if _nested_string(current_ref, "object", "sha") != base_sha:
        return PublishResult(
            status="MAIN_MOVED",
            changed_files=changed_paths,
            commit_sha=new_commit_sha,
            base_sha=base_sha,
        )
    try:
        client.request_json(
            "PATCH",
            _api_path(repository, f"/git/refs/heads/{quoted_branch}"),
            {"sha": new_commit_sha, "force": False},
        )
    except GitHubMainMovedError:
        return PublishResult(
            status="MAIN_MOVED", changed_files=changed_paths,
            commit_sha=new_commit_sha, base_sha=base_sha,
        )
    return PublishResult(
        status="PUBLISHED",
        changed_files=changed_paths,
        commit_sha=new_commit_sha,
        base_sha=base_sha,
    )


def _write_github_output(path: str | None, result: PublishResult) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"publish_status={result.status}\n")
        handle.write(f"changed_files={','.join(result.changed_files)}\n")
        handle.write(f"commit_sha={result.commit_sha}\n")
        handle.write(f"base_sha={result.base_sha}\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Publish selected crew-calendar files via GitHub Git Database API"
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--message", required=True)
    parser.add_argument("--root", default=".")
    parser.add_argument("--github-output")
    parser.add_argument("--status-prefix", default="GITHUB_API")
    publish_target = parser.add_mutually_exclusive_group(required=True)
    publish_target.add_argument("--files", nargs="+")
    publish_target.add_argument("--airport-manual")
    parser.add_argument("--expected-main-sha", default="")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    try:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", args.status_prefix):
            raise GitHubApiError("Invalid status prefix")
        client = (
            GitHubApiClient(
                token,
                timeout=AIRPORT_MANUAL_API_TIMEOUT_SECONDS,
            )
            if args.airport_manual
            else GitHubApiClient(token)
        )
        if args.airport_manual:
            result = publish_airport_manual(
                client,
                repository=args.repository,
                branch=args.branch,
                message=args.message,
                root=Path(args.root),
                manual_file=args.airport_manual,
                expected_main_sha=args.expected_main_sha,
            )
        else:
            result = publish_files(
                client,
                repository=args.repository,
                branch=args.branch,
                message=args.message,
                root=Path(args.root),
                candidate_files=args.files,
                expected_main_sha=args.expected_main_sha or None,
            )
        print(f"BASE_MAIN_SHA={result.base_sha}")
        print(f"GITHUB_API_PUBLISH={result.status}")
        print(f"GITHUB_API_CHANGED_FILES={','.join(result.changed_files)}")
        print(f"GITHUB_API_COMMIT_SHA={result.commit_sha}")
        if args.status_prefix != "GITHUB_API":
            print(f"{args.status_prefix}_PUBLISH={result.status}")
            print(
                f"{args.status_prefix}_CHANGED_FILES="
                f"{','.join(result.changed_files)}"
            )
            print(f"{args.status_prefix}_COMMIT_SHA={result.commit_sha}")
        _write_github_output(args.github_output, result)
        return 2 if result.status == "MAIN_MOVED" else 0
    except Exception as exc:
        print(f"GITHUB_API_PUBLISH=ERROR ERROR_TYPE={type(exc).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
