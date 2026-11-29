#!/usr/bin/env python3
"""watch_diff.py - 여러 URL 병렬 변화 감지 + 바뀐 줄 diff 요약기 (표준 라이브러리만)

지난 회차의 해시·본문을 baseline 으로 받아, 지금 페이지가 바뀌었는지 판정하고
바뀐 핵심 줄만 최대 N줄로 보여 준다. script·style 을 걷어낸 "본문 텍스트" 기준이라
광고 배너·해시태그 같은 잡음에 덜 흔들린다. 최대 10개 URL, 동시에 병렬로 본다.

Usage:
    python3 scripts/watch_diff.py https://a.example https://b.example
    python3 scripts/watch_diff.py https://a.example --baseline-json '{"https://a.example": {"hash": "abc123def456", "text": "old line"}}'
    python3 scripts/watch_diff.py https://a.example --baseline-file prev.json --max-diff-lines 10
    python3 scripts/watch_diff.py https://a.example --include-text --compact

출력(URL 하나당)
    url, final_url(리다이렉트 반영), status, ok, response_time_ms, title,
    hash(정규화 본문 SHA-256 앞 12자리), text_chars, text_lines,
    changed(true/false/null), diff{available, added_lines, removed_lines, truncated, lines},
    error, (--include-text 일 때만) text

baseline (선택)
    `{"url": {"hash": "abc123def456", "text": "..."}}` 또는 `{"url": "abc123def456"}`.
    text 는 문자열이나 줄 배열 모두 받는다. `{"pages": {...}}` 로 감싸도 된다.
    hash 만 있으면 changed 만 채우고 diff 는 available:false.
    text 까지 있으면 difflib.unified_diff 로 바뀐 줄(+/-)만 뽑는다.

종료 코드
    0 : 보고서를 만들었다(개별 URL 실패는 결과의 error 로 남는다)
    2 : 사용법 오류 - URL 없음, 10개 초과, 잘못된 URL, baseline/max-diff-lines 오류

지키는 선
    * GET 만 보낸다. 쿠키·토큰을 쓰지 않는다.
    * 응답 본문은 정규화 텍스트로만 쓰고, 원문 HTML 은 출력하지 않는다.
    * --include-text 는 baseline 을 만들기 위한 선택이며, 텍스트 상한(기본 6000자)을 넘으면
      잘라 내고 text_truncated:true 로 표시한다.
"""

import argparse
import difflib
import gzip
import hashlib
import html
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor

VERSION = "1.0"
TOOL = "watch_diff"
USER_AGENT = "strawberry-runner/1.0 (+https://github.com/buriburiyj/strawberry-runner)"

MAX_URLS = 10
MAX_WORKERS = 10
DEFAULT_TIMEOUT = 6.0
MAX_BYTES = 512 * 1024
HASH_CHARS = 12
TITLE_MAX_CHARS = 200
DIFF_LINE_MAX_CHARS = 300
TEXT_MAX_LINES = 2000
TEXT_MAX_CHARS = 200 * 1024
DEFAULT_TEXT_OUT = 6000
DEFAULT_MAX_DIFF_LINES = 20

TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
REMOVE_BLOCK_RE = re.compile(
    r"<(script|style|noscript|template|svg|iframe)\b[^>]*>.*?</\1\s*>", re.I | re.S
)
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
BLOCK_BREAK_RE = re.compile(
    r"</?(?:p|div|br|hr|li|ul|ol|dl|dt|dd|tr|td|th|table|thead|tbody|section|article|"
    r"header|footer|nav|main|aside|h[1-6]|pre|blockquote|form|figure|figcaption)\b[^>]*>",
    re.I,
)
TAG_RE = re.compile(r"<[^>]+>")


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


def _decompress(raw, encoding):
    encoding = (encoding or "").lower()
    if not raw:
        return raw
    try:
        if "gzip" in encoding:
            return gzip.decompress(raw)
        if "deflate" in encoding:
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:
        return raw
    return raw


def _charset(content_type):
    match = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", content_type or "", re.I)
    return match.group(1) if match else "utf-8"


def _decode(raw, content_type):
    try:
        return raw.decode(_charset(content_type), "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


def _title_from(text):
    match = TITLE_RE.search(text or "")
    if not match:
        return None
    return " ".join(html.unescape(match.group(1)).split())[:TITLE_MAX_CHARS].strip() or None


def normalize_url(raw):
    candidate = (raw or "").strip()
    if not candidate:
        raise ValueError("empty url")
    if "://" not in candidate:
        candidate = "https://" + candidate
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("url must start with http:// or https://: " + candidate)
    if not parsed.netloc:
        raise ValueError("url has no host: " + candidate)
    return candidate


def extract_text(document):
    """HTML 에서 script/style/주석을 걷어내고 줄 단위 본문 텍스트로 정규화한다."""
    text = REMOVE_BLOCK_RE.sub(" ", document or "")
    text = COMMENT_RE.sub(" ", text)
    text = BLOCK_BREAK_RE.sub("\n", text)
    text = TAG_RE.sub(" ", text)
    text = html.unescape(text)

    lines = []
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if line:
            lines.append(line[:DIFF_LINE_MAX_CHARS])
            if len(lines) >= TEXT_MAX_LINES:
                break
    joined = "\n".join(lines)
    if len(joined) > TEXT_MAX_CHARS:
        joined = joined[:TEXT_MAX_CHARS]
    return joined


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:HASH_CHARS]


def diff_summary(previous_text, current_text, max_lines):
    previous_lines = previous_text.splitlines()
    current_lines = current_text.splitlines()
    added = 0
    removed = 0
    picked = []
    for line in difflib.unified_diff(
        previous_lines, current_lines, fromfile="before", tofile="after", lineterm="", n=0
    ):
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
        else:
            continue
        if len(picked) < max_lines:
            picked.append(line[:DIFF_LINE_MAX_CHARS])
    return {
        "available": True,
        "added_lines": added,
        "removed_lines": removed,
        "truncated": (added + removed) > len(picked),
        "lines": picked,
    }


# ---------------------------------------------------------------------- fetch


def check_one(url, timeout=DEFAULT_TIMEOUT, baseline=None, include_text=False, text_out=DEFAULT_TEXT_OUT,
              max_diff_lines=DEFAULT_MAX_DIFF_LINES):
    started = time.monotonic()
    result = {
        "url": url,
        "final_url": url,
        "status": None,
        "ok": False,
        "response_time_ms": 0,
        "title": None,
        "hash": None,
        "text_chars": 0,
        "text_lines": 0,
        "changed": None,
        "diff": None,
        "error": None,
    }
    request = urllib.request.Request(
        url,
        method="GET",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
            "Accept-Encoding": "identity",
        },
    )
    body = b""
    headers = {}
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result["status"] = getattr(response, "status", None)
            result["final_url"] = response.geturl() or url
            headers = {name.lower(): value for name, value in response.headers.items()}
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as err:
        result["status"] = err.code
        try:
            result["final_url"] = err.geturl() or url
        except Exception:
            pass
        try:
            headers = {name.lower(): value for name, value in err.headers.items()}
        except Exception:
            headers = {}
        try:
            body = err.read(MAX_BYTES + 1)
        except Exception:
            body = b""
    except Exception as err:  # URLError, timeout, SSL ...
        result["error"] = _short_error(err)
        result["response_time_ms"] = int(round((time.monotonic() - started) * 1000))
        return result

    body = _decompress(body, headers.get("content-encoding"))[:MAX_BYTES]
    content_type = headers.get("content-type")
    document = _decode(body, content_type)
    text = extract_text(document)
    result["title"] = _title_from(document)
    result["hash"] = text_hash(text)
    result["text_chars"] = len(text)
    result["text_lines"] = len(text.splitlines())
    result["response_time_ms"] = int(round((time.monotonic() - started) * 1000))
    result["ok"] = result["status"] is not None and result["status"] < 400

    if baseline is not None:
        previous = baseline.get(url)
        if previous is not None:
            previous_hash = previous.get("hash")
            previous_text = previous.get("text")
            result["changed"] = None if previous_hash is None else (previous_hash != result["hash"])
            if previous_text is not None:
                result["diff"] = diff_summary(previous_text, text, max_diff_lines)
            else:
                result["diff"] = {
                    "available": False,
                    "reason": "baseline has no text",
                    "added_lines": None,
                    "removed_lines": None,
                    "truncated": False,
                    "lines": [],
                }
            if result["changed"] is None:
                result["changed"] = bool(result["diff"]["added_lines"] or result["diff"]["removed_lines"])

    if include_text:
        clipped = text[:text_out]
        result["text"] = clipped
        result["text_truncated"] = len(text) > len(clipped)

    return result


# ----------------------------------------------------------------- baseline io


def parse_baseline(raw_text, label):
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as err:
        raise ValueError("%s is not valid JSON: %s" % (label, err))
    if isinstance(data, dict) and isinstance(data.get("pages"), dict):
        data = data["pages"]
    if isinstance(data, dict) and isinstance(data.get("baselines"), dict):
        data = data["baselines"]
    if not isinstance(data, dict):
        raise ValueError("%s must be a JSON object: {\"url\": {\"hash\": \"...\", \"text\": \"...\"}}" % label)

    clean = {}
    for raw_url, value in data.items():
        if not isinstance(raw_url, str):
            continue
        try:
            url = normalize_url(raw_url)
        except ValueError:
            continue
        if isinstance(value, str):
            clean[url] = {"hash": value.strip() or None, "text": None}
            continue
        if not isinstance(value, dict):
            continue
        hash_value = value.get("hash") or value.get("sha") or value.get("digest")
        if hash_value is not None:
            hash_value = str(hash_value).strip()[:64] or None
        text_value = value.get("text")
        if isinstance(text_value, list):
            text_value = "\n".join(str(line) for line in text_value)
        if text_value is not None and not isinstance(text_value, str):
            text_value = None
        clean[url] = {"hash": hash_value, "text": text_value}
    return clean


# ------------------------------------------------------------------------ main


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="watch_diff.py",
        description="여러 URL 의 본문 변화를 지난 회차(baseline)와 비교해 바뀐 줄만 요약한다 (최대 10개).",
    )
    parser.add_argument("urls", nargs="*", help="점검할 URL 목록 (최대 10개)")
    parser.add_argument("--baseline-json", metavar="JSON", help="지난 회차 baseline JSON 문자열")
    parser.add_argument("--baseline-file", metavar="PATH", help="지난 회차 baseline JSON 파일")
    parser.add_argument(
        "--max-diff-lines",
        type=int,
        default=DEFAULT_MAX_DIFF_LINES,
        metavar="N",
        help="URL 하나당 보여 줄 바뀐 줄 수 (1~100, 기본 20)",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SEC", help="URL 하나당 타임아웃 초 (기본 6)"
    )
    parser.add_argument("--include-text", action="store_true", help="다음 baseline 용으로 정규화 텍스트를 함께 출력")
    parser.add_argument(
        "--text-chars",
        type=int,
        default=DEFAULT_TEXT_OUT,
        metavar="N",
        help="--include-text 로 넣을 텍스트 상한 글자 (100~20000, 기본 6000)",
    )
    parser.add_argument("--compact", action="store_true", help="JSON 을 한 줄로 출력")
    args = parser.parse_args(argv)

    if not args.urls:
        parser.error("at least one url is required")
    if len(args.urls) > MAX_URLS:
        parser.error("too many urls: %d (max %d)" % (len(args.urls), MAX_URLS))
    if not 1 <= args.max_diff_lines <= 100:
        parser.error("--max-diff-lines must be between 1 and 100")
    if not 0.5 <= args.timeout <= 60:
        parser.error("--timeout must be between 0.5 and 60 seconds")
    if not 100 <= args.text_chars <= 20000:
        parser.error("--text-chars must be between 100 and 20000")

    urls = []
    for raw in args.urls:
        try:
            urls.append(normalize_url(raw))
        except ValueError as err:
            parser.error(str(err))

    if args.baseline_json and args.baseline_file:
        parser.error("use either --baseline-json or --baseline-file, not both")

    baseline = None
    if args.baseline_json or args.baseline_file:
        try:
            if args.baseline_file:
                with open(args.baseline_file, "r", encoding="utf-8") as handle:
                    raw_baseline = handle.read()
                baseline = parse_baseline(raw_baseline, "baseline file")
            else:
                baseline = parse_baseline(args.baseline_json, "--baseline-json")
        except (OSError, ValueError) as err:
            parser.error("cannot read baseline: " + _short_error(err))

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    started = time.monotonic()
    workers = max(1, min(MAX_WORKERS, len(urls)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(
            pool.map(
                lambda url: check_one(
                    url,
                    timeout=args.timeout,
                    baseline=baseline,
                    include_text=args.include_text,
                    text_out=args.text_chars,
                    max_diff_lines=args.max_diff_lines,
                ),
                urls,
            )
        )
    elapsed_ms = int(round((time.monotonic() - started) * 1000))

    changed_values = [item["changed"] for item in results]
    report = {
        "ok": all(item["ok"] for item in results),
        "tool": TOOL,
        "version": VERSION,
        "count": len(results),
        "parallel": workers,
        "timeout_s": args.timeout,
        "max_diff_lines": args.max_diff_lines,
        "elapsed_ms": elapsed_ms,
        "results": results,
        "summary": {
            "ok_count": sum(1 for item in results if item["ok"]),
            "error_count": sum(1 for item in results if item["error"]),
            "http_error_count": sum(
                1 for item in results if item["status"] is not None and item["status"] >= 400
            ),
            "changed_count": sum(1 for value in changed_values if value is True),
            "unchanged_count": sum(1 for value in changed_values if value is False),
            "not_in_baseline_count": sum(1 for value in changed_values if value is None),
            "diff_available_count": sum(
                1 for item in results if item["diff"] and item["diff"].get("available")
            ),
            "baseline_supplied": baseline is not None,
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=None if args.compact else 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
