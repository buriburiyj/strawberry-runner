#!/usr/bin/env python3
"""free_ai_probe.py - 무료 AI·개발 서비스 빠른 생존 프로버 (표준 라이브러리만)

카드 없이 쓸 수 있는 주요 AI·개발 서비스의 공개 상태 페이지/API 를 병렬로 찔러
"지금 살아 있는지, 얼마나 빨리 답하는지, 무료 모델이 몇 개인지"를 한 덩어리 JSON 으로 낸다.
로그인·키 없이 공개 엔드포인트만 본다.

Usage:
    python3 scripts/free_ai_probe.py
    python3 scripts/free_ai_probe.py --extra https://example.com https://status.example.com
    python3 scripts/free_ai_probe.py --no-defaults --extra https://openrouter.ai/api/v1/models
    python3 scripts/free_ai_probe.py --compact

출력
    JSON 1개: ok, tool, count, elapsed_ms, free_models_total, results[], summary
    results[] 하나당: name, url, kind(model_catalog|text|site), status, ok, response_time_ms,
        title, models{total, free, free_ids[]} (모델 카탈로그일 때), note, error

판정
    * ok = 응답이 왔고 상태코드가 500 미만. 401/403 은 "서비스는 살아 있지만 인증이 필요"로 본다.
    * OpenRouter 계열 `/api/v1/models` 는 실제 응답에서 id 가 `:free` 로 끝나는 모델 수를 센다.

종료 코드
    0 : 보고서를 만들었다(개별 대상 실패는 results[].error 로 남는다)
    2 : 사용법 오류 - 대상 없음, 잘못된 URL, 대상 20개 초과
"""

import argparse
import gzip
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
TOOL = "free_ai_probe"
USER_AGENT = "strawberry-runner/1.0 (+https://github.com/buriburiyj/strawberry-runner)"

DEFAULT_TIMEOUT = 6.0
MAX_BYTES = 512 * 1024
MAX_CATALOG_BYTES = 4 * 1024 * 1024
MAX_TARGETS = 20
MAX_WORKERS = 12
MAX_FREE_IDS = 8
TITLE_MAX_CHARS = 120

TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)

DEFAULT_TARGETS = [
    {"name": "openrouter_models", "url": "https://openrouter.ai/api/v1/models", "kind": "model_catalog"},
    {"name": "github_api_zen", "url": "https://api.github.com/zen", "kind": "text"},
    {"name": "groq", "url": "https://groq.com", "kind": "site"},
    {"name": "google_ai_studio", "url": "https://aistudio.google.com", "kind": "site"},
    {"name": "huggingface", "url": "https://huggingface.co", "kind": "site"},
    {"name": "ebsai", "url": "https://ebsai.co.kr", "kind": "site"},
    {"name": "deepseek_api", "url": "https://api.deepseek.com", "kind": "site"},
    {"name": "mistral", "url": "https://mistral.ai", "kind": "site"},
]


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
    return " ".join(html.unescape(match.group(1)).split())[:TITLE_MAX_CHARS] or None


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


def classify(url, declared=None):
    """모델 카탈로그인지 URL 로 알아본다(테스트·--extra 도 같은 규칙)."""
    parsed = urllib.parse.urlparse(url)
    path = parsed.path.rstrip("/").lower()
    if path.endswith("/api/v1/models") or path.endswith("/v1/models") or path == "/models":
        return "model_catalog"
    if path == "/zen":
        return "text"
    return declared or "site"


def name_for(url):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "target").replace(".", "_")
    tail = parsed.path.strip("/").replace("/", "_")[:40]
    return host + ("_" + tail if tail else "")


def model_summary(payload):
    """OpenRouter 모델 카탈로그에서 총 모델 수와 :free 모델 수를 센다."""
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return None
    total = 0
    free_ids = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not isinstance(model_id, str):
            continue
        total += 1
        if model_id.endswith(":free"):
            free_ids.append(model_id)
    return {
        "total": total,
        "free": len(free_ids),
        "free_ids": free_ids[:MAX_FREE_IDS],
        "free_ids_omitted": max(0, len(free_ids) - MAX_FREE_IDS),
    }


# ---------------------------------------------------------------------- probe


def probe_one(target, timeout=DEFAULT_TIMEOUT):
    url = target["url"]
    kind = target["kind"]
    # OpenRouter 모델 카탈로그는 900KB 를 넘는다. 카탈로그만 상한을 크게 잡는다.
    byte_limit = MAX_CATALOG_BYTES if kind == "model_catalog" else MAX_BYTES
    started = time.monotonic()
    result = {
        "name": target["name"],
        "url": url,
        "kind": kind,
        "status": None,
        "ok": False,
        "response_time_ms": 0,
        "title": None,
        "models": None,
        "note": None,
        "error": None,
    }
    request = urllib.request.Request(
        url,
        method="GET",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/json;q=0.9,text/plain;q=0.8,*/*;q=0.7",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
            "Accept-Encoding": "identity",
        },
    )
    body = b""
    headers = {}
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result["status"] = getattr(response, "status", None)
            headers = {name.lower(): value for name, value in response.headers.items()}
            body = response.read(byte_limit + 1)
    except urllib.error.HTTPError as err:
        result["status"] = err.code
        try:
            headers = {name.lower(): value for name, value in err.headers.items()}
        except Exception:
            headers = {}
        try:
            body = err.read(byte_limit + 1)
        except Exception:
            body = b""
    except Exception as err:  # URLError, timeout, SSL ...
        result["error"] = _short_error(err)
        result["response_time_ms"] = int(round((time.monotonic() - started) * 1000))
        return result

    body = _decompress(body, headers.get("content-encoding"))[:byte_limit]
    content_type = headers.get("content-type") or ""
    document = _decode(body, content_type)
    result["response_time_ms"] = int(round((time.monotonic() - started) * 1000))
    result["ok"] = result["status"] is not None and result["status"] < 500
    result["title"] = _title_from(document)

    if "json" in content_type.lower() or document.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(document)
        except ValueError:
            payload = None
        if kind == "model_catalog" and payload is not None:
            summary = model_summary(payload)
            if summary is None:
                result["note"] = "JSON parsed but no models list"
            else:
                result["models"] = summary
                result["note"] = "%d free / %d models" % (summary["free"], summary["total"])
        elif payload is not None and kind == "text":
            text = payload.get("zen") if isinstance(payload, dict) else None
            result["note"] = text[:120] if isinstance(text, str) else "JSON ok"
        elif payload is None:
            result["note"] = "invalid JSON (read %d bytes)" % len(body)
    elif kind == "text":
        first = next((line.strip() for line in document.splitlines() if line.strip()), "")
        result["note"] = first[:120] or None
    elif result["title"]:
        result["note"] = result["title"]

    if result["status"] in (401, 403) and result["error"] is None:
        result["note"] = (result["note"] + " / " if result["note"] else "") + "auth required (alive)"
    return result


# ------------------------------------------------------------------------ main


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="free_ai_probe.py",
        description="무료 AI·개발 서비스의 공개 상태·API 엔드포인트를 병렬로 찔러 생존을 확인한다.",
    )
    parser.add_argument(
        "--extra",
        nargs="+",
        action="append",
        metavar="URL",
        help="기본 목록에 더할 URL (여러 번 쓸 수 있다)",
    )
    parser.add_argument("--no-defaults", action="store_true", help="기본 목록 없이 --extra 만 본다")
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SEC", help="대상 하나당 타임아웃 초 (기본 6)"
    )
    parser.add_argument("--compact", action="store_true", help="JSON 을 한 줄로 출력")
    args = parser.parse_args(argv)

    if not 0.5 <= args.timeout <= 60:
        parser.error("--timeout must be between 0.5 and 60 seconds")

    targets = []
    seen = set()
    if not args.no_defaults:
        for target in DEFAULT_TARGETS:
            targets.append(dict(target))
            seen.add(target["url"])
    for group in args.extra or []:
        for raw in group:
            try:
                url = normalize_url(raw)
            except ValueError as err:
                parser.error(str(err))
            if url in seen:
                continue
            targets.append({"name": name_for(url), "url": url, "kind": classify(url)})
            seen.add(url)

    if not targets:
        parser.error("no targets: give --extra URL or drop --no-defaults")
    if len(targets) > MAX_TARGETS:
        parser.error("too many targets: %d (max %d)" % (len(targets), MAX_TARGETS))

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    started = time.monotonic()
    workers = max(1, min(MAX_WORKERS, len(targets)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda target: probe_one(target, timeout=args.timeout), targets))

    free_total = sum((item.get("models") or {}).get("free", 0) for item in results)
    report = {
        "ok": any(item["ok"] for item in results),
        "tool": TOOL,
        "version": VERSION,
        "count": len(results),
        "parallel": workers,
        "timeout_s": args.timeout,
        "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
        "free_models_total": free_total,
        "results": results,
        "summary": {
            "ok_count": sum(1 for item in results if item["ok"]),
            "error_count": sum(1 for item in results if item["error"]),
            "http_error_count": sum(
                1 for item in results if item["status"] is not None and item["status"] >= 400
            ),
            "auth_required_count": sum(1 for item in results if item["status"] in (401, 403)),
            "model_catalogs": sum(1 for item in results if item["models"] is not None),
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=None if args.compact else 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
