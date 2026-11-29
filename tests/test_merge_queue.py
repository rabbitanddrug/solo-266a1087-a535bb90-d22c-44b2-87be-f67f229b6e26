"""End-to-end tests of the merge-queue semantics."""
import json
from pathlib import Path

from conftest import commit_on_branch, enqueue, report, run_git


def test_submit_builds_candidate_and_lists_job(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)

    assert item["status"] == "queued"
    assert item["candidate"] != sha
    assert item["base"] == run_git(repo, "rev-parse", "main")
    # the candidate accumulates the submitted change on top of main
    assert run_git(repo, "show", f"{item['candidate']}:a.txt") == "A"

    jobs = client.get("/ci/jobs").json()["jobs"]
    assert [j["id"] for j in jobs] == [item["id"]]
    assert jobs[0]["candidate"] == item["candidate"]


def test_candidates_accumulate_in_enqueue_order(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)

    # B's candidate builds on A's candidate, not on main
    assert item_b["base"] == item_a["candidate"]
    assert run_git(repo, "show", f"{item_b['candidate']}:a.txt") == "A"
    assert run_git(repo, "show", f"{item_b['candidate']}:b.txt") == "B"


def test_head_pass_promotes_main(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)

    result = report(client, item, True)
    assert result["promoted"] == [item["id"]]
    assert run_git(repo, "rev-parse", "main") == item["candidate"]
    assert run_git(repo, "show", "main:a.txt") == "A"
    assert client.get("/queue").json()["items"] == []


def test_later_item_tested_first_then_chain_promotes(client, repo):
    """Later items may be tested before earlier ones finish; when the head
    lands, successors whose baseline is unchanged reuse their pass."""
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    main_before = run_git(repo, "rev-parse", "main")

    # B reports success first: nothing may merge yet.
    result = report(client, item_b, True)
    assert result["promoted"] == []
    assert run_git(repo, "rev-parse", "main") == main_before

    # A passes: A merges, and B's baseline (A's candidate) is now exactly
    # main, so B's earlier pass is reused and B merges in the same chain.
    result = report(client, item_a, True)
    assert result["promoted"] == [item_a["id"], item_b["id"]]
    assert run_git(repo, "rev-parse", "main") == item_b["candidate"]
    assert run_git(repo, "show", "main:a.txt") == "A"
    assert run_git(repo, "show", "main:b.txt") == "B"


def test_head_failure_keeps_main_and_rebuilds_successors(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    main_before = run_git(repo, "rev-parse", "main")

    # B already passed on the old candidate...
    report(client, item_b, True)

    # ...but the head fails: main stays, A is dropped, B is rebuilt.
    result = client.post(
        "/ci/report",
        json={
            "item_id": item_a["id"],
            "candidate": item_a["candidate"],
            "success": False,
            "detail": "tests failed",
        },
    ).json()
    assert result["action"] == "removed"
    assert result["removed"] == item_a["id"]
    assert run_git(repo, "rev-parse", "main") == main_before

    items = client.get("/queue").json()["items"]
    assert len(items) == 1
    rebuilt_b = items[0]
    assert rebuilt_b["id"] == item_b["id"]
    assert rebuilt_b["candidate"] != item_b["candidate"]
    assert rebuilt_b["base"] == main_before
    # the old pass record must not release the rebuilt candidate
    assert rebuilt_b["status"] == "queued"

    # a late report for the old candidate is ignored
    stale = report(client, item_b, True)
    assert stale["applied"] is False
    assert run_git(repo, "rev-parse", "main") == main_before

    # only a fresh result on the rebuilt candidate promotes it
    result = report(client, rebuilt_b, True)
    assert result["promoted"] == [item_b["id"]]
    assert run_git(repo, "rev-parse", "main") == rebuilt_b["candidate"]
    assert run_git(repo, "show", "main:b.txt") == "B"
    assert "a.txt" not in run_git(repo, "ls-tree", "--name-only", "main")


def test_middle_failure_rebuilds_only_successors(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    sha_c = commit_on_branch(repo, "feat-c", {"c.txt": "C\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    item_c = enqueue(client, sha_c)

    result = client.post(
        "/ci/report",
        json={"item_id": item_b["id"], "candidate": item_b["candidate"], "success": False},
    ).json()
    assert result["removed"] == item_b["id"]

    items = client.get("/queue").json()["items"]
    assert [i["id"] for i in items] == [item_a["id"], item_c["id"]]
    # A untouched, C rebuilt directly onto A's candidate
    assert items[0]["candidate"] == item_a["candidate"]
    assert items[1]["candidate"] != item_c["candidate"]
    assert items[1]["base"] == item_a["candidate"]
    assert "b.txt" not in run_git(repo, "ls-tree", "--name-only", items[1]["candidate"])


def test_conflicting_submission_rejected(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"shared.txt": "from A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"shared.txt": "from B\n"})
    enqueue(client, sha_a)

    response = client.post("/queue", json={"sha": sha_b})
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "merge_conflict"
    assert response.json()["detail"]["conflicts"] == ["shared.txt"]
    # queue and main are untouched
    assert len(client.get("/queue").json()["items"]) == 1


def test_rebuild_after_external_main_move_drops_conflicting_item(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"shared.txt": "from A\n"})
    item_a = enqueue(client, sha_a)

    # someone pushes a conflicting commit straight to main
    run_git(repo, "checkout", "-q", "-b", "hotfix", "main")
    (repo / "shared.txt").write_text("hotfix\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "hotfix")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--ff-only", "hotfix")

    result = client.post("/admin/rebuild").json()
    assert [c["id"] for c in result["conflicted"]] == [item_a["id"]]
    assert client.get("/queue").json()["items"] == []
    history = client.get("/queue").json()["history"]
    assert history[0]["status"] == "conflict"
    assert run_git(repo, "show", "main:shared.txt") == "hotfix"


def test_duplicate_and_already_merged_rejected(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    enqueue(client, sha_a)
    assert client.post("/queue", json={"sha": sha_a}).status_code == 409
    head = run_git(repo, "rev-parse", "main")
    assert client.post("/queue", json={"sha": head}).status_code == 409


def test_unknown_commit_rejected(client):
    assert client.post("/queue", json={"sha": "deadbeef" * 5}).status_code == 404


def test_report_for_unknown_item_ignored(client):
    result = client.post(
        "/ci/report", json={"item_id": 999, "candidate": "0" * 40, "success": True}
    ).json()
    assert result["applied"] is False


def test_cancel_middle_item_rebuilds_successors(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    sha_c = commit_on_branch(repo, "feat-c", {"c.txt": "C\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    item_c = enqueue(client, sha_c)

    result = client.delete(f"/queue/{item_b['id']}").json()
    assert result["removed"] == item_b["id"]

    items = client.get("/queue").json()["items"]
    assert [i["id"] for i in items] == [item_a["id"], item_c["id"]]
    assert items[1]["candidate"] != item_c["candidate"]
    assert items[1]["base"] == item_a["candidate"]
    assert client.delete(f"/queue/{item_b['id']}").status_code == 404


def test_candidate_refs_published_for_ci(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha_a)
    assert run_git(repo, "rev-parse", f"refs/merge-queue/{item['id']}") == item["candidate"]
    report(client, item, True)
    # ref is cleaned up once the item leaves the queue
    assert run_git(repo, "for-each-ref", "refs/merge-queue/") == ""


def test_state_survives_restart(repo):
    from fastapi.testclient import TestClient

    from app.main import create_app

    state = str(repo / ".git" / "mq-state.json")
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})

    with TestClient(create_app(repo=str(repo), state_path=state, wait_seconds=0)) as c1:
        item = enqueue(c1, sha_a)

    with TestClient(create_app(repo=str(repo), state_path=state, wait_seconds=0)) as c2:
        items = c2.get("/queue").json()["items"]
        assert len(items) == 1
        assert items[0]["sha"] == sha_a
        assert items[0]["status"] == "queued"  # pass records never survive a rebuild
        assert items[0]["candidate"] == item["candidate"]  # deterministic rebuild


def test_reload_with_missing_commit_drops_item(repo):
    from fastapi.testclient import TestClient

    from app.main import create_app

    state = str(repo / ".git" / "mq-state.json")
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    with TestClient(create_app(repo=str(repo), state_path=state, wait_seconds=0)) as c1:
        enqueue(c1, sha_a)

    # simulate the repository having been reset while the service was down
    data = json.loads(Path(state).read_text())
    data["items"][0]["sha"] = "1" * 40
    Path(state).write_text(json.dumps(data))

    with TestClient(create_app(repo=str(repo), state_path=state, wait_seconds=0)) as c2:
        view = c2.get("/queue").json()
        assert view["items"] == []
        assert view["history"][0]["status"] == "conflict"
