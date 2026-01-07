#!/usr/bin/env python3
import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
from collections import deque
from typing import Dict, Iterable, Optional, Set, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from rich.console import Console
from publicsuffix2 import get_sld

API_ENDPOINT = "https://www.googleapis.com/customsearch/v1"
USER_AGENT = "gcpsubfinder/1.0"
REQUEST_TIMEOUT_SECONDS = 30
MAX_RESULTS_PER_QUERY = 100
RESULTS_PER_PAGE = 10
MAX_RETRIES = 5
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
REQUEST_DELAY_SECONDS = 0.35
ALNUM_TOKENS = "abcdefghijklmnopqrstuvwxyz0123456789"
ROOT_TOKENS = list(ALNUM_TOKENS)
EXPAND_TOKENS = list(f"{ALNUM_TOKENS}._-")
EXPAND_TOKENS_AFTER_SEP = list(f"{ALNUM_TOKENS}_")
MAX_PREFIX_LENGTH = 5

URL_REGEX = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
TAG_REGEX = re.compile(r"<[^>]+>")
HOSTNAME_REGEX = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$",
    re.IGNORECASE,
)

STATUS_COLORS = {
    "INFO": "blue",
    "QUERY": "cyan",
    "SHARD": "yellow",
    "SAVE": "green",
    "WARN": "yellow",
    "ERROR": "red",
    "RESUME": "magenta",
    "DONE": "green",
}


def emit(console: Console, label: str, message: str) -> None:
    color = STATUS_COLORS.get(label, "white")
    console.print(f"[bold {color}]{label}[/] {message}")


def current_timestamp() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def strip_html_tags(text: str) -> str:
    return TAG_REGEX.sub("", text)


def is_valid_hostname(host: str) -> bool:
    if not host or "." not in host:
        return False
    return bool(HOSTNAME_REGEX.match(host))


def domain_key_for_host(host: str) -> Optional[str]:
    try:
        registrable = get_sld(host)
    except Exception:
        registrable = None
    if registrable:
        return registrable.lower()
    return host.lower()


def domain_key_from_url(raw_url: str) -> Optional[str]:
    try:
        parsed = urlparse(raw_url)
    except Exception:
        return None
    host = parsed.hostname
    if not host:
        return None
    if not is_valid_hostname(host):
        return None
    return domain_key_for_host(host)


def parse_google_error_reason(body: str) -> Optional[str]:
    try:
        payload = json.loads(body)
    except Exception:
        return None
    error = payload.get("error", {})
    errors = error.get("errors", [])
    if errors and isinstance(errors, list) and isinstance(errors[0], dict):
        reason = errors[0].get("reason")
        if isinstance(reason, str):
            return reason
    return None


def write_json_atomic(path: str, payload: Dict) -> bool:
    ensure_parent_dir(path)
    directory = os.path.dirname(os.path.abspath(path))
    filename = os.path.basename(path)
    tmp_path = os.path.join(directory, f".{filename}.{os.getpid()}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=False)
        handle.write("\n")

    for attempt in range(10):
        try:
            os.replace(tmp_path, path)
            return True
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))

    fallback_path = f"{path}.latest"
    try:
        os.replace(tmp_path, fallback_path)
    except Exception:
        pass
    return False


def load_json_file(path: str) -> Dict:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def load_output(path: str) -> Tuple[Set[str], Optional[Dict]]:
    if not os.path.exists(path):
        return set(), None
    payload = load_json_file(path)
    subdomains = set(payload.get("subdomains", []))
    metadata = payload.get("metadata")
    return subdomains, metadata


def load_resume(path: str) -> Optional[Dict]:
    if not path or not os.path.exists(path):
        return None
    return load_json_file(path)


def build_output_payload(
    args: argparse.Namespace,
    subdomains: Set[str],
    counters: Dict[str, int],
    started_at: str,
    elapsed_seconds: float,
) -> Dict:
    return {
        "metadata": {
            "cse_id": args.cseid,
            "queried_at": started_at,
            "last_updated": current_timestamp(),
            "root_token_count": len(ROOT_TOKENS),
            "expand_token_count": len(EXPAND_TOKENS),
            "max_prefix_length": MAX_PREFIX_LENGTH,
            "request_count": counters["request_count"],
            "query_count": counters["query_count"],
            "root_query_count": counters["root_query_count"],
            "shard_query_count": counters["shard_query_count"],
            "item_count": counters["item_count"],
            "subdomain_count": len(subdomains),
            "failed_queries": counters["failed_queries"],
            "runtime_seconds": round(elapsed_seconds, 2),
        },
        "subdomains": sorted(subdomains),
    }


def build_resume_payload(
    args: argparse.Namespace,
    queue: deque,
    seen_prefixes: Set[str],
    current_prefix: Optional[str],
    current_start_index: int,
    counters: Dict[str, int],
    started_at: str,
    elapsed_seconds: float,
) -> Dict:
    return {
        "version": 1,
        "cse_id": args.cseid,
        "started_at": started_at,
        "elapsed_seconds": round(elapsed_seconds, 2),
        "current_prefix": current_prefix,
        "current_start_index": current_start_index,
        "queue": list(queue),
        "seen_prefixes": sorted(seen_prefixes),
        "config": {
            "root_tokens": ROOT_TOKENS,
            "expand_tokens": EXPAND_TOKENS,
            "max_prefix_length": MAX_PREFIX_LENGTH,
        },
        "stats": counters.copy(),
    }


class CSERequestError(RuntimeError):
    def __init__(self, status: int, body: str, reason: Optional[str] = None):
        super().__init__(f"CSE request failed with status {status}")
        self.status = status
        self.body = body
        self.reason = reason


class CSEQuotaExceeded(RuntimeError):
    pass


class Throttle:
    def __init__(self, base_delay_seconds: float):
        self.delay_seconds = max(0.0, base_delay_seconds)
        self._consecutive_429 = 0

    def on_success(self) -> None:
        self._consecutive_429 = 0

    def on_429(self) -> None:
        self._consecutive_429 += 1
        backoff = 0.5 * (2 ** min(self._consecutive_429 - 1, 3))
        self.delay_seconds = max(self.delay_seconds, min(5.0, backoff))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Aggressive subdomain discovery via Google CSE."
    )
    parser.add_argument("--cseid", required=True, help="Google Custom Search Engine ID")
    parser.add_argument("--api-key", required=True, help="GCP API key for Custom Search API")
    parser.add_argument(
        "--json-file",
        required=True,
        help="Output JSON file path for discovered subdomains",
    )
    parser.add_argument(
        "--resume-file",
        help="Resume state file to continue scans without losing progress",
    )
    return parser.parse_args()


def request_json(url: str, console: Console, throttle: Throttle) -> Dict:
    delay = 1.0
    last_error: Optional[Exception] = None
    for _ in range(MAX_RETRIES):
        try:
            req = Request(url, headers={"User-Agent": USER_AGENT})
            with urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                payload = resp.read().decode("utf-8", errors="replace")
            return json.loads(payload)
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            reason = parse_google_error_reason(body)
            if exc.code == 429 and reason in {"dailyLimitExceeded", "quotaExceeded"}:
                raise CSEQuotaExceeded(f"Quota exceeded ({reason}).") from exc
            if exc.code in RETRYABLE_STATUSES:
                if exc.code == 429:
                    throttle.on_429()
                emit(console, "WARN", f"Retryable HTTP {exc.code}. Sleeping {delay:.1f}s.")
                time.sleep(delay)
                delay *= 2
                last_error = exc
                continue
            raise CSERequestError(exc.code, body, reason=reason) from exc
        except URLError as exc:
            emit(console, "WARN", f"Network error: {exc.reason}. Sleeping {delay:.1f}s.")
            time.sleep(delay)
            delay *= 2
            last_error = exc
    if last_error:
        raise last_error
    raise RuntimeError("Unhandled request failure")


def parse_total_results(response: Dict) -> Optional[int]:
    info = response.get("searchInformation", {})
    total = info.get("totalResults")
    if not total:
        return None
    try:
        return int(total)
    except (TypeError, ValueError):
        return None


def build_query_url(api_key: str, cse_id: str, query: str, start: int) -> str:
    params = {
        "key": api_key,
        "cx": cse_id,
        "q": query,
        "start": start,
        "num": RESULTS_PER_PAGE,
        "safe": "off",
        "filter": "0",
    }
    return f"{API_ENDPOINT}?{urlencode(params)}"


def build_prefix_query(prefix: str) -> str:
    return f'inurl:"//{prefix}"'


def expand_prefix(prefix: str) -> Iterable[str]:
    if prefix.endswith((".", "-")):
        tokens = EXPAND_TOKENS_AFTER_SEP
    else:
        tokens = EXPAND_TOKENS
    for token in tokens:
        yield f"{prefix}{token}"


def extract_urls_from_text(text: str) -> Set[str]:
    if not text:
        return set()
    cleaned = strip_html_tags(html.unescape(text))
    matches = set(URL_REGEX.findall(cleaned))
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        matches.add(cleaned)
    return {sanitize_url(url) for url in matches if sanitize_url(url)}


def sanitize_url(raw_url: str) -> Optional[str]:
    candidate = raw_url.strip().strip(" \t\r\n\"'<>),.;")
    if "..." in candidate or "…" in candidate:
        return None
    if "<" in candidate or ">" in candidate:
        return None
    if candidate.startswith("http://") or candidate.startswith("https://"):
        return candidate
    return None


def iter_string_values(obj: object) -> Iterable[str]:
    if isinstance(obj, dict):
        for value in obj.values():
            yield from iter_string_values(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from iter_string_values(value)
    elif isinstance(obj, str):
        yield obj


def normalize_url(url: str) -> Optional[str]:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    if not parsed.hostname:
        return None
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if not is_valid_hostname(host):
        return None
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return f"{scheme}://{host}"


def collect_from_item(item: Dict) -> Set[str]:
    urls: Set[str] = set()
    link_value = item.get("link")
    link = sanitize_url(link_value) if isinstance(link_value, str) else None
    domain_key = domain_key_from_url(link) if link else None
    if link:
        urls.add(link)

    def maybe_add(url: str) -> None:
        if not domain_key:
            return
        candidate_key = domain_key_from_url(url)
        if candidate_key and candidate_key == domain_key:
            urls.add(url)

    for field in ("snippet", "htmlSnippet"):
        value = item.get(field, "")
        if isinstance(value, str):
            for extracted in extract_urls_from_text(value):
                maybe_add(extracted)
    pagemap = item.get("pagemap")
    if pagemap:
        for value in iter_string_values(pagemap):
            if isinstance(value, str):
                for extracted in extract_urls_from_text(value):
                    maybe_add(extracted)
    return urls


def ensure_parent_dir(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)


def main() -> int:
    args = parse_args()
    console = Console(stderr=True)
    console.rule("[bold magenta]GCPsubfinder[/]")
    throttle = Throttle(REQUEST_DELAY_SECONDS)

    try:
        subdomains, existing_metadata = load_output(args.json_file)
    except Exception as exc:
        emit(console, "ERROR", f"Failed to read output file: {exc}")
        return 1

    if existing_metadata:
        emit(
            console,
            "RESUME",
            f"Loaded output with {len(subdomains)} subdomains.",
        )

    resume_state: Optional[Dict] = None
    if args.resume_file:
        try:
            resume_state = load_resume(args.resume_file)
        except Exception as exc:
            emit(console, "ERROR", f"Failed to read resume file: {exc}")
            return 1

    started_at = current_timestamp()
    elapsed_base = 0.0
    counters = {
        "request_count": 0,
        "query_count": 0,
        "root_query_count": 0,
        "shard_query_count": 0,
        "item_count": 0,
        "failed_queries": 0,
    }
    shard_queue: deque = deque()
    seen_prefixes: Set[str] = set()
    current_prefix: Optional[str] = None
    current_start_index = 1

    if resume_state:
        resume_cse_id = resume_state.get("cse_id")
        if resume_cse_id and resume_cse_id != args.cseid:
            emit(console, "ERROR", "Resume file CSE ID does not match --cseid.")
            return 1
        started_at = resume_state.get("started_at") or started_at
        elapsed_base = float(resume_state.get("elapsed_seconds", 0.0))
        stats = resume_state.get("stats", {})
        for key in counters:
            counters[key] = int(stats.get(key, 0))
        shard_queue = deque(resume_state.get("queue", []))
        seen_prefixes = set(resume_state.get("seen_prefixes", []))
        current_prefix = resume_state.get("current_prefix")
        current_start_index = int(resume_state.get("current_start_index", 1))
        emit(console, "RESUME", f"Loaded resume state with {len(shard_queue)} pending prefixes.")
        config = resume_state.get("config", {})
        if config:
            if config.get("max_prefix_length") != MAX_PREFIX_LENGTH:
                emit(console, "WARN", "Resume config max_prefix_length differs from current settings.")
            if config.get("root_tokens") and config.get("root_tokens") != ROOT_TOKENS:
                emit(console, "WARN", "Resume config root_tokens differs from current settings.")
            if config.get("expand_tokens") and config.get("expand_tokens") != EXPAND_TOKENS:
                emit(console, "WARN", "Resume config expand_tokens differs from current settings.")
    else:
        shard_queue = deque(ROOT_TOKENS)
        seen_prefixes = set(ROOT_TOKENS)

    emit(
        console,
        "INFO",
        f"Starting scan. pending={len(shard_queue)} seen={len(seen_prefixes)}",
    )

    session_start = time.time()

    def elapsed_seconds() -> float:
        return elapsed_base + (time.time() - session_start)

    def persist_output() -> None:
        try:
            payload = build_output_payload(args, subdomains, counters, started_at, elapsed_seconds())
            wrote_primary = write_json_atomic(args.json_file, payload)
            if not wrote_primary:
                emit(
                    console,
                    "WARN",
                    f"Could not update {args.json_file} (locked). Wrote to {args.json_file}.latest instead.",
                )
        except Exception as exc:
            emit(console, "WARN", f"Failed to persist output: {exc}")

    def persist_resume() -> None:
        if not args.resume_file:
            return
        try:
            payload = build_resume_payload(
                args,
                shard_queue,
                seen_prefixes,
                current_prefix,
                current_start_index,
                counters,
                started_at,
                elapsed_seconds(),
            )
            wrote_primary = write_json_atomic(args.resume_file, payload)
            if not wrote_primary:
                emit(
                    console,
                    "WARN",
                    f"Could not update {args.resume_file} (locked). Wrote to {args.resume_file}.latest instead.",
                )
        except Exception as exc:
            emit(console, "WARN", f"Failed to persist resume state: {exc}")

    def should_shard(total_results: Optional[int], hit_page_limit: bool) -> bool:
        return hit_page_limit or (
            total_results is not None and total_results > MAX_RESULTS_PER_QUERY
        )

    def run_query(prefix: str, start_index: int, count_query: bool) -> Tuple[Optional[int], bool, bool]:
        nonlocal current_prefix, current_start_index
        query = build_prefix_query(prefix)
        if count_query:
            counters["query_count"] += 1
            if len(prefix) == 1:
                counters["root_query_count"] += 1
        emit(console, "QUERY", f'{query} (start={start_index})')
        total_results: Optional[int] = None
        hit_page_limit = False
        while start_index <= MAX_RESULTS_PER_QUERY:
            current_prefix = prefix
            current_start_index = start_index
            persist_resume()

            url = build_query_url(args.api_key, args.cseid, query, start_index)
            try:
                response = request_json(url, console, throttle)
            except CSERequestError as exc:
                emit(console, "WARN", f"Query failed: {query} (status {exc.status})")
                counters["failed_queries"] += 1
                current_prefix = None
                current_start_index = 1
                persist_resume()
                return None, False, False
            except Exception as exc:
                emit(console, "WARN", f"Query failed: {query} ({exc})")
                counters["failed_queries"] += 1
                current_prefix = None
                current_start_index = 1
                persist_resume()
                return None, False, False

            counters["request_count"] += 1
            throttle.on_success()
            if total_results is None:
                total_results = parse_total_results(response)

            items = response.get("items", [])
            if not items:
                break

            counters["item_count"] += len(items)
            for item in items:
                for raw_url in collect_from_item(item):
                    base = normalize_url(raw_url)
                    if not base:
                        continue
                    subdomains.add(base)

            is_last_page = start_index + RESULTS_PER_PAGE > MAX_RESULTS_PER_QUERY
            if is_last_page and len(items) == RESULTS_PER_PAGE:
                hit_page_limit = True

            start_index += RESULTS_PER_PAGE
            current_start_index = start_index
            persist_output()
            persist_resume()
            time.sleep(throttle.delay_seconds)

        current_prefix = None
        current_start_index = 1
        persist_output()
        persist_resume()
        emit(
            console,
            "SAVE",
            f"subdomains={len(subdomains)} requests={counters['request_count']}",
        )
        return total_results, hit_page_limit, True

    try:
        persist_output()
        persist_resume()

        if current_prefix:
            emit(
                console,
                "RESUME",
                f"Resuming prefix {current_prefix} from start={current_start_index}.",
            )
            total_results, hit_page_limit, ok = run_query(
                current_prefix, current_start_index, False
            )
            if ok and should_shard(total_results, hit_page_limit):
                if len(current_prefix) < MAX_PREFIX_LENGTH:
                    emit(console, "SHARD", f"Prefix capped: {current_prefix} -> expanding")
                    for child in expand_prefix(current_prefix):
                        if child in seen_prefixes:
                            continue
                        seen_prefixes.add(child)
                        shard_queue.append(child)
                        counters["shard_query_count"] += 1
                    persist_resume()
                else:
                    emit(console, "WARN", f"Shard saturated at max depth: {current_prefix}")

            current_prefix = None
            current_start_index = 1
            persist_resume()

        while shard_queue:
            prefix = shard_queue.popleft()
            total_results, hit_page_limit, ok = run_query(prefix, 1, True)
            if not ok:
                continue
            if not should_shard(total_results, hit_page_limit):
                continue
            if len(prefix) >= MAX_PREFIX_LENGTH:
                emit(console, "WARN", f"Shard saturated at max depth: {prefix}")
                continue
            emit(console, "SHARD", f"Prefix capped: {prefix} -> expanding")
            for child in expand_prefix(prefix):
                if child in seen_prefixes:
                    continue
                seen_prefixes.add(child)
                shard_queue.append(child)
                counters["shard_query_count"] += 1
            persist_resume()
    except CSEQuotaExceeded as exc:
        emit(console, "ERROR", f"{exc} Progress saved; resume later.")
        persist_output()
        persist_resume()
        return 75
    except KeyboardInterrupt:
        emit(console, "WARN", "Execution interrupted by user. Progress saved.")
        persist_output()
        persist_resume()
        return 130

    emit(
        console,
        "DONE",
        f"Completed. subdomains={len(subdomains)}",
    )
    persist_output()
    persist_resume()
    return 0


if __name__ == "__main__":
    sys.exit(main())
