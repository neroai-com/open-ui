#!/usr/bin/env python3
"""Offline unit tests for upstream_sync_report.py. No network sockets required."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import upstream_sync_report as report  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
             "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"},
    )
    return result.stdout.strip()


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class FakeResponse:
    def __init__(self, status: int, payload) -> None:
        self.status = status
        self._payload = payload

    def getcode(self) -> int:
        return self.status

    def read(self) -> bytes:
        if self._payload is None:
            return b"null"
        if isinstance(self._payload, (bytes, bytearray)):
            return bytes(self._payload)
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ScriptedOpener:
    """Return or raise a programmed result for each GitHub API call."""

    def __init__(self, handlers):
        self.handlers = list(handlers)
        self.calls = []

    def __call__(self, request, timeout=None):
        method = request.get_method()
        url = request.full_url
        self.calls.append((method, url))
        if not self.handlers:
            raise AssertionError(f"unexpected request {method} {url}")
        handler = self.handlers.pop(0)
        if isinstance(handler, Exception):
            raise handler
        status, payload = handler
        if status >= 400:
            raise urllib.error.HTTPError(
                url, status, "error", hdrs=None, fp=io.BytesIO(b"{}")
            )
        return FakeResponse(status, payload)


def _http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.github.com/repos/example/open-ui/issues",
        status,
        "error",
        hdrs=None,
        fp=io.BytesIO(b"{}"),
    )


class RepoFixture:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _git(self.root, "init", "-q")
        _git(self.root, "config", "user.name", "Test")
        _git(self.root, "config", "user.email", "test@example.com")
        _write(
            self.root / "guides" / "index.json",
            json.dumps({"apps": {}, "entries": {}, "images": {}}),
        )
        _write(self.root / "README.md", "start\n")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "initial")
        self.before = _git(self.root, "rev-parse", "HEAD")
        self.after = self.before

    def commit_all(self, message: str) -> str:
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", message)
        self.after = _git(self.root, "rev-parse", "HEAD")
        return self.after

    def close(self) -> None:
        self._tmp.cleanup()


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = RepoFixture()
        self.summary = self.repo.root / "step-summary.md"
        self.artifact = self.repo.root / "upstream-sync-report.md"

    def tearDown(self) -> None:
        self.repo.close()

    def _env(self, **overrides) -> dict:
        env = {
            "BEFORE_SHA": self.repo.before,
            "AFTER_SHA": self.repo.after,
            "GITHUB_REPOSITORY": "neroai-com/open-ui",
            "UPSTREAM_REPO": "21ar/open-ui",
            "ISSUE_LABEL": "upstream-sync",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "1",
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_WORKSPACE": str(self.repo.root),
            "UPSTREAM_SYNC_REPORT_PATH": str(self.artifact),
            "MERGE_OUTCOME": "success",
            "UPSTREAM_SHA": self.repo.after,
            "GH_TOKEN": "test-token",
            "GITHUB_API_URL": "https://api.github.com",
        }
        env.update(overrides)
        return env

    def test_no_change_run_writes_step_summary(self) -> None:
        code = report.run(self._env(), opener=ScriptedOpener([]))
        self.assertEqual(code, 0)
        text = self.summary.read_text(encoding="utf-8")
        self.assertIn("already up to date", text)
        self.assertIn("Upstream commits merged: 0", text)
        self.assertIn("Files: 0 added, 0 modified, 0 removed", text)
        self.assertIn("guides/index.json changed: no", text)
        self.assertIn("Swift snippets: 0 new, 0 updated", text)
        self.assertIn(f"`{self.repo.before[:12]}..{self.repo.after[:12]}`", text)
        self.assertEqual(text, self.artifact.read_text(encoding="utf-8"))

    def test_changes_without_swift_write_step_summary(self) -> None:
        _write(self.repo.root / "README.md", "changed\n")
        _write(
            self.repo.root / "guides" / "index.json",
            json.dumps(
                {
                    "apps": {"Demo": "guides/apps/demo/DESIGN.md"},
                    "entries": {},
                    "images": {},
                }
            ),
        )
        _write(self.repo.root / "guides" / "apps" / "demo" / "DESIGN.md", "# Demo\n")
        self.repo.commit_all("Add demo guide")

        opener = ScriptedOpener(
            [
                (201, {"name": "upstream-sync"}),
                (200, []),
                (201, {"number": 7, "html_url": "https://example.test/issues/7"}),
            ]
        )
        code = report.run(self._env(), opener=opener)
        self.assertEqual(code, 0)
        text = self.summary.read_text(encoding="utf-8")
        self.assertIn("merged 1 upstream commit(s)", text)
        self.assertIn("Upstream commits merged: 1", text)
        self.assertIn("Add demo guide", text)
        self.assertIn("guides/index.json changed: yes", text)
        self.assertIn("index `apps`: 1 new, 0 updated, 0 removed", text)
        self.assertIn("Swift snippets: 0 new, 0 updated", text)
        self.assertNotIn("### New Swift snippet files", text)
        self.assertIn("guides/apps/demo/DESIGN.md", text)

    def test_changes_with_swift_list_snippets(self) -> None:
        _write(self.repo.root / "Snippets" / "Hero.swift", "struct Hero {}\n")
        self.repo.commit_all("Add Hero snippet")
        _write(self.repo.root / "Snippets" / "Hero.swift", "struct Hero { var body: Int }\n")
        _write(self.repo.root / "Snippets" / "Card.swift", "struct Card {}\n")
        self.repo.commit_all("Update snippets")

        opener = ScriptedOpener(
            [
                (201, {"name": "upstream-sync"}),
                (200, []),
                (201, {"number": 8, "html_url": "https://example.test/issues/8"}),
            ]
        )
        code = report.run(self._env(), opener=opener)
        self.assertEqual(code, 0)
        text = self.summary.read_text(encoding="utf-8")
        self.assertIn("Swift snippets: 2 new, 0 updated", text)
        self.assertIn("### New Swift snippet files (2)", text)
        self.assertIn("`Snippets/Hero.swift`", text)
        self.assertIn("`Snippets/Card.swift`", text)
        self.assertIn("merged 2 upstream commit(s)", text)


class IssuePostingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = RepoFixture()
        _write(self.repo.root / "Snippets" / "Hero.swift", "struct Hero {}\n")
        self.repo.commit_all("Add Hero snippet")
        self.summary = self.repo.root / "step-summary.md"
        self.artifact = self.repo.root / "upstream-sync-report.md"

    def tearDown(self) -> None:
        self.repo.close()

    def _env(self, **overrides) -> dict:
        env = {
            "BEFORE_SHA": self.repo.before,
            "AFTER_SHA": self.repo.after,
            "GITHUB_REPOSITORY": "neroai-com/open-ui",
            "UPSTREAM_REPO": "21ar/open-ui",
            "ISSUE_LABEL": "upstream-sync",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "1",
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_WORKSPACE": str(self.repo.root),
            "UPSTREAM_SYNC_REPORT_PATH": str(self.artifact),
            "MERGE_OUTCOME": "success",
            "UPSTREAM_SHA": self.repo.after,
            "GH_TOKEN": "test-token",
            "GITHUB_API_URL": "https://api.github.com",
        }
        env.update(overrides)
        return env

    def _run_with_issue_status(self, status: int):
        opener = ScriptedOpener(
            [
                (201, {"name": "upstream-sync"}),
                _http_error(status),
            ]
        )
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            code = report.run(self._env(), opener=opener)
        return code, buf.getvalue()

    def test_http_403_warns_and_exits_zero(self) -> None:
        code, output = self._run_with_issue_status(403)
        self.assertEqual(code, 0)
        self.assertIn("::warning::", output)
        self.assertIn("Issue creation skipped", output)
        self.assertIn("HTTP 403", output)
        self.assertTrue(self.summary.read_text(encoding="utf-8"))

    def test_http_404_warns_and_exits_zero(self) -> None:
        code, output = self._run_with_issue_status(404)
        self.assertEqual(code, 0)
        self.assertIn("::warning::", output)
        self.assertIn("HTTP 404", output)

    def test_http_410_warns_and_exits_zero(self) -> None:
        code, output = self._run_with_issue_status(410)
        self.assertEqual(code, 0)
        self.assertIn("::warning::", output)
        self.assertIn("Issues are disabled or unavailable", output)
        self.assertIn("HTTP 410", output)

    def test_http_410_on_conflict_still_exits_zero_from_report_step(self) -> None:
        opener = ScriptedOpener(
            [
                (201, {"name": "upstream-sync"}),
                _http_error(410),
            ]
        )
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            code = report.run(
                self._env(MERGE_OUTCOME="failure", MERGE_STATUS="conflict"),
                opener=opener,
            )
        self.assertEqual(code, 0)
        self.assertIn("::warning::", buf.getvalue())
        summary = self.summary.read_text(encoding="utf-8")
        self.assertIn("FAILED (conflict)", summary)

    def test_http_500_fails_closed(self) -> None:
        code, output = self._run_with_issue_status(500)
        self.assertNotEqual(code, 0)
        self.assertIn("::error::", output)
        self.assertNotIn("::warning::Issue creation skipped", output)

    def test_http_502_fails_closed(self) -> None:
        code, output = self._run_with_issue_status(502)
        self.assertNotEqual(code, 0)
        self.assertIn("::error::", output)

    def test_network_error_fails_closed(self) -> None:
        opener = ScriptedOpener(
            [
                (201, {"name": "upstream-sync"}),
                urllib.error.URLError("timed out"),
            ]
        )
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            code = report.run(self._env(), opener=opener)
        self.assertNotEqual(code, 0)
        self.assertIn("::error::", buf.getvalue())

    def test_http_201_success_exits_zero(self) -> None:
        opener = ScriptedOpener(
            [
                (201, {"name": "upstream-sync"}),
                (200, []),
                (201, {"number": 12, "html_url": "https://example.test/issues/12"}),
            ]
        )
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            code = report.run(self._env(), opener=opener)
        self.assertEqual(code, 0)
        self.assertIn("Opened issue #12", buf.getvalue())
        self.assertNotIn("::warning::", buf.getvalue())

    def test_label_already_exists_then_creates_issue(self) -> None:
        opener = ScriptedOpener(
            [
                _http_error(422),
                (200, []),
                (201, {"number": 3, "html_url": "https://example.test/issues/3"}),
            ]
        )
        code = report.run(self._env(), opener=opener)
        self.assertEqual(code, 0)


class StatusParsingTests(unittest.TestCase):
    def test_issues_endpoint_maps_410_to_unavailable(self) -> None:
        def opener(request, timeout=None):
            raise _http_error(410)

        with self.assertRaises(report.IssuesUnavailable) as ctx:
            report.github_request(
                "GET",
                "/repos/neroai-com/open-ui/issues",
                token="t",
                api_url="https://api.github.com",
                opener=opener,
                issues_endpoint=True,
            )
        self.assertEqual(ctx.exception.status, 410)

    def test_non_issues_410_fails_closed(self) -> None:
        def opener(request, timeout=None):
            raise _http_error(410)

        with self.assertRaises(report.GitHubAPIError) as ctx:
            report.github_request(
                "POST",
                "/repos/neroai-com/open-ui/labels",
                token="t",
                api_url="https://api.github.com",
                body={"name": "upstream-sync"},
                opener=opener,
                issues_endpoint=False,
            )
        self.assertEqual(ctx.exception.status, 410)


if __name__ == "__main__":
    unittest.main()
