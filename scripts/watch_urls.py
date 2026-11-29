#!/usr/bin/env python3
"""watch_urls.py - 여러 URL 병렬 상태·변화 점검기 (표준 라이브러리만)

링크·무료 서비스·내 사이트들을 한 번에 훑어 "살아 있는지, 뭐라고 답하는지,
지난번과 내용이 바뀌었는지"를 한 덩어리 JSON으로 낸다. 최대 15개, 동시에 병렬로 본다.

Usage:
    python3 scripts/watch_urls.py https://a.example https://b.example
    python3 scripts/watch_urls.py $(cat urls.txt) --timeout 8
    python3 scripts/watch_urls.py https://a.example --baseline prev.json
    python3 scripts/watch_urls.py https://a.example --compact

출력(URL 하나당)
    url, final_url(리다이렉트 반영), status, ok, response_time_ms,
    title(<title>), hash(본문 SHA-256 앞 12자리), bytes, content_type, error, changed

baseline (선택)
    지난 회차 해시를 담은 JSON 파일. `{"https://a.example": "abc123def456"}` 또는
    `{"hashes": {...}}` 모양 둘 다 받는다. 있으면 결과마다 changed(true/false/null)를 채운다.
    (null = baseline 에 그 URL 이 없음) - 스스로 파일을 저장하지는 않는다.

종료 코드
    0 : 보고서를 만들었다(개별 URL 실패는 결과의 error 로 남는다)
    2 : 사용법 오류 - URL 없음, 15개 초과, 잘못된 URL, baseline 파일을 못 읽음

지키는 선
    * GET 만 보낸다. 쿠키·토큰을 쓰지 않는다.
    * 본문은 해시·제목만 쓰고 저장하지 않는다. 출력에도 본문을 넣지 않는다.
    * 응답 본문 상한(기본 512KB)으로 큰 파일은 앞부분만 해시한다(그 사실을 truncated 로 표시).
"""

import argparse
import hashlib
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import gzip
import zlib
from concurrent.futures import ThreadPoolExecutor

VERSION = "1.0"
TOOL = "watch_urls"
USER_AGENT = "strawberry-runner/1.0 (+https://github.com/buriburiyj/strawberry-runner)"

MAX_URLS = 15
MAX_WORKERS = 8
DEFAULT_TIMEOUT = 10.0
MAX_BYTES = 512 * 1024
TITLE_MAX_CHARS = 200
HASH_CHARS = 12

TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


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
    return " ".join(match.group(1).split())[:TITLE_MAX_CHARS].strip() or None


def _normalize_url(raw):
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


# ----------------------------------------------------------------------- check


def check_one(url, timeout=DEFAULT_TIMEOUT, max_bytes=MAX_BYTES, baseline=None):
    started = time.monotonic()
    result = {
        "url": url,
        "final_url": url,
        "status": None,
        "ok": False,
        "response_time_ms": 0,
        "title": None,
        "hash": None,
        "bytes": 0,
        "content_type": None,
        "truncated": False,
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
            body = response.read(max_bytes + 1)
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
            body = err.read(max_bytes + 1)
        except Exception:
            body = b""
    except Exception as err:  # URLError, timeout, SSL ...
        result["error"] = _short_error(err)
        result["response_time_ms"] = int(round((time.monotonic() - started) * 1000))
        if baseline is not None:
            result["changed"] = None
        return result

    body = _decompress(body, headers.get("content-encoding"))
    result["truncated"] = len(body) > max_bytes
    body = body[:max_bytes]
    result["bytes"] = len(body)
    result["content_type"] = headers.get("content-type")
    result["hash"] = hashlib.sha256(body).hexdigest()[:HASH_CHARS]
    result["title"] = _title_from(_decode(body, result["content_type"]))
    result["response_time_ms"] = int(round((time.monotonic() - started) * 1000))
    result["ok"] = result["status"] is not None and result["status"] < 400
    if baseline is not None:
        previous = baseline.get(url)
        result["changed"] = None if previous is None else (previous != result["hash"])
    return result


# ------------------------------------------------------------------ baseline io


def load_baseline(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, dict) and isinstance(data.get("hashes"), dict):
        data = data["hashes"]
    if not isinstance(data, dict):
        raise ValueError("baseline must be a JSON object: {\"url\": \"hash12\"}")
    clean = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, str):
            clean[key.strip()] = value.strip()
    return clean


# ------------------------------------------------------------------------- main


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="watch_urls.py",
        description="여러 URL 을 병렬로 열어 상태·제목·본문 해시를 JSON 으로 낸다 (최대 15개).",
    )
    parser.add_argument("urls", nargs="*", help="점검할 URL 목록 (최대 15개)")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        metavar="SEC",
        help="URL 하나당 타임아웃 초 (기본 10)",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=MAX_BYTES,
        metavar="N",
        help="URL 하나당 읽을 본문 상한 바이트 (기본 524288)",
    )
    parser.add_argument(
        "--baseline",
        metavar="PATH",
        help="지난 회차 해시 JSON 파일 {url: hash12} - 주면 changed 를 채운다",
    )
    parser.add_argument("--compact", action="store_true", help="JSON 을 한 줄로 출력")
    args = parser.parse_args(argv)

    if not args.urls:
        parser.error("at least one url is required")
    if len(args.urls) > MAX_URLS:
        parser.error("too many urls: %d (max %d)" % (len(args.urls), MAX_URLS))
    if not 0.5 <= args.timeout <= 60:
        parser.error("--timeout must be between 0.5 and 60 seconds")
    if not 1024 <= args.max_bytes <= 4 * 1024 * 1024:
        parser.error("--max-bytes must be between 1024 and 4194304")

    urls = []
    for raw in args.urls:
        try:
            urls.append(_normalize_url(raw))
        except ValueError as err:
            parser.error(str(err))

    baseline = None
    if args.baseline:
        try:
            baseline = load_baseline(args.baseline)
        except Exception as err:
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
                lambda url: check_one(url, timeout=args.timeout, max_bytes=args.max_bytes, baseline=baseline),
                urls,
            )
        )
    elapsed_ms = int(round((time.monotonic() - started) * 1000))

    report = {
        "ok": all(item["ok"] for item in results),
        "tool": TOOL,
        "version": VERSION,
        "count": len(results),
        "parallel": workers,
        "timeout_s": args.timeout,
        "elapsed_ms": elapsed_ms,
        "results": results,
        "summary": {
            "ok_count": sum(1 for item in results if item["ok"]),
            "error_count": sum(1 for item in results if item["error"]),
            "http_error_count": sum(
                1 for item in results if item["status"] is not None and item["status"] >= 400
            ),
            "changed_count": (
                None
                if baseline is None
                else sum(1 for item in results if item.get("changed") is True)
            ),
            "baseline_supplied": baseline is not None,
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=None if args.compact else 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
