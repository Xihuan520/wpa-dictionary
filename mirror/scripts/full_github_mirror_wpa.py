#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Generic, append-only GitHub repository mirror archiver.

Design goals:
- preserve branches, tags, PR refs, issue/PR metadata, comments, reviews,
  release assets, wiki and externally linked attachments;
- never force-push, prune, delete remote refs/releases/assets, or overwrite
  a differently named historical archive;
- every run gets a unique directory and release tag;
- produce Git bundle, source archive, metadata archive, checksums and a
  machine-readable verification report.

The script is intentionally conservative: unresolved third-party attachments,
deleted wiki repositories and unavailable Actions logs are recorded rather
than guessed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

URL_RE = re.compile(r"https?://[^\s\"'<>\\\)]+")
MD_LINK_RE = re.compile(r"!\[[^\]]*\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
TEXT_EXT = {
    ".md", ".txt", ".go", ".mod", ".sum", ".yaml", ".yml", ".json", ".toml",
    ".sh", ".py", ".js", ".ts", ".html", ".css", ".csv", ".xml", ".proto",
    ".sql", ".conf", ".ini", ".cfg", ".gitignore", ".gitattributes",
}
DIRECT_ASSET_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".avif", ".bmp", ".ico",
    ".mp4", ".mov", ".webm", ".m4v", ".mkv", ".avi",
    ".mp3", ".wav", ".flac", ".ogg", ".m4a",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv",
    ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".exe", ".msi",
    ".apk", ".ipa", ".deb", ".rpm", ".dmg", ".pkg", ".bin", ".dat", ".db",
    ".sqlite", ".sqlite3", ".json", ".yaml", ".yml", ".toml", ".proto",
}
SOURCE_CODE_HOSTS = {
    "raw.githubusercontent.com", "githubusercontent.com",
    "objects.githubusercontent.com", "camo.githubusercontent.com",
    "private-user-images.githubusercontent.com", "user-images.githubusercontent.com",
}


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sniff_media_extension(path: Path) -> str:
    """Best-effort extension for GitHub attachments whose URL has no suffix."""
    try:
        head = path.read_bytes()[:32]
    except OSError:
        return ""
    signatures = (
        (b"\x89PNG\r\n\x1a\n", ".png"),
        (b"\xff\xd8\xff", ".jpg"),
        (b"GIF87a", ".gif"),
        (b"GIF89a", ".gif"),
        (b"RIFF", ".webp"),  # WEBP is confirmed by bytes 8-11 below.
        (b"%PDF-", ".pdf"),
        (b"PK\x03\x04", ".zip"),
        (b"\x1f\x8b\x08", ".gz"),
        (b"BM", ".bmp"),
    )
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ".webp"
    for signature, ext in signatures:
        if ext == ".webp":
            continue
        if head.startswith(signature):
            return ext
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return ".mp4"
    return ""


def run(cmd: list[str], cwd: Path | str | None = None, check: bool = True,
        timeout: int = 3600, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    p = subprocess.run(
        [str(x) for x in cmd], cwd=str(cwd) if cwd else None,
        text=True, capture_output=True, timeout=timeout, env=env,
    )
    if check and p.returncode != 0:
        raise RuntimeError(
            f"command failed ({p.returncode}): {' '.join(map(str, cmd))}\n"
            f"stdout={p.stdout[-1200:]}\nstderr={p.stderr[-1600:]}"
        )
    return p


def gh(args: list[str], check: bool = True, timeout: int = 240,
       headers: list[str] | None = None) -> subprocess.CompletedProcess:
    cmd = ["gh"] + args
    if headers:
        for h in headers:
            cmd += ["-H", h]
    last_err = ""
    for attempt in range(5):
        p = run(cmd, check=False, timeout=timeout)
        if p.returncode == 0:
            return p
        last_err = (p.stderr or p.stdout or "").strip()
        retryable = any(s in last_err.lower() for s in (
            "rate limit", "http 429", "http 500", "http 502", "http 503",
            "http 504", "timeout", "timed out", "connection reset",
            "temporarily unavailable", "eof",
        ))
        if not retryable or not check:
            if check:
                raise RuntimeError(f"gh {' '.join(args[:3])} failed: {last_err[:1200]}")
            return p
        time.sleep(2 + attempt * 3)
    if check:
        raise RuntimeError(f"gh failed after retries: {last_err[:1200]}")
    return p


def gh_json(path: str, method: str = "GET", body: dict[str, Any] | None = None,
            check: bool = True) -> Any:
    args = ["api", path, "-X", method]
    if body:
        for k, v in body.items():
            if v is None:
                continue
            args += ["-f", f"{k}={v}"]
    p = gh(args, check=check)
    txt = p.stdout.strip()
    if not txt:
        return None
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        return {"_raw": txt, "_parse_error": True}


def gh_paged(path: str, per_page: int = 100, max_pages: int = 300) -> list[Any]:
    out: list[Any] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        p = gh(
            ["api", f"{path}{sep}per_page={per_page}&page={page}"],
            check=False, timeout=300,
        )
        if p.returncode != 0:
            err = (p.stderr or p.stdout or "").strip()
            # GitHub's event API deliberately rejects deep pagination.
            if "422" in err or "pagination is limited" in err.lower():
                raise PaginationLimited(err)
            raise RuntimeError(f"paged API failed {path} page {page}: {err[:800]}")
        try:
            chunk = json.loads(p.stdout)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"invalid JSON from {path} page {page}: {e}")
        if not isinstance(chunk, list):
            raise RuntimeError(f"expected list from {path} page {page}")
        if not chunk:
            break
        out.extend(chunk)
        if len(chunk) < per_page:
            break
    return out


class PaginationLimited(RuntimeError):
    pass


def save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=False)
    os.replace(tmp, path)


def append_jsonl(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def safe_name(value: str, maxlen: int = 140) -> str:
    value = re.sub(r"[^A-Za-z0-9._\-()\u4e00-\u9fff]+", "_", value)
    return value[:maxlen] or "unnamed"


def parse_ls_remote(text: str) -> dict[str, str]:
    # `git ls-remote` output: <object-sha>\t<refname>
    refs: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            refs[parts[1]] = parts[0]
    return refs


def parse_for_each_ref(text: str) -> dict[str, str]:
    # `git for-each-ref --format=%(refname)\t%(objectname)` output:
    # <refname>\t<object-sha>
    refs: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            refs[parts[0]] = parts[1]
    return refs


def git_local_refs(bare: Path) -> dict[str, str]:
    p = run(["git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname)\t%(objectname)"],
            check=False)
    return parse_for_each_ref(p.stdout) if p.returncode == 0 else {}


def git_remote_refs(url: str) -> dict[str, str]:
    p = run(["git", "ls-remote", "--refs", url], check=False)
    if p.returncode != 0:
        raise RuntimeError(f"git ls-remote failed for {url}: {p.stderr[:800]}")
    return parse_ls_remote(p.stdout)


def download_url(url: str, dst: Path, expected_size: int | None = None,
                 timeout: int = 900) -> dict[str, Any]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and dst.stat().st_size > 0:
        if expected_size is None or dst.stat().st_size == expected_size:
            return {"status": "cached", "size": dst.stat().st_size,
                    "sha256": sha256_file(dst)}
    part = dst.with_name(dst.name + ".part")
    cmd = [
        "curl", "-fL", "--retry", "4", "--retry-delay", "2",
        "--connect-timeout", "20", "--max-time", str(timeout),
        "-A", "github-full-mirror-archiver/1.0",
        "-o", str(part), url,
    ]
    last = ""
    for attempt in range(4):
        p = run(cmd, check=False, timeout=timeout + 30)
        if p.returncode == 0 and part.exists() and part.stat().st_size > 0:
            os.replace(part, dst)
            return {"status": 200, "size": dst.stat().st_size,
                    "sha256": sha256_file(dst)}
        last = (p.stderr or p.stdout or "").strip()[-500:]
        time.sleep(2 + attempt * 3)
    if part.exists():
        # Preserve a failed partial download as evidence instead of deleting it.
        failed = dst.with_name(dst.name + f".failed-{int(time.time())}")
        try:
            os.replace(part, failed)
        except OSError:
            failed = part
    return {"status": "download_failed", "error": last, "partial": str(failed)}


def tar_directory(src: Path, out: Path, arcname: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out, "w:gz") as tf:
        tf.add(src, arcname=arcname)


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class Mirror:
    def __init__(self, args: argparse.Namespace):
        self.up = args.up.rstrip("/")
        self.tgt = args.target.rstrip("/")
        self.repo = args.repo or self.up.split("/")[-1]
        self.owner, self.up_name = self.up.split("/", 1)
        self.target_url = f"https://github.com/{self.tgt}.git"
        self.up_url = f"https://github.com/{self.up}.git"
        self.stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        if args.run_dir:
            self.run_dir = Path(args.run_dir).expanduser().resolve()
            m = re.search(r"(\d{8}-\d{6})$", self.run_dir.name)
            if m:
                self.stamp = m.group(1)
        else:
            self.run_dir = Path(args.run_root).expanduser() / f"{self.repo}-mirror-{self.stamp}"
        self.bare = self.run_dir / "bare.git"
        self.work = self.run_dir / "work"
        self.meta = self.work / "mirror"
        self.github_meta = self.meta / "github"
        self.issue_dir = self.meta / "issues"
        self.pr_dir = self.meta / "pulls"
        self.attach_dir = self.meta / "attachments"
        self.wiki_dir = self.meta / "wiki"
        self.archive = self.run_dir / "archive"
        self.report_dir = self.run_dir / "report"
        self.logs = self.run_dir / "logs"
        self.stats: dict[str, Any] = {}
        self.failures: list[dict[str, Any]] = []
        self.attach_manifest: list[dict[str, Any]] = []
        self.external_urls: list[dict[str, Any]] = []
        self.release_tag = f"mirror-archive-{self.stamp}"
        self.release_url = f"https://github.com/{self.tgt}/releases/tag/{self.release_tag}"
        self.target_sha: str | None = None
        self.upstream_sha: str | None = None
        self.default_branch = "master"
        self.archive_files: list[Path] = []
        self.final_checksums: dict[str, str] = {}

        for d in (self.run_dir, self.github_meta, self.issue_dir, self.pr_dir,
                  self.attach_dir, self.wiki_dir, self.archive, self.report_dir,
                  self.logs):
            d.mkdir(parents=True, exist_ok=True)

    def record_failure(self, where: str, error: Any) -> None:
        item = {"where": where, "error": str(error)[:1200],
                "at": datetime.now(timezone.utc).isoformat()}
        self.failures.append(item)
        append_jsonl(self.github_meta / "failures.jsonl", item)
        log(f"WARN {where}: {str(error)[:220]}")

    def gh_json(self, path: str, check: bool = True) -> Any:
        return gh_json(path, check=check)

    def gh_paged(self, path: str) -> list[Any]:
        return gh_paged(path)

    # ---------- GitHub metadata ----------
    def collect_github_metadata(self) -> None:
        log("collecting GitHub repository metadata")
        endpoints = {
            "repo.json": f"repos/{self.up}",
            "releases.json": f"repos/{self.up}/releases",
            "tags-github.json": f"repos/{self.up}/tags",
            "branches.json": f"repos/{self.up}/branches?per_page=100",
            "contributors.json": f"repos/{self.up}/contributors?per_page=100",
            "languages.json": f"repos/{self.up}/languages",
            "labels.json": f"repos/{self.up}/labels?per_page=100",
            "milestones.json": f"repos/{self.up}/milestones?state=all&per_page=100",
            "forks.json": f"repos/{self.up}/forks?per_page=100",
            "workflows.json": f"repos/{self.up}/actions/workflows?per_page=100",
            "actions-runs.json": f"repos/{self.up}/actions/runs?per_page=100",
        }
        paged_names = {
            "releases.json", "tags-github.json", "branches.json",
            "contributors.json", "labels.json", "milestones.json", "forks.json",
        }
        for name, path in endpoints.items():
            try:
                if name in paged_names:
                    data = self.gh_paged(path)
                else:
                    # Repository objects such as workflows and Actions runs are
                    # JSON objects, not arrays. Their nested lists are handled
                    # separately when needed.
                    data = self.gh_json(path)
                save_json(self.github_meta / name, data)
            except Exception as e:
                self.record_failure(name, e)
                save_json(self.github_meta / name, {"error": str(e)[:1200]})

        # Events have a documented deep-pagination limit; first page is enough
        # for recent activity, and Git history preserves all commits/refs.
        try:
            events = gh([
                "api", f"repos/{self.up}/events?per_page=100"
            ])
            save_json(self.github_meta / "events-recent.json", json.loads(events.stdout))
        except Exception as e:
            self.record_failure("events-recent.json", e)

        repo = self.gh_json(f"repos/{self.up}")
        self.default_branch = repo.get("default_branch") or "master"
        save_json(self.github_meta / "repo.json", repo)
        self.stats["upstream_default_branch"] = self.default_branch
        self.stats["upstream_description"] = repo.get("description") or ""
        self.stats["upstream_license"] = ((repo.get("license") or {}).get("spdx_id"))

        # Actions job/logs (normally empty for this old repository).
        runs = []
        try:
            runs_data = json.loads((self.github_meta / "actions-runs.json").read_text())
            runs = runs_data.get("workflow_runs", []) if isinstance(runs_data, dict) else []
        except Exception:
            runs = []
        jobs_dir = self.github_meta / "actions-jobs"
        logs_dir = self.github_meta / "actions-logs"
        jobs_dir.mkdir(exist_ok=True)
        logs_dir.mkdir(exist_ok=True)
        for run_info in runs:
            rid = run_info.get("id")
            try:
                jobs = self.gh_paged(f"repos/{self.up}/actions/runs/{rid}/jobs")
                save_json(jobs_dir / f"{rid}.json", jobs)
                for job in jobs.get("jobs", []) if isinstance(jobs, dict) else []:
                    jid = job.get("id")
                    if not jid:
                        continue
                    p = gh([
                        "api", f"repos/{self.up}/actions/jobs/{jid}/logs",
                        "--method", "GET",
                    ], check=False)
                    if p.returncode == 0 and p.stdout.strip():
                        (logs_dir / f"{jid}.log").write_bytes(p.stdout.encode())
                    else:
                        self.record_failure(
                            f"actions-log-{jid}",
                            (p.stderr or p.stdout or "unavailable")[:300],
                        )
            except Exception as e:
                self.record_failure(f"actions-run-{rid}", e)

        # Issue/PR threads. The issues endpoint includes pull requests.
        log("collecting issues, pull requests, comments, reviews and timelines")
        try:
            threads = self.gh_paged(
                f"repos/{self.up}/issues?state=all&sort=created&direction=asc"
            )
        except Exception as e:
            self.record_failure("issues-index", e)
            threads = []
        save_json(self.github_meta / "issues-index.json", threads)
        self.stats["threads"] = len(threads)
        issue_count = pr_count = 0

        def one_thread(item: dict[str, Any]) -> None:
            number = item["number"]
            is_pr = bool(item.get("pull_request"))
            kind = "pulls" if is_pr else "issues"
            outdir = self.pr_dir if is_pr else self.issue_dir
            bundle: dict[str, Any] = {
                "number": number, "is_pr": is_pr,
                "issue": item, "comments": [], "timeline": [],
            }
            try:
                bundle["issue"] = self.gh_json(f"repos/{self.up}/issues/{number}")
            except Exception as e:
                self.record_failure(f"issue-{number}-detail", e)
            try:
                bundle["comments"] = self.gh_paged(
                    f"repos/{self.up}/issues/{number}/comments"
                )
            except Exception as e:
                self.record_failure(f"issue-{number}-comments", e)
            try:
                timeline = gh([
                    "api", f"repos/{self.up}/issues/{number}/timeline",
                    "-H", "Accept: application/vnd.github+json",
                ], check=False)
                if timeline.returncode == 0:
                    bundle["timeline"] = json.loads(timeline.stdout)
                else:
                    self.record_failure(
                        f"issue-{number}-timeline",
                        (timeline.stderr or timeline.stdout)[:300],
                    )
            except Exception as e:
                self.record_failure(f"issue-{number}-timeline", e)

            if is_pr:
                for key, path in (
                    ("pull", f"repos/{self.up}/pulls/{number}"),
                    ("reviews", f"repos/{self.up}/pulls/{number}/reviews"),
                    ("review_comments", f"repos/{self.up}/pulls/{number}/comments"),
                    ("files", f"repos/{self.up}/pulls/{number}/files?per_page=100"),
                    ("commits", f"repos/{self.up}/pulls/{number}/commits?per_page=100"),
                ):
                    try:
                        if key in {"reviews", "review_comments", "files", "commits"}:
                            bundle[key] = self.gh_paged(path)
                        else:
                            bundle[key] = self.gh_json(path)
                    except Exception as e:
                        self.record_failure(f"pr-{number}-{key}", e)
                        bundle[key] = []

                # Raw patch/diff are independent of API pagination and are
                # useful when a PR was later force-pushed or its files endpoint
                # is incomplete.
                for suffix, field_name in ((".patch", "raw_patch"), (".diff", "raw_diff")):
                    patch_path = self.pr_dir / f"{number:04d}-pr{suffix}"
                    try:
                        result = download_url(
                            f"https://github.com/{self.up}/pull/{number}{suffix}",
                            patch_path,
                        )
                        bundle[field_name] = result
                        if not result.get("ok"):
                            self.record_failure(
                                f"pr-{number}-{suffix.lstrip('.')}",
                                result.get("error") or "download failed",
                            )
                    except Exception as e:
                        bundle[field_name] = {"ok": False, "error": str(e)[:500]}
                        self.record_failure(f"pr-{number}-{suffix.lstrip('.')}", e)

            save_json(outdir / f"{number:04d}-{'pr' if is_pr else 'issue'}.json", bundle)

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(one_thread, x) for x in threads]
            for i, fut in enumerate(as_completed(futures), 1):
                fut.result()
                if i % 20 == 0:
                    log(f"  threads {i}/{len(futures)}")

        for item in threads:
            if item.get("pull_request"):
                pr_count += 1
            else:
                issue_count += 1
        self.stats["issues"] = issue_count
        self.stats["pull_requests"] = pr_count

        # Fork metadata. Full fork clones are intentionally not recursively
        # cloned unless requested; fork repository metadata and default refs are
        # saved, and the upstream Git history remains complete.
        try:
            forks = json.loads((self.github_meta / "forks.json").read_text())
            self.stats["forks"] = len(forks) if isinstance(forks, list) else None
        except Exception:
            self.stats["forks"] = None

        self.write_thread_index(threads)

    def write_thread_index(self, threads: list[dict[str, Any]]) -> None:
        lines = [
            f"# {self.up} 协作记录索引", "",
            f"- 上游：https://github.com/{self.up}",
            f"- 条目：{self.stats.get('threads', 0)}"
            f"（Issue {self.stats.get('issues', 0)} / PR {self.stats.get('pull_requests', 0)}）",
            "- 每条记录的正文、评论、时间线、Review、Review 评论、文件和提交见对应 JSON。",
            "", "| # | 类型 | 标题 | 状态 | 作者 | 创建时间 | 评论 |",
            "|---:|---|---|---|---|---|---:|",
        ]
        for x in sorted(threads, key=lambda y: y.get("number", 0)):
            title = re.sub(r"\s+", " ", x.get("title", "")).replace("|", "\\|")
            user = ((x.get("user") or {}).get("login") or "")
            kind = "PR" if x.get("pull_request") else "Issue"
            lines.append(
                f"| {x.get('number')} | {kind} | {title} | {x.get('state')} | "
                f"{user} | {x.get('created_at')} | {x.get('comments', 0)} |"
            )
        if self.failures:
            lines += ["", "## 抓取失败项", ""]
            for f in self.failures[:200]:
                lines.append(f"- `{f['where']}`: {f['error']}")
        write_text(self.meta / "INDEX.md", "\n".join(lines) + "\n")

    # ---------- Git refs and source ----------
    def quarantine_invalid_preserve_refs(self) -> None:
        """Move files created by the earlier ref-map bug out of refs/.

        The files are preserved under run/quarantine rather than deleted.
        A valid Git loose ref must contain one 40-hex object SHA.
        """
        root = self.bare / "refs" / "mirror-preserve"
        if not root.exists():
            return
        quarantine = self.run_dir / "quarantine" / "invalid-preserve-refs"
        actions: list[dict[str, str]] = []
        for path in sorted(x for x in root.rglob("*") if x.is_file()):
            try:
                content = path.read_text(encoding="utf-8").strip()
            except Exception:
                content = ""
            if re.fullmatch(r"[0-9a-f]{40}", content):
                continue
            rel = path.relative_to(root)
            dst = quarantine / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                dst = dst.with_name(dst.name + f".moved-{int(time.time()*1000)}")
            shutil.move(str(path), str(dst))
            actions.append({"from": str(path), "to": str(dst)})
            log(f"quarantined invalid generated ref: {rel}")
        if actions:
            save_json(self.report_dir / "quarantined-invalid-refs.json", actions)
            self.stats["quarantined_invalid_refs"] = len(actions)

    def init_bare_and_fetch(self) -> None:
        log("cloning/fetching all upstream Git references")
        if not self.bare.exists():
            run(["git", "init", "--bare", str(self.bare)])
        run(["git", "remote", "remove", "origin"], cwd=self.bare, check=False)
        run(["git", "remote", "add", "origin", self.up_url], cwd=self.bare)
        self.quarantine_invalid_preserve_refs()

        # Preserve any changed old local refs. No --prune and no deletion.
        old = git_local_refs(self.bare)
        preserve_dir = self.bare / "refs" / "mirror-preserve" / self.stamp
        for ref, sha in old.items():
            if ref.startswith("refs/mirror-preserve/"):
                continue
            target = preserve_dir / safe_name(ref.replace("refs/", ""), 180)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(sha + "\n", encoding="utf-8")

        fetch_cmd = [
            "git", "fetch", "--tags", "origin",
            "+refs/heads/*:refs/heads/*",
            "+refs/tags/*:refs/tags/*",
        ]
        run(fetch_cmd, cwd=self.bare, timeout=3600)

        pr_refs = {r: s for r, s in git_remote_refs(self.up_url).items()
                   if r.startswith("refs/pull/")}
        save_json(self.github_meta / "github-pull-refs.json", pr_refs)
        if pr_refs:
            log(f"fetching {len(pr_refs)} GitHub PR head/merge refs")
            run([
                "git", "fetch", "origin",
                "+refs/pull/*:refs/archive/pr/*",
            ], cwd=self.bare, timeout=3600)

        refs = git_local_refs(self.bare)
        save_json(self.github_meta / "git-refs-before-push.json", refs)
        self.upstream_sha = refs.get(f"refs/heads/{self.default_branch}")
        self.stats["upstream_commit"] = self.upstream_sha
        self.stats["commits"] = int(run(
            ["git", "--git-dir", str(self.bare), "rev-list", "--all", "--count"]
        ).stdout.strip())
        self.stats["branches"] = sum(k.startswith("refs/heads/") for k in refs)
        self.stats["tags"] = sum(k.startswith("refs/tags/") for k in refs)
        self.stats["pr_git_refs"] = sum(k.startswith("refs/archive/pr/") for k in refs)

        log("creating/verifying target GitHub repository")
        view = gh(["repo", "view", self.tgt, "--json",
                   "name,url,defaultBranchRef,isPrivate,createdAt"], check=False)
        if view.returncode != 0:
            description = self.stats.get("upstream_description", "")
            gh([
                "repo", "create", self.tgt, "--public",
                "--description", description,
            ])
            log(f"created target {self.tgt}")
        else:
            log(f"target already exists: {self.tgt}")

        run(["git", "--git-dir", str(self.bare), "remote", "remove", "target"], check=False)
        run(["git", "--git-dir", str(self.bare), "remote", "add",
             "target", self.target_url])

        # Non-forced pushes. Existing target histories are never overwritten.
        for pattern in ("refs/heads/*:refs/heads/*",
                        "refs/tags/*:refs/tags/*",
                        "refs/archive/*:refs/archive/*"):
            p = run([
                "git", "--git-dir", str(self.bare), "push", "target", pattern
            ], check=False, timeout=3600)
            if p.returncode != 0:
                raise RuntimeError(
                    "non-fast-forward target push rejected; no force push was "
                    "performed. Existing target refs were preserved.\n"
                    f"{p.stderr[-2000:]}"
                )

        # Set the target default branch without deleting any other branch.
        try:
            gh_json(
                f"repos/{self.tgt}", "PATCH",
                {"default_branch": self.default_branch},
            )
        except Exception as e:
            self.record_failure("set-default-branch", e)

    def sync_worktree(self) -> None:
        log("preparing working tree")
        self.work.mkdir(parents=True, exist_ok=True)
        if not (self.work / ".git").exists():
            # Metadata directories are created before Git clone, so the work
            # directory is intentionally non-empty. Initialize and check out
            # the remote branch while preserving those untracked metadata files.
            run(["git", "init", "-b", self.default_branch], cwd=self.work)
            run(["git", "remote", "remove", "origin"], cwd=self.work, check=False)
            run(["git", "remote", "add", "origin", self.target_url], cwd=self.work)
            run(["git", "fetch", "origin", "--tags"], cwd=self.work, timeout=3600)
            run([
                "git", "checkout", "-B", self.default_branch,
                f"origin/{self.default_branch}",
            ], cwd=self.work, timeout=3600)
        else:
            run(["git", "remote", "remove", "origin"], cwd=self.work, check=False)
            run(["git", "remote", "add", "origin", self.target_url], cwd=self.work)
            run(["git", "fetch", "origin", "--tags"], cwd=self.work, timeout=3600)
            run([
                "git", "checkout", self.default_branch,
            ], cwd=self.work, check=False)
            run([
                "git", "reset", "--mixed",
                f"origin/{self.default_branch}",
            ], cwd=self.work, timeout=3600)

        run(["git", "remote", "remove", "upstream"], cwd=self.work, check=False)
        run(["git", "remote", "add", "upstream", self.up_url], cwd=self.work)
        run(["git", "fetch", "upstream", "--tags"], cwd=self.work, timeout=3600)
        run(["git", "config", "user.name", "Xihuan520"], cwd=self.work)
        run(["git", "config", "user.email", "624015796@qq.com"], cwd=self.work)

        # Merge any upstream advancement into an existing mirror commit. A
        # conflict stops the run and preserves everything for manual resolution.
        upstream_ref = f"upstream/{self.default_branch}"
        current = run(["git", "rev-parse", "HEAD"], cwd=self.work).stdout.strip()
        upstream_sha = run(
            ["git", "rev-parse", upstream_ref], cwd=self.work
        ).stdout.strip()
        self.stats["upstream_commit"] = upstream_sha
        if current != upstream_sha:
            ancestor = run(
                ["git", "merge-base", "--is-ancestor", upstream_sha, "HEAD"],
                cwd=self.work, check=False,
            )
            if ancestor.returncode != 0:
                log("merging upstream updates into mirror metadata branch")
                run(["git", "merge", "--no-edit", upstream_ref], cwd=self.work)
            else:
                log("current target already contains upstream commit")

    # ---------- Wiki and attachments ----------
    def archive_wiki(self) -> None:
        log("checking/archiving wiki")
        wiki_url = f"https://github.com/{self.up}.wiki.git"
        probe = run(["git", "ls-remote", wiki_url, "HEAD"], check=False)
        if probe.returncode != 0:
            save_json(self.github_meta / "wiki-status.json", {
                "available": False,
                "error": (probe.stderr or "wiki repository not found").strip()[:500],
            })
            return
        if not (self.wiki_dir / ".git").exists():
            run(["git", "clone", "--quiet", wiki_url, str(self.wiki_dir)], timeout=1800)
        else:
            run(["git", "-C", str(self.wiki_dir), "pull", "--ff-only"], timeout=1800)
        save_json(self.github_meta / "wiki-status.json", {"available": True})

    def extract_external_urls(self) -> None:
        log("scanning tracked source files for external links and attachments")
        tracked = run(
            ["git", "ls-files"], cwd=self.work
        ).stdout.splitlines()
        url_sources: dict[str, set[str]] = {}

        for rel in tracked:
            p = self.work / rel
            if not p.is_file() or p.stat().st_size > 8 * 1024 * 1024:
                continue
            if p.suffix.lower() not in TEXT_EXT and not rel.endswith(("LICENSE", "README")):
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for m in MD_LINK_RE.finditer(text):
                u = m.group(1).strip()
                if u.startswith(("http://", "https://")):
                    url_sources.setdefault(u, set()).add(rel)
            for m in URL_RE.finditer(text):
                u = m.group(0).rstrip(".,;:)!?'\"")
                if u.startswith(("http://", "https://")):
                    url_sources.setdefault(u, set()).add(rel)

        # Issue/PR bodies, comments, reviews and timeline events can contain
        # GitHub user attachments even when the repository itself has no
        # binary files. Scan every exported JSON record as well.
        for meta_dir, source_label in (
            (self.issue_dir, "issue-thread-json"),
            (self.pr_dir, "pr-thread-json"),
            (self.github_meta, "github-metadata-json"),
        ):
            if not meta_dir.exists():
                continue
            for meta_file in sorted(meta_dir.rglob("*.json")):
                try:
                    meta_text = meta_file.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                source_rel = str(meta_file.relative_to(self.meta))
                for m in URL_RE.finditer(meta_text):
                    u = m.group(0).rstrip(".,;:)!?'\"")
                    if u.startswith(("http://", "https://")):
                        url_sources.setdefault(u, set()).add(
                            f"{source_label}:{source_rel}"
                        )

        # Release asset URLs are authoritative and handled separately.
        releases_file = self.github_meta / "releases.json"
        release_assets: list[dict[str, Any]] = []
        try:
            releases = json.loads(releases_file.read_text())
            for rel in releases if isinstance(releases, list) else []:
                for asset in rel.get("assets", []) or []:
                    url = asset.get("browser_download_url")
                    if url:
                        url_sources.setdefault(url, set()).add(
                            f"release:{rel.get('tag_name')}:{asset.get('name')}"
                        )
                        release_assets.append({
                            "tag": rel.get("tag_name"),
                            "name": asset.get("name"),
                            "url": url,
                            "size": asset.get("size"),
                            "digest": asset.get("digest"),
                        })
        except Exception as e:
            self.record_failure("release-asset-index", e)

        self.external_urls = []
        for url, sources in sorted(url_sources.items()):
            parsed = urllib.parse.urlparse(url)
            path = urllib.parse.unquote(parsed.path)
            ext = Path(path).suffix.lower()
            is_asset = (
                ext in DIRECT_ASSET_EXT
                or "/releases/download/" in path
                or "/attachments/" in path
                or "user-attachments/assets/" in path
                or parsed.netloc in SOURCE_CODE_HOSTS
            )
            self.external_urls.append({
                "url": url,
                "sources": sorted(sources),
                "likely_asset": is_asset,
                "extension": ext,
                "host": parsed.netloc,
            })
        save_json(self.meta / "external-urls.json", self.external_urls)

        log(f"found {len(self.external_urls)} URLs; "
            f"{sum(x['likely_asset'] for x in self.external_urls)} likely attachments")

        release_urls = {a["url"] for a in release_assets if a.get("url")}

        def fetch_one(item: dict[str, Any]) -> dict[str, Any]:
            url = item["url"]
            parsed = urllib.parse.urlparse(url)
            ext = Path(urllib.parse.unquote(parsed.path)).suffix.lower() or ".bin"
            digest = hashlib.sha1(url.encode()).hexdigest()[:16]
            local = self.attach_dir / f"{digest}{ext}"
            result = {
                "url": url,
                "sources": item["sources"],
                "local_path": str(local.relative_to(self.work)),
                "ok": False,
            }
            try:
                dl = download_url(url, local)
                result.update({
                    "ok": dl.get("status") not in {"download_failed"},
                    "status": dl.get("status"),
                    "size": dl.get("size"),
                    "sha256": dl.get("sha256"),
                })
                if result["ok"] and ext in {".bin", ""}:
                    guessed = sniff_media_extension(local)
                    if guessed and local.suffix.lower() != guessed:
                        renamed = local.with_suffix(guessed)
                        if renamed.exists():
                            renamed = local.with_name(
                                f"{local.stem}-content{guessed}"
                            )
                        local.rename(renamed)
                        local = renamed
                        result["local_path"] = str(local.relative_to(self.work))
                        result["detected_extension"] = guessed
                        result["sha256"] = sha256_file(local)
                        result["size"] = local.stat().st_size
                if not result["ok"]:
                    result["error"] = dl.get("error")
            except Exception as e:
                result["error"] = str(e)[:500]
            return result

        # Release assets are fetched again into human-readable tag directories
        # below; avoid a second hash-named copy in the generic attachment pass.
        todo = [
            x for x in self.external_urls
            if x["likely_asset"] and x["url"] not in release_urls
        ]
        with ThreadPoolExecutor(max_workers=6) as pool:
            for result in pool.map(fetch_one, todo):
                self.attach_manifest.append(result)
                append_jsonl(self.attach_dir / "manifest.jsonl", result)
                if not result.get("ok"):
                    self.record_failure(
                        f"attachment:{result['url'][:180]}",
                        result.get("error") or "unknown download error",
                    )

        # Download GitHub Release assets into human-readable tag directories.
        asset_dir = self.attach_dir / "releases"
        for a in release_assets:
            tag = safe_name(str(a.get("tag") or "unknown"))
            name = safe_name(str(a.get("name") or "asset"))
            local = asset_dir / tag / name
            try:
                dl = download_url(a["url"], local, expected_size=a.get("size"))
                if a.get("digest") and str(a["digest"]).startswith("sha256:"):
                    expected = a["digest"].split(":", 1)[1]
                    actual = sha256_file(local)
                    if actual != expected:
                        raise RuntimeError(f"SHA256 mismatch {name}: {actual} != {expected}")
                rec = {
                    "tag": a["tag"], "name": name, "url": a["url"],
                    "local_path": str(local.relative_to(self.work)),
                    "ok": True, **dl,
                }
                self.attach_manifest.append(rec)
                append_jsonl(self.attach_dir / "release-assets-manifest.jsonl", rec)
            except Exception as e:
                self.record_failure(f"release-asset:{a['url'][:180]}", e)

        save_json(self.attach_dir / "manifest.json", self.attach_manifest)
        self.stats["external_urls"] = len(self.external_urls)
        self.stats["attachments_downloaded"] = sum(x.get("ok", False) for x in self.attach_manifest)
        self.stats["attachment_failures"] = sum(not x.get("ok", False) for x in self.attach_manifest)

    # ---------- Documentation and commit ----------
    def write_mirror_docs(self, final: bool = False) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        s = self.stats
        lines = [
            f"# {self.repo} 完整镜像归档", "",
            f"- 上游仓库：https://github.com/{self.up}",
            f"- 镜像仓库：https://github.com/{self.tgt}",
            f"- 归档生成时间：{now}",
            f"- 上游默认分支：`{s.get('upstream_default_branch')}`",
            f"- 上游 HEAD：`{s.get('upstream_commit') or '未知'}`",
            f"- 镜像归档 Release：{self.release_url}", "",
            "## 已保留内容", "",
            f"- Git 提交总数（含全部可达引用）：**{s.get('commits', '?')}**",
            f"- 分支：**{s.get('branches', '?')}**；标签：**{s.get('tags', '?')}**；"
            f"PR 引用：**{s.get('pr_git_refs', 0)}**",
            f"- Issue：**{s.get('issues', 0)}**；PR：**{s.get('pull_requests', 0)}**；"
            "评论、时间线、Review、Review 评论、改动文件和提交均已导出。",
            f"- 外部链接：**{s.get('external_urls', 0)}**；"
            f"成功下载的可识别附件：**{s.get('attachments_downloaded', 0)}**；"
            f"失败：**{s.get('attachment_failures', 0)}**。",
            f"- Wiki：`{'已归档' if (self.wiki_dir / '.git').exists() else '上游无可用 Wiki 或已关闭'}`。",
            "- GitHub Actions 运行记录、工作流定义和可取得的日志已保存。",
            "- 归档 Release 包含 Git Bundle、源码包、完整元数据包、SHA256 校验和与机器可读验证报告。",
            "", "## 目录", "",
            "```text",
            "mirror/github/           # 仓库、Release、标签、分支、Actions 等 API 元数据",
            "mirror/issues/           # Issue 正文、评论和时间线",
            "mirror/pulls/            # PR 正文、评论、Review、文件和提交",
            "mirror/attachments/       # 可直接下载的图片、文档、压缩包和 Release 附件",
            "mirror/wiki/             # Wiki Git 历史（如存在）",
            "mirror/external-urls.json # 源码中提取的全部外部 URL",
            "mirror/INDEX.md          # Issue/PR 总索引",
            "mirror/scripts/          # 可复跑的自动化脚本",
            "```", "",
            "## 复跑与校验", "",
            "```bash",
            f"python3 mirror/scripts/{Path(__file__).name} \\",
            f"  --up {self.up} --target {self.tgt} --repo {self.repo} \\",
            "  --run-root /home/user",
            "sha256sum -c SHA256SUMS.txt",
            "git bundle verify <bundle-file>",
            "```", "",
            "## 边界与失败记录", "",
            "本镜像不在线创建或改写上游 Issue/PR；协作数据以 JSON、补丁和 Git 引用形式归档。",
            "若附件因上游删除、签名过期、权限不足或第三方限流无法取得，会保留 URL、HTTP 错误和失败清单，"
            "不会伪造文件或删除既有归档。",
            "",
        ]
        if self.failures:
            lines += ["### 本次抓取失败/不可用项", ""]
            for f in self.failures[:200]:
                lines.append(f"- `{f['where']}`：{f['error']}")
        else:
            lines += ["本次自动化抓取没有记录失败项。"]
        lines += [
            "", "## 许可证", "",
            f"上游许可证：**{s.get('upstream_license') or '未识别'}**；"
            "源码与历史的版权归属原作者，详见上游 `LICENSE`。",
            "",
        ]
        if final and self.target_sha:
            lines += [
                "## 最终镜像提交", "",
                f"`{self.target_sha}`", "",
            ]
        write_text(self.work / "MIRROR.md", "\n".join(lines))
        write_text(self.meta / "MIRROR.md", "\n".join(lines))

    def commit_metadata(self, final: bool = False) -> None:
        log("committing mirror metadata to target")
        script_dst = self.meta / "scripts" / Path(__file__).name
        script_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(__file__), script_dst)

        stats = dict(self.stats)
        stats["generated_at"] = datetime.now(timezone.utc).isoformat()
        stats["release_tag"] = self.release_tag
        stats["release_url"] = self.release_url
        stats["failures"] = len(self.failures)
        stats["final_target_sha"] = self.target_sha
        save_json(self.meta / "STATS.json", stats)

        # Remove only Python cache created by copying/running this script;
        # source and metadata are never deleted.
        for cache in self.meta.rglob("__pycache__"):
            if cache.is_dir():
                shutil.rmtree(cache)

        run(["git", "add", "MIRROR.md", "mirror"], cwd=self.work)
        status = run(["git", "status", "--porcelain"], cwd=self.work).stdout.strip()
        if not status:
            log("no metadata changes to commit")
            return
        run([
            "git", "commit", "-m",
            "chore: archive complete GitHub mirror metadata" if not final
            else "chore: finalize complete mirror verification report",
        ], cwd=self.work)
        run(["git", "push", "origin", f"HEAD:refs/heads/{self.default_branch}"],
            cwd=self.work, timeout=1800)
        self.target_sha = run(
            ["git", "rev-parse", "HEAD"], cwd=self.work
        ).stdout.strip()
        log(f"pushed target commit {self.target_sha}")

    # ---------- Archive and release ----------
    def create_archives(self) -> None:
        log("creating source, metadata and Git bundle archives")
        # Refresh bare refs after target metadata commit. The target metadata
        # commit is a descendant of upstream, so this is a fast-forward.
        run(["git", "--git-dir", str(self.bare), "fetch", "target",
             "refs/heads/*:refs/heads/*",
             "refs/archive/*:refs/archive/*",
             "refs/tags/*:refs/tags/*"], timeout=1800)

        source_ref = self.target_sha or f"refs/heads/{self.default_branch}"
        source = self.archive / f"{self.repo}-source-{self.target_sha[:12]}-{self.stamp}.tar.gz"
        run([
            "git", "--git-dir", str(self.bare), "archive",
            "--format=tar.gz", f"--prefix={self.repo}-{self.target_sha[:12]}/",
            "-o", str(source), source_ref,
        ], timeout=1800)

        metadata_tar = self.archive / f"{self.repo}-github-metadata-{self.stamp}.tar.gz"
        tar_directory(self.meta, metadata_tar, f"{self.repo}-mirror")

        bundle = self.archive / f"{self.repo}-all-refs-{self.stamp}.bundle"
        run([
            "git", "--git-dir", str(self.bare), "bundle", "create",
            str(bundle), "--all",
        ], timeout=1800)

        self.archive_files = [source, metadata_tar, bundle]
        for f in self.archive_files:
            if not f.exists() or f.stat().st_size == 0:
                raise RuntimeError(f"archive is empty or missing: {f}")

        # Include a copy of the human report and automation script.
        report_md = self.archive / "MIRROR.md"
        shutil.copy2(self.work / "MIRROR.md", report_md)
        script_copy = self.archive / Path(__file__).name
        shutil.copy2(Path(__file__), script_copy)
        self.archive_files += [report_md, script_copy]

        checksums: dict[str, str] = {}
        for f in self.archive_files:
            checksums[f.name] = sha256_file(f)
        write_text(
            self.archive / "SHA256SUMS.txt",
            "\n".join(f"{h}  {name}" for name, h in sorted(checksums.items())) + "\n",
        )
        self.final_checksums = checksums

    def upload_release(self) -> dict[str, Any]:
        log(f"creating release {self.release_tag}")
        body = f"""## {self.repo} 完整镜像归档

- 镜像仓库：https://github.com/{self.tgt}
- 上游仓库：https://github.com/{self.up}
- 生成时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}
- 上游提交：`{self.upstream_sha}`
- 镜像提交：`{self.target_sha}`

### 资产

- `{self.repo}-all-refs-*.bundle`：全部分支、标签、PR 引用和镜像提交。
- `{self.repo}-source-*.tar.gz`：镜像默认分支完整源码快照。
- `{self.repo}-github-metadata-*.tar.gz`：Issue/PR、评论、Review、附件清单、Wiki、Actions 和外部链接元数据。
- `SHA256SUMS.txt`：归档校验值。
- `VERIFY.json`：远端引用、Release 资产和校验结果。

### 边界

上游没有提供的 Release 附件、已删除 Wiki、过期 Actions 日志或第三方受限资源会在元数据和 `MIRROR.md` 中如实记录。本脚本不删除、不强推、不覆盖历史 Release 资产。
"""
        notes = self.archive / "RELEASE-NOTES.md"
        write_text(notes, body)
        gh([
            "release", "create", self.release_tag, "--repo", self.tgt,
            "--title", f"{self.repo} 完整镜像归档 {self.stamp}",
            "--notes-file", str(notes),
        ])

        uploaded = []
        for f in self.archive_files + [self.archive / "SHA256SUMS.txt"]:
            log(f"uploading {f.name} ({f.stat().st_size} bytes)")
            gh([
                "release", "upload", self.release_tag, str(f),
                "--repo", self.tgt,
            ], timeout=3600)
            uploaded.append({"name": f.name, "size": f.stat().st_size,
                            "sha256": sha256_file(f)})

        rel = gh_json(f"repos/{self.tgt}/releases/tags/{self.release_tag}")
        remote_assets = [
            {"id": a.get("id"), "name": a.get("name"), "size": a.get("size"),
             "download_url": a.get("browser_download_url")}
            for a in rel.get("assets", [])
        ]
        return {
            "release_id": rel.get("id"),
            "release_url": rel.get("html_url") or self.release_url,
            "uploaded": uploaded,
            "remote_assets": remote_assets,
        }

    def verify(self, release_info: dict[str, Any]) -> dict[str, Any]:
        log("verifying refs, bundle, checksums and release assets")
        remote_refs = git_remote_refs(self.target_url)
        local_refs = git_local_refs(self.bare)
        expected_prefixes = ("refs/heads/", "refs/tags/", "refs/archive/")
        mismatches = []
        compared = 0
        for ref, sha in local_refs.items():
            if not ref.startswith(expected_prefixes):
                continue
            compared += 1
            if remote_refs.get(ref) != sha:
                mismatches.append({"ref": ref, "local": sha,
                                   "remote": remote_refs.get(ref)})

        ancestor_ok = False
        if self.upstream_sha and self.target_sha:
            p = run([
                "git", "--git-dir", str(self.bare), "merge-base",
                "--is-ancestor", self.upstream_sha, self.target_sha,
            ], check=False)
            ancestor_ok = p.returncode == 0

        bundle_path = next(
            f for f in self.archive_files if f.name.endswith(".bundle")
        )
        bundle_verify = run(
            ["git", "--git-dir", str(self.bare), "bundle", "verify", str(bundle_path)],
            check=False,
        )
        sum_check = run(
            ["sha256sum", "-c", "SHA256SUMS.txt"],
            cwd=self.archive, check=False, timeout=1800,
        )

        asset_names = {a["name"] for a in release_info["remote_assets"]}
        missing_assets = [
            f.name for f in self.archive_files + [self.archive / "SHA256SUMS.txt"]
            if f.name not in asset_names
        ]

        report = {
            "status": "complete" if (
                not mismatches and ancestor_ok and bundle_verify.returncode == 0
                and sum_check.returncode == 0 and not missing_assets
                and not self.failures
                and self.stats.get("attachment_failures", 0) == 0
            ) else "completed_with_warnings",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "upstream": self.up,
            "target": self.tgt,
            "run_dir": str(self.run_dir),
            "release_tag": self.release_tag,
            "release_url": release_info["release_url"],
            "upstream_sha": self.upstream_sha,
            "target_sha": self.target_sha,
            "default_branch": self.default_branch,
            "counts": self.stats,
            "refs": {
                "compared": compared,
                "mismatches": mismatches,
                "remote_count": len(remote_refs),
                "local_count": len(local_refs),
            },
            "ancestor_preserved": ancestor_ok,
            "bundle_verify": {
                "returncode": bundle_verify.returncode,
                "stdout": bundle_verify.stdout[-2000:],
                "stderr": bundle_verify.stderr[-2000:],
            },
            "checksum_verify": {
                "returncode": sum_check.returncode,
                "stdout": sum_check.stdout[-3000:],
                "stderr": sum_check.stderr[-3000:],
            },
            "release": release_info,
            "missing_release_assets": missing_assets,
            "failures": self.failures,
        }
        save_json(self.report_dir / "VERIFY.json", report)
        write_text(
            self.report_dir / "VERIFY.txt",
            json.dumps(report, ensure_ascii=False, indent=2),
        )

        # Upload verification JSON after the main asset set. It is intentionally
        # not included in the earlier checksum file because it describes uploads.
        verify_asset = self.archive / "VERIFY.json"
        shutil.copy2(self.report_dir / "VERIFY.json", verify_asset)
        gh([
            "release", "upload", self.release_tag, str(verify_asset),
            "--repo", self.tgt,
        ], timeout=1800)

        final_sums: dict[str, str] = {}
        for f in self.archive_files + [
            self.archive / "SHA256SUMS.txt", verify_asset
        ]:
            if f.exists():
                final_sums[f.name] = sha256_file(f)
        write_text(
            self.archive / "SHA256SUMS-FINAL.txt",
            "\n".join(f"{h}  {n}" for n, h in sorted(final_sums.items())) + "\n",
        )
        gh([
            "release", "upload", self.release_tag,
            str(self.archive / "SHA256SUMS-FINAL.txt"),
            "--repo", self.tgt,
        ], timeout=1800)

        # Copy human-readable deliverables to the requested chat project.
        dest = Path(os.environ.get(
            "MIRROR_REPORT_DEST",
            os.environ.get(
                "GOHIVE_REPORT_DEST",
                "/home/user/Doubao/chats/38463028603472386/goHive-mirror-report",
            ),
        ))
        dest.mkdir(parents=True, exist_ok=True)
        for f in [self.work / "MIRROR.md", self.report_dir / "VERIFY.json",
                  self.archive / "SHA256SUMS.txt",
                  self.archive / "SHA256SUMS-FINAL.txt"]:
            if f.exists():
                shutil.copy2(f, dest / f.name)
        for name in ("github", "issues", "pulls", "attachments", "wiki"):
            src = self.meta / name
            if src.exists():
                dst = dest / name
                if dst.exists():
                    # Append-only: copy only files absent in destination.
                    for root, _, files in os.walk(src):
                        rel = Path(root).relative_to(src)
                        (dst / rel).mkdir(parents=True, exist_ok=True)
                        for fn in files:
                            sp = Path(root) / fn
                            dp = dst / rel / fn
                            if not dp.exists():
                                shutil.copy2(sp, dp)
                else:
                    shutil.copytree(src, dst)

        latest = Path("/home/user") / f"{self.repo}-mirror-latest"
        try:
            if latest.is_symlink() or latest.exists():
                if latest.is_symlink():
                    latest.unlink()
                else:
                    # Do not delete a real directory. Create a unique link.
                    latest = Path("/home/user") / f"{self.repo}-mirror-latest-{self.stamp}"
            latest.symlink_to(self.run_dir)
        except Exception as e:
            self.record_failure("latest-symlink", e)

        return report

    def run(self) -> dict[str, Any]:
        try:
            self.collect_github_metadata()
            self.init_bare_and_fetch()
            self.sync_worktree()
            self.archive_wiki()
            self.extract_external_urls()
            self.write_mirror_docs(final=False)
            self.commit_metadata(final=False)

            # Final documentation now knows the target metadata commit.
            self.write_mirror_docs(final=True)
            self.commit_metadata(final=True)

            self.create_archives()
            release_info = self.upload_release()
            report = self.verify(release_info)
            log(f"done: {report['status']} {self.release_url}")
            if report["status"] != "complete":
                log("completed with warnings; see VERIFY.json")
            return report
        except Exception:
            err_path = self.report_dir / "FATAL.txt"
            import traceback
            write_text(err_path, traceback.format_exc())
            log(f"FATAL: {err_path}")
            raise


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--up", required=True, help="upstream owner/repo")
    ap.add_argument("--target", required=True, help="target owner/repo")
    ap.add_argument("--repo", default="", help="repository short name")
    ap.add_argument("--run-root", default="/home/user")
    ap.add_argument("--run-dir", default="",
                    help="continue an existing run directory without creating a new one")
    args = ap.parse_args()
    report = Mirror(args).run()
    return 0 if report.get("status") == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
