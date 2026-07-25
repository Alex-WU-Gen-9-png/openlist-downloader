#!/usr/bin/env python3
"""Search files exposed by an OpenList-compatible site.

The script uses the public/read-only OpenList endpoint ``POST /api/fs/list``
to walk directories and performs the keyword search locally.  It does not use
the site's Meilisearch endpoint, so it also works when the built-in search is
broken.

Inaccessible directories are skipped and crawl progress is hidden by default.
Use ``--strict-errors`` or ``--show-crawl`` when diagnosing a site.

Examples:

    python3 openlist_search.py https://catcat.cloud 关键词
    python3 openlist_search.py https://example.com/openlist "movie 2024" \
        --cache index.jsonl --files-only
    python3 openlist_search.py https://catcat.cloud 关键词 \
        --from-cache --cache index.jsonl
    python3 openlist_search.py https://catcat.cloud 关键词 --files-only --links
    python3 openlist_search.py https://catcat.cloud 关键词 --files-only --download
    python3 openlist_search.py

For a protected site, pass a JWT with ``--token`` or the OPENLIST_TOKEN
environment variable.  The token is never printed or written to the cache.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import sys
import subprocess
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen


class OpenListError(RuntimeError):
    """An OpenList request or response failed."""


@dataclass(frozen=True)
class Entry:
    path: str
    name: str
    is_dir: bool
    size: int | float | None = None
    modified: str | None = None
    created: str | None = None


def normalize_base_url(raw_url: str) -> str:
    """Return the deployment URL without a trailing slash/query/fragment."""

    value = raw_url.strip()
    if not value:
        raise ValueError("站点 URL 不能为空")
    if "://" not in value:
        value = "https://" + value

    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"无效的站点 URL: {raw_url}")

    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def api_url(base_url: str, endpoint: str) -> str:
    """Build an API URL while preserving an optional reverse-proxy prefix."""

    base = base_url.rstrip("/")
    if base.endswith("/api"):
        return base + endpoint
    return base + "/api" + endpoint


def normalize_remote_path(path: str) -> str:
    path = str(path or "/").replace("\\", "/")
    path = "/" + path.lstrip("/")
    if path != "/":
        path = path.rstrip("/")
    return path or "/"


def child_path(parent: str, name: str) -> str:
    parent = normalize_remote_path(parent)
    clean_name = str(name).strip("/")
    if not clean_name:
        return parent
    return normalize_remote_path(posixpath.join(parent, clean_name))


def bool_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in {"1", "true", "yes", "y"}
    return bool(value)


class OpenListClient:
    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        password: str = "",
        timeout: float = 20.0,
        delay: float = 0.05,
        refresh: bool = False,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.list_endpoint = api_url(self.base_url, "/fs/list")
        self.get_endpoint = api_url(self.base_url, "/fs/get")
        self.password = password
        self.timeout = timeout
        self.delay = max(0.0, delay)
        self.refresh = refresh
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "openlist-search/1.0",
        }
        if token:
            clean_token = token.strip()
            if clean_token.lower().startswith("bearer "):
                clean_token = clean_token[7:].strip()
            self.headers["Authorization"] = "Bearer " + clean_token

    def list_page(self, path: str, page: int, per_page: int) -> tuple[list[dict[str, Any]], int | None]:
        payload = {
            "path": normalize_remote_path(path),
            "password": self.password,
            "refresh": self.refresh,
            "page": page,
            "per_page": per_page,
        }
        if self.delay:
            time.sleep(self.delay)

        request = Request(
            self.list_endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self.headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise OpenListError(f"目录请求失败 HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            raise OpenListError(f"无法连接站点: {exc.reason}") from exc
        except TimeoutError as exc:
            raise OpenListError("目录请求超时") from exc

        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OpenListError("站点返回的不是有效 JSON") from exc

        code = body.get("code") if isinstance(body, dict) else None
        if code not in (None, 200, "200"):
            message = body.get("message", "未知错误") if isinstance(body, dict) else str(body)
            raise OpenListError(f"OpenList API 错误 code={code}: {message}")

        data = body.get("data", {}) if isinstance(body, dict) else {}
        if not isinstance(data, dict):
            raise OpenListError("OpenList API 返回缺少 data 对象")

        content = data.get("content", [])
        if not isinstance(content, list):
            raise OpenListError("OpenList API 返回的 content 不是数组")

        total = data.get("total")
        try:
            total_value = int(total) if total is not None else None
        except (TypeError, ValueError):
            total_value = None
        return [item for item in content if isinstance(item, dict)], total_value

    def get_download_url(self, path: str) -> str:
        """Return the temporary direct URL generated by OpenList for a file.

        ``/api/fs/get`` is the user-facing endpoint used by OpenList's file
        page.  Its ``raw_url`` may point at a storage/CDN host rather than the
        OpenList host, and usually contains an expiring signature.  We resolve
        it on demand instead of putting it in the persistent index cache.
        """

        payload = {
            "path": normalize_remote_path(path),
            "password": self.password,
        }
        if self.delay:
            time.sleep(self.delay)

        request = Request(
            self.get_endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self.headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise OpenListError(f"下载链接请求失败 HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            raise OpenListError(f"无法获取下载链接: {exc.reason}") from exc
        except TimeoutError as exc:
            raise OpenListError("下载链接请求超时") from exc

        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OpenListError("下载链接接口返回的不是有效 JSON") from exc

        code = body.get("code") if isinstance(body, dict) else None
        if code not in (None, 200, "200"):
            message = body.get("message", "未知错误") if isinstance(body, dict) else str(body)
            raise OpenListError(f"下载链接 API 错误 code={code}: {message}")

        data = body.get("data", {}) if isinstance(body, dict) else {}
        raw_url = data.get("raw_url") if isinstance(data, dict) else None
        if not raw_url:
            raise OpenListError("接口没有返回 raw_url；该文件可能不允许直接下载")

        # Older deployments can return a relative raw_url.  Keep absolute
        # storage/CDN URLs untouched, while making relative responses usable.
        return urljoin(self.base_url.rstrip("/") + "/", str(raw_url))


def entry_from_item(parent: str, item: dict[str, Any]) -> Entry | None:
    name = item.get("name")
    if name is None:
        return None
    name = str(name)

    # Most OpenList responses only return name; some versions also return path.
    # Prefer a returned path only when it is clearly a logical child of parent.
    returned_path = item.get("path")
    normalized_returned = normalize_remote_path(returned_path) if returned_path else ""
    normalized_parent = normalize_remote_path(parent)
    if normalized_returned == normalized_parent or normalized_returned.startswith(
        normalized_parent.rstrip("/") + "/"
    ):
        path = normalized_returned
    else:
        path = child_path(normalized_parent, name)

    is_dir = bool_value(item.get("is_dir", item.get("isDir", False)))
    if item.get("type") == 1:
        is_dir = True

    size = item.get("size")
    if not isinstance(size, (int, float)):
        size = None

    return Entry(
        path=path,
        name=name,
        is_dir=is_dir,
        size=size,
        modified=item.get("modified"),
        created=item.get("created"),
    )


def crawl(
    client: OpenListClient,
    root: str,
    per_page: int,
    max_depth: int | None = None,
    max_items: int | None = None,
    skip_errors: bool = True,
    quiet: bool = True,
) -> list[Entry]:
    """Walk accessible directories, skipping errors and progress output by default."""

    if per_page < 1:
        raise ValueError("--page-size 必须大于 0")
    if max_depth is not None and max_depth < 0:
        raise ValueError("--max-depth 不能小于 0")

    queue: deque[tuple[str, int]] = deque([(normalize_remote_path(root), 0)])
    visited: set[str] = set()
    entries: list[Entry] = []

    while queue:
        directory, depth = queue.popleft()
        if directory in visited:
            continue
        visited.add(directory)

        page = 1
        pages_seen = 0
        while True:
            pages_seen += 1
            if pages_seen > 100_000:
                raise OpenListError(f"目录 {directory} 的分页次数异常，已停止")

            try:
                items, total = client.list_page(directory, page, per_page)
            except OpenListError as exc:
                if not skip_errors:
                    raise
                print(f"[skip] {directory}: {exc}", file=sys.stderr)
                break
            if not quiet:
                print(
                    f"[crawl] {directory} page={page} items={len(items)}",
                    file=sys.stderr,
                )

            for item in items:
                entry = entry_from_item(directory, item)
                if entry is None:
                    continue
                entries.append(entry)
                if max_items is not None and len(entries) >= max_items:
                    return entries[:max_items]
                if entry.is_dir and (max_depth is None or depth < max_depth):
                    queue.append((entry.path, depth + 1))

            if not items:
                break
            if total is not None and page * per_page >= total:
                break
            if total is None and len(items) < per_page:
                break
            page += 1

    return entries


def save_cache(cache_path: Path, entries: Iterable[Entry]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")


def load_cache(cache_path: Path) -> list[Entry]:
    entries: list[Entry] = []
    with cache_path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                entries.append(Entry(**item))
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise OpenListError(f"缓存第 {line_number} 行无效") from exc
    return entries


def format_size(size: int | float | None) -> str:
    if size is None:
        return "-"
    value = float(size)
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    for unit in units:
        if abs(value) < 1024 or unit == units[-1]:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return "-"


def find_matches(entries: Iterable[Entry], keyword: str, files_only: bool) -> list[Entry]:
    query = keyword.casefold().strip()
    if not query:
        raise ValueError("关键词不能为空")
    matches = []
    for entry in entries:
        if files_only and entry.is_dir:
            continue
        haystack = f"{entry.name}\n{entry.path}".casefold()
        if query in haystack:
            matches.append(entry)
    return sorted(matches, key=lambda item: item.path.casefold())


def resolve_download_links(
    client: OpenListClient,
    matches: Iterable[Entry],
) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve links for matching files, retaining per-file errors."""

    links: dict[str, str] = {}
    errors: dict[str, str] = {}
    for entry in matches:
        if entry.is_dir:
            continue
        try:
            links[entry.path] = client.get_download_url(entry.path)
        except OpenListError as exc:
            errors[entry.path] = str(exc)
    return links, errors


def safe_filename(name: str) -> str:
    """Make an entry name safe to use as a local filename."""

    # Keep Unicode names (including the full-width slash used by some game
    # titles), but remove characters that are path separators or invalid on
    # common platforms.
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip()
    return cleaned if cleaned not in {"", ".", ".."} else "download"


def parse_selection(value: str, count: int) -> list[int]:
    """Parse 1-based result numbers such as ``1,3-5`` or ``all``."""

    text = value.strip().casefold()
    if not text:
        return []
    if text == "all":
        return list(range(count))

    selected: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_text, end_text = (piece.strip() for piece in part.split("-", 1))
            try:
                start, end = int(start_text), int(end_text)
            except ValueError as exc:
                raise ValueError(f"无效的结果编号: {part}") from exc
            if start > end:
                start, end = end, start
            numbers = range(start, end + 1)
        else:
            try:
                numbers = (int(part),)
            except ValueError as exc:
                raise ValueError(f"无效的结果编号: {part}") from exc

        for number in numbers:
            if number < 1 or number > count:
                raise ValueError(f"结果编号超出范围: {number}（可选 1-{count}）")
            selected.add(number - 1)

    return sorted(selected)


def choose_download_method() -> str:
    print("下载方式：1) 手动下载（显示临时链接）  2) 使用 curl 下载")
    while True:
        choice = input("请选择 [1/2，回车取消]: ").strip().casefold()
        if not choice:
            return "cancel"
        if choice in {"1", "manual", "手动"}:
            return "manual"
        if choice in {"2", "curl"}:
            return "curl"
        print("请输入 1 或 2。")


def choose_interactive_action() -> str:
    print("处理方式：1) 只查看结果  2) 手动下载  3) 使用 curl 下载")
    while True:
        choice = input("请选择 [1/2/3，回车取消]: ").strip().casefold()
        if not choice:
            return "cancel"
        if choice in {"1", "search", "查看"}:
            return "none"
        if choice in {"2", "manual", "手动"}:
            return "manual"
        if choice in {"3", "curl"}:
            return "curl"
        print("请输入 1、2 或 3。")


def prompt_value(label: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default is not None else ""
    value = input(f"{label}{suffix}: ").strip()
    if value:
        return value
    if default is not None:
        return default
    raise ValueError(f"{label}不能为空")


def choose_results(matches: list[Entry], requested: str | None) -> list[int]:
    if requested is not None:
        return parse_selection(requested, len(matches))
    if not sys.stdin.isatty():
        raise OpenListError("非交互终端请使用 --select 指定结果编号，例如 --select 1,3")
    print("请输入要处理的结果编号，例如 1,3 或 1-3；输入 all 处理全部，回车取消。")
    return parse_selection(input("选择结果: "), len(matches))


def destination_for(entry: Entry, output_dir: Path, used: set[Path]) -> Path:
    """Choose a stable local destination and avoid same-name collisions."""

    output_dir.mkdir(parents=True, exist_ok=True)
    filename = safe_filename(entry.name)
    candidate = output_dir / filename
    stem = candidate.stem
    suffix = candidate.suffix
    number = 2
    while candidate in used:
        candidate = output_dir / f"{stem} ({number}){suffix}"
        number += 1
    used.add(candidate)
    return candidate


def download_with_curl(
    entry: Entry,
    url: str,
    output_dir: Path,
    used_destinations: set[Path],
) -> Path:
    curl = shutil.which("curl")
    if not curl:
        raise OpenListError("找不到 curl，请安装 curl 或选择手动下载")

    destination = destination_for(entry, output_dir, used_destinations)
    if destination.exists() and entry.size is not None:
        try:
            if destination.stat().st_size == int(entry.size):
                print(f"[skip] 已存在完整文件: {destination}")
                return destination
        except OSError:
            pass

    command = [
        curl,
        "--fail",
        "--location",
        "--retry",
        "5",
        "--retry-delay",
        "3",
        "--retry-all-errors",
        "--continue-at",
        "-",
        "--output",
        str(destination),
        url,
    ]
    print(f"[curl] {entry.name} -> {destination}")
    completed = subprocess.run(command, check=False)
    if completed.returncode != 0:
        raise OpenListError(f"curl 下载失败，退出码 {completed.returncode}: {destination}")
    return destination


def print_results(
    matches: list[Entry],
    links: dict[str, str] | None = None,
    link_errors: dict[str, str] | None = None,
) -> None:
    links = links or {}
    link_errors = link_errors or {}
    for index, item in enumerate(matches, start=1):
        kind = "DIR " if item.is_dir else "FILE"
        print(f"[{index}] {kind}\t{format_size(item.size):>10}\t{item.path}")
        if item.path in links:
            print(f"    下载链接: {links[item.path]}")
        elif item.path in link_errors:
            print(f"    下载链接获取失败: {link_errors[item.path]}")


def print_selected_links(
    matches: list[Entry],
    selected: Iterable[int],
    links: dict[str, str],
    link_errors: dict[str, str],
) -> None:
    for index in selected:
        entry = matches[index]
        link = links.get(entry.path)
        if link:
            print(f"[{index + 1}] {entry.name}\n{link}")
        else:
            print(
                f"[{index + 1}] {entry.name}: "
                f"{link_errors.get(entry.path, '没有可用下载链接')}"
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="递归读取 OpenList 目录并在本地搜索文件名/路径。"
    )
    parser.add_argument("url", nargs="?", help="OpenList 站点地址，例如 https://catcat.cloud")
    parser.add_argument("keyword", nargs="?", help="要搜索的关键词；含空格时请加引号")
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="交互式输入网站、关键词和定位路径，并选择下载方式",
    )
    parser.add_argument("--root", default="/", help="OpenList 逻辑根路径，默认 /")
    parser.add_argument(
        "--token",
        default=os.environ.get("OPENLIST_TOKEN"),
        help="JWT；也可用 OPENLIST_TOKEN 环境变量，不会写入缓存",
    )
    parser.add_argument("--password", default="", help="目录元信息密码（如站点要求）")
    parser.add_argument("--page-size", type=int, default=100, help="每页条目数，默认 100")
    parser.add_argument("--delay", type=float, default=0.05, help="请求间隔秒数，默认 0.05")
    parser.add_argument("--timeout", type=float, default=20.0, help="单次请求超时秒数")
    parser.add_argument("--refresh", action="store_true", help="请求站点刷新目录缓存")
    parser.add_argument("--max-depth", type=int, help="最多递归深度；默认不限制")
    parser.add_argument("--max-items", type=int, help="最多读取多少条，适合先试跑")
    error_options = parser.add_mutually_exclusive_group()
    error_options.add_argument(
        "--skip-errors",
        dest="skip_errors",
        action="store_true",
        help="跳过无权限/受保护目录，继续遍历其他目录（默认）",
    )
    error_options.add_argument(
        "--strict-errors",
        dest="skip_errors",
        action="store_false",
        help="遇到目录错误立即停止，不跳过错误",
    )
    parser.add_argument("--files-only", action="store_true", help="结果中排除目录")
    parser.add_argument("--cache", type=Path, help="将遍历结果保存为 JSONL 缓存")
    parser.add_argument("--from-cache", action="store_true", help="只从 --cache 搜索，不访问站点")
    parser.add_argument(
        "--links",
        action="store_true",
        help="为匹配到的文件提取临时直链并显示；直链通常会过期，不写入缓存",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="显示结果后选择手动下载或使用 curl 下载",
    )
    parser.add_argument(
        "--download-method",
        choices=("manual", "curl"),
        help="直接指定下载方式；设置后等价于 --download，可配合 --select 使用",
    )
    parser.add_argument(
        "--select",
        help="要处理的结果编号，如 1、1,3 或 1-3；也可用 all",
    )
    parser.add_argument(
        "--download-dir",
        type=Path,
        default=Path("download"),
        help="curl 下载目录，默认 ./download",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 数组输出结果")
    progress_options = parser.add_mutually_exclusive_group()
    progress_options.add_argument(
        "--quiet",
        dest="quiet",
        action="store_true",
        help="不显示遍历进度（默认）",
    )
    progress_options.add_argument(
        "--show-crawl",
        dest="quiet",
        action="store_false",
        help="显示每个目录的遍历进度",
    )
    parser.set_defaults(skip_errors=True, quiet=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    interactive_mode = args.interactive or args.url is None or args.keyword is None
    if args.from_cache and not args.cache:
        parser.error("--from-cache 必须同时指定 --cache")
    if args.page_size < 1 or args.timeout <= 0 or args.delay < 0:
        parser.error("--page-size 必须大于 0，--timeout 必须大于 0，--delay 不能小于 0")
    download_requested = args.download or args.download_method is not None
    if args.json and download_requested:
        parser.error("--json 不能与 --download/--download-method 同时使用")
    if args.json and interactive_mode:
        parser.error("--json 不能与交互式输入同时使用")
    if args.select and not download_requested:
        parser.error("--select 必须与 --download 或 --download-method 一起使用")

    try:
        if interactive_mode:
            args.url = prompt_value("OpenList 网站 URL", args.url)
            args.keyword = prompt_value("搜索关键词", args.keyword)
            args.root = prompt_value("搜索定位路径", args.root or "/")
            # Interactive search is intended for choosing downloadable files,
            # so directories are hidden unless the non-interactive CLI is used.
            args.files_only = True

        client: OpenListClient | None = None
        if args.from_cache:
            entries = load_cache(args.cache)
        else:
            client = OpenListClient(
                args.url,
                token=args.token,
                password=args.password,
                timeout=args.timeout,
                delay=args.delay,
                refresh=args.refresh,
            )
            entries = crawl(
                client,
                args.root,
                per_page=args.page_size,
                max_depth=args.max_depth,
                max_items=args.max_items,
                skip_errors=args.skip_errors,
                quiet=args.quiet,
            )
            if args.cache:
                save_cache(args.cache, entries)
                if not args.quiet:
                    print(f"[cache] 已保存 {len(entries)} 条到 {args.cache}", file=sys.stderr)

        matches = find_matches(entries, args.keyword, args.files_only)

        if interactive_mode:
            print(f"找到 {len(matches)} 条结果")
            print_results(matches)
            if not matches:
                return 0

            # ``--links`` in interactive mode means: show all links and stop.
            # Without it, ask whether the user wants to download anything.
            if args.links and not download_requested:
                if client is None:
                    client = OpenListClient(
                        args.url,
                        token=args.token,
                        password=args.password,
                        timeout=args.timeout,
                        delay=args.delay,
                        refresh=args.refresh,
                    )
                links, link_errors = resolve_download_links(client, matches)
                print_results(matches, links, link_errors)
                return 0

            method = args.download_method
            if method is None:
                method = choose_download_method() if download_requested else choose_interactive_action()
            if method in {"cancel", "none"}:
                return 0

            selected = choose_results(matches, args.select)
            if not selected:
                print("未选择结果，已取消。")
                return 0

            selected_entries = [matches[index] for index in selected]
            if client is None:
                client = OpenListClient(
                    args.url,
                    token=args.token,
                    password=args.password,
                    timeout=args.timeout,
                    delay=args.delay,
                    refresh=args.refresh,
                )
            links, link_errors = resolve_download_links(client, selected_entries)
            if method == "manual":
                print_selected_links(matches, selected, links, link_errors)
            else:
                used_destinations: set[Path] = set()
                for index in selected:
                    entry = matches[index]
                    link = links.get(entry.path)
                    if not link:
                        print(
                            f"[skip] {entry.name}: "
                            f"{link_errors.get(entry.path, '没有可用下载链接')}",
                            file=sys.stderr,
                        )
                        continue
                    download_with_curl(
                        entry,
                        link,
                        args.download_dir,
                        used_destinations,
                    )
            return 0

        links: dict[str, str] = {}
        link_errors: dict[str, str] = {}
        need_links = args.links or download_requested
        if need_links and matches:
            if client is None:
                # A cached index still needs the live site URL to resolve a
                # fresh raw_url; signed links are intentionally never cached.
                client = OpenListClient(
                    args.url,
                    token=args.token,
                    password=args.password,
                    timeout=args.timeout,
                    delay=args.delay,
                    refresh=args.refresh,
                )
            links, link_errors = resolve_download_links(client, matches)

        if args.json:
            result_data = []
            for item in matches:
                record = asdict(item)
                if item.path in links:
                    record["download_url"] = links[item.path]
                if item.path in link_errors:
                    record["download_error"] = link_errors[item.path]
                result_data.append(record)
            print(json.dumps(result_data, ensure_ascii=False, indent=2))
        else:
            print(f"找到 {len(matches)} 条结果")
            print_results(matches, links, link_errors)

        if download_requested and matches:
            method = args.download_method or choose_download_method()
            if method == "cancel":
                return 0
            selected = choose_results(matches, args.select)
            if not selected:
                print("未选择结果，已取消。")
                return 0

            if method == "manual":
                print_selected_links(matches, selected, links, link_errors)
            else:
                used_destinations: set[Path] = set()
                for index in selected:
                    entry = matches[index]
                    link = links.get(entry.path)
                    if not link:
                        print(
                            f"[skip] {entry.name}: "
                            f"{link_errors.get(entry.path, '没有可用下载链接')}",
                            file=sys.stderr,
                        )
                        continue
                    download_with_curl(
                        entry,
                        link,
                        args.download_dir,
                        used_destinations,
                    )
        return 0
    except (OpenListError, OSError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    except EOFError:
        print("\n输入已结束", file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        print("\n已中止", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
