#!/usr/bin/env python3
"""Reconstruct unavailable PR patches from retained Git pull refs.

The original GitHub PR API/web patch endpoints can return 404 after a source
repository or PR is deleted. The mirror still preserves refs/archive/pr/N/head
and all reachable commit objects, so this script regenerates:
  * a cumulative binary diff from the merge base;
  * a per-commit git format-patch mbox;
  * diffstat and commit list;
  * a machine-readable manifest and Markdown report.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path("/home/user/wpa-dictionary-mirror-20270101-224500")
BARE = ROOT / "bare.git"
WORK = ROOT / "work"
OUT = WORK / "mirror" / "pulls" / "reconstructed"
EVIDENCE = WORK / "mirror" / "github" / "deleted-pull-refs"
SUMMARY = WORK / "mirror" / "recovery" / "recovery-summary.json"
REPORT = WORK / "mirror" / "recovery" / "deleted-pr-reconstruction-r4.md"
PRS = (17, 18)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def git_bytes(args: list[str]) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(BARE), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', 'replace')}"
        )
    return proc.stdout


def git_text(args: list[str]) -> str:
    return git_bytes(args).decode("utf-8", "replace").strip()


def rel(path: Path) -> str:
    return path.relative_to(WORK).as_posix()


def write_bytes(path: Path, data: bytes) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"path": rel(path), "bytes": len(data), "sha256": sha256_file(path)}


def evidence_for(number: int) -> list[dict[str, Any]]:
    result = []
    for path in sorted(EVIDENCE.glob(f"{number:04d}-*")):
        if path.is_file():
            result.append(
                {
                    "path": rel(path),
                    "bytes": path.stat().st_size,
                    "sha256": sha256_file(path),
                }
            )
    return result


def main() -> None:
    generated_at = datetime.now(timezone.utc).isoformat()
    OUT.mkdir(parents=True, exist_ok=True)
    current_head = git_text(["rev-parse", "HEAD"])
    records: list[dict[str, Any]] = []

    for number in PRS:
        ref = f"refs/archive/pr/{number}/head"
        head = git_text(["rev-parse", ref])
        base = git_text(["merge-base", "master", head])
        commit_count = int(git_text(["rev-list", "--count", f"{base}..{head}"]))
        log_text = git_text(
            [
                "log",
                "--date=iso-strict",
                "--format=%H%x09%ad%x09%an <%ae>%x09%s",
                f"{base}..{head}",
            ]
        )
        commits = []
        for line in log_text.splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                commits.append(
                    {
                        "sha": parts[0],
                        "date": parts[1],
                        "author": parts[2],
                        "subject": "\t".join(parts[3:]),
                    }
                )

        cumulative_diff = OUT / f"{number:04d}-reconstructed-cumulative.diff"
        format_patch = OUT / f"{number:04d}-reconstructed-commits.patch"
        stat_file = OUT / f"{number:04d}-reconstructed-stat.txt"
        commits_file = OUT / f"{number:04d}-commits.tsv"

        files = {
            "cumulative_diff": write_bytes(
                cumulative_diff, git_bytes(["diff", "--binary", base, head])
            ),
            "format_patch": write_bytes(
                format_patch,
                git_bytes(["format-patch", "--binary", "--stdout", f"{base}..{head}"]),
            ),
            "diffstat": write_bytes(
                stat_file,
                git_bytes(["diff", "--stat", base, head]),
            ),
            "commits": write_bytes(
                commits_file,
                (log_text + "\n").encode("utf-8") if log_text else b"",
            ),
        }

        records.append(
            {
                "pr": number,
                "pull_ref": ref,
                "head_sha": head,
                "merge_base_sha": base,
                "commit_count": commit_count,
                "commits": commits,
                "files": files,
                "original_404_evidence": evidence_for(number),
                "method": "git merge-base + git diff --binary and git format-patch --binary",
                "caveat": (
                    "This is reconstructed from preserved Git objects. It equals the "
                    "PR's cumulative code change only when the retained head is the "
                    "original PR tip and the merge base is the original target-base "
                    "commit. GitHub's deleted PR page, comments, and original patch "
                    "endpoint remain unavailable."
                ),
            }
        )

    manifest = {
        "generated_at": generated_at,
        "source_repo": "https://github.com/conwnet/wpa-dictionary",
        "mirror_repo": "https://github.com/Xihuan520/wpa-dictionary",
        "mirror_head_before_commit": current_head,
        "upstream_default_branch": "master",
        "upstream_final_commit": "a7c1344b6726b484fc5f851d9847f3395f4ad075",
        "prs": records,
    }
    manifest_path = OUT / "reconstruction-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    summary = json.loads(SUMMARY.read_text(encoding="utf-8"))
    summary["r4_deleted_pr_reconstruction"] = {
        "generated_at": generated_at,
        "mirror_head_before_commit": current_head,
        "reconstructed_prs": len(records),
        "total_commits": sum(item["commit_count"] for item in records),
        "manifest": rel(manifest_path),
        "report": rel(REPORT),
        "note": (
            "PR #17 and #18 original GitHub patch endpoints remain 404, but their "
            "preserved head refs and commit objects allow cumulative binary diffs "
            "and per-commit format-patch files to be reconstructed."
        ),
    }
    SUMMARY.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    lines = [
        "# 已删除 PR 补丁的 Git 对象重建（第四轮）",
        "",
        f"- 生成时间：{generated_at}",
        f"- 重建前镜像提交：`{current_head}`",
        "- 上游默认分支：`master`",
        "- 上游最终提交：`a7c1344b6726b484fc5f851d9847f3395f4ad075`",
        "",
        "## 重建结果",
        "",
        "| PR | 合并基准 | PR head | 提交数 | 累积二进制 diff | 逐提交 format-patch |",
        "|---:|---|---|---:|---|---|",
    ]
    for item in records:
        lines.append(
            f"| #{item['pr']} | `{item['merge_base_sha'][:12]}` | "
            f"`{item['head_sha'][:12]}` | {item['commit_count']} | "
            f"`{item['files']['cumulative_diff']['path']}` "
            f"({item['files']['cumulative_diff']['bytes']} B) | "
            f"`{item['files']['format_patch']['path']}` "
            f"({item['files']['format_patch']['bytes']} B) |"
        )

    lines.extend(
        [
            "",
            "## 提交清单",
            "",
        ]
    )
    for item in records:
        lines.extend([f"### PR #{item['pr']}", ""])
        for commit in item["commits"]:
            lines.append(
                f"- `{commit['sha']}` {commit['date']} {commit['author']} — {commit['subject']}"
            )
        lines.append("")

    lines.extend(
        [
            "## 方法与边界",
            "",
            "对每个保留的 `refs/archive/pr/N/head`：",
            "",
            "1. 用 `git merge-base master <pr-head>` 找到与上游默认分支的共同祖先；",
            "2. 用 `git diff --binary <base> <head>` 生成累积代码差异；",
            "3. 用 `git format-patch --binary --stdout <base>..<head>` 生成逐提交补丁；",
            "4. 同时保存 `git diff --stat`、提交清单、原始 404 证据和 SHA256。",
            "",
            "PR #18 的提交链包含 PR #17 的两个提交，因此其累积 diff 覆盖 PR #17 的改动并继续删除后续字典文件。",
            "",
            "这些文件是根据本地完整 Git 对象重建的补丁，不是 GitHub 页面在删除前返回的原始 PR 附件。若上游曾在删除前强制推送、压缩提交或改变目标分支基准，GitHub 原始补丁可能与这里的结果不同；但当前保留的 head、base、提交元数据、树对象和二进制差异均已可核验。",
            "",
            f"机器可读清单：`{rel(manifest_path)}`。",
            "",
        ]
    )
    REPORT.write_text("\n".join(lines), encoding="utf-8")

    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
