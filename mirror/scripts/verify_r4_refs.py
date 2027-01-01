#!/usr/bin/env python3
"""Verify R4 remote refs and the complete Git bundle."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/home/user/wpa-dictionary-mirror-20270101-224500")
WORK = ROOT / "work"
BARE = ROOT / "bare.git"
ARCHIVE = ROOT / "archive" / "r4"
IDENTITY = ARCHIVE / "release-identity.txt"


def run(cwd: Path, args: list[str]) -> str:
    p = subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip())
    return p.stdout.strip()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_refs(text: str) -> dict[str, str]:
    result = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        sha, ref = line.split(maxsplit=1)
        result[ref.strip()] = sha.strip()
    return result


def main() -> None:
    tag, expected_commit = IDENTITY.read_text().splitlines()[:2]
    generated_at = datetime.now(timezone.utc).isoformat()

    # Fast-forward the local bare object store from the verified work tree.
    run(BARE, ["fetch", str(WORK), "refs/heads/master:refs/heads/master"])
    run(BARE, ["fetch", "--tags", str(WORK)])

    refs_text = run(
        BARE,
        ["for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags", "refs/archive"],
    )
    local_refs = {}
    for ref in refs_text.splitlines():
        local_refs[ref] = run(BARE, ["rev-parse", ref])

    bundle_path = ARCHIVE / f"wpa-dictionary-all-refs-{tag}.bundle"
    if bundle_path.exists():
        bundle_path.unlink()  # Only removes a freshly generated same-run bundle.
    run(
        BARE,
        ["bundle", "create", str(bundle_path), *local_refs.keys()],
    )
    verify_proc = subprocess.run(
        ["git", "-C", str(BARE), "bundle", "verify", str(bundle_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    bundle_heads = parse_refs(run(BARE, ["bundle", "list-heads", str(bundle_path)]))

    remote_refs = parse_refs(run(WORK, ["ls-remote", "--refs", "origin"]))
    expected_refs = {
        "refs/heads/master": expected_commit,
        **{
            f"refs/archive/pr/{n}/head": run(
                BARE, ["rev-parse", f"refs/archive/pr/{n}/head"]
            )
            for n in (4, 6, 17, 18)
        },
        f"refs/tags/{tag}": run(BARE, ["rev-parse", f"refs/tags/{tag}"]),
    }

    missing_remote = []
    mismatches = []
    checked = []
    for ref, expected_sha in expected_refs.items():
        remote_sha = remote_refs.get(ref)
        local_sha = local_refs.get(ref)
        bundle_sha = bundle_heads.get(ref)
        if remote_sha is None:
            missing_remote.append(ref)
        elif remote_sha != expected_sha:
            mismatches.append(
                {"ref": ref, "expected": expected_sha, "remote": remote_sha}
            )
        if local_sha != expected_sha or bundle_sha != expected_sha:
            mismatches.append(
                {
                    "ref": ref,
                    "expected": expected_sha,
                    "local": local_sha,
                    "bundle": bundle_sha,
                }
            )
        checked.append(
            {
                "ref": ref,
                "expected_sha": expected_sha,
                "remote_sha": remote_sha,
                "local_sha": local_sha,
                "bundle_sha": bundle_sha,
            }
        )

    # Annotated tags have a tag object and a peeled commit. Record both.
    tag_peeled = run(BARE, ["rev-parse", f"{tag}^{{commit}}"])

    report = {
        "generated_at": generated_at,
        "repository": "https://github.com/Xihuan520/wpa-dictionary",
        "release_tag": tag,
        "release_url": f"https://github.com/Xihuan520/wpa-dictionary/releases/tag/{tag}",
        "expected_commit": expected_commit,
        "tag_object_sha": expected_refs[f"refs/tags/{tag}"],
        "tag_peeled_commit_sha": tag_peeled,
        "local_ref_count": len(local_refs),
        "bundle_ref_count": len(bundle_heads),
        "remote_ref_count": len(remote_refs),
        "expected_ref_count": len(expected_refs),
        "missing_remote_refs": missing_remote,
        "ref_mismatches": mismatches,
        "bundle": {
            "path": str(bundle_path.relative_to(ROOT)),
            "bytes": bundle_path.stat().st_size,
            "sha256": sha256(bundle_path),
            "verify_exit_code": verify_proc.returncode,
            "verify_output": verify_proc.stdout.strip(),
        },
        "checked_refs": checked,
        "all_local_refs": local_refs,
        "remote_refs": remote_refs,
    }

    out_json = ARCHIVE / f"FINAL-REF-VERIFY-{tag}.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    mirror_copy = WORK / "mirror" / "recovery" / out_json.name
    mirror_copy.write_text(out_json.read_text(encoding="utf-8"), encoding="utf-8")

    summary_path = WORK / "mirror" / "recovery" / "recovery-summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["r4_deleted_pr_reconstruction"].update(
        {
            "release_tag": tag,
            "release_url": report["release_url"],
            "target_sha_after": expected_commit,
            "bundle_path": report["bundle"]["path"],
            "final_ref_verification": str(mirror_copy.relative_to(WORK)),
            "missing_remote_refs": missing_remote,
            "ref_mismatches": mismatches,
        }
    )
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if missing_remote or mismatches or verify_proc.returncode != 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
