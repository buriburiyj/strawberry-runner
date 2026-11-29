#!/usr/bin/env python3
"""gh_pulse.py - GitHub 공개 레포·CI·릴리스 스캐너 (표준 라이브러리만, 토큰 없이)

`owner/repo` 를 주면 그 레포를, `owner` 만 주면 그 계정의 최근 수정 공개 레포 상위 N개를
GitHub 공개 REST API 로 훑어 최근 커밋·Actions 상태·최신 릴리스/태그·오픈 이슈·별 수를
한 덩어리 JSON 으로 낸다. 토큰을 쓰지 않으므로 시간당 60회 한도 안에서만 돈다.

Usage:
    python3 scripts/gh_pulse.py buriburiyj/strawberry-runner buriburiyj/buriburiyj.github.io
    python3 scripts/gh_pulse.py buriburiyj --limit 5
    python3 scripts/gh_pulse.py buriburiyj/strawberry-runner --commits 5 --compact

출력
    JSON 1개: ok, tool, api_base, requested, repos[], summary, rate_limit
    repos[] 하나당: target, full_name, url, description, stars, forks, open_issues,
        language, pushed_at, archived,
        commits[{sha(7자리), message, date}],
        actions{available, runs[{name, status, conclusion, branch, event, created_at, url}]},
        release{latest{tag, name, published_at, url} | null, tag{name, sha} | null},
        errors[{endpoint, status, message}]

동작 규칙
    * 인증 토큰을 쓰지 않는다. User-Agent: strawberry-runner 헤더를 반드시 붙인다.
    * 404·rate limit·타임아웃은 errors[] 에 적고 크래시하지 않는다. 한 레포가 실패해도 나머지는 계속.
    * 릴리스가 없으면(404) 태그를 대신 본다.

종료 코드
    0 : 보고서를 만들었다(개별 레포 실패는 repos[].errors 로 남는다)
    2 : 사용법 오류 - 대상 없음, 잘못된 owner/repo 형식, --limit/--commits 범위 오류
"""

import argparse
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

VERSION = "1.0"
TOOL = "gh_pulse"
USER_AGENT = "strawberry-runner"
DEFAULT_API_BASE = "https://api.github.com"
DEFAULT_LIMIT = 5
MAX_LIMIT = 10
DEFAULT_COMMITS = 3
MAX_COMMITS = 10
DEFAULT_RUNS = 2
DEFAULT_TIMEOUT = 5.0
DEFAULT_MAX_SECONDS = 25.0
MAX_WORKERS = 4
MESSAGE_MAX_CHARS = 120


# --------------------------------------------------------------------- helpers


def _short_error(err):
    reason = getattr(err, "reason", None)
    for candidate in (err, reason):
        if isinstance(candidate, (socket.timeout, TimeoutError)):
            return "timeout"
    if isinstance(err, urllib.error.URLError):
        if isinstance(reason, str) and reason:
            return "URLError: " + reason[:160]
        if reason is not None:
            name = type(reason).__name__
            text = str(reason)[:120]
            return "URLError: " + name + (": " + text if text else "")
        return "URLError"
    text = str(err)[:160]
    return type(err).__name__ + (": " + text if text else "")


def _one_line(text, limit=MESSAGE_MAX_CHARS):
    if not isinstance(text, str):
        return None
    cleaned = " ".join(text.split())
    return cleaned[:limit] if cleaned else None


def parse_target(raw):
    """'owner' 또는 'owner/repo' 를 검증해 dict 로 돌려준다."""
    candidate = (raw or "").strip().strip("/")
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if candidate.startswith(prefix):
            candidate = candidate[len(prefix):].strip("/")
            break
    parts = candidate.split("/")
    if len(parts) == 1:
        owner, repo = parts[0], None
    elif len(parts) == 2:
        owner, repo = parts
    else:
        raise ValueError("target must be 'owner' or 'owner/repo': " + raw)
    if not owner or owner.startswith("-") or owner.endswith("-") or len(owner) > 39:
        raise ValueError("bad owner: " + raw)
    for char in owner:
        if not (char.isalnum() or char == "-"):
            raise ValueError("bad owner: " + raw)
    if repo is not None:
        if not repo or repo in (".", "..") or len(repo) > 100:
            raise ValueError("bad repo: " + raw)
        for char in repo:
            if not (char.isalnum() or char in "._-"):
                raise ValueError("bad repo: " + raw)
    return {"owner": owner, "repo": repo}


# -------------------------------------------------------------------- http api


class Api(object):
    """공개 GitHub REST 호출. 상태·rate limit 을 기억하고 실패를 예외 대신 값으로 돌려준다."""

    def __init__(self, base, timeout, deadline):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.deadline = deadline
        self.rate_limit = {"limit": None, "remaining": None, "reset_at": None}
        self.requests = 0
        self._lock = threading.Lock()

    def _remember_rate(self, headers):
        if not headers:
            return
        limit = headers.get("x-ratelimit-limit")
        remaining = headers.get("x-ratelimit-remaining")
        reset = headers.get("x-ratelimit-reset")
        with self._lock:
            if limit and limit.isdigit():
                self.rate_limit["limit"] = int(limit)
            if remaining and remaining.isdigit():
                seen = int(remaining)
                if self.rate_limit["remaining"] is None or seen < self.rate_limit["remaining"]:
                    self.rate_limit["remaining"] = seen
            if reset and reset.isdigit():
                try:
                    self.rate_limit["reset_at"] = time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(reset))
                    )
                except (OverflowError, OSError, ValueError):
                    pass

    def get(self, path):
        """(status, data, error_entry) - error_entry 는 실패일 때만 dict."""
        if time.monotonic() > self.deadline:
            return None, None, {"endpoint": path, "status": None, "message": "deadline_exceeded"}
        request = urllib.request.Request(
            self.base + path,
            method="GET",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with self._lock:
            self.requests += 1
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = getattr(response, "status", None)
                headers = {name.lower(): value for name, value in response.headers.items()}
                self._remember_rate(headers)
                raw = response.read(2 * 1024 * 1024 + 1)
                try:
                    return status, json.loads(raw.decode("utf-8", "replace")), None
                except ValueError:
                    return status, None, {"endpoint": path, "status": status, "message": "invalid_json"}
        except urllib.error.HTTPError as err:
            status = err.code
            headers = {}
            try:
                headers = {name.lower(): value for name, value in err.headers.items()}
            except Exception:
                pass
            self._remember_rate(headers)
            message = None
            try:
                parsed = json.loads(err.read(64 * 1024).decode("utf-8", "replace"))
                message = _one_line(parsed.get("message"))
            except Exception:
                message = None
            if status in (403, 429) and self.rate_limit.get("remaining") == 0:
                message = "rate limited (reset %s)" % (self.rate_limit.get("reset_at") or "?")
            return status, None, {
                "endpoint": path,
                "status": status,
                "message": message or ("HTTP %d" % status),
            }
        except Exception as err:
            return None, None, {"endpoint": path, "status": None, "message": _short_error(err)}


# ------------------------------------------------------------------ repo shape


def _repo_meta(item):
    return {
        "full_name": item.get("full_name"),
        "url": item.get("html_url"),
        "description": _one_line(item.get("description"), 160),
        "stars": item.get("stargazers_count"),
        "forks": item.get("forks_count"),
        "open_issues": item.get("open_issues_count"),
        "language": item.get("language"),
        "pushed_at": item.get("pushed_at"),
        "archived": item.get("archived"),
        "default_branch": item.get("default_branch"),
    }


def _commits(api, full_name, count, errors):
    status, data, error = api.get("/repos/%s/commits?per_page=%d" % (full_name, count))
    if error:
        errors.append(error)
        return []
    if not isinstance(data, list):
        errors.append({"endpoint": "commits", "status": status, "message": "unexpected_shape"})
        return []
    commits = []
    for entry in data[:count]:
        inner = entry.get("commit") or {}
        author = inner.get("author") or {}
        commits.append(
            {
                "sha": (entry.get("sha") or "")[:7],
                "message": _one_line(inner.get("message"), 100),
                "date": author.get("date"),
            }
        )
    return commits


def _actions(api, full_name, count, errors):
    status, data, error = api.get("/repos/%s/actions/runs?per_page=%d" % (full_name, count))
    if error:
        if error.get("status") == 404:
            return {"available": False, "runs": [], "note": "actions not available"}
        errors.append(error)
        return {"available": None, "runs": []}
    runs = []
    for entry in ((data or {}).get("workflow_runs") or [])[:count]:
        runs.append(
            {
                "name": _one_line(entry.get("name"), 60),
                "status": entry.get("status"),
                "conclusion": entry.get("conclusion"),
                "branch": entry.get("head_branch"),
                "event": entry.get("event"),
                "created_at": entry.get("created_at"),
                "url": entry.get("html_url"),
            }
        )
    return {"available": True, "runs": runs}


def _release(api, full_name, errors):
    status, data, error = api.get("/repos/%s/releases/latest" % full_name)
    if error is None and isinstance(data, dict):
        return {
            "latest": {
                "tag": data.get("tag_name"),
                "name": _one_line(data.get("name"), 80),
                "published_at": data.get("published_at"),
                "url": data.get("html_url"),
            },
            "tag": None,
        }
    if error and error.get("status") != 404:
        errors.append(error)

    status, data, error = api.get("/repos/%s/tags?per_page=1" % full_name)
    tag = None
    if error:
        if error.get("status") != 404:
            errors.append(error)
    elif isinstance(data, list) and data:
        first = data[0] or {}
        sha = (first.get("commit") or {}).get("sha") or ""
        tag = {"name": first.get("name"), "sha": sha[:7] or None}
    return {"latest": None, "tag": tag}


# ------------------------------------------------------------------- resolving


def resolve_targets(api, targets, limit):
    """대상 목록 -> [{target, meta}] 또는 [{target, error}] (네트워크 호출)."""
    resolved = []
    for target in targets:
        if target["repo"]:
            label = "%s/%s" % (target["owner"], target["repo"])
            status, data, error = api.get("/repos/%s/%s" % (target["owner"], target["repo"]))
            if error or not isinstance(data, dict):
                resolved.append(
                    {
                        "target": label,
                        "error": error or {"endpoint": "repo", "status": status, "message": "not_found"},
                    }
                )
                continue
            resolved.append({"target": label, "meta": _repo_meta(data)})
            continue

        status, data, error = api.get(
            "/users/%s/repos?sort=updated&per_page=%d" % (target["owner"], limit)
        )
        if error or not isinstance(data, list):
            resolved.append(
                {
                    "target": target["owner"],
                    "error": error
                    or {"endpoint": "repos", "status": status, "message": "unexpected_shape"},
                }
            )
            continue
        for item in data[:limit]:
            label = item.get("full_name") or target["owner"]
            resolved.append({"target": label, "meta": _repo_meta(item)})
    return resolved


def build_record(api, entry, commits_count, runs_count):
    if "error" in entry:
        return {"target": entry["target"], "errors": [entry["error"]]}
    record = {"target": entry["target"]}
    record.update(entry["meta"])
    errors = []
    full_name = record.get("full_name") or entry["target"]
    record["commits"] = _commits(api, full_name, commits_count, errors)
    record["actions"] = _actions(api, full_name, runs_count, errors)
    record["release"] = _release(api, full_name, errors)
    record["errors"] = errors
    return record


# ------------------------------------------------------------------------ main


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="gh_pulse.py",
        description="GitHub 공개 레포의 최근 커밋·Actions·릴리스·이슈·별 수를 JSON 으로 요약한다.",
    )
    parser.add_argument("targets", nargs="*", help="owner 또는 owner/repo (여러 개 가능)")
    parser.add_argument(
        "--limit", type=int, default=DEFAULT_LIMIT, metavar="N", help="owner 당 최근 레포 수 (1~10, 기본 5)"
    )
    parser.add_argument(
        "--commits", type=int, default=DEFAULT_COMMITS, metavar="N", help="레포 당 최근 커밋 수 (1~10, 기본 3)"
    )
    parser.add_argument(
        "--runs", type=int, default=DEFAULT_RUNS, metavar="N", help="레포 당 최근 Actions 실행 수 (1~10, 기본 2)"
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SEC", help="API 요청 하나당 타임아웃 초 (기본 5)"
    )
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=DEFAULT_MAX_SECONDS,
        metavar="SEC",
        help="전체 수집 예산 초 (기본 25, 넘으면 남은 호출을 건너뛴다)",
    )
    parser.add_argument(
        "--api-base", default=DEFAULT_API_BASE, metavar="URL", help="GitHub API 주소 (기본 https://api.github.com)"
    )
    parser.add_argument("--compact", action="store_true", help="JSON 을 한 줄로 출력")
    args = parser.parse_args(argv)

    if not args.targets:
        parser.error("at least one target is required (owner or owner/repo)")
    if not 1 <= args.limit <= MAX_LIMIT:
        parser.error("--limit must be between 1 and %d" % MAX_LIMIT)
    if not 1 <= args.commits <= MAX_COMMITS:
        parser.error("--commits must be between 1 and %d" % MAX_COMMITS)
    if not 1 <= args.runs <= 10:
        parser.error("--runs must be between 1 and 10")
    if not 0.5 <= args.timeout <= 30:
        parser.error("--timeout must be between 0.5 and 30 seconds")
    if not 1 <= args.max_seconds <= 120:
        parser.error("--max-seconds must be between 1 and 120")
    if not args.api_base.startswith(("http://", "https://")):
        parser.error("--api-base must start with http:// or https://")

    targets = []
    for raw in args.targets:
        try:
            targets.append(parse_target(raw))
        except ValueError as err:
            parser.error(str(err))

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    started = time.monotonic()
    api = Api(args.api_base, args.timeout, started + args.max_seconds)

    # 1) owner/repo 해석은 대상 단위로 병렬(owner 하나가 여러 레포를 낳는다).
    with ThreadPoolExecutor(max_workers=max(1, min(MAX_WORKERS, len(targets)))) as pool:
        groups = list(pool.map(lambda target: resolve_targets(api, [target], args.limit), targets))
    entries = [entry for group in groups for entry in group]

    # 2) 레포별 세부(커밋·Actions·릴리스)는 레포 단위로 병렬.
    with ThreadPoolExecutor(max_workers=max(1, min(MAX_WORKERS, len(entries) or 1))) as pool:
        repos = list(
            pool.map(lambda entry: build_record(api, entry, args.commits, args.runs), entries)
        )

    unresolved = [record for record in repos if record.get("full_name") is None]
    resolved = [record for record in repos if record.get("full_name") is not None]
    summary = {
        "requested": len(targets),
        "repos": len(repos),
        "resolved": len(resolved),
        "failed": len(unresolved),
        "with_errors": sum(1 for record in resolved if record.get("errors")),
        "commits": sum(len(record.get("commits") or []) for record in resolved),
        "workflow_runs": sum(
            len((record.get("actions") or {}).get("runs") or []) for record in resolved
        ),
        "with_release": sum(1 for record in resolved if (record.get("release") or {}).get("latest")),
        "with_tag": sum(1 for record in resolved if (record.get("release") or {}).get("tag")),
    }
    report = {
        "ok": not unresolved,
        "tool": TOOL,
        "version": VERSION,
        "api_base": api.base,
        "requested": [("%s/%s" % (t["owner"], t["repo"])) if t["repo"] else t["owner"] for t in targets],
        "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
        "http_requests": api.requests,
        "rate_limit": api.rate_limit,
        "repos": repos,
        "summary": summary,
    }
    print(json.dumps(report, ensure_ascii=False, indent=None if args.compact else 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
