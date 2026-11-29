import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def run_git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        env={**os.environ, **GIT_ENV},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"git {' '.join(args)}: {result.stderr}"
    return result.stdout.strip()


def commit_on_branch(repo, branch, changes: dict[str, str], base="main"):
    """Create a branch with one commit touching the given files; return its SHA."""
    run_git(repo, "checkout", "-q", "-b", branch, base)
    for name, content in changes.items():
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", f"{branch}: {', '.join(changes)}")
    sha = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "checkout", "-q", "main")
    return sha


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("base\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "initial")
    return repo


@pytest.fixture
def client(repo):
    app = create_app(repo=str(repo), main_branch="main", state_path="", wait_seconds=0)
    with TestClient(app) as test_client:
        yield test_client


def enqueue(client, sha):
    response = client.post("/queue", json={"sha": sha})
    assert response.status_code == 201, response.text
    return response.json()


def report(client, item, success):
    return client.post(
        "/ci/report",
        json={"item_id": item["id"], "candidate": item["candidate"], "success": success},
    ).json()
