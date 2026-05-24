import json
import sys
import time

from src.agent.runtime import AgentRuntime, RuntimeState


def test_timeout_cancels_process_group_and_records_one_terminal_state(tmp_path):
    state_file = tmp_path / "runtime-state.json"
    marker_file = tmp_path / "child-finished.txt"

    child_code = (
        "import pathlib, time; "
        "time.sleep(1.0); "
        f"pathlib.Path({str(marker_file)!r}).write_text('finished')"
    )
    parent_code = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        "time.sleep(60)"
    )

    runtime = AgentRuntime(state_path=str(state_file))

    assert runtime.start("worker-1", [sys.executable, "-c", parent_code])
    assert runtime.wait("worker-1", timeout=0.2) == RuntimeState.TIMED_OUT

    time.sleep(1.2)

    assert not runtime.is_running("worker-1")
    assert not marker_file.exists()
    assert runtime.wait("worker-1", timeout=0.1) == RuntimeState.TIMED_OUT

    persisted = json.loads(state_file.read_text())
    records = persisted["terminal_records"]
    assert list(records) == ["worker-1"]
    assert records["worker-1"]["state"] == RuntimeState.TIMED_OUT.value
    assert records["worker-1"]["reason"] == "run_timeout"


def test_terminal_state_is_idempotent_and_blocks_stale_updates(tmp_path):
    state_file = tmp_path / "runtime-state.json"
    runtime = AgentRuntime(state_path=str(state_file))

    assert runtime.start("worker-2", [sys.executable, "-c", "import time; time.sleep(60)"])
    assert runtime.cancel("worker-2", timeout=0.2, reason="caller_cancelled")

    first_record = runtime.get_terminal_record("worker-2")
    assert first_record["state"] == RuntimeState.CANCELLED.value

    assert not runtime.cancel("worker-2", timeout=0.2, reason="retry_cancelled")
    assert runtime.get_terminal_record("worker-2") == first_record
    assert not runtime.start("worker-2", [sys.executable, "-c", "print('stale')"])
