"""Executor slots: parallelism, thread safety, registry and graceful stop."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agentbus.config import WorkerSettings
from agentbus.worker import Client, Pool, repo_lock, run_dynamic, run_slots

from .conftest import TOKEN

FAKE_OPENCODE = """#!{python}
import json
import os
import sys
import time
from pathlib import Path

journal = Path(os.environ["FAKE_JOURNAL"])
cwd = Path.cwd()
with journal.open("a", encoding="utf-8") as sink:
    sink.write(f"start {{time.time()}} {{cwd}}\\n")
    sink.flush()

time.sleep(float(os.environ.get("FAKE_SLEEP", "0.5")))
(cwd / "FAKE_OUTPUT").write_text("ok", encoding="utf-8")

print(json.dumps({{"type": "text", "part": {{"time": {{"end": time.time()}}, "text": "done"}}}}))
print(json.dumps({{"type": "step_finish", "part": {{"cost": 0.0, "tokens": {{"input": 1, "output": 2}}}}}}))
print("stdout:", " ".join(sys.argv[1:]))

with journal.open("a", encoding="utf-8") as sink:
    sink.write(f"end {{time.time()}}\\n")
    sink.flush()
"""


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    (path / "README.md").write_text("repo\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-qm",
            "init",
        ],
        check=True,
    )
    return path


@pytest.fixture()
def fake_opencode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("FAKE_JOURNAL", str(tmp_path / "journal.txt"))
    monkeypatch.setenv("FAKE_SLEEP", "0.5")
    script = tmp_path / "fake-opencode"
    script.write_text(FAKE_OPENCODE.format(python=sys.executable), encoding="utf-8")
    script.chmod(0o755)
    return script


def worker_settings(
    tmp_path: Path,
    repo: Path,
    *,
    slots: int = 1,
    timeout: int = 60,
    grace: int = 10,
) -> WorkerSettings:
    return WorkerSettings(
        url="http://testserver",
        token=TOKEN,
        agent="local-opencode",
        model="fake/model",
        repos=(str(tmp_path),),
        state_dir=str(tmp_path / "state"),
        task_timeout_seconds=timeout,
        lease_ttl_seconds=60,
        opencode_bin=str(tmp_path / "fake-opencode"),
        extra_instructions="",
        slots=slots,
        stop_grace_seconds=grace,
        commit_author="agentbus executor <agentbus@localhost>",
    )


def send(client: TestClient, **overrides) -> dict:
    payload = {
        "sender": "cage-claude",
        "recipient": "local-opencode",
        "kind": "task",
        "body": "do the work",
    }
    payload.update(overrides)
    response = client.post("/v1/messages", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def wait_state(client: TestClient, message_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    row: dict = {}
    while time.monotonic() < deadline:
        row = client.get(f"/v1/messages/{message_id}").json()
        if row.get("state") in ("done", "failed"):
            return row
        time.sleep(0.02)
    raise AssertionError(f"{message_id} did not finish: {row.get('state')}")


def wait_for_result(client: TestClient, message: dict) -> None:
    assert wait_state(client, message["id"])["state"] == "done"
    messages = client.get(f"/v1/threads/{message['thread_id']}").json()["messages"]
    assert any(row["kind"] == "result" and row["parent_id"] == message["id"] for row in messages)


def join_all(threads: list[threading.Thread], timeout: float = 10.0) -> None:
    for thread in threads:
        thread.join(timeout=timeout)
        assert not thread.is_alive(), f"slot {thread.name} did not stop"


def join_pool(pool: Pool, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in pool.threads():
        thread.join(max(0.0, deadline - time.monotonic()))
        assert not thread.is_alive(), f"pool thread {thread.name} did not stop"


def fast_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the elastic dispatcher from long-polling for a minute after stop."""
    original_lease = Client.lease

    def lease(self, wait, owner=None):
        return original_lease(self, wait=0, owner=owner)

    monkeypatch.setattr(Client, "lease", lease)


def journal_times(tmp_path: Path) -> tuple[list[float], list[float]]:
    starts: list[float] = []
    ends: list[float] = []
    journal = tmp_path / "journal.txt"
    if not journal.exists():
        return starts, ends
    for line in journal.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts[0] == "start":
            starts.append(float(parts[1]))
        elif parts[0] == "end":
            ends.append(float(parts[1]))
    return starts, ends


def wait_for_starts(tmp_path: Path, count: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(journal_times(tmp_path)[0]) >= count:
            return
        time.sleep(0.02)
    raise AssertionError(f"journal has fewer than {count} starts")


def test_two_slots_run_two_threads_of_one_repo_in_parallel(
    tmp_path: Path, repo: Path, client: TestClient, fake_opencode: Path
) -> None:
    settings = worker_settings(tmp_path, repo, slots=2)
    stop = threading.Event()
    first = send(client, repo=str(repo), body="first")
    second = send(client, repo=str(repo), body="second")

    threads = run_slots(settings, stop, http=client)
    try:
        wait_for_result(client, first)
        wait_for_result(client, second)
    finally:
        stop.set()
        join_all(threads)

    starts, ends = journal_times(tmp_path)
    assert len(starts) == 2 and len(ends) == 2
    assert max(starts) < min(ends), "the two runs should overlap"

    for message in (first, second):
        worktree = tmp_path / "state" / "worktrees" / message["thread_id"]
        assert (worktree / "FAKE_OUTPUT").exists()


def test_two_slots_do_not_run_two_messages_of_one_thread(
    tmp_path: Path, repo: Path, client: TestClient, fake_opencode: Path
) -> None:
    settings = worker_settings(tmp_path, repo, slots=2)
    stop = threading.Event()
    task = send(client, repo=str(repo), body="work")
    note = send(client, kind="note", body="note", thread_id=task["thread_id"])

    threads = run_slots(settings, stop, http=client)
    try:
        wait_for_result(client, task)
        wait_for_result(client, note)
    finally:
        stop.set()
        join_all(threads)

    starts, ends = journal_times(tmp_path)
    assert len(starts) == 2 and len(ends) == 2
    assert ends[0] <= starts[1], "messages of one thread must not overlap"

    worktree = tmp_path / "state" / "worktrees" / task["thread_id"]
    assert (worktree / "FAKE_OUTPUT").exists()


def test_one_slot_keeps_the_default_sequential_behaviour(
    tmp_path: Path, repo: Path, client: TestClient, fake_opencode: Path
) -> None:
    settings = worker_settings(tmp_path, repo, slots=1)
    stop = threading.Event()
    first = send(client, repo=str(repo), body="first")
    second = send(client, repo=str(repo), body="second")

    threads = run_slots(settings, stop, http=client)
    try:
        wait_for_result(client, first)
        wait_for_result(client, second)
    finally:
        stop.set()
        join_all(threads)

    starts, ends = journal_times(tmp_path)
    assert len(starts) == 2 and len(ends) == 2
    assert ends[0] <= starts[1], "one slot must not run two tasks at once"


def test_unlimited_pool_runs_every_task_in_parallel(
    tmp_path: Path, repo: Path, client: TestClient, fake_opencode: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_SLEEP", "1")
    fast_lease(monkeypatch)
    settings = worker_settings(tmp_path, repo, slots=0)
    stop = threading.Event()
    tasks = [send(client, repo=str(repo), body=f"job {index}") for index in range(4)]

    pool = run_dynamic(settings, stop, http=client)
    try:
        wait_for_starts(tmp_path, 4)
        busy = {
            row["id"]
            for row in client.get("/v1/workers").json()["workers"]
            if row["state"] == "busy"
        }
        assert len(busy) == 4
        for task in tasks:
            wait_for_result(client, task)
    finally:
        stop.set()
        join_pool(pool)

    starts, ends = journal_times(tmp_path)
    assert len(starts) == 4 and len(ends) == 4
    assert max(starts) < min(ends), "all four tasks should overlap"

    workers = client.get("/v1/workers").json()["workers"]
    assert [row for row in workers if row["id"] != "local-opencode#pool"] == []


def test_unlimited_pool_stop_finishes_running_task_and_queues_late(
    tmp_path: Path, repo: Path, client: TestClient, fake_opencode: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_SLEEP", "1")
    fast_lease(monkeypatch)
    settings = worker_settings(tmp_path, repo, slots=0)
    stop = threading.Event()
    running = send(client, repo=str(repo), body="running")

    pool = run_dynamic(settings, stop, http=client)
    try:
        wait_for_starts(tmp_path, 1)
        stop.set()
        late = send(client, repo=str(repo), body="after stop")
    finally:
        stop.set()
        join_pool(pool)

    assert wait_state(client, running["id"])["state"] == "done"
    assert client.get(f"/v1/messages/{late['id']}").json()["state"] == "queued"


def test_registry_shows_busy_slot_and_stops_both(
    tmp_path: Path, repo: Path, client: TestClient, fake_opencode: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_SLEEP", "1")
    settings = worker_settings(tmp_path, repo, slots=2)
    stop = threading.Event()
    task = send(client, repo=str(repo), body="work")

    threads = run_slots(settings, stop, http=client)
    try:
        deadline = time.monotonic() + 10
        workers: dict[str, dict] = {}
        while time.monotonic() < deadline:
            workers = {row["id"]: row for row in client.get("/v1/workers").json()["workers"]}
            busy = [row for row in workers.values() if row["state"] == "busy"]
            if {"local-opencode#0", "local-opencode#1"} <= set(workers) and busy:
                break
            time.sleep(0.02)

        assert {"local-opencode#0", "local-opencode#1"} <= set(workers)
        busy = [row for row in workers.values() if row["state"] == "busy"]
        assert len(busy) == 1
        assert busy[0]["message_id"] == task["id"]
    finally:
        stop.set()
        join_all(threads)

    final = client.get("/v1/workers").json()["workers"]
    assert {row["id"] for row in final} == {"local-opencode#0", "local-opencode#1"}
    assert all(row["state"] == "stopped" for row in final)


def test_stop_finishes_the_running_task_and_keeps_new_ones_queued(
    tmp_path: Path, repo: Path, client: TestClient, fake_opencode: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_SLEEP", "0.8")
    settings = worker_settings(tmp_path, repo, slots=1)
    stop = threading.Event()
    running = send(client, repo=str(repo), body="running")

    threads = run_slots(settings, stop, http=client)
    try:
        wait_for_starts(tmp_path, 1)
        stop.set()
        late = send(client, repo=str(repo), body="after stop")
    finally:
        stop.set()
        join_all(threads)

    assert wait_state(client, running["id"])["state"] == "done"
    assert client.get(f"/v1/messages/{late['id']}").json()["state"] == "queued"


def test_lease_returned_while_stopping_goes_back_to_the_queue_at_once(
    tmp_path: Path,
    repo: Path,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = worker_settings(tmp_path, repo)
    stop = threading.Event()
    task = send(client, repo=str(repo), body="work")
    original_lease = Client.lease

    def lease_then_stop(self, wait, owner=None):
        message = original_lease(self, wait=0, owner=owner)
        stop.set()
        return message

    monkeypatch.setattr(Client, "lease", lease_then_stop)

    threads = run_slots(settings, stop, http=client)
    try:
        join_all(threads)
    finally:
        stop.set()
        join_all(threads)

    # the slot released the lease itself: no TTL (60 s here) had to expire
    row = client.get(f"/v1/messages/{task['id']}").json()
    assert row["state"] == "queued"
    assert row["lease_owner"] is None
    assert row["attempt"] == 0


def test_repo_lock_serialises_one_repo_and_allows_different_ones(tmp_path: Path) -> None:
    settings = worker_settings(tmp_path, tmp_path)
    one = tmp_path / "one"
    two = tmp_path / "two"

    active = 0
    peak = 0
    guard = threading.Lock()

    def work(repo: Path) -> None:
        nonlocal active, peak
        with repo_lock(settings, repo, "test"):
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.2)
            with guard:
                active -= 1

    threads = [threading.Thread(target=work, args=(one,)) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak == 1

    barrier = threading.Barrier(2)
    entered: list[Path] = []
    entered_guard = threading.Lock()

    def parallel(repo: Path) -> None:
        with repo_lock(settings, repo, "test"):
            barrier.wait(timeout=5)
            with entered_guard:
                entered.append(repo)

    threads = [
        threading.Thread(target=parallel, args=(one,)),
        threading.Thread(target=parallel, args=(two,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(entered) == {one, two}


def test_registry_failure_does_not_block_the_task(
    tmp_path: Path,
    repo: Path,
    client: TestClient,
    fake_opencode: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = worker_settings(tmp_path, repo)
    stop = threading.Event()
    task = send(client, repo=str(repo), body="work")

    def broken_put(url: str, **_kwargs) -> httpx.Response:
        request = httpx.Request("PUT", f"http://testserver{url}")
        return httpx.Response(500, request=request)

    monkeypatch.setattr(client, "put", broken_put)

    threads = run_slots(settings, stop, http=client)
    try:
        wait_for_result(client, task)
    finally:
        stop.set()
        join_all(threads)


SCRIPTED_OPENCODE = """#!__PYTHON__
import json
import os
import subprocess
import sys
import time
from pathlib import Path

journal = os.environ.get("FAKE_JOURNAL")
if journal:
    with open(journal, "a", encoding="utf-8") as sink:
        sink.write(f"start {time.time()} {Path.cwd()}\\n")
        sink.flush()

argv_file = os.environ.get("FAKE_ARGV_FILE")
if argv_file:
    with open(argv_file, "a", encoding="utf-8") as sink:
        sink.write(json.dumps(sys.argv[1:]) + "\\n")
        sink.flush()

for line in os.environ.get("FAKE_FIRST_LINES", "").splitlines():
    print(line, flush=True)

time.sleep(float(os.environ.get("FAKE_SLEEP", "0.1")))

cwd = Path.cwd()
for name, content in json.loads(os.environ.get("FAKE_FILES", "{}")).items():
    path = cwd / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

time.sleep(float(os.environ.get("FAKE_SLEEP_AFTER_FILES", "0")))

message = os.environ.get("FAKE_GIT_COMMIT")
if message:
    subprocess.run(
        ["git", "-c", "user.name=executor", "-c", "user.email=executor@test", "add", "-A"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=executor",
            "-c",
            "user.email=executor@test",
            "commit",
            "-qm",
            message,
        ],
        check=True,
    )

for line in os.environ.get("FAKE_EVENTS", "").splitlines():
    print(line, flush=True)

if journal:
    with open(journal, "a", encoding="utf-8") as sink:
        sink.write(f"end {time.time()}\\n")
        sink.flush()
"""


@pytest.fixture()
def scripted_opencode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / "fake-opencode"
    script.write_text(SCRIPTED_OPENCODE.replace("__PYTHON__", sys.executable), encoding="utf-8")
    script.chmod(0o755)

    def configure(**env: str) -> None:
        for key, value in env.items():
            monkeypatch.setenv(key, value)

    configure(FAKE_SLEEP="0.05")
    return configure


def git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def result_of(client: TestClient, message: dict) -> dict:
    messages = client.get(f"/v1/threads/{message['thread_id']}").json()["messages"]
    return next(
        row for row in messages if row["kind"] == "result" and row["parent_id"] == message["id"]
    )


def artifacts_of(settings: WorkerSettings, result: dict) -> Path:
    return Path(settings.state_dir) / "artifacts" / result["id"]


def run_one(settings: WorkerSettings, client: TestClient, **overrides) -> tuple[dict, dict, Path]:
    stop = threading.Event()
    message = send(client, **overrides)
    threads = run_slots(settings, stop, http=client)
    try:
        wait_for_result(client, message)
    finally:
        stop.set()
        join_all(threads)
    result = result_of(client, message)
    return message, result, artifacts_of(settings, result)


def test_task_makes_one_commit_and_accumulated_patch(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode(FAKE_FILES=json.dumps({"note.txt": "one\n"}))
    settings = worker_settings(tmp_path, repo)
    base = git(repo, "rev-parse", "HEAD")

    message, result, artifacts = run_one(settings, client, repo=str(repo), meta={"ticket": "T4b.1"})
    worktree = tmp_path / "state" / "worktrees" / message["thread_id"]

    assert git(worktree, "rev-list", "--count", f"{base}..HEAD") == "1"
    assert (
        git(worktree, "log", "-1", "--format=%an <%ae>") == "agentbus executor <agentbus@localhost>"
    )
    assert git(worktree, "log", "-1", "--format=%s") == "agentbus: T4b.1 attempt 1"

    meta = result["meta"]
    patch = (artifacts / "patch.diff").read_text(encoding="utf-8")
    assert "note.txt" in patch
    assert meta["files_changed"] == ["note.txt"]
    assert meta["patch_bytes"] > 0
    assert meta["head_commit"] == git(worktree, "rev-parse", "HEAD")


def test_fix_in_same_thread_keeps_worktree_and_accumulated_patch(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode(FAKE_FILES=json.dumps({"note.txt": "one\n"}))
    settings = worker_settings(tmp_path, repo)
    base = git(repo, "rev-parse", "HEAD")
    stop = threading.Event()
    threads = run_slots(settings, stop, http=client)
    try:
        first = send(client, repo=str(repo), body="first")
        wait_for_result(client, first)
        scripted_opencode(FAKE_FILES=json.dumps({"other.txt": "two\n"}))
        second = send(
            client,
            kind="fix",
            repo=str(repo),
            thread_id=first["thread_id"],
            body="follow-up",
        )
        wait_for_result(client, second)
    finally:
        stop.set()
        join_all(threads)

    worktree = tmp_path / "state" / "worktrees" / first["thread_id"]
    assert git(worktree, "rev-list", "--count", f"{base}..HEAD") == "2"
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == f"agentbus/{first['thread_id']}"
    assert (worktree / "note.txt").is_file()
    assert (worktree / "other.txt").is_file()

    first_result = result_of(client, first)
    second_result = result_of(client, second)
    first_artifacts = artifacts_of(settings, first_result)
    second_artifacts = artifacts_of(settings, second_result)

    full = (second_artifacts / "patch.diff").read_text(encoding="utf-8")
    attempt = (second_artifacts / "attempt.diff").read_text(encoding="utf-8")
    assert "note.txt" in full and "other.txt" in full
    assert "other.txt" in attempt and "note.txt" not in attempt
    assert second_result["meta"]["files_changed"] == ["note.txt", "other.txt"]
    assert second_result["meta"]["attempt_files_changed"] == ["other.txt"]

    first_patch = (first_artifacts / "patch.diff").read_text(encoding="utf-8")
    assert "note.txt" in first_patch and "other.txt" not in first_patch
    assert first_result["meta"]["attempt_files_changed"] == ["note.txt"]


def reply_verdict(client: TestClient, result: dict, body: str = "please continue") -> dict:
    response = client.post(
        f"/v1/messages/{result['id']}/reply",
        json={
            "sender": "cage-claude",
            "kind": "verdict",
            "body": body,
            "meta": {"decision": "rework"},
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_verdict_reuses_thread_worktree_branch_and_session(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    argv_file = tmp_path / "argv.jsonl"
    session_event = json.dumps(
        {
            "type": "text",
            "sessionID": "ses_first",
            "part": {"time": {"end": 1}, "text": "done"},
        }
    )
    scripted_opencode(
        FAKE_FILES=json.dumps({"note.txt": "one\n"}),
        FAKE_EVENTS=session_event,
        FAKE_ARGV_FILE=str(argv_file),
    )
    settings = worker_settings(tmp_path, repo)
    base = git(repo, "rev-parse", "HEAD")
    stop = threading.Event()
    threads = run_slots(settings, stop, http=client)
    try:
        task = send(client, repo=str(repo), body="first")
        wait_for_result(client, task)
        first_result = result_of(client, task)
        assert first_result["meta"]["session_id"] == "ses_first"

        scripted_opencode(FAKE_FILES=json.dumps({"fix.txt": "two\n"}))
        verdict = reply_verdict(client, first_result)
        wait_for_result(client, verdict)
    finally:
        stop.set()
        join_all(threads)

    second_result = result_of(client, verdict)
    worktree = tmp_path / "state" / "worktrees" / task["thread_id"]
    assert first_result["meta"]["worktree"] == str(worktree)
    assert second_result["meta"]["worktree"] == str(worktree)
    assert second_result["meta"]["branch"] == f"agentbus/{task['thread_id']}"
    assert second_result["meta"]["base_commit"] == first_result["meta"]["base_commit"]
    assert git(worktree, "rev-list", "--count", f"{base}..HEAD") == "2"
    assert (worktree / "note.txt").is_file()
    assert (worktree / "fix.txt").is_file()

    commands = [json.loads(line) for line in argv_file.read_text(encoding="utf-8").splitlines()]
    assert len(commands) == 2
    assert "--session" not in commands[0]
    assert commands[1][commands[1].index("--session") + 1] == "ses_first"

    attempt = (artifacts_of(settings, second_result) / "attempt.diff").read_text(encoding="utf-8")
    assert "fix.txt" in attempt and "note.txt" not in attempt


def test_timeout_commits_the_attempt_for_the_next_verdict(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode(
        FAKE_SLEEP="0",
        FAKE_SLEEP_AFTER_FILES="5",
        FAKE_FILES=json.dumps({"partial.txt": "one\n"}),
    )
    settings = worker_settings(tmp_path, repo, timeout=1)
    stop = threading.Event()
    threads = run_slots(settings, stop, http=client)
    try:
        task = send(client, repo=str(repo), body="slow")
        wait_for_result(client, task)
        first_result = result_of(client, task)
        assert first_result["meta"]["timeout"] is True

        scripted_opencode(
            FAKE_SLEEP_AFTER_FILES="0",
            FAKE_FILES=json.dumps({"after.txt": "two\n"}),
        )
        verdict = reply_verdict(client, first_result)
        wait_for_result(client, verdict)
    finally:
        stop.set()
        join_all(threads)

    second_result = result_of(client, verdict)
    worktree = tmp_path / "state" / "worktrees" / task["thread_id"]
    assert (worktree / "partial.txt").is_file()
    assert (worktree / "after.txt").is_file()
    assert "attempt 1 (timeout)" in git(worktree, "log", "--format=%s")

    attempt = (artifacts_of(settings, second_result) / "attempt.diff").read_text(encoding="utf-8")
    assert "after.txt" in attempt and "partial.txt" not in attempt


def test_isolate_opt_in_gets_its_own_worktree(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode(FAKE_FILES=json.dumps({"note.txt": "one\n"}))
    settings = worker_settings(tmp_path, repo)
    stop = threading.Event()
    threads = run_slots(settings, stop, http=client)
    try:
        first = send(client, repo=str(repo), body="first")
        wait_for_result(client, first)
        scripted_opencode(FAKE_FILES=json.dumps({"other.txt": "two\n"}))
        isolated = send(
            client,
            kind="fix",
            repo=str(repo),
            thread_id=first["thread_id"],
            meta={"isolate": True},
            body="separate",
        )
        wait_for_result(client, isolated)
    finally:
        stop.set()
        join_all(threads)

    worktree = tmp_path / "state" / "worktrees" / isolated["id"]
    assert (worktree / "other.txt").is_file()
    assert not (worktree / "note.txt").exists()
    result = result_of(client, isolated)
    assert result["meta"]["branch"] == f"agentbus/{isolated['id']}"
    assert result["meta"]["files_changed"] == ["other.txt"]


def test_no_worktree_task_runs_in_repo_without_worker_commit(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode(
        FAKE_FILES=json.dumps({"deploy.txt": "done\n"}),
        FAKE_JOURNAL=str(tmp_path / "journal.txt"),
    )
    settings = worker_settings(tmp_path, repo)
    base = git(repo, "rev-parse", "HEAD")

    _message, result, _ = run_one(
        settings, client, repo=str(repo), meta={"worktree": False, "ticket": "OPS-deploy"}
    )

    assert result["meta"]["worktree"] is None
    assert result["meta"]["cwd"] == str(repo)
    assert result["meta"]["branch"] is None
    assert result["meta"]["repo"] == str(repo)
    assert git(repo, "rev-parse", "HEAD") == base, "no-worktree tasks must not be committed"
    assert (repo / "deploy.txt").is_file()
    assert str(repo) in (tmp_path / "journal.txt").read_text(encoding="utf-8")


def test_no_worktree_task_can_use_an_explicit_cwd(
    tmp_path: Path, client: TestClient, scripted_opencode
) -> None:
    target = tmp_path / "research"
    target.mkdir()
    scripted_opencode(FAKE_FILES=json.dumps({"notes.md": "findings\n"}))
    settings = worker_settings(tmp_path, target)

    _message, result, _ = run_one(
        settings, client, meta={"worktree": False, "cwd": str(target), "ticket": "RESEARCH"}
    )

    assert result["meta"]["worktree"] is None
    assert result["meta"]["cwd"] == str(target)
    assert result["meta"]["repo"] is None
    assert (target / "notes.md").is_file()


def test_no_worktree_cwd_outside_allowlist_fails(
    tmp_path: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode()
    settings = worker_settings(tmp_path, tmp_path)

    message = send(client, meta={"worktree": False, "cwd": "/etc"})
    stop = threading.Event()
    threads = run_slots(settings, stop, http=client)
    try:
        row = wait_state(client, message["id"])
    finally:
        stop.set()
        join_all(threads)

    assert row["state"] == "failed"
    assert "outside AGENTBUS_REPOS" in (row.get("meta") or {}).get("state_note", "")


def test_executor_commits_are_kept_and_included_in_patch(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode(
        FAKE_FILES=json.dumps({"exec.txt": "executor\n"}),
        FAKE_GIT_COMMIT="executor: own commit",
    )
    settings = worker_settings(tmp_path, repo)
    base = git(repo, "rev-parse", "HEAD")

    message, result, artifacts = run_one(settings, client, repo=str(repo))
    worktree = tmp_path / "state" / "worktrees" / message["thread_id"]

    assert git(worktree, "rev-list", "--count", f"{base}..HEAD") == "1"
    assert git(worktree, "log", "-1", "--format=%an <%ae>") == "executor <executor@test>"
    assert git(worktree, "log", "-1", "--format=%s") == "executor: own commit"

    patch = (artifacts / "patch.diff").read_text(encoding="utf-8")
    assert "exec.txt" in patch
    assert result["meta"]["files_changed"] == ["exec.txt"]
    assert result["meta"]["patch_bytes"] > 0


def test_empty_attempt_makes_no_commit_and_zero_patch(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode()
    settings = worker_settings(tmp_path, repo)
    base = git(repo, "rev-parse", "HEAD")

    message, result, artifacts = run_one(settings, client, repo=str(repo))
    worktree = tmp_path / "state" / "worktrees" / message["thread_id"]

    assert git(worktree, "rev-list", "--count", f"{base}..HEAD") == "0"
    assert (artifacts / "patch.diff").read_text(encoding="utf-8") == ""
    assert (artifacts / "attempt.diff").read_text(encoding="utf-8") == ""
    assert result["meta"]["patch_bytes"] == 0
    assert result["meta"]["files_changed"] == []
    assert result["meta"]["attempt_files_changed"] == []


def test_usage_sums_all_steps_and_counts_tool_calls(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    events = [
        {"type": "tool_use", "part": {"tool": "bash"}},
        {
            "type": "step_finish",
            "part": {
                "cost": 0.1,
                "tokens": {
                    "input": 1,
                    "output": 2,
                    "reasoning": 3,
                    "cache": {"read": 4, "write": 5},
                },
            },
        },
        {"type": "tool_use", "part": {"tool": "read"}},
        {
            "type": "step_finish",
            "part": {
                "cost": 0.2,
                "tokens": {
                    "input": 10,
                    "output": 20,
                    "reasoning": 30,
                    "cache": {"read": 40, "write": 50},
                },
            },
        },
        {
            "type": "step_finish",
            "part": {
                "cost": 0.3,
                "tokens": {
                    "input": 100,
                    "output": 200,
                    "reasoning": 300,
                    "cache": {"read": 400, "write": 500},
                },
            },
        },
    ]
    scripted_opencode(FAKE_EVENTS="\n".join(json.dumps(event) for event in events))
    settings = worker_settings(tmp_path, repo)

    _, result, _ = run_one(settings, client, repo=str(repo))
    usage = result["meta"]["usage"]

    assert usage["steps"] == 3
    assert usage["tool_calls"] == 2
    assert usage["tokens"]["input"] == 111
    assert usage["tokens"]["output"] == 222
    assert usage["tokens"]["reasoning"] == 333
    assert usage["tokens"]["cache"] == {"read": 444, "write": 555}
    assert usage["cost"] == pytest.approx(0.6)
    assert result["meta"]["model"] == "fake/model"
    assert result["meta"]["harness"] == "opencode"


def test_run_log_shows_lines_while_opencode_is_running(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    line = json.dumps({"type": "text", "part": {"time": {"end": 1.0}, "text": "first"}})
    scripted_opencode(
        FAKE_FIRST_LINES=line,
        FAKE_SLEEP="2",
        FAKE_JOURNAL=str(tmp_path / "journal.txt"),
    )
    settings = worker_settings(tmp_path, repo)
    stop = threading.Event()
    message = send(client, repo=str(repo), body="slow")
    threads = run_slots(settings, stop, http=client)
    try:
        log_path = tmp_path / "state" / "artifacts" / message["id"] / "run.log"
        deadline = time.monotonic() + 10
        seen = False
        while time.monotonic() < deadline:
            if log_path.exists() and line in log_path.read_text(encoding="utf-8"):
                seen = True
                break
            time.sleep(0.02)
        assert seen, "run.log did not expose the first line while opencode was running"
        _, ends = journal_times(tmp_path)
        assert not ends, "the line was only visible after opencode finished"
        wait_for_result(client, message)
    finally:
        stop.set()
        join_all(threads)


def test_thread_without_base_file_falls_back_to_merge_base(
    tmp_path: Path, repo: Path, client: TestClient, scripted_opencode
) -> None:
    scripted_opencode()
    settings = worker_settings(tmp_path, repo)
    base = git(repo, "rev-parse", "HEAD")
    message = send(client, repo=str(repo), body="old thread")

    worktree = tmp_path / "state" / "worktrees" / message["thread_id"]
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(
        repo,
        "worktree",
        "add",
        "-b",
        f"agentbus/{message['thread_id']}",
        str(worktree),
    )
    (worktree / "legacy.txt").write_text("legacy\n", encoding="utf-8")
    git(worktree, "-c", "user.name=e", "-c", "user.email=e@t", "add", "-A")
    git(
        worktree,
        "-c",
        "user.name=e",
        "-c",
        "user.email=e@t",
        "commit",
        "-qm",
        "legacy change",
    )
    base_file = tmp_path / "state" / "threads" / f"{message['thread_id']}.json"
    assert not base_file.exists()

    stop = threading.Event()
    threads = run_slots(settings, stop, http=client)
    try:
        wait_for_result(client, message)
    finally:
        stop.set()
        join_all(threads)

    result = result_of(client, message)
    artifacts = artifacts_of(settings, result)
    patch = (artifacts / "patch.diff").read_text(encoding="utf-8")
    assert result["meta"]["base_commit"] == base
    assert "legacy.txt" in patch
    assert result["meta"]["files_changed"] == ["legacy.txt"]
    assert result["meta"]["patch_bytes"] > 0


def test_git_diff_tolerates_non_utf8_payload(tmp_path: Path) -> None:
    """A windows-1251 file in the diff must not crash the result collection."""
    from agentbus.worker import _git

    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
        ["commit", "-q", "--allow-empty", "-m", "base"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    (repo / "cbr.xml").write_bytes("<Name>Доллар США</Name>\n".encode("cp1251"))
    subprocess.run(["git", "-C", str(repo), "add", "cbr.xml"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "fixture"], check=True)

    patch = _git(repo, "diff", "HEAD~1..HEAD")

    assert "cbr.xml" in patch
    assert "�" in patch
