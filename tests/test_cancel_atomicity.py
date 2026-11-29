"""Failure-atomicity tests for DELETE /queue/{item_id}.

Two fault classes are exercised:

1. a git ref is locked (``<ref>.lock`` left behind), so update-ref cannot
   delete the cancelled item's ref or publish a rebuilt successor ref;
2. the queue state file cannot be written.

In both cases the API must report an error while candidate refs, queue
order, CI results and dequeue history stay byte-for-byte identical to the
pre-request state. After the fault clears, a restart restores the last
successfully persisted queue and the operator can retry the cancellation.
"""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from conftest import commit_on_branch, enqueue, report, run_git  # noqa: E402


@pytest.fixture
def state_path(repo):
    return str(repo / ".git" / "mq-state.json")


@pytest.fixture
def persisted_client(repo, state_path):
    app = create_app(
        repo=str(repo), main_branch="main", state_path=state_path, wait_seconds=0
    )
    with TestClient(app) as test_client:
        yield test_client


def _lock_ref(repo, item_id: int) -> Path:
    """Simulate a crashed git process holding the item's candidate ref."""
    lock = Path(repo) / ".git" / "refs" / "merge-queue" / f"{item_id}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    return lock


def _snapshot(client):
    """Everything the task says must survive a failed cancellation."""
    view = client.get("/queue").json()
    repo = client.app.state.mq.repo
    refs = {}
    listing = run_git(repo, "for-each-ref", "--format=%(refname) %(objectname)",
                      "refs/merge-queue/")
    for line in listing.splitlines():
        if line:
            ref, sha = line.split(" ")
            refs[ref] = sha
    return {
        "item_ids": [i["id"] for i in view["items"]],
        "items": {
            i["id"]: {k: i[k] for k in ("candidate", "base", "status", "generation")}
            for i in view["items"]
        },
        "history": view["history"],
        "main": view["main"],
        "refs": refs,
        "jobs": {
            j["id"]: j["candidate"] for j in client.get("/ci/jobs").json()["jobs"]
        },
    }


def _assert_unchanged(before, after):
    assert after == before


def test_locked_cancelled_ref_errors_and_changes_nothing(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    sha_c = commit_on_branch(repo, "feat-c", {"c.txt": "C\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    item_c = enqueue(client, sha_c)
    # a CI result already recorded must be preserved too
    report(client, item_c, True)
    before = _snapshot(client)

    _lock_ref(repo, item_b["id"])
    response = client.delete(f"/queue/{item_b['id']}")

    assert response.status_code == 500, response.text
    _assert_unchanged(before, _snapshot(client))
    # the candidate the CI polls must still resolve to the same SHA
    ref = f"refs/merge-queue/{item_b['id']}"
    assert run_git(repo, "rev-parse", ref) == item_b["candidate"]


def test_locked_successor_ref_rolls_back_whole_cancellation(client, repo):
    """The cancelled item's ref may be deletable, but rebuilding the next
    candidate hits a lock. Nothing may remain half-done."""
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    sha_c = commit_on_branch(repo, "feat-c", {"c.txt": "C\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    item_c = enqueue(client, sha_c)
    before = _snapshot(client)

    # B's own ref deletes fine; C's ref cannot be republished.
    _lock_ref(repo, item_c["id"])
    response = client.delete(f"/queue/{item_b['id']}")

    assert response.status_code == 500, response.text
    _assert_unchanged(before, _snapshot(client))
    # B's ref must have been restored by the rollback, pointing at its SHA
    assert (
        run_git(repo, "rev-parse", f"refs/merge-queue/{item_b['id']}")
        == item_b["candidate"]
    )
    assert (
        run_git(repo, "rev-parse", f"refs/merge-queue/{item_c['id']}")
        == item_c["candidate"]
    )


def test_retry_after_unlock_succeeds_and_rebuilds_successors(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    sha_c = commit_on_branch(repo, "feat-c", {"c.txt": "C\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    item_c = enqueue(client, sha_c)
    old_c_candidate = item_c["candidate"]

    lock = _lock_ref(repo, item_b["id"])
    failed = client.delete(f"/queue/{item_b['id']}")
    assert failed.status_code == 500

    # fault clears; the on-call operator retries the exact same request
    lock.unlink()
    ok = client.delete(f"/queue/{item_b['id']}")
    assert ok.status_code == 200, ok.text
    assert ok.json()["removed"] == item_b["id"]

    items = client.get("/queue").json()["items"]
    assert [i["id"] for i in items] == [item_a["id"], item_c["id"]]
    rebuilt_c = items[1]
    assert rebuilt_c["candidate"] != old_c_candidate
    assert rebuilt_c["base"] == item_a["candidate"]
    assert rebuilt_c["status"] == "queued"  # old CI result invalidated by rebuild
    # cancelled item's ref is gone, remaining refs match advertised SHAs
    assert run_git(
        repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/merge-queue/"
    ).splitlines() == [
        f"refs/merge-queue/{item_a['id']} {item_a['candidate']}",
        f"refs/merge-queue/{item_c['id']} {rebuilt_c['candidate']}",
    ]
    # every job the CI polls resolves to the published candidate SHA
    for job in client.get("/ci/jobs").json()["jobs"]:
        assert (
            run_git(repo, "rev-parse", f"refs/merge-queue/{job['id']}")
            == job["candidate"]
        )
    history = client.get("/queue").json()["history"]
    assert history[0]["id"] == item_b["id"]
    assert history[0]["status"] == "cancelled"


def test_state_write_failure_rolls_back_cancellation(persisted_client, repo, state_path):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_a = enqueue(persisted_client, sha_a)
    item_b = enqueue(persisted_client, sha_b)
    before = _snapshot(persisted_client)
    persisted_state = Path(state_path).read_text()

    def boom(*_args, **_kwargs):
        raise OSError("disk unavailable while writing queue state")

    persisted_client.app.state.mq._persist = boom
    response = persisted_client.delete(f"/queue/{item_b['id']}")

    assert response.status_code == 500, response.text
    _assert_unchanged(before, _snapshot(persisted_client))
    # the persisted file still describes the pre-failure queue
    saved = json.loads(Path(state_path).read_text())
    assert [d["id"] for d in saved["items"]] == [item_a["id"], item_b["id"]]
    assert Path(state_path).read_text() == persisted_state


def test_restart_after_fault_restores_last_successful_queue(repo, state_path):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    sha_c = commit_on_branch(repo, "feat-c", {"c.txt": "C\n"})

    with TestClient(
        create_app(repo=str(repo), state_path=state_path, wait_seconds=0)
    ) as c1:
        item_a = enqueue(c1, sha_a)
        item_b = enqueue(c1, sha_b)
        item_c = enqueue(c1, sha_c)
        lock = _lock_ref(repo, item_b["id"])
        failed = c1.delete(f"/queue/{item_b['id']}")
        assert failed.status_code == 500
        active_before = [i["id"] for i in c1.get("/queue").json()["items"]]
        assert active_before == [item_a["id"], item_b["id"], item_c["id"]]

    lock.unlink()  # fault clears while the service is down

    with TestClient(
        create_app(repo=str(repo), state_path=state_path, wait_seconds=0)
    ) as c2:
        view = c2.get("/queue").json()
        assert [i["id"] for i in view["items"]] == active_before
        by_id = {i["id"]: i for i in view["items"]}
        # deterministic rebuild: same candidates as before the failed cancel
        assert by_id[item_a["id"]]["candidate"] == item_a["candidate"]
        assert by_id[item_b["id"]]["candidate"] == item_b["candidate"]
        assert by_id[item_c["id"]]["candidate"] == item_c["candidate"]
        # every advertised candidate matches its ref
        for job in c2.get("/ci/jobs").json()["jobs"]:
            assert (
                run_git(repo, "rev-parse", f"refs/merge-queue/{job['id']}")
                == job["candidate"]
            )
        # operator retries the cancellation after recovery
        retry = c2.delete(f"/queue/{item_b['id']}")
        assert retry.status_code == 200
        assert [i["id"] for i in c2.get("/queue").json()["items"]] == [
            item_a["id"],
            item_c["id"],
        ]


def test_successful_cancel_deletes_ref_and_publishes_consistent_shas(client, repo):
    """Baseline happy path with end-to-end ref/SHA consistency for CI."""
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)

    response = client.delete(f"/queue/{item_b['id']}")
    assert response.status_code == 200
    assert response.json()["rebuilt"] == []  # tail item: no successors to rebuild

    assert client.get("/queue").json()["history"][0]["status"] == "cancelled"
    remaining = run_git(
        repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/merge-queue/"
    )
    assert remaining == f"refs/merge-queue/{item_a['id']} {item_a['candidate']}"
    jobs = client.get("/ci/jobs").json()["jobs"]
    assert jobs[0]["candidate"] == run_git(
        repo, "rev-parse", f"refs/merge-queue/{jobs[0]['id']}"
    )
    assert client.delete(f"/queue/{item_b['id']}").status_code == 404
