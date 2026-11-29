"""Merge-queue state machine.

One active item per submitted commit. Every active item owns a *candidate*: a
merge commit that accumulates, starting from the current main branch and in
enqueue order, the changes of every queued item up to and including itself.
CI may test candidates in any order and reports results keyed by
(item id, candidate sha). Only when the head item has passed *and* its direct
baseline is still the current main does main advance to the head candidate;
successors whose baseline is unchanged keep their earlier pass. A head
failure or a merge conflict removes the item, keeps main untouched, and
rebuilds every successor candidate — old pass records and late reports never
release a rebuilt candidate.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
import time
from collections import deque
from dataclasses import dataclass, field

from . import gitops

# Active statuses.
QUEUED = "queued"  # candidate built, waiting for a CI result
PASSED = "passed"  # CI reported success for the current candidate
# Terminal statuses.
MERGED = "merged"
FAILED = "failed"
CONFLICT = "conflict"
CANCELLED = "cancelled"


class QueueError(Exception):
    """Expected, client-visible failure."""

    status_code = 400


class UnknownCommit(QueueError):
    status_code = 404


class DuplicateSubmission(QueueError):
    status_code = 409


class AlreadyContained(QueueError):
    status_code = 409


class MergeConflict(QueueError):
    status_code = 409

    def __init__(self, sha: str, base: str, files: list[str]):
        self.files = files
        super().__init__(
            f"merging {sha[:12]} onto {base[:12]} conflicts in: {', '.join(files)}"
        )


class OperationFailed(QueueError):
    """A mutation could not be completed atomically. Every visible effect
    (refs, queue order, history, state file) has been rolled back to the
    pre-operation snapshot, so the client may retry once the fault clears."""

    status_code = 500


@dataclass
class Item:
    id: int
    sha: str
    candidate: str | None
    base: str | None
    status: str = QUEUED
    generation: int = 1  # bumped on every rebuild; stale reports die with the old generation
    submitted_at: float = field(default_factory=time.time)
    detail: str | None = None

    @property
    def ref(self) -> str:
        return f"refs/merge-queue/{self.id}"


class MergeQueue:
    def __init__(
        self,
        repo: str,
        main_branch: str = "main",
        state_path: str | None = None,
        history_limit: int = 200,
    ):
        self.repo = repo
        self.main_branch = main_branch
        self.main_ref = f"refs/heads/{main_branch}"
        self.state_path = state_path  # "AUTO" resolves into the git dir at start()
        self.items: list[Item] = []
        self.history: deque[Item] = deque(maxlen=history_limit)
        self.lock = asyncio.Lock()
        self._next_id = 1

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #

    async def start(self, wait_seconds: float = 30.0) -> None:
        """Wait for the repository/branch to appear, then restore state."""
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                await self.main_sha()
                break
            except gitops.GitError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"{self.repo} has no branch {self.main_branch!r} "
                        f"(waited {wait_seconds:.0f}s)"
                    )
                await asyncio.sleep(0.5)
        if self.state_path == "AUTO":
            git_dir = await gitops.git(self.repo, "rev-parse", "--absolute-git-dir")
            self.state_path = os.path.join(git_dir, "merge-queue-state.json")
        await self._cleanup_refs()
        await self._load()

    async def main_sha(self) -> str:
        return await gitops.git(self.repo, "rev-parse", "--verify", self.main_ref)

    async def _cleanup_refs(self) -> None:
        for ref in await gitops.list_refs(self.repo, "refs/merge-queue/"):
            await gitops.delete_ref(self.repo, ref)

    async def _load(self) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        with open(self.state_path, encoding="utf-8") as fh:
            data = json.load(fh)
        self._next_id = data.get("next_id", 1)
        self.items = [
            Item(
                id=d["id"],
                sha=d["sha"],
                candidate=None,
                base=None,
                generation=d.get("generation", 1),
                submitted_at=d.get("submitted_at", time.time()),
            )
            for d in data.get("items", [])
        ]
        # Candidates are always rebuilt against the *current* main and every
        # item goes back to "queued": pass records never survive a rebuild.
        await self._rebuild_from(0)
        await self._persist()

    async def _persist(self) -> None:
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "next_id": self._next_id,
                    "items": [
                        {
                            "id": i.id,
                            "sha": i.sha,
                            "generation": i.generation,
                            "submitted_at": i.submitted_at,
                        }
                        for i in self.items
                    ],
                },
                fh,
            )
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)

    # ------------------------------------------------------------------ #
    # atomic transactions
    # ------------------------------------------------------------------ #
    #
    # Every mutation runs inside _transaction(). A snapshot taken up front
    # covers the in-memory queue/history and every ref the service owns
    # (the merge-queue refs plus the main branch). Any fault afterwards —
    # a locked git ref, a ref whose SHA does not match the published
    # candidate, or a state-file write failure — restores that exact
    # snapshot, so a failed API call never leaves partial effects behind.

    async def _snapshot_refs(self) -> dict[str, str]:
        refs = {
            ref: await gitops.git(self.repo, "rev-parse", "--verify", ref)
            for ref in await gitops.list_refs(self.repo, "refs/merge-queue/")
        }
        refs[self.main_ref] = await self.main_sha()
        return refs

    async def _restore_refs(self, snapshot: dict[str, str]) -> None:
        """Put refs back exactly as the snapshot records them. Values that
        already match (including a ref that stayed locked all along) are
        skipped, so the rollback cannot be blocked by the same lock that
        aborted the operation."""
        current = {
            ref: await gitops.git(self.repo, "rev-parse", "--verify", ref)
            for ref in await gitops.list_refs(self.repo, "refs/merge-queue/")
        }
        try:
            current[self.main_ref] = await self.main_sha()
        except gitops.GitError:
            pass
        for ref, want in snapshot.items():
            if current.get(ref) == want:
                continue
            await gitops.publish_ref(self.repo, ref, want)
        for ref in current:
            if ref not in snapshot:
                await gitops.delete_ref(self.repo, ref)

    @contextlib.asynccontextmanager
    async def _transaction(self):
        items_backup = copy.deepcopy(self.items)
        history_backup = copy.deepcopy(list(self.history))
        next_id_backup = self._next_id
        refs_backup = await self._snapshot_refs()
        try:
            yield
        except QueueError:
            # Expected client-side rejections (4xx) happen before any
            # mutation; nothing to roll back. Re-raise as-is.
            raise
        except Exception as exc:
            self.items = items_backup
            self.history = deque(history_backup, maxlen=self.history.maxlen)
            self._next_id = next_id_backup
            try:
                await self._restore_refs(refs_backup)
            except Exception as restore_exc:  # rollback must not mask the cause
                raise OperationFailed(
                    f"operation failed and rollback could not fully restore refs: "
                    f"{exc}; rollback error: {restore_exc}"
                ) from exc
            raise OperationFailed(
                f"operation rolled back after failure: {exc}"
            ) from exc
        # Happy path: prove every candidate ref resolves to exactly the SHA
        # the API hands out to CI before the commit is allowed to stand.
        try:
            for item in self.items:
                if item.candidate is None:
                    continue
                actual = await gitops.git(
                    self.repo, "rev-parse", "--verify", item.ref
                )
                if actual != item.candidate:
                    raise OperationFailed(
                        f"candidate ref {item.ref} resolves to {actual}, "
                        f"expected {item.candidate}; operation rolled back"
                    )
        except Exception as exc:
            self.items = items_backup
            self.history = deque(history_backup, maxlen=self.history.maxlen)
            self._next_id = next_id_backup
            try:
                await self._restore_refs(refs_backup)
            except Exception as restore_exc:  # rollback must not mask the cause
                raise OperationFailed(
                    f"operation failed and rollback could not fully restore refs: "
                    f"{exc}; rollback error: {restore_exc}"
                ) from exc
            if isinstance(exc, OperationFailed):
                raise
            raise OperationFailed(
                f"operation rolled back after failure: {exc}"
            ) from exc

    # ------------------------------------------------------------------ #
    # candidate construction
    # ------------------------------------------------------------------ #

    async def _try_build(self, item: Item, base: str) -> list[str]:
        """Build item's candidate on top of `base`. Returns conflicting paths
        ([] on success)."""
        result = await gitops.merge_tree(self.repo, base, item.sha)
        if result.conflicts:
            return result.conflicts
        item.candidate = await gitops.commit_tree(
            self.repo,
            result.tree,
            [base, item.sha],
            f"merge-queue #{item.id}: {item.sha[:12]}",
            item.submitted_at,
        )
        item.base = base
        await gitops.publish_ref(self.repo, item.ref, item.candidate)
        return []

    async def _rebuild_from(self, start: int) -> tuple[list[Item], list[Item]]:
        """Rebuild candidates for items[start:]. Items that no longer merge
        are moved to history as conflicts. Returns (rebuilt, conflicted)."""
        base = self.items[start - 1].candidate if start > 0 else await self.main_sha()
        kept = self.items[:start]
        rebuilt: list[Item] = []
        conflicted: list[Item] = []
        for item in self.items[start:]:
            item.generation += 1
            conflicts = await self._try_build(item, base)
            if conflicts:
                item.status = CONFLICT
                item.detail = "merge conflict in: " + ", ".join(conflicts)
                item.candidate = item.base = None
                self.history.append(item)
                await gitops.delete_ref(self.repo, item.ref)
                conflicted.append(item)
                continue
            # A rebuilt candidate must earn its own pass; previous results
            # (and late reports for the old candidate) never release it.
            item.status = QUEUED
            item.detail = None
            kept.append(item)
            rebuilt.append(item)
            base = item.candidate
        self.items[:] = kept
        return rebuilt, conflicted

    async def _remove(self, item: Item, status: str, detail: str | None = None) -> None:
        self.items.remove(item)
        item.status = status
        item.detail = detail
        item.candidate = item.base = None
        self.history.append(item)
        await gitops.delete_ref(self.repo, item.ref)

    async def _promote(self) -> list[Item]:
        """Advance main past every passed head whose baseline is still main.

        After the head merges, the next item's direct baseline *is* the new
        main, so an earlier pass on its unchanged candidate carries over and
        the loop can promote a whole chain in one go.
        """
        promoted: list[Item] = []
        while self.items and self.items[0].status == PASSED:
            head = self.items[0]
            main = await self.main_sha()
            if head.base != main:
                break  # main moved underneath us; wait for a rebuild
            if not await gitops.update_ref(self.repo, self.main_ref, head.candidate, main):
                # The compare-and-swap lost a race or the ref is locked.
                # Failing loudly lets the transaction roll everything back;
                # the operator can retry instead of getting a silent no-op.
                raise gitops.GitError(
                    ("update-ref", self.main_ref, head.candidate, main),
                    1,
                    "main branch ref could not be advanced (locked or moved)",
                )
            self.items.pop(0)
            head.status = MERGED
            self.history.append(head)
            await gitops.delete_ref(self.repo, head.ref)
            promoted.append(head)
        return promoted

    # ------------------------------------------------------------------ #
    # operations
    # ------------------------------------------------------------------ #

    async def submit(self, rev: str) -> Item:
        async with self.lock:
            async with self._transaction():
                sha = await gitops.resolve_commit(self.repo, rev)
                if sha is None:
                    raise UnknownCommit(f"unknown commit: {rev}")
                if any(i.sha == sha for i in self.items):
                    raise DuplicateSubmission(f"commit {sha[:12]} is already queued")
                base = self.items[-1].candidate if self.items else await self.main_sha()
                if await gitops.is_ancestor(self.repo, sha, base):
                    raise AlreadyContained(
                        f"commit {sha[:12]} is already contained in main or the queue"
                    )
                item = Item(id=self._next_id, sha=sha, candidate=None, base=None)
                conflicts = await self._try_build(item, base)
                if conflicts:
                    raise MergeConflict(sha, base, conflicts)
                self._next_id += 1
                self.items.append(item)
                await self._persist()
            return item

    async def report(
        self, item_id: int, candidate: str, success: bool, detail: str | None = None
    ) -> dict:
        async with self.lock:
            async with self._transaction():
                item = next((i for i in self.items if i.id == item_id), None)
                if item is None:
                    past = next((h for h in self.history if h.id == item_id), None)
                    reason = f"item {item_id} is not active"
                    if past is not None:
                        reason += f" (already {past.status})"
                    return {"applied": False, "item_id": item_id, "reason": reason}
                if item.candidate != candidate:
                    # Late/duplicate report for a superseded candidate: ignore.
                    return {
                        "applied": False,
                        "item_id": item_id,
                        "reason": "stale candidate",
                        "current_candidate": item.candidate,
                    }
                if success:
                    item.status = PASSED
                    promoted = await self._promote()
                    await self._persist()
                    return {
                        "applied": True,
                        "item_id": item_id,
                        "action": "passed",
                        "promoted": [i.id for i in promoted],
                        "main": await self.main_sha(),
                    }
                idx = self.items.index(item)
                await self._remove(item, FAILED, detail or "CI reported failure")
                rebuilt, conflicted = await self._rebuild_from(idx)
                await self._persist()
                return {
                    "applied": True,
                    "item_id": item_id,
                    "action": "removed",
                    "removed": item.id,
                    "rebuilt": [self._brief(i) for i in rebuilt],
                    "conflicted": [self._brief(i) for i in conflicted],
                    "main": await self.main_sha(),
                }

    async def cancel(self, item_id: int) -> dict | None:
        async with self.lock:
            async with self._transaction():
                item = next((i for i in self.items if i.id == item_id), None)
                if item is None:
                    return None
                idx = self.items.index(item)
                await self._remove(item, CANCELLED, "cancelled by user")
                rebuilt, conflicted = await self._rebuild_from(idx)
                await self._persist()
                return {
                    "removed": item.id,
                    "rebuilt": [self._brief(i) for i in rebuilt],
                    "conflicted": [self._brief(i) for i in conflicted],
                }

    async def rebuild_all(self) -> dict:
        """Rebase the whole queue onto the current main (e.g. after main was
        moved by an external push)."""
        async with self.lock:
            async with self._transaction():
                rebuilt, conflicted = await self._rebuild_from(0)
                await self._persist()
                return {
                    "rebuilt": [self._brief(i) for i in rebuilt],
                    "conflicted": [self._brief(i) for i in conflicted],
                    "main": await self.main_sha(),
                }

    # ------------------------------------------------------------------ #
    # views
    # ------------------------------------------------------------------ #

    @staticmethod
    def _brief(item: Item) -> dict:
        return {
            "id": item.id,
            "sha": item.sha,
            "candidate": item.candidate,
            "status": item.status,
            "generation": item.generation,
        }

    def _view(self, item: Item, position: int) -> dict:
        return {
            **self._brief(item),
            "base": item.base,
            "position": position,
            "detail": item.detail,
            "submitted_at": item.submitted_at,
        }

    async def queue_view(self) -> dict:
        async with self.lock:
            return {
                "main": await self.main_sha(),
                "main_branch": self.main_branch,
                "items": [self._view(i, n + 1) for n, i in enumerate(self.items)],
                "history": [
                    {
                        "id": h.id,
                        "sha": h.sha,
                        "status": h.status,
                        "detail": h.detail,
                    }
                    for h in reversed(self.history)
                ],
            }

    async def jobs_view(self) -> dict:
        """Everything a CI worker needs: the pending items and the candidate
        SHA to test for each (testable in any order)."""
        async with self.lock:
            return {
                "main": await self.main_sha(),
                "jobs": [
                    self._view(i, n + 1)
                    for n, i in enumerate(self.items)
                    if i.status == QUEUED
                ],
            }
