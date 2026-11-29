"""Async wrappers around the git CLI.

Only plumbing commands are used (merge-tree / commit-tree / update-ref), so
the service never touches a worktree and works against bare and non-bare
repositories alike.
"""
from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field

_IDENTITY_ENV = {
    "GIT_AUTHOR_NAME": "merge-queue",
    "GIT_AUTHOR_EMAIL": "merge-queue@localhost",
    "GIT_COMMITTER_NAME": "merge-queue",
    "GIT_COMMITTER_EMAIL": "merge-queue@localhost",
}

# Variables that would leak a foreign repository context into our commands.
_STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")


class GitError(RuntimeError):
    def __init__(self, argv: tuple[str, ...], returncode: int, stderr: str):
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"git {' '.join(argv)} failed ({returncode}): {stderr.strip()}")


async def _run(repo: str, *args: str, extra_env: dict[str, str] | None = None):
    env = {**os.environ, **_IDENTITY_ENV, **(extra_env or {})}
    for key in _STRIP_ENV:
        env.pop(key, None)
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", repo, *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, err = await proc.communicate()
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


async def git(repo: str, *args: str, extra_env: dict[str, str] | None = None) -> str:
    """Run a git command that must succeed; return stripped stdout."""
    code, out, err = await _run(repo, *args, extra_env=extra_env)
    if code != 0:
        raise GitError(args, code, err)
    return out.strip()


async def resolve_commit(repo: str, rev: str) -> str | None:
    """Resolve a revision to a full commit SHA, or None if it is not a commit."""
    code, out, _ = await _run(repo, "rev-parse", "--verify", f"{rev}^{{commit}}")
    return out.strip() if code == 0 else None


async def is_ancestor(repo: str, old: str, new: str) -> bool:
    code, _, err = await _run(repo, "merge-base", "--is-ancestor", old, new)
    if code == 0:
        return True
    if code == 1:
        return False
    raise GitError(("merge-base", "--is-ancestor", old, new), code, err)


@dataclass
class MergeResult:
    tree: str | None
    conflicts: list[str] = field(default_factory=list)


# Conflicted-file-info lines look like: "100644 <oid> <stage>\t<path>"
_CONFLICTED_FILE_RE = re.compile(r"^\d{6} [0-9a-f]{40} \d\t(.+)$", re.MULTILINE)


async def merge_tree(repo: str, base: str, sha: str) -> MergeResult:
    """Compute the merge of `sha` into `base` without touching the worktree."""
    code, out, err = await _run(repo, "merge-tree", "--write-tree", base, sha)
    if code == 0:
        return MergeResult(tree=out.splitlines()[0].strip())
    if code == 1:
        files = sorted(set(_CONFLICTED_FILE_RE.findall(out)))
        if not files:
            # Not a content conflict (e.g. "not something we can merge" for a
            # missing commit): surface stderr as the reason instead.
            reason = err.strip().splitlines()[0] if err.strip() else "merge failed"
            files = [reason]
        return MergeResult(tree=None, conflicts=files)
    raise GitError(("merge-tree", "--write-tree", base, sha), code, err)


async def commit_tree(repo: str, tree: str, parents: list[str], message: str, date_ts: float) -> str:
    """Create a commit object. The date is pinned so rebuilding an unchanged
    queue reproduces identical candidate SHAs."""
    args = ["commit-tree", tree]
    for parent in parents:
        args += ["-p", parent]
    args += ["-m", message]
    date = f"@{int(date_ts)} +0000"
    return await git(repo, *args, extra_env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})


async def update_ref(repo: str, ref: str, new: str, old: str | None = None) -> bool:
    """Update a ref, optionally compare-and-swapping against the expected old
    value. Returns whether the swap landed (False means the CAS lost a race)."""
    args = ["update-ref", ref, new] + ([old] if old else [])
    code, _, _ = await _run(repo, *args)
    return code == 0


async def publish_ref(repo: str, ref: str, sha: str) -> None:
    """Create or force-update a ref so it points exactly at `sha`.

    A locked ref (``<ref>.lock``) or any other update-ref failure raises
    instead of being swallowed, and the resulting ref is read back to prove
    the SHA advertised to CI is the SHA the ref actually resolves to.
    """
    code, _, err = await _run(repo, "update-ref", ref, sha)
    if code != 0:
        raise GitError(("update-ref", ref, sha), code, err)
    code, out, verr = await _run(repo, "rev-parse", "--verify", ref)
    actual = out.strip()
    if code != 0 or actual != sha:
        raise GitError(
            ("rev-parse", "--verify", ref),
            code or 1,
            verr.strip() or f"ref points at {actual}, expected {sha}",
        )


async def delete_ref(repo: str, ref: str) -> None:
    """Delete a ref, raising on failure (e.g. a lingering ``<ref>.lock``)."""
    code, _, err = await _run(repo, "update-ref", "-d", ref)
    if code != 0:
        raise GitError(("update-ref", "-d", ref), code, err)


async def list_refs(repo: str, prefix: str) -> list[str]:
    out = await git(repo, "for-each-ref", "--format=%(refname)", prefix)
    return [line for line in out.splitlines() if line]
