#!/usr/bin/env python3
"""site_inspect.py - 사이트 기술 조사·정찰기 (표준 라이브러리만)

한 URL을 실제로 열어서 "이 사이트는 무엇으로 만들어졌고, 어디로 요청을 보내는가"를
한 덩어리 JSON으로 뽑는다. 소스코드를 직접 받아 보는 조사의 첫 단계용.

Usage:
    python3 scripts/site_inspect.py https://example.com
    python3 scripts/site_inspect.py https://example.com --max-js 5
    python3 scripts/site_inspect.py https://example.com --max-js 0 --timeout 8 --compact

수집하는 것
  * 최종 URL(리다이렉트 반영), 상태코드, 응답 시간(ms)
  * 주요 헤더: server, x-powered-by, content-security-policy, content-type,
    x-frame-options, cache-control, set-cookie(이름만 - 값은 절대 출력하지 않는다)
  * /robots.txt 존재 여부와 Disallow 경로 요약('*' 그룹 기준), Sitemap, Crawl-delay
  * HTML: <title>, 주석(<!-- ... -->), <script src>, <link href>, 인라인 스크립트 수
  * 인라인 스크립트 + 상위 N개 JS 파일에서 정규식으로 뽑은
    API 경로('/api/...'), fetch(...) 대상, axios(...)/axios.get(...) 대상, 절대 https URL

출력 / 종료 코드
  * stdout: JSON 하나. "ok" 는 2xx/3xx 로 답했는지. 응답 실패·4xx/5xx 는 "ok": false 와
    error(또는 http_error·status)로 남는다.
  * exit 0 : 보고서를 만들었다(대상 사이트의 성공·실패와 무관, "ok" 가 그 결과를 말한다)
  * exit 2 : 사용법 오류(URL 없음/형식 오류, --max-js 범위 밖 등) - 아무것도 요청하지 않는다

지키는 선
  * 토큰·쿠키 값을 출력하지 않는다(set-cookie 는 이름만).
  * GET 만 보낸다. 폼 전송·로그인·state 를 바꾸는 요청은 하지 않는다.
  * 응답 본문 상한(HTML 512KB, JS 400KB)과 전체 시간 예산(55초)을 넘기면 멈추고 표시한다.
  * Cloudflare 가 Python-urllib 기본 UA 를 1010 으로 막으므로 식별 가능한 UA 를 쓴다.
"""

import argparse
import gzip
import json
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser

VERSION = "1.0"
TOOL = "site_inspect"
USER_AGENT = "strawberry-runner/1.0 (+https://github.com/buriburiyj/strawberry-runner)"

DEFAULT_TIMEOUT = 15.0
MAX_HTML_BYTES = 512 * 1024
MAX_JS_BYTES = 400 * 1024
MAX_JS_FILES = 5
MAX_TOTAL_SECONDS = 55.0
MAX_INLINE_BYTES = 300 * 1024

# 목록 상한 - execute.py 가 stdout 을 16KB 에서 자르므로 여기서 먼저 줄인다.
CAPS = {
    "comments": 10,
    "scripts": 25,
    "links": 25,
    "api_paths": 30,
    "fetch_targets": 20,
    "axios_targets": 15,
    "http_urls": 20,
    "cookies": 15,
    "disallow": 25,
    "sitemaps": 5,
}
COMMENT_MAX_CHARS = 200

HEADER_KEYS = (
    "server",
    "x-powered-by",
    "content-security-policy",
    "content-type",
    "x-frame-options",
    "cache-control",
    "via",
)
LONG_HEADER_MAX_CHARS = 300

API_PATH_RE = re.compile(r"""["'`](/api/[^"'`\s<>\\]{0,120})""")
FETCH_RE = re.compile(r"""\bfetch\s*\(\s*["'`]([^"'`\s]{1,300})["'`]""")
AXIOS_RE = re.compile(
    r"""\baxios\s*\.\s*(get|post|put|patch|delete|head|options|request)\s*\(\s*"""
    r"""["'`]([^"'`\s]{1,300})["'`]"""
)
AXIOS_URL_FIELD_RE = re.compile(
    r"""\baxios\s*\(\s*\{[^}]{0,400}?\burl\s*:\s*["'`]([^"'`\s]{1,300})["'`]""",
    re.S,
)
HTTP_URL_RE = re.compile(r"""https?://[^\s"'`<>\\^|{}\[\]]{4,300}""")
URL_NOISE_HOSTS = ("www.w3.org", "w3.org", "schema.org", "localhost:0")


# --------------------------------------------------------------------- helpers


def _mono_ms(started):
    return int(round((time.monotonic() - started) * 1000))


def _short_error(err):
    """예외에서 비밀값·쿼리를 떼어낸 짧은 문자열."""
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


def _charset(content_type, raw):
    match = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", content_type or "", re.I)
    if match:
        return match.group(1)
    head = raw[:4096].decode("ascii", "ignore")
    match = re.search(r"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9._-]+)""", head, re.I)
    if match:
        return match.group(1)
    return "utf-8"


def _decode(raw, content_type):
    charset = _charset(content_type, raw)
    try:
        return raw.decode(charset, "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


def _uniq(items):
    seen = set()
    out = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _take(items, cap):
    """중복 제거 후 상한까지 자르고 (남긴 목록, 잘린 개수) 반환."""
    unique = _uniq(items)
    return unique[:cap], max(0, len(unique) - cap)


def _clean_text(value, max_chars):
    text = " ".join(str(value).split())
    return text[:max_chars].strip()


# ----------------------------------------------------------------------- fetch


def fetch(url, timeout, max_bytes):
    """GET 한 번. 예외를 던지지 않고 status/headers/body/error 를 담은 dict 반환."""
    started = time.monotonic()
    info = {
        "requested_url": url,
        "final_url": url,
        "status": None,
        "headers_list": [],
        "body": b"",
        "bytes": 0,
        "truncated": False,
        "http_error": False,
        "error": None,
        "response_time_ms": 0,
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
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            info["status"] = getattr(response, "status", None)
            info["final_url"] = response.geturl() or url
            info["headers_list"] = list(response.headers.items())
            body = response.read(max_bytes + 1)
    except urllib.error.HTTPError as err:
        info["status"] = err.code
        info["http_error"] = True
        try:
            info["final_url"] = err.geturl() or url
        except Exception:
            pass
        try:
            info["headers_list"] = list(err.headers.items())
        except Exception:
            info["headers_list"] = []
        try:
            body = err.read(max_bytes + 1)
        except Exception:
            body = b""
    except Exception as err:  # URLError, timeout, SSL, ConnectionReset ...
        info["error"] = _short_error(err)
        info["response_time_ms"] = _mono_ms(started)
        return info

    encoding = ""
    for name, value in info["headers_list"]:
        if name.lower() == "content-encoding":
            encoding = value
    body = _decompress(body, encoding)
    info["truncated"] = len(body) > max_bytes
    info["body"] = body[:max_bytes]
    info["bytes"] = len(info["body"])
    info["response_time_ms"] = _mono_ms(started)
    return info


def _header_dict(headers_list):
    headers = {}
    for name, value in headers_list:
        headers[name.lower()] = value
    return headers


def _header_summary(headers_list):
    out = {}
    for name, value in headers_list:
        key = name.lower()
        if key in HEADER_KEYS:
            text = value if len(value) <= LONG_HEADER_MAX_CHARS else value[:LONG_HEADER_MAX_CHARS] + "…"
            out[key] = text
    cookie_names = []
    for name, value in headers_list:
        if name.lower() != "set-cookie":
            continue
        cookie_name = value.split("=", 1)[0].strip()
        if cookie_name:
            cookie_names.append(cookie_name)
    cookies, omitted = _take(cookie_names, CAPS["cookies"])
    out["set-cookie_names"] = cookies
    if omitted:
        out["set-cookie_names_omitted"] = omitted
    return out


# ---------------------------------------------------------------------- robots


def _parse_robots(text):
    groups = []
    current = None
    rules_seen = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            if current is None or rules_seen:
                current = {"user_agents": [], "disallow": [], "allow": []}
                groups.append(current)
                rules_seen = False
            current["user_agents"].append(value)
            continue
        if current is None:
            continue
        rules_seen = True
        if key == "disallow":
            if value:
                current["disallow"].append(value)
        elif key == "allow":
            if value:
                current["allow"].append(value)
    return groups


def inspect_robots(origin, timeout):
    url = urllib.parse.urljoin(origin, "/robots.txt")
    result = fetch(url, timeout, 64 * 1024)
    out = {
        "url": url,
        "found": result["status"] == 200 and bool(result["body"]),
        "status": result["status"],
        "error": result["error"],
    }
    if not out["found"]:
        return out
    text = _decode(result["body"], _header_dict(result["headers_list"]).get("content-type"))
    groups = _parse_robots(text)
    star = None
    for group in groups:
        if "*" in [ua.strip() for ua in group["user_agents"]]:
            star = group
            break
    if star is None and groups:
        star = groups[0]
    disallow = star["disallow"] if star else []
    allow = star["allow"] if star else []
    sitemaps = [
        line.split(":", 1)[1].strip()
        for line in text.splitlines()
        if line.strip().lower().startswith("sitemap:") and ":" in line
    ]
    out.update(
        {
            "groups": len(groups),
            "user_agents": _uniq([ua for group in groups for ua in group["user_agents"]])[:15],
            "disallow": _take(disallow, CAPS["disallow"])[0],
            "disallow_omitted": _take(disallow, CAPS["disallow"])[1],
            "allow": _take(allow, CAPS["disallow"])[0],
            "sitemaps": _take(sitemaps, CAPS["sitemaps"])[0],
            "blocks_everything": "/" in disallow,
        }
    )
    return out


# ------------------------------------------------------------------------ html


class _PageParser(HTMLParser):
    """<title>, 주석, <script src>, <link>, 인라인 스크립트, <base href> 만 뽑는다."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.in_title = False
        self.comments = []
        self.scripts = []
        self.links = []
        self.inline_scripts = []
        self.inline_count = 0
        self.inline_bytes = 0
        self.base_href = None
        self._in_script = False
        self._script_buf = []
        self._script_overflow = False

    def handle_starttag(self, tag, attrs):
        attrs = {name.lower(): (value or "") for name, value in attrs}
        if tag == "title":
            self.in_title = True
        elif tag == "script":
            self._in_script = True
            self._script_buf = []
            self._script_overflow = False
            src = attrs.get("src")
            if src:
                self.scripts.append({"src": src, "type": attrs.get("type") or None})
            else:
                self.inline_count += 1
        elif tag == "link":
            href = attrs.get("href")
            if href:
                self.links.append(
                    {
                        "href": href,
                        "rel": attrs.get("rel") or None,
                        "as": attrs.get("as") or None,
                        "type": attrs.get("type") or None,
                    }
                )
        elif tag == "base" and attrs.get("href") and self.base_href is None:
            self.base_href = attrs["href"]

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag == "script":
            if self._in_script and not self._script_overflow:
                text = "".join(self._script_buf)
                if text.strip():
                    self.inline_scripts.append(text)
                    self.inline_bytes += len(text.encode("utf-8", "ignore"))
            self._in_script = False
            self._script_buf = []

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
        if self._in_script:
            if self._script_overflow:
                return
            self._script_buf.append(data)
            if sum(len(part) for part in self._script_buf) > MAX_INLINE_BYTES:
                self._script_overflow = True
                self._script_buf = []

    def handle_comment(self, data):
        text = _clean_text(data, COMMENT_MAX_CHARS)
        if text:
            self.comments.append(text)


def _abs_url(base, href):
    if not href:
        return None
    if href[:1] in ("#", "?", "{"):
        return None
    try:
        resolved = urllib.parse.urljoin(base, href.strip())
    except Exception:
        return None
    scheme = urllib.parse.urlparse(resolved).scheme.lower()
    if scheme not in ("http", "https"):
        return None
    return resolved


# -------------------------------------------------------------------- js review


def _strip_url_tail(url):
    return url.rstrip(".,;:)]}\\")


def _extract_targets(text):
    """스크립트 한 덩어리에서 API 경로·fetch·axios·http URL 후보를 뽑는다."""
    api_paths = [match.group(1) for match in API_PATH_RE.finditer(text)]
    fetch_targets = [match.group(1) for match in FETCH_RE.finditer(text)]
    axios_targets = [
        match.group(1).upper() + " " + match.group(2) for match in AXIOS_RE.finditer(text)
    ]
    axios_targets += [
        "GET " + match.group(1) for match in AXIOS_URL_FIELD_RE.finditer(text)
    ]
    http_urls = []
    for match in HTTP_URL_RE.finditer(text):
        candidate = _strip_url_tail(match.group(0))
        host = urllib.parse.urlparse(candidate).netloc.lower()
        if any(noise in host for noise in URL_NOISE_HOSTS):
            continue
        http_urls.append(candidate)
    return api_paths, fetch_targets, axios_targets, http_urls


# ---------------------------------------------------------------------- inspect


def inspect(url, max_js=MAX_JS_FILES, timeout=DEFAULT_TIMEOUT, budget_seconds=MAX_TOTAL_SECONDS):
    started = time.monotonic()
    deadline = started + budget_seconds

    page = fetch(url, timeout, MAX_HTML_BYTES)
    headers = _header_dict(page["headers_list"])
    content_type = headers.get("content-type")
    origin = "{0}://{1}".format(
        urllib.parse.urlparse(page["final_url"]).scheme,
        urllib.parse.urlparse(page["final_url"]).netloc,
    )

    report = {
        "ok": page["error"] is None
        and page["status"] is not None
        and page["status"] < 400,
        "tool": TOOL,
        "version": VERSION,
        "input_url": url,
        "url": page["final_url"],
        "status": page["status"],
        "response_time_ms": page["response_time_ms"],
        "redirected": page["final_url"] != url,
        "http_error": page["http_error"],
        "error": page["error"],
        "body_bytes": page["bytes"],
        "body_truncated": page["truncated"],
        "headers": _header_summary(page["headers_list"]),
    }

    notes = []
    if page["error"]:
        notes.append("page fetch failed: " + page["error"])
    if page["status"] is not None and page["status"] >= 400:
        notes.append("page answered HTTP " + str(page["status"]))

    report["robots"] = inspect_robots(origin, timeout) if origin != "://" else None
    if report["robots"] and report["robots"]["error"]:
        notes.append("robots.txt fetch failed: " + report["robots"]["error"])

    html_text = _decode(page["body"], content_type) if page["body"] else ""
    parser = _PageParser()
    if html_text:
        try:
            parser.feed(html_text)
            parser.close()
        except Exception as err:
            notes.append("html parse stopped early: " + type(err).__name__)

    base_url = _abs_url(page["final_url"], parser.base_href) or page["final_url"]
    title = _clean_text(" ".join(parser.title_parts), 300) if parser.title_parts else None

    external_scripts = []
    for script in parser.scripts:
        absolute = _abs_url(base_url, script["src"])
        if absolute:
            external_scripts.append({"url": absolute, "type": script["type"]})
    script_cap, script_omitted = _take([item["url"] for item in external_scripts], CAPS["scripts"])

    links = []
    for link in parser.links:
        absolute = _abs_url(base_url, link["href"])
        if absolute:
            links.append(
                {
                    "href": absolute,
                    "rel": link["rel"],
                    "as": link["as"],
                    "type": link["type"],
                }
            )
    comment_cap, comment_omitted = _take(parser.comments, CAPS["comments"])

    report["page"] = {
        "title": title,
        "title_length": len(title) if title else 0,
        "html_bytes": page["bytes"],
        "comments": comment_cap,
        "comments_omitted": comment_omitted,
        "scripts": script_cap,
        "scripts_omitted": script_omitted,
        "inline_scripts": parser.inline_count,
        "inline_bytes": parser.inline_bytes,
        "links": links[: CAPS["links"]],
        "links_omitted": max(0, len(links) - CAPS["links"]),
        "base_href": parser.base_href,
    }

    api_paths = []
    fetch_targets = []
    axios_targets = []
    http_urls = []
    for text in parser.inline_scripts:
        a, f, x, u = _extract_targets(text)
        api_paths += a
        fetch_targets += f
        axios_targets += x
        http_urls += u

    js_files = []
    js_budget_hit = False
    targets = [item["url"] for item in external_scripts][:max_js]
    for js_url in targets:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            js_budget_hit = True
            break
        js_fetch = fetch(js_url, min(timeout, remaining), MAX_JS_BYTES)
        entry = {
            "url": js_url,
            "status": js_fetch["status"],
            "bytes": js_fetch["bytes"],
            "truncated": js_fetch["truncated"],
            "error": js_fetch["error"],
        }
        js_files.append(entry)
        if js_fetch["body"]:
            js_text = _decode(js_fetch["body"], _header_dict(js_fetch["headers_list"]).get("content-type"))
            a, f, x, u = _extract_targets(js_text)
            api_paths += a
            fetch_targets += f
            axios_targets += x
            http_urls += u

    api_cap, api_omitted = _take(api_paths, CAPS["api_paths"])
    fetch_cap, fetch_omitted = _take(fetch_targets, CAPS["fetch_targets"])
    axios_cap, axios_omitted = _take(axios_targets, CAPS["axios_targets"])
    url_cap, url_omitted = _take(http_urls, CAPS["http_urls"])

    report["js"] = {
        "inline_analyzed": len(parser.inline_scripts),
        "inline_bytes": parser.inline_bytes,
        "max_js": max_js,
        "files": js_files,
        "files_skipped": max(0, len(external_scripts) - len(js_files)),
        "budget_hit": js_budget_hit,
        "api_paths": api_cap,
        "api_paths_omitted": api_omitted,
        "fetch_targets": fetch_cap,
        "fetch_targets_omitted": fetch_omitted,
        "axios_targets": axios_cap,
        "axios_targets_omitted": axios_omitted,
        "http_urls": url_cap,
        "http_urls_omitted": url_omitted,
    }

    if js_budget_hit:
        notes.append("time budget reached - remaining js files skipped")
    report["limits"] = {
        "timeout_s": timeout,
        "max_html_bytes": MAX_HTML_BYTES,
        "max_js_bytes": MAX_JS_BYTES,
        "total_seconds": budget_seconds,
        "caps": CAPS,
    }
    report["duration_ms"] = _mono_ms(started)
    report["notes"] = notes
    return report


# ------------------------------------------------------------------------- main


def _validate_url(raw):
    candidate = (raw or "").strip()
    if not candidate:
        raise ValueError("url is empty")
    if "://" not in candidate:
        candidate = "https://" + candidate
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("url must start with http:// or https://")
    if not parsed.netloc:
        raise ValueError("url has no host")
    return candidate


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="site_inspect.py",
        description="사이트 기술 조사·정찰기: 헤더·robots.txt·HTML·JS 에서 단서를 뽑아 JSON 으로 낸다.",
    )
    parser.add_argument("url", help="조사할 URL (http/https)")
    parser.add_argument(
        "--max-js",
        type=int,
        default=MAX_JS_FILES,
        metavar="N",
        help="내려받아 분석할 외부 JS 파일 수 (0~10, 기본 5)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        metavar="SEC",
        help="요청 한 번의 타임아웃 초 (기본 15)",
    )
    parser.add_argument("--compact", action="store_true", help="JSON 을 한 줄로 출력")
    args = parser.parse_args(argv)

    if not 0 <= args.max_js <= 10:
        parser.error("--max-js must be between 0 and 10")
    if not 0.5 <= args.timeout <= 60:
        parser.error("--timeout must be between 0.5 and 60 seconds")
    try:
        url = _validate_url(args.url)
    except ValueError as err:
        parser.error(str(err))

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    report = inspect(url, max_js=args.max_js, timeout=args.timeout)
    print(json.dumps(report, ensure_ascii=False, indent=None if args.compact else 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
