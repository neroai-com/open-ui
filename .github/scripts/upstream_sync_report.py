#!/usr/bin/env python3
"""Build the upstream-sync diff report and optionally open/update a GitHub issue.

Stdlib only. Designed for the fork's scheduled upstream-sync workflow:
always write the markdown report to $GITHUB_STEP_SUMMARY, then try to
file an issue when the sync failed or notable catalog/snippet changes
landed. HTTP 403/404/410 from the Issues API are treated as "Issues
disabled or unavailable": emit a GitHub Actions warning and exit 0.
Any other API or network failure exits non-zero.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, MutableMapping, Optional

ISSUES_UNAVAILABLE_STATUSES = frozenset({403, 404, 410})
DEFAULT_REPORT_PATH = "upstream-sync-report.md"
Opener = Callable[..., Any]


class IssuesUnavailable(Exception):
    """GitHub Issues API returned 403, 404, or 410."""

    def __init__(self, status: int, detail: str = "") -> None:
        self.status = status
        super().__init__(detail or f"HTTP {status}")


class GitHubAPIError(Exception):
    """GitHub API or transport failure that must fail the job."""

    def __init__(self, detail: str, status: Optional[int] = None) -> None:
        self.status = status
        super().__init__(detail)


def git(*args: str, check: bool = True, cwd: Optional[str] = None) -> str:
    result = subprocess.run(
        ["git", *args], capture_output=True, text=True, cwd=cwd
    )
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout


def load_index(sha: str, cwd: Optional[str] = None) -> dict:
    result = subprocess.run(
        ["git", "show", f"{sha}:guides/index.json"],
        capture_output=True,
        cwd=cwd,
    )
    if result.returncode:
        return {}
    try:
        data = json.loads(result.stdout)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _section_diff(before: Mapping, after: Mapping, name: str):
    previous = before.get(name, {}) or {}
    current = after.get(name, {}) or {}
    if not isinstance(previous, dict):
        previous = {}
    if not isinstance(current, dict):
        current = {}
    new = sorted(k for k in current if k not in previous)
    updated = sorted(k for k in current if k in previous and current[k] != previous[k])
    gone = sorted(k for k in previous if k not in current)
    return current, new, updated, gone


def collect_diff(before: str, after: str, cwd: Optional[str] = None) -> dict:
    changed_files: list[list[str]] = []
    if before != after:
        for line in git(
            "diff", "--name-status", "-M", f"{before}..{after}", cwd=cwd
        ).splitlines():
            parts = line.split("\t")
            if parts:
                changed_files.append(parts)

    added = [p[-1] for p in changed_files if p and p[0].startswith("A")]
    modified = [p[-1] for p in changed_files if p and p[0].startswith("M")]
    removed = [p[-1] for p in changed_files if p and p[0].startswith("D")]
    new_swift = [p for p in added if p.endswith(".swift")]
    mod_swift = [p for p in modified if p.endswith(".swift")]
    new_guides = [
        p for p in added if p.startswith("guides/") and p.endswith("DESIGN.md")
    ]

    index_before, index_after = load_index(before, cwd=cwd), load_index(after, cwd=cwd)
    index_changed = any(p[-1] == "guides/index.json" for p in changed_files if p)
    sections = {
        name: _section_diff(index_before, index_after, name)
        for name in ("apps", "entries", "images")
    }

    commits: list[str] = []
    if before != after:
        commits = git(
            "log", "--no-merges", "--format=%h %s", f"{before}..{after}", cwd=cwd
        ).splitlines()

    return {
        "changed_files": changed_files,
        "added": added,
        "modified": modified,
        "removed": removed,
        "new_swift": new_swift,
        "mod_swift": mod_swift,
        "new_guides": new_guides,
        "index_changed": index_changed,
        "sections": sections,
        "commits": commits,
    }


def render_report(
    *,
    before: str,
    after: str,
    upstream: str,
    run_url: str,
    upstream_sha: str,
    failed: bool,
    status: str,
    diff: Mapping,
) -> str:
    commits = list(diff["commits"])
    added = list(diff["added"])
    modified = list(diff["modified"])
    removed = list(diff["removed"])
    new_swift = list(diff["new_swift"])
    mod_swift = list(diff["mod_swift"])
    new_guides = list(diff["new_guides"])
    sections = diff["sections"]

    lines = [
        f"## Upstream sync: {upstream}",
        "",
        f"- Run: {run_url}",
        f"- Before: `{before[:12]}`  →  After: `{after[:12]}`  (upstream `{upstream_sha[:12]}`)",
        f"- Commit range: `{before[:12]}..{after[:12]}`",
    ]
    if failed:
        lines.append(f"- **Result: FAILED ({status}). Manual sync needed.**")
        lines.append(f"- Upstream commits merged: {len(commits)}")
    elif before == after:
        lines.append("- Result: already up to date; nothing merged.")
        lines.append("- Upstream commits merged: 0")
    else:
        lines.append(f"- Result: merged {len(commits)} upstream commit(s).")
        lines.append(f"- Upstream commits merged: {len(commits)}")
    lines.append(
        f"- Files: {len(added)} added, {len(modified)} modified, {len(removed)} removed"
    )
    lines.append(
        f"- guides/index.json changed: {'yes' if diff['index_changed'] else 'no'}"
    )
    for name, (mapping, new, updated, gone) in sections.items():
        lines.append(
            f"- index `{name}`: {len(new)} new, {len(updated)} updated, "
            f"{len(gone)} removed (total {len(mapping)})"
        )
    lines.append(f"- Swift snippets: {len(new_swift)} new, {len(mod_swift)} updated")
    lines.append(f"- New guide DESIGN.md files: {len(new_guides)}")

    detail: list[str] = []
    if commits:
        detail.append("### Upstream commits")
        detail += [f"- {c}" for c in commits[:40]]
        if len(commits) > 40:
            detail.append(f"- … and {len(commits) - 40} more")
        detail.append("")
    elif before == after and not failed:
        detail.append("### Upstream commits")
        detail.append("- (none)")
        detail.append("")

    def entry_line(section: str, key: str, mapping: Mapping) -> str:
        path = mapping.get(key, "")
        return f"- `{section}:{key}` → `{path}`"

    for name, (mapping, new, updated, gone) in sections.items():
        if new:
            detail.append(f"### New `{name}` entries ({len(new)})")
            detail += [entry_line(name, k, mapping) for k in new[:150]]
            if len(new) > 150:
                detail.append(f"- … and {len(new) - 150} more")
            detail.append("")
        if updated and name != "images":
            detail.append(f"### Updated `{name}` entries ({len(updated)})")
            detail += [entry_line(name, k, mapping) for k in updated[:60]]
            if len(updated) > 60:
                detail.append(f"- … and {len(updated) - 60} more")
            detail.append("")
    if new_swift:
        detail.append(f"### New Swift snippet files ({len(new_swift)})")
        detail += [f"- `{p}`" for p in new_swift[:150]]
        detail.append("")
    if mod_swift:
        detail.append(f"### Updated Swift snippet files ({len(mod_swift)})")
        detail += [f"- `{p}`" for p in mod_swift[:60]]
        detail.append("")
    if new_guides:
        detail.append(f"### New guide pages ({len(new_guides)})")
        detail += [f"- `{p}`" for p in new_guides[:80]]
        if len(new_guides) > 80:
            detail.append(f"- … and {len(new_guides) - 80} more")
        detail.append("")
    detail.append(
        "_Reference only: upstream has no LICENSE file. Use patterns/motion as "
        "reference and implement with original Mamile tokens and assets._"
    )
    return "\n".join(lines + [""] + detail) + "\n"


def write_report(summary: str, env: Mapping[str, str]) -> None:
    summary_path = env.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(summary)
    report_path = env.get("UPSTREAM_SYNC_REPORT_PATH") or DEFAULT_REPORT_PATH
    with open(report_path, "w", encoding="utf-8") as handle:
        handle.write(summary)
    print(summary, end="" if summary.endswith("\n") else "\n")


def github_request(
    method: str,
    path: str,
    *,
    token: str,
    api_url: str,
    body: Optional[dict] = None,
    opener: Optional[Opener] = None,
    issues_endpoint: bool = False,
) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        api_url.rstrip("/") + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request) as response:
            status = int(getattr(response, "status", None) or response.getcode())
            raw = response.read() or b"null"
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        detail = f"HTTP {status} {exc.reason} for {method} {path}"
        if issues_endpoint and status in ISSUES_UNAVAILABLE_STATUSES:
            raise IssuesUnavailable(status, detail) from exc
        raise GitHubAPIError(detail, status=status) from exc
    except urllib.error.URLError as exc:
        raise GitHubAPIError(f"Network error for {method} {path}: {exc.reason}") from exc
    except OSError as exc:
        raise GitHubAPIError(f"Network error for {method} {path}: {exc}") from exc

    if not (200 <= status < 300):
        detail = f"HTTP {status} for {method} {path}"
        if issues_endpoint and status in ISSUES_UNAVAILABLE_STATUSES:
            raise IssuesUnavailable(status, detail)
        raise GitHubAPIError(detail, status=status)

    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GitHubAPIError(f"Invalid JSON from {method} {path}") from exc


def ensure_label(
    *,
    repo: str,
    label: str,
    token: str,
    api_url: str,
    opener: Optional[Opener] = None,
) -> None:
    try:
        github_request(
            "POST",
            f"/repos/{repo}/labels",
            token=token,
            api_url=api_url,
            body={
                "name": label,
                "color": "0e8a16",
                "description": "Changes synced from 21ar/open-ui upstream",
            },
            opener=opener,
            issues_endpoint=False,
        )
    except GitHubAPIError as exc:
        # 422: label already exists. 403/410: Issues/labels unavailable; the
        # subsequent Issues call will classify 403/404/410 if needed.
        if exc.status in {403, 410, 422}:
            print(f"label exists or could not be created: {exc}")
            return
        raise


def issue_title(
    *,
    failed: bool,
    status: str,
    upstream: str,
    new_index_entries: int,
    new_swift: list,
    new_guides: list,
) -> str:
    if failed:
        return f"Upstream sync failed ({status}): manual sync with {upstream} needed"
    bits = []
    if new_index_entries:
        noun = "y" if new_index_entries == 1 else "ies"
        bits.append(f"{new_index_entries} new index entr{noun}")
    if new_swift:
        bits.append(
            f"{len(new_swift)} new Swift snippet{'s' if len(new_swift) != 1 else ''}"
        )
    if not bits and new_guides:
        bits.append(
            f"{len(new_guides)} new guide page{'s' if len(new_guides) != 1 else ''}"
        )
    return "Upstream sync: " + ", ".join(bits) + f" from {upstream}"


def post_or_update_issue(
    *,
    repo: str,
    label: str,
    token: str,
    api_url: str,
    title: str,
    body: str,
    failed: bool,
    opener: Optional[Opener] = None,
) -> str:
    ensure_label(
        repo=repo, label=label, token=token, api_url=api_url, opener=opener
    )
    issues = github_request(
        "GET",
        f"/repos/{repo}/issues?state=open&labels={label}&per_page=50",
        token=token,
        api_url=api_url,
        opener=opener,
        issues_endpoint=True,
    ) or []
    issues = [item for item in issues if isinstance(item, dict) and "pull_request" not in item]
    match = None
    for item in issues:
        item_title = item.get("title") or ""
        if failed and item_title.startswith("Upstream sync failed"):
            match = item
            break
        if not failed and item_title.startswith("Upstream sync:"):
            match = item
            break
    if match:
        number = match["number"]
        github_request(
            "POST",
            f"/repos/{repo}/issues/{number}/comments",
            token=token,
            api_url=api_url,
            body={"body": body},
            opener=opener,
            issues_endpoint=True,
        )
        github_request(
            "PATCH",
            f"/repos/{repo}/issues/{number}",
            token=token,
            api_url=api_url,
            body={"title": title},
            opener=opener,
            issues_endpoint=True,
        )
        return f"Updated issue #{number}: {match.get('html_url', '')}"
    created = github_request(
        "POST",
        f"/repos/{repo}/issues",
        token=token,
        api_url=api_url,
        body={"title": title, "body": body, "labels": [label]},
        opener=opener,
        issues_endpoint=True,
    )
    return f"Opened issue #{created['number']}: {created.get('html_url', '')}"


def should_file_issue(failed: bool, diff: Mapping) -> bool:
    new_index_entries = sum(len(section[1]) for section in diff["sections"].values())
    notable = bool(new_index_entries or diff["new_swift"] or diff["new_guides"])
    return failed or notable


def run(env: Optional[MutableMapping[str, str]] = None, opener: Optional[Opener] = None) -> int:
    env = env if env is not None else os.environ
    before = env["BEFORE_SHA"]
    after = env.get("AFTER_SHA") or before
    repo = env["GITHUB_REPOSITORY"]
    upstream = env["UPSTREAM_REPO"]
    label = env.get("ISSUE_LABEL") or "upstream-sync"
    server = env.get("GITHUB_SERVER_URL") or "https://github.com"
    run_id = env.get("GITHUB_RUN_ID") or "0"
    run_url = f"{server}/{repo}/actions/runs/{run_id}"
    failed = env.get("MERGE_OUTCOME") != "success"
    status = env.get("MERGE_STATUS") or ("ok" if not failed else "failed")
    cwd = env.get("GITHUB_WORKSPACE") or None

    diff = collect_diff(before, after, cwd=cwd)
    summary = render_report(
        before=before,
        after=after,
        upstream=upstream,
        run_url=run_url,
        upstream_sha=env.get("UPSTREAM_SHA") or "",
        failed=failed,
        status=status,
        diff=diff,
    )
    write_report(summary, env)

    if not should_file_issue(failed, diff):
        print("No new index entries or Swift snippets; no issue needed.")
        return 0

    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or ""
    api_url = env.get("GITHUB_API_URL") or "https://api.github.com"
    new_index_entries = sum(len(section[1]) for section in diff["sections"].values())
    title = issue_title(
        failed=failed,
        status=status,
        upstream=upstream,
        new_index_entries=new_index_entries,
        new_swift=list(diff["new_swift"]),
        new_guides=list(diff["new_guides"]),
    )
    try:
        message = post_or_update_issue(
            repo=repo,
            label=label,
            token=token,
            api_url=api_url,
            title=title,
            body=summary,
            failed=failed,
            opener=opener,
        )
        print(message)
        return 0
    except IssuesUnavailable as exc:
        print(
            "::warning::Issue creation skipped because GitHub Issues are "
            f"disabled or unavailable (HTTP {exc.status})."
        )
        return 0
    except GitHubAPIError as exc:
        print(f"::error::GitHub API request failed while filing the upstream-sync issue: {exc}")
        return 1
    except Exception as exc:
        print(f"::error::Unexpected error filing the upstream-sync issue: {exc}")
        return 1


def main() -> None:
    try:
        code = run()
    except Exception as exc:
        print(f"::error::Upstream sync report failed: {exc}")
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
