#!/usr/bin/env python3
"""GitHub daily patrol for account 4evour.

Two-phase workflow:
  1. `collect` fully reads open PRs/issues, every page of their comment sections,
     validates declared counts, and prepares required table rows + a report template.
     It writes only to scans/latest and scans/archive/<scanId>; it does NOT advance state.
  2. The agent fills reports/<date>.md and runs `verify --report <path>`.
     `verify` checks that every required row / bot item / section marker is present,
     then commits the candidate state atomically.

Only read-only GitHub API calls are made.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

BASE_DIR = Path(os.environ.get("GITHUB_DAILY_DATA_DIR") or Path(__file__).resolve().parent).resolve()
STATE_DIR = BASE_DIR / "state"
DEFAULT_STATE = STATE_DIR / "current.json"
SCANS_DIR = BASE_DIR / "scans"
LATEST_DIR = SCANS_DIR / "latest"
ARCHIVE_DIR = SCANS_DIR / "archive"
REPORTS_DIR = BASE_DIR / "reports"

CST = timezone(timedelta(hours=8))
API_ROOT = "https://api.github.com"
DEFAULT_LOGIN = "4evour"
DEFAULT_WORKERS = 6
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 100
HTTP_TIMEOUT = 40

FAIL_CONCLUSIONS = {
    "failure", "timed_out", "cancelled", "action_required", "stale",
    "startup_failure", "error",
}
PENDING_CHECK_STATUSES = {"queued", "in_progress", "waiting", "requested", "pending"}
# GitHub Apps normally expose type=Bot / login ending in [bot]; a few well-known
# automation accounts are ordinary User accounts. Keep the list explicit and conservative.
KNOWN_BOT_LOGINS = {
    "claassistant",
    "codecov-commenter", "codecov",
    "coderabbitai", "coderabbitai[bot]",
    "sourcery-ai", "sourcery-ai[bot]",
    "gemini-code-assist", "gemini-code-assist[bot]",
    "cubic-dev-ai", "cubic-dev-ai[bot]",
    "qodo-merge-pro", "qodo-merge-pro[bot]",
    "deepsource-io", "deepsourcebot",
    "sonarcloud[bot]", "sonarqubecloud[bot]",
    "renovate[bot]", "dependabot[bot]", "github-actions[bot]",
    "mergify[bot]", "netlify[bot]", "vercel[bot]",
    "cloudflare-workers-and-pages[bot]",
    "dependabot-preview[bot]", "greenkeeper[bot]",
    "stale[bot]", "welcome[bot]",
    "opencode-review[bot]",
}
ACTION_FLAGS = {
    "changes_requested", "unanswered", "inline_unresolved", "merge_conflict",
    "ci_failed", "review_request", "assigned_issue", "inaccessible",
}
P0_FLAGS = {"changes_requested", "merge_conflict", "ci_failed"}

REVIEW_STATE_LABELS = {
    "APPROVED": "已批准",
    "CHANGES_REQUESTED": "要求修改",
    "COMMENTED": "评论",
    "DISMISSED": "已撤销",
    "PENDING": "待提交",
}


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def local_str(value: str | datetime | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if value is None:
        return "—"
    dt = value if isinstance(value, datetime) else parse_ts(value)
    if dt is None:
        return str(value)
    return dt.astimezone(CST).strftime(fmt)


def eprint(*args: Any, **kwargs: Any) -> None:
    print(*args, file=sys.stderr, flush=True, **kwargs)


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def plain_excerpt(body: str | None, limit: int = 400) -> str:
    s = body or ""
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)
    s = re.sub(r"<img[^>]*>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[:limit].rstrip() + "…"
    return s


def strip_html_comments(text: str | None) -> str:
    return re.sub(r"<!--.*?-->", "", text or "", flags=re.S).strip()


def md_escape(text: Any) -> str:
    s = str(text if text is not None else "")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("|", "\\|")
    s = s.replace("\n", "<br>")
    return s


def md_link(title: str, url: str) -> str:
    safe_title = str(title or url).replace("[", "\\[").replace("]", "\\]").replace("\n", " ")
    return f"[{safe_title}]({url})"


def fenced(text: str, lang: str = "") -> str:
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", text or "")), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text or ''}\n{fence}"


def clean_for_label(text: str | None) -> str:
    return re.sub(r"\s+", " ", strip_html_comments(text)).strip()


# ---------------------------------------------------------------------------
# Errors and GitHub API client
# ---------------------------------------------------------------------------

class FatalError(Exception):
    """A failure that must abort the scan; no state will be committed."""


class ApiHttpError(Exception):
    def __init__(self, status: int, message: str, headers: dict[str, str] | None = None):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.headers = headers or {}


class NotFoundError(ApiHttpError):
    pass


class CountMismatchError(Exception):
    pass


class GitHubClient:
    def __init__(self, token: str, per_page: int = DEFAULT_PAGE_SIZE, timeout: int = HTTP_TIMEOUT, verbose: bool = True):
        self.token = token
        self.per_page = per_page
        self.timeout = timeout
        self.verbose = verbose

    def _url(self, path: str, params: dict[str, Any] | None) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            url = path
        else:
            url = API_ROOT + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += ("&" if "?" in url else "?") + urlparse.urlencode(clean)
        return url

    def _once(self, method: str, path: str, params: dict[str, Any] | None = None,
              body: Any = None) -> tuple[Any, dict[str, str]]:
        url = self._url(path, params)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dsh-github-daily/1.0",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urlrequest.Request(url, data=data, method=method, headers=headers)
        try:
            with urlrequest.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                payload = json.loads(raw.decode("utf-8")) if raw else None
                return payload, {k.lower(): v for k, v in resp.headers.items()}
        except urlerror.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            msg = raw[:400]
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    msg = parsed.get("message", msg)
                    if parsed.get("errors"):
                        msg += " | " + json.dumps(parsed["errors"], ensure_ascii=False)[:600]
            except Exception:
                pass
            hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
            if exc.code == 404:
                raise NotFoundError(exc.code, msg, hdrs) from None
            raise ApiHttpError(exc.code, msg, hdrs) from None

    def request(self, method: str, path: str, params: dict[str, Any] | None = None,
                body: Any = None, max_attempts: int = 6) -> Any:
        delay = 1.2
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                payload, _ = self._once(method, path, params, body)
                return payload
            except NotFoundError:
                raise
            except ApiHttpError as exc:
                last_exc = exc
                status = exc.status
                if status == 401:
                    raise FatalError(f"GitHub 认证失败（401）：{exc.message}。请检查 gh auth status。") from None
                if status not in (403, 429) and status < 500:
                    # Keep as ApiHttpError so callers such as fetch_checks can fall back to another repo.
                    raise ApiHttpError(status, exc.message, exc.headers) from None
                wait: float
                if status in (403, 429):
                    retry_after = exc.headers.get("retry-after")
                    remaining = exc.headers.get("x-ratelimit-remaining")
                    reset = exc.headers.get("x-ratelimit-reset")
                    msg_l = exc.message.lower()
                    if retry_after:
                        try:
                            wait = float(retry_after) + 0.5
                        except Exception:
                            wait = delay * 2
                    elif remaining == "0" and reset:
                        try:
                            wait = max(1.0, float(reset) - time.time() + 1.0)
                        except Exception:
                            wait = 60.0
                    elif "secondary" in msg_l or "abuse" in msg_l or "rate limit" in msg_l:
                        wait = max(5.0, delay * 2)
                    else:
                        wait = delay
                    if wait > 100:
                        reset_txt = local_str(datetime.fromtimestamp(float(reset), timezone.utc)) if reset and reset.replace(".", "", 1).isdigit() else "稍后"
                        raise FatalError(f"GitHub API 限流，需要等待约 {int(wait)} 秒（重置时间 {reset_txt} 北京时间）。") from None
                else:
                    wait = delay
                if attempt == max_attempts:
                    break
                if self.verbose:
                    eprint(f"[api] {method} {path}: {exc}; 第 {attempt} 次重试，等待 {wait:.1f}s")
                time.sleep(wait + random.uniform(0, 0.5))
                delay = min(delay * 2, 20.0)
                continue
            except (urlerror.URLError, http.client.HTTPException, TimeoutError, ConnectionError, OSError, ValueError) as exc:
                last_exc = exc
                if attempt == max_attempts:
                    break
                wait = delay + random.uniform(0, 0.5)
                if self.verbose:
                    eprint(f"[api] {method} {path}: 网络/解析错误 {exc}; 第 {attempt} 次重试，等待 {wait:.1f}s")
                time.sleep(wait)
                delay = min(delay * 2, 20.0)
                continue
        raise FatalError(f"GitHub API 请求失败（重试 {max_attempts} 次）：{method} {path} -> {last_exc}")

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        payload = self.request("POST", "/graphql", body={"query": query, "variables": variables})
        if isinstance(payload, dict) and payload.get("errors"):
            raise FatalError("GraphQL 错误：" + json.dumps(payload["errors"], ensure_ascii=False)[:800])
        return payload.get("data") if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Pagination and GitHub fetching
# ---------------------------------------------------------------------------

def get_token() -> str:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        return token.strip()
    try:
        proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, encoding="utf-8", timeout=30)
    except FileNotFoundError:
        raise FatalError("找不到 gh 命令，也没有 GITHUB_TOKEN 环境变量。") from None
    if proc.returncode != 0 or not proc.stdout.strip():
        raise FatalError("无法从 gh 获取 token；请运行 gh auth login 或设置 GITHUB_TOKEN。")
    return proc.stdout.strip()


def paginate(client: GitHubClient, path: str, params: dict[str, Any] | None = None,
             per_page: int | None = None, max_pages: int = 500) -> list[Any]:
    pp = max(1, min(per_page or client.per_page, MAX_PAGE_SIZE))
    out: list[Any] = []
    seen_ids: set[Any] = set()
    page = 1
    while True:
        q = dict(params or {})
        q.update({"per_page": pp, "page": page})
        batch = client.get(path, q)
        if not isinstance(batch, list):
            raise FatalError(f"分页接口返回非列表：{path}")
        for entry in batch:
            if isinstance(entry, dict) and "id" in entry:
                if entry["id"] in seen_ids:
                    continue
                seen_ids.add(entry["id"])
            out.append(entry)
        if len(batch) < pp:
            break
        page += 1
        if page > max_pages:
            raise FatalError(f"分页超过保护上限 {max_pages} 页：{path}")
    return out


def search_all(client: GitHubClient, query: str, sort: str | None = None,
               order: str | None = None) -> list[dict[str, Any]]:
    """Search API + verification that all pages were received."""
    for attempt in range(1, 4):
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        total: int | None = None
        page = 1
        ok = True
        while True:
            params: dict[str, Any] = {"q": query, "per_page": 100, "page": page}
            if sort:
                params["sort"] = sort
            if order:
                params["order"] = order
            data = client.get("/search/issues", params)
            if not isinstance(data, dict):
                raise FatalError("搜索接口返回异常。")
            if total is None:
                total = int(data.get("total_count", 0))
            batch = data.get("items") or []
            for entry in batch:
                key = entry["repository_url"].split("/repos/")[-1] + "#" + str(entry["number"])
                if key in seen:
                    continue
                seen.add(key)
                out.append(entry)
            if len(batch) < 100 or len(out) >= (total or 0):
                break
            page += 1
            if page > 20:
                ok = False
                break
        if total is not None and total > 1000:
            eprint(f"[search] 警告：{query!r} 总数 {total} 超过搜索 API 的 1000 条上限，结果可能不完整。")
            return out
        if ok and total is not None and len(out) == total:
            return out
        eprint(f"[search] 结果数与 total_count 不一致（{len(out)}/{total}），第 {attempt} 次重试：{query}")
        time.sleep(2.0 * attempt)
    raise FatalError(f"搜索分页结果不完整：{query}（得到 {len(out)} / total {total}）")


def fetch_checks(client: GitHubClient, repo: str, head_repo: str | None, sha: str,
                 warnings: list[str]) -> dict[str, Any]:
    """Read combined check-runs and commit statuses for the PR head commit.

    Prefer the base repository (the PR's actual required checks). Fall back to the
    head repo only when the base endpoint cannot resolve the commit.
    """
    sources = [repo]
    if head_repo and head_repo != repo:
        sources.append(head_repo)
    chosen: str | None = None
    runs: list[dict[str, Any]] = []
    statuses: list[dict[str, Any]] = []
    status_state: str | None = None
    last_error: str | None = None
    for src in sources:
        try:
            # check-runs (latest only); handle >100 by paging to total_count
            all_runs: list[dict[str, Any]] = []
            page = 1
            while True:
                data = client.get(f"/repos/{src}/commits/{sha}/check-runs",
                                  {"per_page": min(client.per_page, 100), "page": page, "filter": "latest"})
                batch = data.get("check_runs") or []
                all_runs.extend(batch)
                total = int(data.get("total_count", len(all_runs)))
                if len(all_runs) >= total or len(batch) < min(client.per_page, 100) or not batch:
                    break
                page += 1
                if page > 50:
                    break
            # commit statuses (legacy)
            st_data = client.get(f"/repos/{src}/commits/{sha}/status", {"per_page": min(client.per_page, 100)})
            all_statuses = list(st_data.get("statuses") or [])
            st_total = int(st_data.get("total_count", len(all_statuses)))
            page = 2
            while len(all_statuses) < st_total and page <= 50:
                more = client.get(f"/repos/{src}/commits/{sha}/status",
                                  {"per_page": min(client.per_page, 100), "page": page})
                batch = more.get("statuses") or []
                if not batch:
                    break
                all_statuses.extend(batch)
                page += 1
            chosen = src
            runs = all_runs
            statuses = all_statuses
            status_state = st_data.get("state")
            break
        except NotFoundError as exc:
            last_error = str(exc)
            continue
        except FatalError as exc:
            last_error = str(exc)
            break
        except ApiHttpError as exc:
            last_error = str(exc)
            continue
    if chosen is None:
        warnings.append(f"{repo}#{sha[:8]} CI/状态检查无法获取：{last_error or '无可用仓库接口'}")
        return {"overall": "unavailable", "failing": [], "pending": [], "passing_count": 0,
                "total_count": 0, "source": None, "error": last_error, "status_context": None}
    # latest run per (name, app?) - API filter=latest should already do this; dedupe exact ids.
    uniq: dict[Any, dict[str, Any]] = {}
    for run in runs:
        uniq[run.get("id")] = run
    runs = list(uniq.values())
    failing: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    passing = 0
    for run in runs:
        name = run.get("name") or "(未命名检查)"
        conclusion = (run.get("conclusion") or "").lower()
        status = (run.get("status") or "").lower()
        item = {
            "name": name,
            "status": status,
            "conclusion": conclusion or None,
            "html_url": run.get("html_url") or run.get("details_url"),
            "details_url": run.get("details_url"),
            "app": (run.get("app") or {}).get("slug") if isinstance(run.get("app"), dict) else None,
        }
        if status and status != "completed":
            pending.append(item)
        elif conclusion in FAIL_CONCLUSIONS:
            failing.append(item)
        else:
            passing += 1
    for st in statuses:
        ctx = st.get("context") or "(status)"
        state = (st.get("state") or "").lower()
        item = {"name": f"status: {ctx}", "status": "completed" if state in ("success", "failure", "error") else "pending",
                "conclusion": state, "html_url": st.get("target_url"), "details_url": st.get("target_url"), "app": "commit-status"}
        if state in ("failure", "error"):
            failing.append(item)
        elif state == "pending":
            pending.append(item)
        elif state == "success":
            passing += 1
    if failing:
        overall = "failing"
    elif pending:
        overall = "pending"
    elif runs or statuses:
        overall = "passing"
    else:
        overall = "none"
    return {
        "overall": overall,
        "failing": failing,
        "pending": pending,
        "passing_count": passing,
        "total_count": len(runs) + len(statuses),
        "source": chosen,
        "error": None,
        "combined_status_state": status_state,
    }


# ---------------------------------------------------------------------------
# GraphQL review threads
# ---------------------------------------------------------------------------

THREADS_QUERY = """
query($owner:String!,$name:String!,$num:Int!,$threadsCursor:String){
  repository(owner:$owner,name:$name){
    pullRequest(number:$num){
      reviewThreads(first:60, after:$threadsCursor){
        totalCount
        pageInfo{ hasNextPage endCursor }
        nodes{
          id
          isResolved
          isOutdated
          path
          line
          originalLine
          comments(first:100){
            totalCount
            pageInfo{ hasNextPage endCursor }
            nodes{ databaseId }
          }
        }
      }
    }
  }
}
"""

THREAD_COMMENTS_QUERY = """
query($id:ID!,$cursor:String){
  node(id:$id){
    ... on PullRequestReviewThread{
      comments(first:100, after:$cursor){
        pageInfo{ hasNextPage endCursor }
        nodes{ databaseId }
      }
    }
  }
}
"""


def fetch_threads(client: GitHubClient, owner: str, name: str, num: int) -> tuple[list[dict[str, Any]], int]:
    threads: list[dict[str, Any]] = []
    cursor: str | None = None
    total: int | None = None
    while True:
        data = client.graphql(THREADS_QUERY, {"owner": owner, "name": name, "num": num, "threadsCursor": cursor})
        try:
            rt = data["repository"]["pullRequest"]["reviewThreads"]
        except Exception as exc:
            raise FatalError(f"GraphQL 线程响应结构异常：{exc}") from None
        if total is None:
            total = int(rt.get("totalCount", 0))
        for node in rt.get("nodes") or []:
            ids = [c.get("databaseId") for c in (node.get("comments") or {}).get("nodes") or []]
            cpi = (node.get("comments") or {}).get("pageInfo") or {}
            while cpi.get("hasNextPage"):
                more = client.graphql(THREAD_COMMENTS_QUERY, {"id": node["id"], "cursor": cpi.get("endCursor")})
                try:
                    block = more["node"]["comments"]
                except Exception:
                    raise FatalError("GraphQL 线程评论分页响应结构异常") from None
                ids.extend(c.get("databaseId") for c in block.get("nodes") or [])
                cpi = block.get("pageInfo") or {}
            threads.append({
                "id": node["id"],
                "isResolved": node.get("isResolved"),
                "isOutdated": node.get("isOutdated"),
                "path": node.get("path"),
                "line": node.get("line"),
                "originalLine": node.get("originalLine"),
                "commentIds": [i for i in ids if i is not None],
            })
        pi = rt.get("pageInfo") or {}
        if not pi.get("hasNextPage"):
            break
        cursor = pi.get("endCursor")
        if not cursor:
            break
    if total is not None and len(threads) != total:
        raise FatalError(f"GraphQL reviewThreads 数量不一致：{len(threads)}/{total}")
    return threads, total or len(threads)


def fetch_pr_full(client: GitHubClient, repo: str, num: int) -> dict[str, Any]:
    owner, name = repo.split("/", 1)
    last_err: Exception | None = None
    pr: dict[str, Any] | None = None
    issue_comments: list[dict[str, Any]] = []
    review_comments: list[dict[str, Any]] = []
    reviews: list[dict[str, Any]] = []
    declared_ic = declared_rc = 0
    for attempt in range(1, 4):
        pr = client.get(f"/repos/{repo}/pulls/{num}")
        declared_ic = int(pr.get("comments", 0) or 0)
        declared_rc = int(pr.get("review_comments", 0) or 0)
        issue_comments = paginate(client, f"/repos/{repo}/issues/{num}/comments") if declared_ic > 0 else []
        review_comments = paginate(client, f"/repos/{repo}/pulls/{num}/comments") if declared_rc > 0 else []
        reviews = paginate(client, f"/repos/{repo}/pulls/{num}/reviews")
        if len(issue_comments) >= declared_ic and len(review_comments) >= declared_rc:
            last_err = None
            break
        last_err = CountMismatchError(
            f"{repo}#{num} 评论计数不一致：会话 {len(issue_comments)}/{declared_ic}，行内 {len(review_comments)}/{declared_rc}"
        )
        time.sleep(1.2 * attempt)
    if pr is None or last_err is not None:
        raise FatalError(f"评论分页核对失败：{last_err}")
    warnings: list[str] = []
    if len(issue_comments) > declared_ic:
        warnings.append(f"{repo}#{num} PR 会话评论在扫描期间新增：API 声明 {declared_ic}，已读取 {len(issue_comments)} 条，全部纳入。")
    if len(review_comments) > declared_rc:
        warnings.append(f"{repo}#{num} PR 行内评论在扫描期间新增：API 声明 {declared_rc}，已读取 {len(review_comments)} 条，全部纳入。")
    # GraphQL thread resolution; fallback is handled later, with a visible warning.
    threads_raw: list[dict[str, Any]] | None = None
    threads_total = 0
    if review_comments:
        for attempt in range(1, 3):
            try:
                threads_raw, threads_total = fetch_threads(client, owner, name, num)
                break
            except Exception as exc:
                if attempt == 1:
                    time.sleep(1.5)
                    continue
                warnings.append(f"{repo}#{num} GraphQL 行内线程读取失败，已使用 REST 线程回退（无法确认线程是否 resolved）：{exc}")
    checks: dict[str, Any] = {}
    if pr.get("state") == "open" and not pr.get("merged"):
        head_repo = (pr.get("head") or {}).get("repo") or {}
        base_repo = (pr.get("base") or {}).get("repo") or {}
        checks = fetch_checks(client, base_repo.get("full_name") or repo, head_repo.get("full_name"),
                              (pr.get("head") or {}).get("sha") or "", warnings)
    return {
        "pr": pr,
        "issue_comments": issue_comments,
        "review_comments": review_comments,
        "reviews": reviews,
        "threads_raw": threads_raw,
        "threads_total": threads_total,
        "checks": checks,
        "warnings": warnings,
        "declared_issue_comments": declared_ic,
        "declared_review_comments": declared_rc,
    }


def fetch_issue_full(client: GitHubClient, repo: str, num: int) -> dict[str, Any]:
    last_err: Exception | None = None
    issue: dict[str, Any] | None = None
    comments: list[dict[str, Any]] = []
    declared = 0
    for attempt in range(1, 4):
        issue = client.get(f"/repos/{repo}/issues/{num}")
        declared = int(issue.get("comments", 0) or 0)
        comments = paginate(client, f"/repos/{repo}/issues/{num}/comments") if declared > 0 else []
        if len(comments) >= declared:
            last_err = None
            break
        last_err = CountMismatchError(f"{repo}#{num} issue 评论计数不一致：{len(comments)}/{declared}")
        time.sleep(1.2 * attempt)
    if issue is None or last_err is not None:
        raise FatalError(f"评论分页核对失败：{last_err}")
    warnings: list[str] = []
    if len(comments) > declared:
        warnings.append(f"{repo}#{num} issue 评论在扫描期间新增：API 声明 {declared}，已读取 {len(comments)} 条，全部纳入。")
    return {"issue": issue, "comments": comments, "warnings": warnings, "declared_comments": declared}


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

def _user_login(user: Any) -> str:
    if isinstance(user, dict):
        return user.get("login") or "ghost"
    return "ghost"


def user_class(user: Any, self_login: str) -> str:
    login = _user_login(user)
    if login.lower() == self_login.lower():
        return "self"
    if isinstance(user, dict) and (
        user.get("type") == "Bot"
        or login.endswith("[bot]")
        or login.lower() in KNOWN_BOT_LOGINS
    ):
        return "bot"
    return "human"


def build_threads(review_comments: list[dict[str, Any]], raw_threads: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """Return threads with REST comment objects, graphql_verified flag, warnings."""
    by_id = {c["id"]: c for c in review_comments}
    warnings: list[str] = []
    threads: list[dict[str, Any]] = []
    covered: set[int] = set()
    if raw_threads is not None:
        for rt in raw_threads:
            cs = [by_id[i] for i in rt.get("commentIds", []) if i in by_id]
            covered.update(c["id"] for c in cs)
            cs.sort(key=lambda c: (c.get("created_at") or "", c.get("id") or 0))
            threads.append({
                "id": rt["id"],
                "resolved": rt.get("isResolved"),
                "outdated": rt.get("isOutdated"),
                "path": rt.get("path") or (cs[0].get("path") if cs else None),
                "line": rt.get("line") if rt.get("line") is not None else (cs[0].get("line") if cs else None),
                "comments": cs,
                "graphql": True,
            })
    leftover = [c for c in review_comments if c["id"] not in covered]
    if leftover and raw_threads is not None:
        warnings.append(f"GraphQL 线程未覆盖 {len(leftover)} 条行内评论，已按 REST 回复关系归组。")
    # Fallback grouping for anything not covered (or when GraphQL failed entirely)
    if leftover:
        root_of: dict[int, int] = {}

        def root(cid: int) -> int:
            if cid in root_of:
                return root_of[cid]
            c = by_id.get(cid)
            parent = c.get("in_reply_to_id") if c else None
            if parent and parent in by_id and parent != cid:
                r = root(parent)
            else:
                r = cid
            root_of[cid] = r
            return r

        groups: dict[int, list[dict[str, Any]]] = {}
        for c in leftover:
            groups.setdefault(root(c["id"]), []).append(c)
        for rid, cs in groups.items():
            cs.sort(key=lambda c: (c.get("created_at") or "", c.get("id") or 0))
            threads.append({
                "id": f"rest-{rid}",
                "resolved": None,
                "outdated": None,
                "path": cs[0].get("path"),
                "line": cs[0].get("line") if cs[0].get("line") is not None else cs[0].get("original_line"),
                "comments": cs,
                "graphql": False,
            })
    threads.sort(key=lambda t: ((t["comments"][0].get("created_at") or "") if t["comments"] else "", t["id"] or ""))
    verified = raw_threads is not None and not leftover
    return threads, verified, warnings


def normalize_pr(repo: str, num: int, raw: dict[str, Any], self_login: str) -> dict[str, Any]:
    pr = raw["pr"]
    review_comments = list(raw["review_comments"])
    reviews = [r for r in raw["reviews"] if r.get("submitted_at")]
    issue_comments = list(raw["issue_comments"])
    threads, graphql_verified, twarn = build_threads(review_comments, raw.get("threads_raw"))
    state = "merged" if pr.get("merged") or pr.get("merged_at") else str(pr.get("state") or "open")
    base_repo = ((pr.get("base") or {}).get("repo") or {}).get("full_name") or repo
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    requested_reviewers = [u.get("login") for u in (pr.get("requested_reviewers") or []) if u.get("login")]
    requested_teams = [t.get("name") for t in (pr.get("requested_teams") or []) if t.get("name")]
    return {
        "kind": "pr",
        "key": f"pr:{repo}#{num}",
        "repo": repo,
        "number": num,
        "title": pr.get("title") or "",
        "url": pr.get("html_url") or f"https://github.com/{repo}/pull/{num}",
        "state": state,
        "is_open": state == "open",
        "draft": bool(pr.get("draft")),
        "created_at": pr.get("created_at"),
        "updated_at": pr.get("updated_at"),
        "merged_at": pr.get("merged_at"),
        "closed_at": pr.get("closed_at"),
        "mergeable": pr.get("mergeable"),
        "mergeable_state": pr.get("mergeable_state"),
        "requested_reviewers": requested_reviewers,
        "requested_teams": requested_teams,
        "base_repo": base_repo,
        "base_ref": (pr.get("base") or {}).get("ref"),
        "head_repo": head_repo,
        "head_ref": (pr.get("head") or {}).get("ref"),
        "head_sha": (pr.get("head") or {}).get("sha"),
        "body": pr.get("body") or "",
        "body_excerpt": plain_excerpt(pr.get("body") or "", 700),
        "user": {"login": pr.get("user", {}).get("login"), "type": pr.get("user", {}).get("type")},
        "issue_comments": sorted(issue_comments, key=lambda c: (c.get("created_at") or "", c.get("id") or 0)),
        "reviews": sorted(reviews, key=lambda r: (r.get("submitted_at") or "", r.get("id") or 0)),
        "review_comments": sorted(review_comments, key=lambda c: (c.get("created_at") or "", c.get("id") or 0)),
        "threads": threads,
        "threads_graphql_verified": graphql_verified,
        "checks": raw.get("checks") or {},
        "warnings": list(raw.get("warnings") or []) + twarn,
        "declared_issue_comments": raw.get("declared_issue_comments", 0),
        "declared_review_comments": raw.get("declared_review_comments", 0),
        "checks_url": f"https://github.com/{repo}/pull/{num}/checks",
    }


def normalize_issue(repo: str, num: int, raw: dict[str, Any], self_login: str) -> dict[str, Any]:
    issue = raw["issue"]
    comments = sorted(raw["comments"], key=lambda c: (c.get("created_at") or "", c.get("id") or 0))
    return {
        "kind": "issue",
        "key": f"issue:{repo}#{num}",
        "repo": repo,
        "number": num,
        "title": issue.get("title") or "",
        "url": issue.get("html_url") or f"https://github.com/{repo}/issues/{num}",
        "state": str(issue.get("state") or "open"),
        "is_open": str(issue.get("state") or "open") == "open",
        "created_at": issue.get("created_at"),
        "updated_at": issue.get("updated_at"),
        "closed_at": issue.get("closed_at"),
        "state_reason": issue.get("state_reason"),
        "merged_at": None,
        "draft": False,
        "mergeable": None,
        "mergeable_state": None,
        "requested_reviewers": [],
        "requested_teams": [],
        "labels": [l.get("name") for l in (issue.get("labels") or []) if isinstance(l, dict)],
        "assignees": [u.get("login") for u in (issue.get("assignees") or []) if u.get("login")],
        "body": issue.get("body") or "",
        "body_excerpt": plain_excerpt(issue.get("body") or "", 700),
        "user": {"login": (issue.get("user") or {}).get("login"), "type": (issue.get("user") or {}).get("type")},
        "issue_comments": comments,
        "reviews": [],
        "review_comments": [],
        "threads": [],
        "threads_graphql_verified": True,
        "checks": {},
        "warnings": list(raw.get("warnings") or []),
        "declared_issue_comments": raw.get("declared_comments", 0),
        "declared_review_comments": 0,
    }


def item_context(item: dict[str, Any]) -> dict[str, Any]:
    ctx = {
        "kind": item["kind"],
        "repo": item["repo"],
        "number": item["number"],
        "key": item["key"],
        "title": item["title"],
        "url": item["url"],
        "state": item["state"],
        "draft": item.get("draft"),
        "body_excerpt": item.get("body_excerpt", ""),
        "labels": item.get("labels", []),
        "assignees": item.get("assignees", []),
    }
    if item["kind"] == "pr":
        ctx.update({
            "base_ref": item.get("base_ref"),
            "head_ref": item.get("head_ref"),
            "head_repo": item.get("head_repo"),
            "requested_reviewers": item.get("requested_reviewers", []),
            "mergeable": item.get("mergeable"),
            "mergeable_state": item.get("mergeable_state"),
        })
    return ctx


# ---------------------------------------------------------------------------
# Row collection and analysis
# ---------------------------------------------------------------------------

@dataclass
class Row:
    dedupe_key: tuple[Any, ...]
    data: dict[str, Any]


class RowCollector:
    def __init__(self) -> None:
        self._by_key: dict[tuple[Any, ...], dict[str, Any]] = {}

    def add(self, dedupe_key: tuple[Any, ...], **fields: Any) -> dict[str, Any]:
        flags = list(fields.pop("flags", []) or [])
        existing = self._by_key.get(dedupe_key)
        if existing is not None:
            for flag in flags:
                if flag not in existing["flags"]:
                    existing["flags"].append(flag)
            for k in ("is_new", "is_edited"):
                if fields.get(k):
                    existing[k] = True
            for k, v in fields.items():
                if k in ("is_new", "is_edited", "flags"):
                    continue
                if v not in (None, "", [], {}) and not existing.get(k):
                    existing[k] = v
                elif k in ("body", "review_state", "thread", "diff_hunk") and v not in (None, "", [], {}):
                    if existing.get(k) in (None, "", [], {}):
                        existing[k] = v
            return existing
        row = {"flags": flags}
        row.update(fields)
        row["dedupe_key"] = dedupe_key
        for k in ("is_new", "is_edited"):
            row.setdefault(k, False)
        self._by_key[dedupe_key] = row
        return row

    def finalize(self, baseline: bool) -> list[dict[str, Any]]:
        rows = list(self._by_key.values())
        for row in rows:
            flags = set(row.get("flags", []))
            row["needs_action"] = bool(flags & ACTION_FLAGS)
            if flags & P0_FLAGS:
                row["priority"] = "P0"
            elif row["needs_action"]:
                row["priority"] = "P1"
            else:
                row["priority"] = "P2"
            if row.get("is_new"):
                origin = "新增"
            elif row.get("is_edited"):
                origin = "已更新"
            elif baseline:
                origin = "基线已有"
            else:
                origin = "遗留"
            row["origin"] = origin
            if row["needs_action"]:
                state_txt = "待处理"
            elif "approved" in flags:
                state_txt = "已批准，无需修复"
            else:
                state_txt = "供参考"
            row["status_label"] = f"{origin} · {state_txt}"
            row["type_label"] = row_type_label(row)
        rank = {"P0": 0, "P1": 1, "P2": 2}
        rows.sort(key=lambda r: (rank.get(r["priority"], 9), r.get("item_key", ""), r.get("created_at") or "", r["kind"]))
        for idx, row in enumerate(rows, 1):
            row["id"] = f"ROW-{idx:03d}"
            row.pop("dedupe_key", None)
        return rows


def row_type_label(row: dict[str, Any]) -> str:
    kind = row.get("kind")
    if kind == "comment":
        ct = row.get("comment_type")
        if ct == "issue_comment":
            return "Issue 评论" if row.get("item_kind") == "issue" else "PR 会话评论"
        if ct == "review_body":
            return f"Review 总评（{REVIEW_STATE_LABELS.get(row.get('review_state'), row.get('review_state') or '')}）"
        if ct == "review_comment":
            loc = ""
            if row.get("path"):
                loc = f" · {row['path']}" + (f":{row['line']}" if row.get("line") is not None else "")
            return "行内 Review 评论" + loc
        return "评论"
    if kind == "review_state":
        return f"Review 结论（{REVIEW_STATE_LABELS.get(row.get('review_state'), row.get('review_state') or '')}）"
    if kind == "ci_failed":
        return "CI 检查未通过（失败/取消等，详见结论）"
    if kind == "merge_conflict":
        return "合并冲突"
    if kind == "review_request":
        return "待我 Review 的 PR"
    if kind == "assigned_issue":
        return "分配给我的 Issue"
    if kind == "inaccessible":
        return "跟踪中的条目无法访问"
    return str(kind or "")


def _thread_context(thread: dict[str, Any], self_login: str) -> dict[str, Any]:
    return {
        "id": thread.get("id"),
        "resolved": thread.get("resolved"),
        "outdated": thread.get("outdated"),
        "path": thread.get("path"),
        "line": thread.get("line"),
        "comments": [
            {
                "author": _user_login(c.get("user")),
                "role": user_class(c.get("user"), self_login),
                "body": c.get("body") or "",
                "created_at": c.get("created_at"),
                "url": c.get("html_url"),
            }
            for c in thread.get("comments", [])
        ],
    }


def _comment_row_fields(item: dict[str, Any], c: dict[str, Any], comment_type: str,
                        self_login: str, thread: dict[str, Any] | None = None,
                        review_state: str | None = None) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "kind": "comment",
        "item_kind": item["kind"],
        "item_key": item["key"],
        "repo": item["repo"],
        "number": item["number"],
        "item_title": item["title"],
        "item_url": item["url"],
        "comment_type": comment_type,
        "author": _user_login(c.get("user")),
        "author_type": user_class(c.get("user"), self_login),
        "created_at": c.get("created_at") or c.get("submitted_at"),
        "updated_at": c.get("updated_at") or c.get("submitted_at"),
        "link": c.get("html_url") or item["url"],
        "body": c.get("body") or "",
    }
    if review_state:
        fields["review_state"] = review_state
    if comment_type == "review_comment":
        fields["path"] = c.get("path")
        fields["line"] = c.get("line") if c.get("line") is not None else c.get("original_line")
        fields["original_line"] = c.get("original_line")
        fields["diff_hunk"] = c.get("diff_hunk") or ""
        fields["in_reply_to_id"] = c.get("in_reply_to_id")
        fields["pull_request_review_id"] = c.get("pull_request_review_id")
        fields["thread"] = _thread_context(thread, self_login) if thread else None
    return fields


def _review_decisive(reviews: list[dict[str, Any]], self_login: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
    """Return (active changes-requested reviews, active approvals, by-login labels)."""
    latest: dict[str, tuple[str, dict[str, Any]]] = {}
    commented: dict[str, list[str]] = {}
    for r in sorted(reviews, key=lambda x: (x.get("submitted_at") or "", x.get("id") or 0)):
        if user_class(r.get("user"), self_login) != "human":
            continue
        login = _user_login(r.get("user"))
        state = (r.get("state") or "").upper()
        if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = (state, r)
        elif state == "COMMENTED":
            commented.setdefault(login, [])
            if login not in commented[login]:
                commented[login].append(login)
    changes: list[dict[str, Any]] = []
    approvals: list[dict[str, Any]] = []
    for login, (state, r) in latest.items():
        if state == "CHANGES_REQUESTED":
            changes.append(r)
        elif state == "APPROVED":
            approvals.append(r)
    changes.sort(key=lambda r: (r.get("submitted_at") or "", r.get("id") or 0))
    approvals.sort(key=lambda r: (r.get("submitted_at") or "", r.get("id") or 0))
    return changes, approvals, commented


def analyze_item(item: dict[str, Any], prev: dict[str, Any] | None, baseline: bool,
                 self_login: str, rows: RowCollector, bot_events: list[dict[str, Any]],
                 item_contexts: dict[str, Any]) -> dict[str, Any]:
    """Analyze one normalized item; add required rows and bot events; return overview entry."""
    is_pr = item["kind"] == "pr"
    is_open = item["is_open"]
    key = item["key"]
    prev_seen_ic = dict((prev or {}).get("seenIssueComments") or {})
    prev_seen_rev = dict((prev or {}).get("seenReviews") or {})
    prev_seen_rc = dict((prev or {}).get("seenReviewComments") or {})
    is_new_item = (prev is None) and not baseline
    transition: str | None = None
    if prev is not None and prev.get("lastKnownState") == "open" and item["state"] != "open":
        transition = item["state"]

    def is_new_or_edited(comments: list[dict[str, Any]], seen_map: dict[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        new_list: list[dict[str, Any]] = []
        edited_list: list[dict[str, Any]] = []
        unchanged: list[dict[str, Any]] = []
        if baseline:
            return [], [], list(comments)
        for c in comments:
            cid = str(c["id"])
            upd = str(c.get("updated_at") or c.get("created_at") or "")
            if cid not in seen_map:
                new_list.append(c)
            elif seen_map[cid] != upd:
                edited_list.append(c)
            else:
                unchanged.append(c)
        return new_list, edited_list, unchanged

    new_ic, edited_ic, _ = is_new_or_edited(item["issue_comments"], prev_seen_ic)
    new_ic_ids = {c["id"] for c in new_ic}
    edited_ic_ids = {c["id"] for c in edited_ic}

    if is_pr:
        new_reviews = [] if baseline else [r for r in item["reviews"] if str(r["id"]) not in prev_seen_rev]
        new_review_ids = {r["id"] for r in new_reviews}
        new_rc, edited_rc, _ = is_new_or_edited(item["review_comments"], prev_seen_rc)
        new_rc_ids = {c["id"] for c in new_rc}
        edited_rc_ids = {c["id"] for c in edited_rc}
    else:
        new_reviews = []
        new_review_ids = set()
        new_rc = []
        edited_rc = []
        new_rc_ids = set()
        edited_rc_ids = set()

    item_contexts[key] = item_context(item)
    cls = lambda user: user_class(user, self_login)

    # ---- review decisions (PR only) --------------------------------------
    active_changes: list[dict[str, Any]] = []
    active_approvals: list[dict[str, Any]] = []
    commented_reviewers: dict[str, list[str]] = {}
    changes_ids: set[int] = set()
    approvals_ids: set[int] = set()
    if is_pr:
        active_changes, active_approvals, commented_reviewers = _review_decisive(item["reviews"], self_login)
        changes_ids = {r["id"] for r in active_changes}
        approvals_ids = {r["id"] for r in active_approvals}

    # ---- conversation-level unanswered comments ---------------------------
    conv: list[dict[str, Any]] = []
    for c in item["issue_comments"]:
        conv.append({
            "source": "issue_comment", "ts": parse_ts(c.get("created_at")), "cls": cls(c.get("user")),
            "body": c.get("body") or "", "author": _user_login(c.get("user")), "obj": c,
            "url": c.get("html_url"),
        })
    if is_pr:
        for r in item["reviews"]:
            body = r.get("body") or ""
            st = (r.get("state") or "").upper()
            if not r.get("submitted_at"):
                continue
            # only content-bearing review bodies matter for reply detection
            if body.strip():
                conv.append({
                    "source": "review_body", "ts": parse_ts(r.get("submitted_at")), "cls": cls(r.get("user")),
                    "body": body, "author": _user_login(r.get("user")), "obj": r, "url": r.get("html_url"),
                })
    conv.sort(key=lambda e: (e["ts"] or datetime.min.replace(tzinfo=timezone.utc), e["author"]))
    human_content = [e for e in conv if e["cls"] == "human" and e["body"].strip()]
    self_content = [e for e in conv if e["cls"] == "self" and e["body"].strip()]
    last_self_ts = max((e["ts"] for e in self_content if e["ts"] is not None), default=None)
    unanswered_conv = [e for e in human_content if last_self_ts is None or (e["ts"] is not None and e["ts"] > last_self_ts)]
    unanswered_conv_keys: set[tuple[str, int]] = set()
    for e in unanswered_conv:
        if e["source"] == "issue_comment":
            unanswered_conv_keys.add(("issue_comment", e["obj"]["id"]))
        elif e["source"] == "review_body":
            unanswered_conv_keys.add(("review", e["obj"]["id"]))

    # ---- inline review threads (PR only) ----------------------------------
    pending_inline_ids: set[int] = set()
    unanswered_inline_ids: set[int] = set()
    thread_by_comment: dict[int, dict[str, Any]] = {}
    threads_for_item: list[dict[str, Any]] = []
    if is_pr:
        for t in item["threads"]:
            humans = [c for c in t["comments"] if cls(c.get("user")) in ("self", "human")]
            for c in t["comments"]:
                thread_by_comment[c["id"]] = t
            if not humans:
                continue
            last = humans[-1]
            last_self_in_thread = max((parse_ts(c.get("created_at")) for c in humans if cls(c.get("user")) == "self" and parse_ts(c.get("created_at"))), default=None)
            # resolved is True -> no action. None means resolution unknown -> conservative pending.
            pending = cls(last.get("user")) == "human" and t.get("resolved") is not True
            if pending:
                for c in humans:
                    if cls(c.get("user")) == "human":
                        cts = parse_ts(c.get("created_at"))
                        if last_self_in_thread is None or (cts is not None and cts > last_self_in_thread):
                            unresolved_ids_for_thread = True
                            unanswered_inline_ids.add(c["id"])
                pending_inline_ids.add(t["id"])

    # ---- helper to append bot events --------------------------------------
    def add_bot_event(c: dict[str, Any], kind: str, review_state: str | None = None, thread: dict[str, Any] | None = None) -> None:
        ev = {
            "item_key": key,
            "item_kind": item["kind"],
            "repo": item["repo"],
            "number": item["number"],
            "item_title": item["title"],
            "item_url": item["url"],
            "kind": kind,
            "author": _user_login(c.get("user")),
            "created_at": c.get("created_at") or c.get("submitted_at"),
            "url": c.get("html_url") or item["url"],
            "body": clean_for_label(c.get("body") or ""),
            "raw_body_excerpt": plain_excerpt(c.get("body") or "", 700),
            "path": c.get("path"),
            "line": c.get("line") if c.get("line") is not None else c.get("original_line"),
            "review_state": review_state,
        }
        bot_events.append(ev)

    # ---- PR / issue issue-comments ----------------------------------------
    for c in item["issue_comments"]:
        role = cls(c.get("user"))
        cid = c["id"]
        is_new = cid in new_ic_ids
        is_edited = cid in edited_ic_ids
        if role == "bot":
            if is_new or is_edited:
                add_bot_event(c, "issue_comment")
            continue
        if role == "self":
            continue
        unanswered = is_open and ("issue_comment", cid) in unanswered_conv_keys
        baseline_inventory = baseline and is_open
        if not (is_new or is_edited or unanswered or baseline_inventory):
            continue
        flags: list[str] = []
        if unanswered:
            flags.append("unanswered")
        elif is_new or is_edited or baseline_inventory:
            flags.append("info")
        rows.add(
            ("issue_comment", cid),
            flags=flags,
            is_new=is_new,
            is_edited=is_edited,
            kind="comment",
            item_kind=item["kind"],
            item_key=key,
            repo=item["repo"],
            number=item["number"],
            item_title=item["title"],
            item_url=item["url"],
            comment_type="issue_comment",
            author=_user_login(c.get("user")),
            author_type=role,
            created_at=c.get("created_at"),
            updated_at=c.get("updated_at"),
            link=c.get("html_url") or item["url"],
            body=c.get("body") or "",
        )

    # ---- PR reviews --------------------------------------------------------
    if is_pr:
        for r in item["reviews"]:
            role = cls(r.get("user"))
            rid = r["id"]
            st = (r.get("state") or "").upper()
            body = r.get("body") or ""
            is_new = rid in new_review_ids
            if role == "bot":
                if is_new:
                    add_bot_event(r, "review", review_state=st)
                continue
            if role != "human":
                continue
            body_nonempty = bool(body.strip())
            unanswered = is_open and ("review", rid) in unanswered_conv_keys
            is_active_change = is_open and rid in changes_ids
            is_active_approval = is_open and rid in approvals_ids
            required = False
            if body_nonempty:
                required = is_new or unanswered or is_active_change or (is_active_approval and is_new) or (baseline and is_open)
            else:
                if is_new and st in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                    required = True
                if is_active_change:
                    required = True
                if baseline and is_open and st in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                    required = True
            if not required:
                continue
            flags = []
            if is_active_change:
                flags.append("changes_requested")
            elif is_active_approval:
                flags.append("approved")
            if unanswered:
                flags.append("unanswered")
            if not flags:
                flags.append("info")
            fields = {
                "kind": "comment",
                "item_kind": "pr",
                "item_key": key,
                "repo": item["repo"],
                "number": item["number"],
                "item_title": item["title"],
                "item_url": item["url"],
                "comment_type": "review_body",
                "author": _user_login(r.get("user")),
                "author_type": "human",
                "created_at": r.get("submitted_at"),
                "updated_at": r.get("submitted_at"),
                "link": r.get("html_url") or item["url"],
                "body": body,
                "review_state": st,
            }
            rows.add(("review", rid), flags=flags, is_new=is_new, is_edited=False, **fields)

        # Active changes-requested must ALWAYS be represented, even when the
        # reviewer left no body and inline comments were already answered.
        for r in active_changes:
            rid = r["id"]
            existing = rows.add(("review", rid), flags=["changes_requested"], is_new=(rid in new_review_ids))
            # If a return from add() was created just now, fill its context.
            target = rows._by_key[("review", rid)]
            target.setdefault("kind", "comment")
            target.setdefault("item_kind", "pr")
            target.setdefault("item_key", key)
            target.setdefault("repo", item["repo"])
            target.setdefault("number", item["number"])
            target.setdefault("item_title", item["title"])
            target.setdefault("item_url", item["url"])
            target.setdefault("comment_type", "review_body")
            target.setdefault("author", _user_login(r.get("user")))
            target.setdefault("author_type", "human")
            target.setdefault("created_at", r.get("submitted_at"))
            target.setdefault("updated_at", r.get("submitted_at"))
            target.setdefault("link", r.get("html_url") or item["url"])
            target.setdefault("body", r.get("body") or "")
            target["review_state"] = (r.get("state") or "").upper()
            if not target.get("body") and (r.get("body") or ""):
                target["body"] = r.get("body") or ""

        # ---- inline review comments ---------------------------------------
        for c in item["review_comments"]:
            role = cls(c.get("user"))
            cid = c["id"]
            is_new = cid in new_rc_ids
            is_edited = cid in edited_rc_ids
            if role == "bot":
                if is_new or is_edited:
                    add_bot_event(c, "review_comment", thread=thread_by_comment.get(cid))
                continue
            if role == "self":
                continue
            t = thread_by_comment.get(cid)
            pending = cid in unanswered_inline_ids and bool(t and t.get("resolved") is not True)
            unanswered = is_open and pending
            baseline_inventory = baseline and is_open
            if not (is_new or is_edited or unanswered or baseline_inventory):
                continue
            flags = []
            if unanswered:
                flags.append("inline_unresolved")
            elif is_new or is_edited or baseline_inventory:
                flags.append("info")
            fields = _comment_row_fields(item, c, "review_comment", self_login, t)
            rows.add(("review_comment", cid), flags=flags, is_new=is_new, is_edited=is_edited, **fields)

        # ---- synthetic PR-level action rows --------------------------------
        if is_open:
            checks = item.get("checks") or {}
            if checks.get("overall") == "failing":
                failing_names = [x.get("name") for x in checks.get("failing", [])]
                rows.add(
                    ("ci_failed", key),
                    flags=["ci_failed"],
                    is_new=False,
                    is_edited=False,
                    kind="ci_failed",
                    item_kind="pr",
                    item_key=key,
                    repo=item["repo"],
                    number=item["number"],
                    item_title=item["title"],
                    item_url=item["url"],
                    link=item.get("checks_url") or item["url"],
                    author=None,
                    created_at=item.get("updated_at"),
                    failing_checks=checks.get("failing", []),
                    pending_checks=checks.get("pending", []),
                    checks_source=checks.get("source"),
                    body="CI 失败的检查：" + "、".join(str(n) for n in failing_names),
                )
            conflict = item.get("mergeable") is False or item.get("mergeable_state") == "dirty"
            if conflict:
                rows.add(
                    ("merge_conflict", key),
                    flags=["merge_conflict"],
                    is_new=False,
                    is_edited=False,
                    kind="merge_conflict",
                    item_kind="pr",
                    item_key=key,
                    repo=item["repo"],
                    number=item["number"],
                    item_title=item["title"],
                    item_url=item["url"],
                    link=item["url"],
                    author=None,
                    created_at=item.get("updated_at"),
                    mergeable=item.get("mergeable"),
                    mergeable_state=item.get("mergeable_state"),
                    body="GitHub 判定该 PR 与 base 存在合并冲突。",
                )

    # ---- overview entry ----------------------------------------------------
    new_human_count = 0
    for c in new_ic:
        if cls(c.get("user")) == "human":
            new_human_count += 1
    new_bot_count = 0
    if is_pr:
        new_human_reviews = [r for r in item["reviews"] if r["id"] in new_review_ids and cls(r.get("user")) == "human"
                             and ((r.get("body") or "").strip() or (r.get("state") or "").upper() in ("APPROVED", "CHANGES_REQUESTED"))]
        new_human_count += len(new_human_reviews)
        for c in new_rc:
            if cls(c.get("user")) == "human":
                new_human_count += 1
        new_bot_count = sum(1 for e in bot_events if e["item_key"] == key)
    else:
        new_bot_count = sum(1 for e in bot_events if e["item_key"] == key)
    # bot events count for this item can include multiple kinds; computed after loops.

    overview: dict[str, Any] = {
        "key": key,
        "kind": item["kind"],
        "repo": item["repo"],
        "number": item["number"],
        "title": item["title"],
        "url": item["url"],
        "state": item["state"],
        "draft": bool(item.get("draft")),
        "is_new_item": bool(is_new_item),
        "transition": transition,
        "new_human_count": new_human_count,
        "new_bot_count": new_bot_count,
        "has_new_activity": bool(new_human_count or new_bot_count or (is_new_item and not baseline)),
        "unanswered_external": len([1 for e in human_content if ("issue_comment", e["obj"]["id"]) in unanswered_conv_keys or ("review", e["obj"]["id"]) in unanswered_conv_keys]),
        "unresolved_inline": len([cid for cid in unanswered_inline_ids if cid in {c["id"] for c in item["review_comments"]}]),
        "issue_comments_total": len(item["issue_comments"]),
        "reviews_total": len(item["reviews"]),
        "review_comments_total": len(item["review_comments"]),
        "reviews_graphql_verified": item.get("threads_graphql_verified", True),
        "checks": {
            "overall": (item.get("checks") or {}).get("overall", "none") if is_pr else None,
            "failing_names": [x.get("name") for x in (item.get("checks") or {}).get("failing", [])] if is_pr else [],
            "failing_details": [
                {"name": x.get("name"), "conclusion": x.get("conclusion"), "status": x.get("status")}
                for x in ((item.get("checks") or {}).get("failing", []) if is_pr else [])
            ],
            "pending_names": [x.get("name") for x in (item.get("checks") or {}).get("pending", [])] if is_pr else [],
            "passing_count": (item.get("checks") or {}).get("passing_count", 0) if is_pr else 0,
            "total_count": (item.get("checks") or {}).get("total_count", 0) if is_pr else 0,
            "source": (item.get("checks") or {}).get("source") if is_pr else None,
        },
        "requested_reviewers": item.get("requested_reviewers", []),
        "changes_requested_by": [_user_login(r.get("user")) for r in active_changes],
        "approved_by": [_user_login(r.get("user")) for r in active_approvals],
        "commented_by": sorted(commented_reviewers.keys()),
        "mergeable": item.get("mergeable"),
        "mergeable_state": item.get("mergeable_state"),
        "base_ref": item.get("base_ref"),
        "head_ref": item.get("head_ref"),
        "item_key": key,
    }

    # ---- candidate state entry --------------------------------------------
    seen_ic = dict(prev_seen_ic)
    for c in item["issue_comments"]:
        seen_ic[str(c["id"])] = str(c.get("updated_at") or c.get("created_at") or "")
    seen_rev = dict(prev_seen_rev)
    if is_pr:
        for r in item["reviews"]:
            seen_rev[str(r["id"])] = str(r.get("submitted_at") or "")
    seen_rc = dict(prev_seen_rc)
    if is_pr:
        for c in item["review_comments"]:
            seen_rc[str(c["id"])] = str(c.get("updated_at") or c.get("created_at") or "")
    new_state = {
        "kind": item["kind"],
        "repo": item["repo"],
        "number": item["number"],
        "title": item["title"],
        "url": item["url"],
        "state": item["state"],
        "lastKnownState": item["state"],
        "archived": not is_open,
        "firstSeenAt": (prev or {}).get("firstSeenAt") or (overview["is_new_item"] and "") or "",
        "lastSeenAt": "",
        "seenIssueComments": seen_ic,
        "seenReviews": seen_rev,
        "seenReviewComments": seen_rc,
    }
    overview["_candidate_state"] = new_state
    return overview


# ---------------------------------------------------------------------------
# Rendering: bot section, overview, audit, input, template
# ---------------------------------------------------------------------------

def format_checks_short(ov: dict[str, Any]) -> str:
    if ov.get("kind") != "pr":
        return "—"
    ch = ov.get("checks") or {}
    overall = ch.get("overall")
    if overall == "failing":
        names = ch.get("failing_names") or []
        details = ch.get("failing_details") or [{"name": n, "conclusion": None} for n in names]
        parts: list[str] = []
        for d in details[:3]:
            conclusion = d.get("conclusion")
            parts.append(f"{d.get('name')}（{conclusion}）" if conclusion else str(d.get("name")))
        more = f" 等{len(details)}项" if len(details) > 3 else ""
        return "未通过：" + "、".join(parts) + more
    if overall == "pending":
        names = ch.get("pending_names") or []
        return f"进行中（{len(names)} 项）"
    if overall == "passing":
        return f"通过（{ch.get('passing_count', 0)} 项）"
    if overall == "unavailable":
        return "无法获取"
    return "无检查"


def format_review_short(ov: dict[str, Any]) -> str:
    if ov.get("kind") != "pr":
        return "—"
    parts: list[str] = []
    if ov.get("changes_requested_by"):
        parts.append("要求修改：" + "、".join(ov["changes_requested_by"]))
    if ov.get("approved_by"):
        parts.append("已批准：" + "、".join(ov["approved_by"]))
    if ov.get("commented_by"):
        parts.append("评论：" + "、".join(ov["commented_by"]))
    if ov.get("requested_reviewers"):
        parts.append("等待：" + "、".join(ov["requested_reviewers"]))
    return "；".join(parts) if parts else "暂无外部 review"


def state_label(ov: dict[str, Any]) -> str:
    if ov.get("inaccessible"):
        return "无法访问"
    st = ov.get("state")
    if st == "merged":
        return "已合并"
    if st == "closed":
        return "已关闭"
    if ov.get("transition"):
        return "已合并" if ov["transition"] == "merged" else "已关闭"
    if ov.get("draft"):
        return "Open · Draft"
    return "Open"


def new_activity_label(ov: dict[str, Any]) -> str:
    parts: list[str] = []
    if ov.get("transition"):
        parts.append("本次关闭/合并")
    if ov.get("is_new_item"):
        parts.append("新条目")
    if ov.get("inaccessible"):
        parts.append("无法访问")
    if ov.get("new_human_count"):
        parts.append(f"真人 {ov['new_human_count']}")
    if ov.get("new_bot_count"):
        parts.append(f"机器人 {ov['new_bot_count']}")
    return "；".join(parts) if parts else "—"


def render_overview_tables(overview: list[dict[str, Any]]) -> tuple[str, str]:
    prs = [o for o in overview if o.get("kind") == "pr"]
    issues = [o for o in overview if o.get("kind") == "issue"]
    # Actionable first, then by repo/number
    def sort_key(o: dict[str, Any]) -> tuple[Any, ...]:
        return (0 if o.get("action_row_ids") else 1, o.get("transition") is not None, o.get("inaccessible", False), o.get("repo", ""), o.get("number", 0))
    prs.sort(key=sort_key)
    issues.sort(key=sort_key)

    lines = ["<!-- overview:pr -->", "### PR 最新状态总览", ""]
    if not prs:
        lines.append("本期没有跟踪中的 PR。")
    else:
        lines += [
            "| PR | 状态 | Review | CI | 待处理 | 本次新增 | 链接 |",
            "|---|---|---|---|---|---|---|",
        ]
        for o in prs:
            title = o.get("title") or ""
            link_title = title if len(title) <= 52 else title[:50].rstrip() + "…"
            item_cell = f"`{o['repo']}#{o['number']}` " + md_link(link_title, o["url"])
            action_n = len(o.get("action_row_ids") or [])
            pending_cell = f"{action_n} 项" if action_n else "—"
            lines.append("| " + " | ".join([
                item_cell,
                state_label(o),
                md_escape(format_review_short(o)),
                md_escape(format_checks_short(o)),
                pending_cell,
                md_escape(new_activity_label(o)),
                md_link("打开", o["url"]),
            ]) + " |")
    pr_text = "\n".join(lines)

    lines = ["<!-- overview:issue -->", "### Issue 最新状态总览", ""]
    if not issues:
        lines.append("本期没有跟踪中的 Issue。")
    else:
        lines += [
            "| Issue | 状态 | 评论总数 | 待处理 | 本次新增 | 链接 |",
            "|---|---|---|---|---|---|",
        ]
        for o in issues:
            title = o.get("title") or ""
            link_title = title if len(title) <= 52 else title[:50].rstrip() + "…"
            item_cell = f"`{o['repo']}#{o['number']}` " + md_link(link_title, o["url"])
            action_n = len(o.get("action_row_ids") or [])
            pending_cell = f"{action_n} 项" if action_n else "—"
            lines.append("| " + " | ".join([
                item_cell,
                state_label(o),
                str(o.get("issue_comments_total", 0)),
                pending_cell,
                md_escape(new_activity_label(o)),
                md_link("打开", o["url"]),
            ]) + " |")
    issue_text = "\n".join(lines)
    return pr_text, issue_text


def finalize_bot_events(bot_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rank = {"issue_comment": 0, "review": 1, "review_comment": 2}
    bot_events.sort(key=lambda e: (e.get("item_key", ""), e.get("created_at") or "", rank.get(e.get("kind"), 9), e.get("url") or ""))
    for idx, ev in enumerate(bot_events, 1):
        ev["id"] = f"BOT-{idx:03d}"
    return bot_events


def render_bot_section(bot_events: list[dict[str, Any]]) -> str:
    lines = ["<!-- bot-section -->", "### 机器人 / 自动化新动态（完整逐条列出，不计入人工待办）", ""]
    if not bot_events:
        lines.append("本期没有新增机器人/自动化评论。")
        return "\n".join(lines)
    lines += [
        f"本期共 **{len(bot_events)}** 条机器人/自动化新增或更新（均已完整读取；完整原文保存在 `scan.json`，摘要仅用于速览）：",
        "",
        "| 编号 | 条目 | 机器人 | 类型 / 位置 | 内容摘要 | 链接 |",
        "|---|---|---|---|---|---|",
    ]
    kind_label = {"issue_comment": "会话评论", "review": "Review", "review_comment": "行内评论"}
    for ev in bot_events:
        item_cell = f"`{ev['repo']}#{ev['number']}`"
        k = kind_label.get(ev.get("kind"), ev.get("kind") or "")
        if ev.get("review_state"):
            k += f"（{REVIEW_STATE_LABELS.get(ev['review_state'], ev['review_state'])}）"
        if ev.get("path"):
            k += f" · {ev['path']}" + (f":{ev['line']}" if ev.get("line") is not None else "")
        excerpt = ev.get("raw_body_excerpt") or "(无正文)"
        if ev.get("kind") == "review" and not excerpt:
            excerpt = "(无总评正文，见行内评论)"
        lines.append("| " + " | ".join([
            ev["id"],
            item_cell,
            md_escape(ev.get("author") or ""),
            md_escape(k),
            md_escape(excerpt),
            f"[查看]({ev['url']}) <!-- bot:{ev['id']} -->",
        ]) + " |")
    return "\n".join(lines)


def render_audit_section(audit: dict[str, Any]) -> str:
    lines = ["<!-- audit-section -->", "### 数据完整性核对", ""]
    mode = "基线扫描（首次运行，历史评论不列为新增）" if audit.get("baseline") else "增量扫描"
    lines.append(f"- 扫描模式：{mode}；账号 `{audit.get('login')}`。")
    lines.append(f"- 扫描批次：`{audit.get('scanId')}`。")
    lines.append(f"- 扫描时间：{audit.get('scan_started_local')} 至 {audit.get('scan_finished_local')}（北京时间）；上次成功扫描：{audit.get('last_scan_local') or '无（本次建立基线）'}。")
    lines.append(
        f"- 覆盖对象：{audit.get('open_prs', 0)} 个 open PR、{audit.get('open_issues', 0)} 个 open Issue；"
        f"另跟踪本次关闭/合并 {audit.get('transitions', 0)} 个、无法访问 {audit.get('inaccessible', 0)} 个。"
    )
    lines.append(
        "- 评论区全量读取（每一页都取到最后一页，并与 GitHub API 声明的数量核对）："
    )
    lines.append(
        f"  - PR 会话评论：读取 {audit.get('pr_issue_comments_fetched', 0)} 条（API 声明 {audit.get('pr_issue_comments_declared', 0)} 条）；"
        f"PR Review 提交记录：{audit.get('pr_reviews_fetched', 0)} 条；"
        f"PR 行内 Review 评论：读取 {audit.get('pr_review_comments_fetched', 0)} 条（API 声明 {audit.get('pr_review_comments_declared', 0)} 条）。"
    )
    lines.append(
        f"  - Issue 评论：读取 {audit.get('issue_comments_fetched', 0)} 条（API 声明 {audit.get('issue_comments_declared', 0)} 条）。"
    )
    lines.append(f"  - 合计读取评论/Review 记录：{audit.get('total_records_fetched', 0)} 条；逐项计数核对：{audit.get('count_check_result', '通过')}。")
    if audit.get("thread_graphql_checked_prs", 0):
        lines.append(
            f"  - 行内线程核对：GraphQL 线程与 REST 行内评论在 {audit.get('thread_graphql_ok_prs', 0)}/{audit.get('thread_graphql_checked_prs', 0)} 个 PR 上完全一一对应"
            f"（覆盖 {audit.get('thread_graphql_mapped', 0)}/{audit.get('pr_review_comments_fetched', 0)} 条）；其余采用 REST 线程回退并在备注中标明。"
        )
    if audit.get("baseline"):
        lines.append("- 本期新增统计：基线建立，不将历史评论计为新增；从下次运行开始只把基线之后出现的评论列为“新增”。")
    else:
        lines.append(
            f"- 本期新增：外部真人评论/Review 事件 {audit.get('new_external_human', 0)} 条；"
            f"机器人/自动化新增或更新 {audit.get('new_bot_events', 0)} 条；"
            f"另有自己新增的评论 {audit.get('new_self_comments', 0)} 条（不计入外部评论）。"
        )
    if audit.get("warnings"):
        lines.append("- 备注 / 警告：")
        for w in audit["warnings"]:
            lines.append(f"  - {w}")
    else:
        lines.append("- 备注 / 警告：无。")
    lines.append("- 说明：机器人/自动化评论已完整读取；仅本轮新增/编辑的事件逐条列入机器人表（基线不重复历史机器人评论），不进入人工待办；这些事件保存在本轮 `scan.json` 的 `bot_events` 中。");
    return "\n".join(lines)


def format_row_detail(row: dict[str, Any], ctx: dict[str, Any] | None, baseline: bool) -> str:
    lines: list[str] = []
    lines.append(f"### {row['id']} · {row['priority']} · {row['type_label']}")
    lines.append(f"- 条目：`{row['repo']}#{row['number']}` · {md_link(row.get('item_title') or '', row.get('item_url') or '')}")
    lines.append(f"- 处理状态：{row['status_label']}；机器标记 flags = `{', '.join(row.get('flags') or [])}`；needs_action = {str(row.get('needs_action')).lower()}")
    if row.get("kind") == "comment":
        lines.append(f"- 评论人：`{row.get('author')}`（{row.get('author_type')}）；评论时间：{local_str(row.get('created_at'))}（北京时间，UTC {row.get('created_at')}）")
    lines.append(f"- 直达链接：{row.get('link')}")
    if row.get("comment_type") == "review_comment":
        lines.append(f"- 文件位置：`{row.get('path')}` 第 {row.get('line')} 行（original_line={row.get('original_line')}；in_reply_to_id={row.get('in_reply_to_id')}）")
    elif row.get("comment_type") == "review_body" or row.get("kind") == "review_state":
        lines.append(f"- Review 结论：{REVIEW_STATE_LABELS.get(row.get('review_state'), row.get('review_state'))}（{row.get('review_state')}）")
    if row.get("kind") == "comment" and row.get("body"):
        lines.append("- 评论原文：")
        lines.append(fenced(row["body"], "text"))
    elif row.get("kind") == "review_state" and row.get("body"):
        lines.append("- Review 正文：")
        lines.append(fenced(row["body"], "text"))
    if row.get("kind") == "ci_failed":
        lines.append("- 未通过的检查（保留原始 status/conclusion，勿把 cancelled 写成测试断言失败）：")
        for f in row.get("failing_checks") or []:
            lines.append(f"  - {f.get('name')} · status={f.get('status')} conclusion={f.get('conclusion')} · {f.get('html_url') or f.get('details_url') or ''}")
        if row.get("pending_checks"):
            lines.append("- 仍在进行中的检查：" + "、".join(str(x.get("name")) for x in row["pending_checks"]))
    if row.get("kind") == "merge_conflict":
        lines.append(f"- GitHub 合并状态：mergeable={row.get('mergeable')}，mergeable_state={row.get('mergeable_state')}")
    if row.get("kind") == "review_request":
        lines.append(f"- 说明：PR 正在请求你 review；PR 作者 `{row.get('author')}`。")
        lines.append("- 条目背景摘录：" + ((ctx or {}).get("body_excerpt") or row.get("body") or "")[:600])
    if row.get("kind") == "assigned_issue":
        lines.append(f"- 说明：该 Issue 分配给你；Issue 作者 `{row.get('author')}`。")
        lines.append("- 条目背景摘录：" + ((ctx or {}).get("body_excerpt") or row.get("body") or "")[:600])
    if row.get("kind") == "inaccessible":
        lines.append("- 说明：上次跟踪时仍为 open，本次无法访问（404），可能被删除、转移或权限变化。")
    # Thread + diff context for inline comments
    thread = row.get("thread")
    if thread:
        res = thread.get("resolved")
        res_txt = "True（已解决）" if res is True else ("False（未解决）" if res is False else "未知（GraphQL 未返回，保守按未解决处理）")
        lines.append(f"- 行内线程：resolved={res_txt}；outdated={thread.get('outdated')}；path={thread.get('path')}；line={thread.get('line')}")
        lines.append("  - 线程全部发言（按时间顺序）：")
        for i, tc in enumerate(thread.get("comments") or [], 1):
            role = {"self": "你自己", "human": "外部真人", "bot": "机器人"}.get(tc.get("role"), tc.get("role"))
            lines.append(f"    {i}. [{role}] `{tc.get('author')}` · {local_str(tc.get('created_at'))} · {tc.get('url')}")
            lines.append(f"       {tc.get('body') or ''}".replace("\n", "\n       "))
    if row.get("diff_hunk"):
        lines.append("- 评论所附 diff hunk：")
        lines.append(fenced(row["diff_hunk"], "diff"))
    if ctx:
        lines.append(
            f"- 条目背景：{ctx.get('title')}；状态={ctx.get('state')}"
            + (f"；draft={ctx.get('draft')}；分支 {ctx.get('head_ref')} → {ctx.get('base_ref')}" if ctx.get("kind") == "pr" else "")
        )
        if ctx.get("body_excerpt"):
            lines.append("- 条目正文摘录：" + ctx["body_excerpt"])
    # Other comments in same review/PR context can help; we intentionally leave that to the listed rows & thread.
    return "\n".join(lines)


def build_report_template(scan: dict[str, Any], template_rows: list[dict[str, Any]]) -> str:
    audit = scan["audit"]
    scan_id = scan["scanId"]
    local_date = scan["localDate"]
    local_time = scan["scanFinishedLocal"]
    mode = "基线扫描（首次建立基线；历史评论不计入新增）" if audit.get("baseline") else "增量扫描（仅把基线之后的新内容标为新增）"
    header = [
        f"# GitHub 每日巡检 · {local_date}",
        "",
        f"> 账号 `{scan['login']}` · 扫描时间 {local_time}（北京时间）· {mode}",
        f"> 已完整读取：{audit.get('open_prs', 0)} 个 open PR + {audit.get('open_issues', 0)} 个 open Issue 的全部评论区（分页到底，计数核对通过）；另含本次关闭/合并 {audit.get('transitions', 0)} 个、无法访问 {audit.get('inaccessible', 0)} 个。",
        f"> 主表共 **{len(template_rows)}** 行（待处理 {audit.get('action_rows', 0)} 行，供参考 {audit.get('info_rows', 0)} 行）；本期外部真人新增/更新 {audit.get('new_external_human', 0)} 条，机器人新增/更新 {audit.get('new_bot_events', 0)} 条。",
        "",
        "## 今日优先",
        "",
        "- 待填写（用 2–4 条短句说明今天最先处理什么；若无待处理事项，写“今天没有需要你出手的事项”。）",
        "",
        "## 主表：逐条处理清单（按优先级排序）",
        "",
        "| 优先级 | 条目 | 评论人 / 类型 | 评论大意 | 我们的修复 / 回复意见 | 状态 | 链接 |",
        "|---|---|---|---|---|---|---|",
    ]
    row_lines: list[str] = []
    for r in template_rows:
        item_title = r.get("item_title") or ""
        short_title = item_title if len(item_title) <= 38 else item_title[:36].rstrip() + "…"
        item_cell = f"`{r['repo']}#{r['number']}` " + md_link(short_title, r.get("item_url") or "")
        if r.get("kind") == "comment":
            who = f"`{r.get('author')}` · {r['type_label']}"
            if r.get("thread") and r["thread"].get("outdated"):
                who += " · outdated"
        elif r.get("kind") in ("review_state",):
            who = f"`{r.get('author')}` · {r['type_label']}"
        else:
            who = "— · " + r["type_label"]
        if r.get("kind") == "comment":
            link_label = "查看原评论"
        elif r.get("kind") == "ci_failed":
            link_label = "查看检查"
        elif r.get("kind") == "review_state":
            link_label = "查看 Review"
        elif r.get("kind") == "review_request":
            link_label = "打开 PR"
        elif r.get("kind") == "assigned_issue":
            link_label = "打开 Issue"
        else:
            link_label = "打开"
        links = f"[{link_label}]({r.get('link')})"
        if r.get("kind") == "comment" and r.get("item_url") and r.get("link") != r.get("item_url"):
            links += f" · {md_link('条目', r.get('item_url'))}"
        cells = [
            r["priority"],
            md_escape(item_cell) if False else item_cell,
            md_escape(who),
            "待填写",
            "待填写",
            md_escape(r["status_label"]),
            f"{links} <!-- row:{r['id']} -->",
        ]
        row_lines.append("| " + " | ".join(cells) + " |")
    if not template_rows:
        row_lines.append("| — | 本期没有新增外部评论或待处理项 | — | — | — | — | — |")
    # If there are zero required rows, verify still expects no row markers, fine.
    parts = header + row_lines + [""]
    parts.append(scan["_overview_pr"])
    parts.append("")
    parts.append(scan["_overview_issue"])
    parts.append("")
    parts.append(scan["_bot_section"])
    parts.append("")
    parts.append(scan["_audit_section"])
    parts.append("")
    return "\n".join(parts)


def build_input_md(scan: dict[str, Any]) -> str:
    audit = scan["audit"]
    lines: list[str] = []
    lines.append("# GitHub 巡检输入包（供生成日报使用，不直接发给用户）")
    lines.append("")
    lines.append(f"- scanId：`{scan['scanId']}`；账号：`{scan['login']}`；模式：{'基线扫描' if audit.get('baseline') else '增量扫描'}。")
    lines.append(f"- 扫描时间：{scan['scanStartedLocal']} 至 {scan['scanFinishedLocal']}（北京时间）；上次成功扫描：{audit.get('last_scan_local') or '无'}。")
    lines.append(f"- 已完整读取：{audit.get('open_prs', 0)} 个 open PR + {audit.get('open_issues', 0)} 个 open Issue 的全部评论区；合计 {audit.get('total_records_fetched', 0)} 条评论/Review 记录（分页到底，计数核对通过）。")
    lines.append(f"- 主表必须覆盖：**{len(scan['required'])} 行**（待处理 {audit.get('action_rows', 0)} 行，供参考 {audit.get('info_rows', 0)} 行）；机器人新动态 {len(scan.get('bot_events', []))} 条（另表逐条列出）；新关闭/合并 {audit.get('transitions', 0)} 个；无法访问 {audit.get('inaccessible', 0)} 个。")
    lines.append("")
    lines.append("## 使用规则（必须遵守）")
    lines.append("")
    lines.append("1. 最终日报必须包含下面**每一行** `ROW-xxx` 对应的内容；每行的 `<!-- row:ROW-xxx -->` 标记原样保留，不能删除、改写，也不能漏行。")
    lines.append("2. 每一行的“评论大意”用中文概括评论者说了什么、要求什么；“我们的修复/回复意见”给出具体可执行的代码修改方向或回复思路。")
    lines.append("3. 修复意见要基于下面的原文、线程上下文、diff hunk、条目背景；信息不足时明确写“需先查看某个文件/上下文”，不要编造未提供的代码事实。对仅知悉/已处理的评论，写清“无需动作”及原因即可。")
    lines.append("4. 机器人动态表、PR/Issue 总览表、完整性核对也要保留在最终日报中；`<!-- bot:BOT-xxx -->`、`<!-- overview:pr -->` 等标记不要删除。")
    lines.append("5. 不要调用 GitHub 写入接口；不要改动 `state` 或 `scan.json`。")
    lines.append("")
    lines.append("## 逐行输入")
    lines.append("")
    for row in scan["required"]:
        ctx = (scan.get("item_contexts") or {}).get(row.get("item_key") or "")
        lines.append(format_row_detail(row, ctx, bool(audit.get("baseline"))))
        lines.append("")
    if not scan["required"]:
        lines.append("本期没有任何必须列入主表的行（无新增外部评论、无遗留待处理项、无 CI 失败/冲突）。日报主表写“本期没有新增外部评论或待处理项”即可，但仍需保留总览、机器人动态（如有）与完整性核对。")
        lines.append("")
    lines.append("## 机器人 / 自动化动态（转抄到日报的对应章节）")
    lines.append("")
    lines.append(scan["_bot_section"])
    lines.append("")
    lines.append("## PR / Issue 最新状态总览（转抄到日报）")
    lines.append("")
    lines.append(scan["_overview_pr"])
    lines.append("")
    lines.append(scan["_overview_issue"])
    lines.append("")
    lines.append("## 完整性核对（转抄到日报）")
    lines.append("")
    lines.append(scan["_audit_section"])
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Command: collect
# ---------------------------------------------------------------------------

def cmd_collect(args: argparse.Namespace) -> int:
    started = now_utc()
    scan_id = started.strftime("%Y%m%dT%H%M%SZ")
    state_path = Path(args.state).resolve() if args.state else DEFAULT_STATE
    login_target = args.login or DEFAULT_LOGIN
    token = get_token()
    page_size = args.page_size or int(os.environ.get("GITHUB_DAILY_PAGE_SIZE") or DEFAULT_PAGE_SIZE)
    page_size = max(1, min(page_size, MAX_PAGE_SIZE))
    workers = max(1, min(int(args.workers or DEFAULT_WORKERS), 12))
    client = GitHubClient(token, per_page=page_size, verbose=True)

    me = client.get("/user")
    login = (me or {}).get("login") or ""
    if login.lower() != login_target.lower():
        raise FatalError(f"当前 gh 登录账号是 {login!r}，不是预期的 {login_target!r}。如要换账号，请重新 gh auth login 或修改 --login。")
    prev_state: dict[str, Any] | None = None
    if state_path.exists():
        try:
            prev_state = load_json(state_path)
            if prev_state.get("login", "").lower() != login.lower():
                raise FatalError("state 文件中的账号与当前登录账号不一致，拒绝继续。")
        except json.JSONDecodeError as exc:
            raise FatalError(f"state 文件损坏：{exc}") from None
    baseline = prev_state is None
    prev_items: dict[str, Any] = (prev_state or {}).get("items") or {}
    prev_last_scan = (prev_state or {}).get("lastScanAt")
    eprint(f"[collect] login={login} baseline={baseline} page_size={page_size} workers={workers}")

    # ---------- discover open authored PRs/issues ----------
    open_pr_search = search_all(client, f"author:{login} type:pr state:open", sort="created", order="asc")
    open_issue_search = search_all(client, f"author:{login} type:issue state:open", sort="created", order="asc")
    open_pr_map: dict[str, dict[str, Any]] = {}
    for it in open_pr_search:
        repo = it["repository_url"].split("/repos/")[-1]
        open_pr_map[f"pr:{repo}#{it['number']}"] = it
    open_issue_map: dict[str, dict[str, Any]] = {}
    for it in open_issue_search:
        repo = it["repository_url"].split("/repos/")[-1]
        open_issue_map[f"issue:{repo}#{it['number']}"] = it

    # Tasks: all current open items + previously tracked open items no longer in search.
    tasks: dict[str, dict[str, Any]] = {}
    for key, it in open_pr_map.items():
        repo = it["repository_url"].split("/repos/")[-1]
        tasks[key] = {"kind": "pr", "repo": repo, "number": it["number"], "key": key, "reason": "open"}
    for key, it in open_issue_map.items():
        repo = it["repository_url"].split("/repos/")[-1]
        tasks[key] = {"kind": "issue", "repo": repo, "number": it["number"], "key": key, "reason": "open"}
    for key, prev in prev_items.items():
        if prev.get("archived") or prev.get("lastKnownState") != "open":
            continue
        if key in tasks:
            continue
        tasks[key] = {
            "kind": prev.get("kind") or key.split(":", 1)[0],
            "repo": prev["repo"], "number": prev["number"], "key": key,
            "reason": "missing_from_open",
        }
    eprint(f"[collect] open PRs={len(open_pr_map)}, open issues={len(open_issue_map)}, extra tracked={sum(1 for t in tasks.values() if t['reason'] != 'open')}, total tasks={len(tasks)}")

    # ---------- fetch everything concurrently ----------
    fetch_results: dict[str, Any] = {}
    fetch_errors: dict[str, str] = {}
    not_found: dict[str, str] = {}

    def _worker(task: dict[str, Any]) -> tuple[str, Any, Exception | None]:
        try:
            if task["kind"] == "pr":
                return task["key"], fetch_pr_full(client, task["repo"], task["number"]), None
            return task["key"], fetch_issue_full(client, task["repo"], task["number"]), None
        except NotFoundError as exc:
            return task["key"], None, exc
        except Exception as exc:  # noqa: BLE001
            return task["key"], None, exc

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_worker, task): task for task in tasks.values()}
        for fut in concurrent.futures.as_completed(futures):
            task = futures[fut]
            key, res, exc = fut.result()
            if exc is not None:
                if isinstance(exc, NotFoundError):
                    not_found[key] = str(exc)
                    eprint(f"[collect] 404: {key} -> {exc}")
                else:
                    fetch_errors[key] = f"{type(exc).__name__}: {exc}"
                    eprint(f"[collect] ERROR: {key} -> {exc}")
            else:
                fetch_results[key] = res

    if fetch_errors:
        # Do not produce an incomplete report or advance state.
        fail_dir = SCANS_DIR / "failed" / scan_id
        write_json(fail_dir / "error.json", {
            "scanId": scan_id, "failedAt": iso_z(now_utc()), "errors": fetch_errors,
            "notFound": not_found,
        })
        for key, msg in fetch_errors.items():
            eprint(f"[collect] 抓取失败：{key}: {msg}")
        raise FatalError(f"有 {len(fetch_errors)} 个条目在重试后仍无法完整读取，已中止扫描且未更新基线；详情见 {fail_dir}")

    # ---------- analyze ----------
    rows = RowCollector()
    bot_events: list[dict[str, Any]] = []
    item_contexts: dict[str, Any] = {}
    overview_by_key: dict[str, dict[str, Any]] = {}
    candidate_items: dict[str, Any] = {k: v for k, v in prev_items.items()}
    processed_items: list[dict[str, Any]] = []
    warnings_all: list[str] = []
    inaccessible_entries: list[dict[str, Any]] = []
    new_self_comments = 0

    for key, task in tasks.items():
        prev = prev_items.get(key) if prev_items.get(key) and not prev_items.get(key, {}).get("archived") else None
        if key in not_found:
            repo, num = task["repo"], task["number"]
            prev_title = (prev or {}).get("title") or f"{repo}#{num}"
            prev_url = (prev or {}).get("url") or (f"https://github.com/{repo}/pull/{num}" if task["kind"] == "pr" else f"https://github.com/{repo}/issues/{num}")
            rows.add(
                ("inaccessible", key), flags=["inaccessible"], is_new=False, is_edited=False,
                kind="inaccessible", item_kind=task["kind"], item_key=key, repo=repo, number=num,
                item_title=prev_title, item_url=prev_url, link=prev_url, author=None,
                created_at=(prev or {}).get("lastSeenAt"), body="该条目上次仍为 open，本次无法访问（404）。",
            )
            ov = {
                "key": key, "kind": task["kind"], "repo": repo, "number": num, "title": prev_title, "url": prev_url,
                "state": "inaccessible", "inaccessible": True, "is_new_item": False, "transition": None,
                "new_human_count": 0, "new_bot_count": 0, "has_new_activity": False,
                "issue_comments_total": 0, "action_row_ids": [],
            }
            overview_by_key[key] = ov
            inaccessible_entries.append({"key": key, "kind": task["kind"], "repo": repo, "number": num, "url": prev_url,
                                         "firstSeenAt": (prev or {}).get("firstSeenAt")})
            candidate_items[key] = {
                **(prev or {}), "kind": task["kind"], "repo": repo, "number": num, "title": prev_title, "url": prev_url,
                "state": "inaccessible", "lastKnownState": "inaccessible", "archived": True, "lastSeenAt": iso_z(started),
                "firstSeenAt": (prev or {}).get("firstSeenAt") or iso_z(started),
            }
            continue
        raw = fetch_results[key]
        if task["kind"] == "pr":
            item = normalize_pr(task["repo"], task["number"], raw, login)
        else:
            item = normalize_issue(task["repo"], task["number"], raw, login)
        processed_items.append(item)
        for w in item.get("warnings", []):
            if w not in warnings_all:
                warnings_all.append(w)
        ov = analyze_item(item, prev, baseline, login, rows, bot_events, item_contexts)
        candidate_state = ov.pop("_candidate_state")
        ov["action_row_ids"] = []  # filled after finalize
        overview_by_key[key] = ov
        candidate_state["firstSeenAt"] = (prev or {}).get("firstSeenAt") or iso_z(started)
        candidate_state["lastSeenAt"] = iso_z(started)
        candidate_items[key] = candidate_state
        # If the item is no longer open but was in open search (race), candidate archived already set in analyze.
        # Recompute new-self count excluding baseline
        if not baseline:
            prev_ic_seen = set(((prev or {}).get("seenIssueComments") or {}).keys())
            prev_rc_seen = set(((prev or {}).get("seenReviewComments") or {}).keys())
            prev_rev_seen = set(((prev or {}).get("seenReviews") or {}).keys())
            for c in item["issue_comments"]:
                if user_class(c.get("user"), login) == "self" and str(c["id"]) not in prev_ic_seen:
                    new_self_comments += 1
            for c in item["review_comments"]:
                if user_class(c.get("user"), login) == "self" and str(c["id"]) not in prev_rc_seen:
                    new_self_comments += 1
            for r in item["reviews"]:
                if user_class(r.get("user"), login) == "self" and str(r["id"]) not in prev_rev_seen:
                    new_self_comments += 1
    # Count self comments for baseline too? no need.

    # ---------- extras: review requests and assigned issues ----------
    prev_extras = (prev_state or {}).get("extras") or {}
    prev_rr = prev_extras.get("reviewRequested") or {}
    prev_assigned = prev_extras.get("assignedIssues") or {}
    extras_errors: list[str] = []
    rr_items: list[dict[str, Any]] = []
    assigned_items: list[dict[str, Any]] = []
    try:
        rr_items = search_all(client, f"review-requested:{login} type:pr state:open", sort="created", order="asc")
    except Exception as exc:  # noqa: BLE001
        extras_errors.append(f"待我 review 的 PR 检索失败：{exc}")
    try:
        assigned_items = search_all(client, f"assignee:{login} type:issue state:open", sort="created", order="asc")
    except Exception as exc:  # noqa: BLE001
        extras_errors.append(f"分配给我的 Issue 检索失败：{exc}")
    for w in extras_errors:
        warnings_all.append(w)

    def _extra_key(it: dict[str, Any]) -> tuple[str, str, int]:
        repo = it["repository_url"].split("/repos/")[-1]
        return (repo, f"{repo}#{it['number']}", it["number"])

    new_rr: dict[str, Any] = {}
    for it in rr_items:
        repo, key, num = _extra_key(it)
        author = (it.get("user") or {}).get("login") or ""
        url = it.get("html_url") or f"https://github.com/{repo}/pull/{num}"
        is_new = (not baseline) and key not in prev_rr
        first_seen = (prev_rr.get(key) or {}).get("firstSeenAt") or iso_z(started)
        new_rr[key] = {"title": it.get("title") or "", "url": url, "author": author, "updatedAt": it.get("updated_at"), "firstSeenAt": first_seen}
        rows.add(
            ("review_request", key), flags=["review_request"], is_new=is_new, is_edited=False,
            kind="review_request", item_kind="pr", item_key=f"pr:{key}", repo=repo, number=num,
            item_title=it.get("title") or "", item_url=url, link=url, author=author,
            created_at=it.get("created_at"), body=(it.get("body") or "")[:1000],
            preexisting=not is_new,
        )
    new_assigned: dict[str, Any] = {}
    for it in assigned_items:
        repo, key, num = _extra_key(it)
        author = (it.get("user") or {}).get("login") or ""
        url = it.get("html_url") or f"https://github.com/{repo}/issues/{num}"
        is_new = (not baseline) and key not in prev_assigned
        first_seen = (prev_assigned.get(key) or {}).get("firstSeenAt") or iso_z(started)
        new_assigned[key] = {"title": it.get("title") or "", "url": url, "author": author, "updatedAt": it.get("updated_at"), "firstSeenAt": first_seen}
        rows.add(
            ("assigned_issue", key), flags=["assigned_issue"], is_new=is_new, is_edited=False,
            kind="assigned_issue", item_kind="issue", item_key=f"issue:{key}", repo=repo, number=num,
            item_title=it.get("title") or "", item_url=url, link=url, author=author,
            created_at=it.get("created_at"), body=(it.get("body") or "")[:1000],
            preexisting=not is_new,
        )

    # ---------- finalize rows, bot events, overview annotations ----------
    final_rows = rows.finalize(baseline)
    final_bots = finalize_bot_events(bot_events)
    # Map action rows back to overview items; review request/assigned items may not be in overview.
    for ov in overview_by_key.values():
        ov["action_row_ids"] = [r["id"] for r in final_rows if r.get("item_key") == ov["key"] and r.get("needs_action")]
        # bot event count per item
        ov["new_bot_count"] = sum(1 for b in final_bots if b.get("item_key") == ov["key"])
        ov["has_new_activity"] = bool(ov.get("new_human_count") or ov.get("new_bot_count") or (ov.get("is_new_item") and not baseline))
    # Add extras as overview entries? Keep separate from PR/issue status tables (they are not authored items).
    overview_list = list(overview_by_key.values())

    # ---------- finish timestamps & audit ----------
    finished = now_utc()
    open_prs = [it for it in processed_items if it["kind"] == "pr" and it["is_open"]]
    open_issues = [it for it in processed_items if it["kind"] == "issue" and it["is_open"]]
    transitions = [ov for ov in overview_list if ov.get("transition")]
    inaccessible_count = len(inaccessible_entries)
    new_item_count = sum(1 for ov in overview_list if ov.get("is_new_item"))
    pr_issue_comments_fetched = sum(len(it["issue_comments"]) for it in processed_items if it["kind"] == "pr")
    pr_issue_comments_declared = sum(int(it.get("declared_issue_comments", 0)) for it in processed_items if it["kind"] == "pr")
    pr_review_comments_fetched = sum(len(it["review_comments"]) for it in processed_items if it["kind"] == "pr")
    pr_review_comments_declared = sum(int(it.get("declared_review_comments", 0)) for it in processed_items if it["kind"] == "pr")
    pr_reviews_fetched = sum(len(it["reviews"]) for it in processed_items if it["kind"] == "pr")
    issue_comments_fetched = sum(len(it["issue_comments"]) for it in processed_items if it["kind"] == "issue")
    issue_comments_declared = sum(int(it.get("declared_issue_comments", 0)) for it in processed_items if it["kind"] == "issue")
    total_fetched = pr_issue_comments_fetched + pr_review_comments_fetched + pr_reviews_fetched + issue_comments_fetched
    count_ok = all(
        len(it["issue_comments"]) >= int(it.get("declared_issue_comments", 0)) and len(it["review_comments"]) >= int(it.get("declared_review_comments", 0))
        for it in processed_items
    )
    thread_checked = sum(1 for it in processed_items if it["kind"] == "pr" and it["review_comments"])
    thread_ok = sum(1 for it in processed_items if it["kind"] == "pr" and it["review_comments"] and it.get("threads_graphql_verified"))
    thread_mapped = sum(len(it["review_comments"]) for it in processed_items if it["kind"] == "pr" and it.get("threads_graphql_verified"))
    new_external_human = sum(1 for r in final_rows if r.get("kind") == "comment" and r.get("is_new"))
    action_rows = sum(1 for r in final_rows if r.get("needs_action"))
    info_rows = len(final_rows) - action_rows

    audit = {
        "baseline": baseline,
        "login": login,
        "scanId": scan_id,
        "scan_started_local": local_str(started),
        "scan_finished_local": local_str(finished),
        "last_scan_local": local_str(prev_last_scan) if prev_last_scan else None,
        "open_prs": len(open_prs),
        "open_issues": len(open_issues),
        "transitions": len(transitions),
        "inaccessible": inaccessible_count,
        "new_items": new_item_count,
        "pr_issue_comments_fetched": pr_issue_comments_fetched,
        "pr_issue_comments_declared": pr_issue_comments_declared,
        "pr_reviews_fetched": pr_reviews_fetched,
        "pr_review_comments_fetched": pr_review_comments_fetched,
        "pr_review_comments_declared": pr_review_comments_declared,
        "issue_comments_fetched": issue_comments_fetched,
        "issue_comments_declared": issue_comments_declared,
        "total_records_fetched": total_fetched,
        "count_check_result": "通过（逐项 fetched ≥ API 声明）" if count_ok else "存在异常，请检查",
        "thread_graphql_checked_prs": thread_checked,
        "thread_graphql_ok_prs": thread_ok,
        "thread_graphql_mapped": thread_mapped,
        "new_external_human": new_external_human,
        "new_bot_events": len(final_bots),
        "new_self_comments": new_self_comments,
        "action_rows": action_rows,
        "info_rows": info_rows,
        "warnings": warnings_all,
    }

    # ---------- candidate state ----------
    # total counts for audit check: all processed items passed count check by construction;
    # if any declared > fetched we'd have aborted in fetch.
    candidate_state = {
        "version": 1,
        "login": login,
        "createdAt": (prev_state or {}).get("createdAt") or iso_z(started),
        "updatedAt": iso_z(finished),
        "lastScanAt": iso_z(finished),
        "lastScanId": scan_id,
        "baselineAt": (prev_state or {}).get("baselineAt") or (iso_z(finished) if baseline else None),
        "items": candidate_items,
        "extras": {"reviewRequested": new_rr, "assignedIssues": new_assigned},
    }
    # remove any archived extras from previous state automatically (new maps only hold current).

    # ---------- render sections ----------
    overview_pr, overview_issue = render_overview_tables(overview_list)
    bot_section = render_bot_section(final_bots)
    audit_section = render_audit_section(audit)
    local_date = finished.astimezone(CST).strftime("%Y-%m-%d")
    report_path = REPORTS_DIR / f"{local_date}.md"
    # A rerun on the same day will later replace reports/YYYY-MM-DD.md. Preserve
    # whatever was there before this scan (usually a previously delivered report).
    if report_path.exists():
        backup_dir = REPORTS_DIR / "archive"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"{local_date}.before-{scan_id}.md"
        if not backup_path.exists():
            shutil.copy2(report_path, backup_path)
    scan = {
        "scanId": scan_id,
        "login": login,
        "baseline": baseline,
        "localDate": local_date,
        "scanStartedAt": iso_z(started),
        "scanFinishedAt": iso_z(finished),
        "scanStartedLocal": local_str(started),
        "scanFinishedLocal": local_str(finished),
        "previousLastScanAt": prev_last_scan,
        "_overview_pr": overview_pr,
        "_overview_issue": overview_issue,
        "_bot_section": bot_section,
        "_audit_section": audit_section,
        "audit": audit,
        "required": final_rows,
        "bot_events": final_bots,
        "overview": [
            {k: v for k, v in ov.items() if k not in ("_candidate_state",)}
            for ov in sorted(overview_list, key=lambda o: (0 if (o.get("kind") == "pr") else 1, 0 if o.get("action_row_ids") else 1, o.get("repo", ""), o.get("number", 0)))
        ],
        "extras": {"reviewRequested": new_rr, "assignedIssues": new_assigned},
        "item_contexts": item_contexts,
        "reportPath": str(report_path),
        "statePath": str(state_path),
    }
    # Save archive + latest
    archive_dir = ARCHIVE_DIR / scan_id
    archive_dir.mkdir(parents=True, exist_ok=True)
    if LATEST_DIR.exists():
        shutil.rmtree(LATEST_DIR)
    LATEST_DIR.mkdir(parents=True, exist_ok=True)

    template = build_report_template(scan, final_rows)
    input_md = build_input_md(scan)
    scan_for_disk = dict(scan)
    scan_for_disk.pop("_overview_pr", None)
    scan_for_disk.pop("_overview_issue", None)
    scan_for_disk.pop("_bot_section", None)
    scan_for_disk.pop("_audit_section", None)
    scan_for_disk["finishedAt"] = iso_z(finished)
    scan_for_disk["status"] = "awaiting_report_and_verify"

    for out_dir in (archive_dir, LATEST_DIR):
        write_json(out_dir / "scan.json", scan_for_disk)
        write_json(out_dir / "candidate_state.json", candidate_state)
        atomic_write_text(out_dir / "input.md", input_md)
        atomic_write_text(out_dir / "report_template.md", template)
        write_json(out_dir / "required.json", final_rows)

    # Output concise instructions to stdout for the scheduled agent.
    print("COLLECT_OK", flush=True)
    print(f"SCAN_ID={scan_id}")
    print(f"SCAN_DIR={LATEST_DIR}")
    print(f"REPORT_PATH={report_path}")
    print(f"MODE={'baseline' if baseline else 'incremental'}")
    print(f"REQUIRED_ROWS={len(final_rows)}")
    print(f"ACTION_ROWS={action_rows}")
    print(f"BOT_EVENTS={len(final_bots)}")
    print(f"NEW_EXTERNAL_HUMAN={new_external_human}")
    print(f"OPEN_PRS={len(open_prs)} OPEN_ISSUES={len(open_issues)} TRANSITIONS={len(transitions)} INACCESSIBLE={inaccessible_count}")
    print(f"TOTAL_RECORDS_FETCHED={total_fetched} PR_COMMENTS={pr_issue_comments_fetched}/{pr_issue_comments_declared} PR_REVIEWS={pr_reviews_fetched} PR_INLINE={pr_review_comments_fetched}/{pr_review_comments_declared} ISSUE_COMMENTS={issue_comments_fetched}/{issue_comments_declared}")
    if warnings_all:
        print(f"WARNINGS={len(warnings_all)}")
        for w in warnings_all:
            print(f"WARNING={w}")
    return 0


# ---------------------------------------------------------------------------
# Command: verify (also commits state)
# ---------------------------------------------------------------------------

PLACEHOLDER_CELL_RE = re.compile(r"^(?:待填写|待补充|待完善|待处理|todo|tbd|n/?a|暂无|无|—|–|-|\.+)$", re.I)


def md_table_cells(line: str) -> list[str] | None:
    """Split one Markdown table row, respecting backslash-escaped pipes."""
    s = line.strip()
    if len(s) < 2 or not (s.startswith("|") and s.endswith("|")):
        return None
    inner = s[1:-1]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch == "\\" and i + 1 < len(inner):
            cur.append(ch)
            cur.append(inner[i + 1])
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def clean_table_cell(cell: str) -> str:
    s = re.sub(r"<!--.*?-->", "", cell or "", flags=re.S)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = s.replace("`", "").replace("**", "").replace("__", "").replace("~~", "")
    return re.sub(r"\s+", " ", s).strip()


def cell_has_meaningful_text(cell: str, minimum: int) -> bool:
    s = clean_table_cell(cell)
    if not s or PLACEHOLDER_CELL_RE.match(s):
        return False
    if re.search(r"待填写|待补充|待完善|TODO|TBD", s, re.I):
        return False
    return len(re.findall(r"[0-9A-Za-z\u4e00-\u9fff]", s)) >= minimum


def validate_report_structure(scan: dict[str, Any], report: str) -> list[str]:
    """Structural checks beyond plain substring presence.

    Verifies that every required row is an actual table row with seven cells,
    has non-placeholder gist + advice cells and the row's own link, that bot
    rows are six-cell table rows with content and link, that every tracked
    item appears in the right overview table, that warning text reached the
    report, and that the report names the bound scanId.
    """
    errors: list[str] = []
    lines = report.splitlines()

    for row in scan.get("required", []):
        rid = row["id"]
        marker = f"<!-- row:{rid} -->"
        hits = [(i, line) for i, line in enumerate(lines) if marker in line]
        if not hits:
            errors.append(f"缺少主表行 {rid} 的标记 `{marker}`（{row.get('kind')} · {row.get('repo')}#{row.get('number')}）")
            continue
        if len(hits) > 1:
            errors.append(f"主表行 {rid} 的标记出现了 {len(hits)} 次；必须且只能在主表该行出现一次。")
            continue
        _, line = hits[0]
        cells = md_table_cells(line)
        if cells is None or len(cells) != 7:
            errors.append(f"主表行 {rid} 不是完整的 7 列 Markdown 表格行（必须保留 7 列并把标记留在链接格内）。")
            continue
        if not cell_has_meaningful_text(cells[3], 6):
            errors.append(f"主表行 {rid} 的“评论大意”为空、过短或仍是占位（需实际概括评论内容）。")
        if not cell_has_meaningful_text(cells[4], 4):
            errors.append(f"主表行 {rid} 的“我们的修复 / 回复意见”为空、过短或仍是占位（需给出可执行的修复或回复建议）。")
        if row.get("link") and row["link"] not in cells[6]:
            errors.append(f"主表行 {rid} 的链接格未包含该行链接 {row['link']}。")

    for bot in scan.get("bot_events", []):
        bid = bot["id"]
        marker = f"<!-- bot:{bid} -->"
        hits = [(i, line) for i, line in enumerate(lines) if marker in line]
        if not hits:
            errors.append(f"缺少机器人动态 {bid} 的标记 `{marker}`。")
            continue
        if len(hits) > 1:
            errors.append(f"机器人动态 {bid} 的标记出现了 {len(hits)} 次；只能出现一次。")
            continue
        _, line = hits[0]
        cells = md_table_cells(line)
        if cells is None or len(cells) != 6:
            errors.append(f"机器人动态 {bid} 不是完整的 6 列 Markdown 表格行。")
            continue
        if len(clean_table_cell(cells[4])) < 2:
            errors.append(f"机器人动态 {bid} 缺少内容摘要或占位。")
        if bot.get("url") and bot["url"] not in cells[5]:
            errors.append(f"机器人动态 {bid} 的链接格未包含 {bot['url']}。")

    scan_id = scan.get("scanId")
    if scan_id and scan_id not in report:
        errors.append(f"日报未写明扫描批次 scanId `{scan_id}`（必须保留审计章节中的扫描批次）。")

    def region(start: str, end: str | None) -> str:
        i = report.find(start)
        if i < 0:
            return ""
        j = report.find(end, i + len(start)) if end else -1
        return report[i:j] if j >= 0 else report[i:]

    pr_region = region("<!-- overview:pr -->", "<!-- overview:issue -->")
    issue_region = region("<!-- overview:issue -->", "<!-- bot-section -->")
    for ov in scan.get("overview", []):
        key = f"{ov.get('repo')}#{ov.get('number')}"
        table_region = pr_region if ov.get("kind") == "pr" else issue_region
        in_table = any(
            line.strip().startswith("|") and key in line
            for line in table_region.splitlines()
        )
        if not in_table:
            errors.append(f"{'PR' if ov.get('kind') == 'pr' else 'Issue'} 状态总览缺少 `{key}` 的表格行。")

    priority_match = re.search(r"^#{2,3}\s*今日优先[^\n]*\n(.*?)(?=\n#{2,3}\s|\Z)", report, re.S | re.M)
    if not priority_match:
        errors.append("缺少“今日优先”章节。")
    elif not any(cell_has_meaningful_text(line, 4) for line in priority_match.group(1).splitlines() if line.strip()):
        errors.append("“今日优先”没有填写实际内容。")

    audit_region = region("<!-- audit-section -->", None)
    for warning in (scan.get("audit") or {}).get("warnings", []):
        probe = str(warning).strip()[:24]
        if probe and probe not in audit_region:
            errors.append(f"审计章节缺少本轮 warning 提示：{probe}…")
    return errors


def cmd_verify(args: argparse.Namespace) -> int:
    scan_dir = Path(args.scan_dir).resolve() if args.scan_dir else LATEST_DIR
    scan_path = scan_dir / "scan.json"
    if not scan_path.exists():
        print(f"VERIFY_FAILED：找不到 {scan_path}，请先运行 collect。", flush=True)
        return 2
    scan = load_json(scan_path)
    candidate_path = scan_dir / "candidate_state.json"
    if not candidate_path.exists():
        print(f"VERIFY_FAILED：找不到 {candidate_path}。", flush=True)
        return 2
    report_path = Path(args.report).resolve() if args.report else Path(scan.get("reportPath") or "")
    if not str(report_path) or not report_path.exists():
        print(f"VERIFY_FAILED：日报文件不存在：{report_path}", flush=True)
        return 2
    report = report_path.read_text(encoding="utf-8")
    errors: list[str] = []
    for token, label in [
        ("<!-- overview:pr -->", "PR 状态总览"),
        ("<!-- overview:issue -->", "Issue 状态总览"),
        ("<!-- bot-section -->", "机器人动态章节"),
        ("<!-- audit-section -->", "数据完整性核对章节"),
    ]:
        if token not in report:
            errors.append(f"缺少 {label} 标记 `{token}`")
    errors.extend(validate_report_structure(scan, report))
    if "待填写" in report:
        errors.append("日报中仍有“待填写”占位符，尚未完成所有评论大意/修复意见/今日优先。")
    if len(report.strip()) < 200:
        errors.append("日报内容过短，疑似不完整。")
    if errors:
        print("VERIFY_FAILED", flush=True)
        for e in errors:
            print(f"MISSING: {e}", flush=True)
        print("未提交状态；请补全后重新运行 verify。", flush=True)
        return 1

    # Commit candidate state atomically. Guard against committing a stale scan over a newer state.
    state_path = Path(args.state).resolve() if args.state else Path(scan.get("statePath") or DEFAULT_STATE).resolve()
    candidate = load_json(candidate_path)
    current: dict[str, Any] | None = None
    if state_path.exists():
        try:
            current = load_json(state_path)
        except Exception:
            current = None
    if current and current.get("lastScanId") not in (None, scan["scanId"]):
        cur_ts = parse_ts(current.get("lastScanAt"))
        cand_ts = parse_ts(candidate.get("lastScanAt"))
        if cur_ts and cand_ts and cur_ts > cand_ts:
            print(f"VERIFY_FAILED：磁盘上的 state 比本轮扫描更新（current={current.get('lastScanId')} vs candidate={scan['scanId']}），拒绝用旧扫描覆盖。", flush=True)
            return 2
    write_json(state_path, candidate)
    if state_path == DEFAULT_STATE.resolve():
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        write_json(STATE_DIR / "last_finalized.json", {
            "scanId": scan["scanId"],
            "reportPath": str(report_path),
            "finalizedAt": iso_z(now_utc()),
            "lastScanAt": candidate.get("lastScanAt"),
            "requiredRows": len(scan.get("required", [])),
            "botEvents": len(scan.get("bot_events", [])),
        })
    # Mark this scan finalized (archive copy, plus latest when it still points to this scan)
    finalize_dirs = {scan_dir, ARCHIVE_DIR / scan["scanId"]}
    if (LATEST_DIR / "scan.json").exists():
        try:
            if load_json(LATEST_DIR / "scan.json").get("scanId") == scan["scanId"]:
                finalize_dirs.add(LATEST_DIR)
        except Exception:
            pass
    for d in finalize_dirs:
        if d.exists():
            write_json(d / "finalized.json", {
                "scanId": scan["scanId"], "reportPath": str(report_path), "finalizedAt": iso_z(now_utc()),
            })
            scan_mark = dict(scan)
            scan_mark["status"] = "finalized"
            scan_mark["reportPath"] = str(report_path)
            write_json(d / "scan.json", scan_mark)
    print("VERIFY_OK", flush=True)
    print(f"STATE_COMMITTED={state_path}", flush=True)
    print(f"REPORT={report_path}", flush=True)
    print(f"REQUIRED_ROWS={len(scan.get('required', []))} BOT_EVENTS={len(scan.get('bot_events', []))}", flush=True)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="GitHub daily patrol collector and report verifier for 4evour")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("collect", help="全量读取 PR/issue 评论区并准备日报输入（不推进 state）")
    c.add_argument("--login", default=DEFAULT_LOGIN)
    c.add_argument("--state", default=None, help="state 文件路径（默认 state/current.json）")
    c.add_argument("--page-size", type=int, default=None, help="每页条数（默认 100；仅测试分页时调小）")
    c.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    c.set_defaults(func=cmd_collect)

    v = sub.add_parser("verify", help="校验日报完整性并提交 candidate state")
    v.add_argument("--scan-dir", default=None, help="默认 scans/latest")
    v.add_argument("--report", default=None, help="日报文件路径，例如 reports/2026-12-19.md")
    v.add_argument("--state", default=None, help="state 文件路径（默认使用扫描时记录的路径）")
    v.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except FatalError as exc:
        eprint(f"[fatal] {exc}")
        return 2
    except ApiHttpError as exc:
        eprint(f"[fatal] GitHub API 返回错误：{exc}")
        return 2
    except KeyboardInterrupt:
        eprint("[fatal] 用户中断")
        return 130
    except Exception:  # noqa: BLE001
        eprint("[fatal] 未预期错误：")
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(main())
