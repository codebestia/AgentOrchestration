"""Agent Runtime — Manages agent process lifecycle."""

import json
import os
import signal
import subprocess
import logging
import tempfile
import time
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class RuntimeState(Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    CRASHED = "crashed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


TERMINAL_STATES = {
    RuntimeState.STOPPED,
    RuntimeState.CRASHED,
    RuntimeState.COMPLETED,
    RuntimeState.CANCELLED,
    RuntimeState.TIMED_OUT,
}


class AgentRuntime:
    def __init__(self, state_path: Optional[str] = None):
        self._processes: Dict[str, subprocess.Popen] = {}
        self._states: Dict[str, RuntimeState] = {}
        self._terminal_records: Dict[str, Dict[str, Any]] = {}
        self.state_path = Path(state_path) if state_path else None
        if self.state_path and self.state_path.exists():
            with self.state_path.open() as f:
                data = json.load(f)
            self._terminal_records = data.get("terminal_records", {})
            for agent_id, record in self._terminal_records.items():
                self._states[agent_id] = RuntimeState(record["state"])

    def start(self, agent_id: str, command: List[str], env: Optional[Dict] = None) -> bool:
        if self._states.get(agent_id) in TERMINAL_STATES:
            logger.warning(f"Agent {agent_id} already has terminal state {self._states[agent_id].value}")
            return False
        if agent_id in self._processes and self._processes[agent_id].poll() is None:
            logger.warning(f"Agent {agent_id} is already running")
            return False

        self._transition(agent_id, RuntimeState.STARTING)
        process_env = os.environ.copy()
        if env:
            process_env.update(env)
        process_env["AO_AGENT_ID"] = agent_id

        try:
            proc = subprocess.Popen(
                command,
                env=process_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            self._processes[agent_id] = proc
            self._transition(agent_id, RuntimeState.RUNNING)
            logger.info(f"Agent {agent_id} started (PID: {proc.pid})")
            return True
        except Exception as e:
            self._record_terminal(agent_id, RuntimeState.CRASHED, reason=str(e))
            logger.error(f"Failed to start agent {agent_id}: {e}")
            return False

    def stop(self, agent_id: str, timeout: int = 10) -> bool:
        return self.cancel(agent_id, timeout=timeout, reason="stop_requested", state=RuntimeState.STOPPED)

    def cancel(
        self,
        agent_id: str,
        timeout: float = 10,
        reason: str = "cancelled",
        state: RuntimeState = RuntimeState.CANCELLED,
    ) -> bool:
        proc = self._processes.get(agent_id)
        if self._states.get(agent_id) in TERMINAL_STATES:
            return False
        if not proc:
            self._record_terminal(agent_id, state, reason=reason)
            return True

        returncode = proc.poll()
        if returncode is not None:
            terminal = RuntimeState.COMPLETED if returncode == 0 else RuntimeState.CRASHED
            self._record_terminal(agent_id, terminal, reason="process_already_exited", returncode=returncode)
            return False

        self._transition(agent_id, RuntimeState.STOPPING)
        self._record_terminal(agent_id, state, reason=reason)
        self._send_process_group_signal(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._send_process_group_signal(proc, signal.SIGKILL)
            proc.wait()

        logger.info(f"Agent {agent_id} cancelled with state {state.value}")
        return True

    def wait(self, agent_id: str, timeout: Optional[float] = None) -> RuntimeState:
        proc = self._processes.get(agent_id)
        if not proc:
            return self.get_state(agent_id)
        if self._states.get(agent_id) in TERMINAL_STATES:
            return self._states[agent_id]

        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.cancel(agent_id, timeout=1, reason="run_timeout", state=RuntimeState.TIMED_OUT)
            return RuntimeState.TIMED_OUT

        terminal = RuntimeState.COMPLETED if returncode == 0 else RuntimeState.CRASHED
        self._record_terminal(agent_id, terminal, reason="process_exited", returncode=returncode)
        return terminal

    def get_state(self, agent_id: str) -> RuntimeState:
        proc = self._processes.get(agent_id)
        if proc and proc.poll() is not None and self._states.get(agent_id) not in TERMINAL_STATES:
            terminal = RuntimeState.COMPLETED if proc.returncode == 0 else RuntimeState.CRASHED
            self._record_terminal(agent_id, terminal, reason="process_exited", returncode=proc.returncode)
        return self._states.get(agent_id, RuntimeState.STOPPED)

    def is_running(self, agent_id: str) -> bool:
        proc = self._processes.get(agent_id)
        return proc is not None and proc.poll() is None

    def get_terminal_record(self, agent_id: str) -> Optional[Dict[str, Any]]:
        return self._terminal_records.get(agent_id)

    def _transition(self, agent_id: str, next_state: RuntimeState) -> bool:
        current = self._states.get(agent_id)
        if current in TERMINAL_STATES:
            return False
        self._states[agent_id] = next_state
        return True

    def _record_terminal(
        self,
        agent_id: str,
        state: RuntimeState,
        reason: str,
        returncode: Optional[int] = None,
    ) -> bool:
        if agent_id in self._terminal_records:
            return False
        record: Dict[str, Any] = {
            "agent_id": agent_id,
            "state": state.value,
            "reason": reason,
            "recorded_at": time.time(),
        }
        if returncode is not None:
            record["returncode"] = returncode
        proc = self._processes.get(agent_id)
        if proc:
            record["pid"] = proc.pid
        self._terminal_records[agent_id] = record
        self._states[agent_id] = state
        self._persist_terminal_records()
        return True

    def _persist_terminal_records(self) -> None:
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"terminal_records": self._terminal_records}
        with tempfile.NamedTemporaryFile("w", dir=self.state_path.parent, delete=False) as f:
            json.dump(payload, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
            temp_name = f.name
        os.replace(temp_name, self.state_path)

    def _send_process_group_signal(self, proc: subprocess.Popen, sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        except Exception:
            if proc.poll() is None:
                proc.send_signal(sig)

# 2019-01-11T10:56:26 update

# 2019-01-22T16:22:30 update

# 2019-03-06T18:13:59 update

# 2019-03-15T11:30:26 update

# 2019-03-18T11:22:04 update

# 2019-03-29T09:30:22 update

# 2019-05-06T17:17:42 update

# 2019-07-08T10:46:12 update

# 2019-10-30T15:01:34 update

# 2019-11-21T11:46:57 update

# 2019-12-09T13:23:07 update

# 2020-02-18T14:01:01 update

# 2020-02-19T11:51:07 update

# 2020-02-27T18:21:42 update

# 2020-03-11T12:29:19 update

# 2020-04-13T09:40:09 update

# 2020-06-16T14:21:27 update

# 2020-08-12T12:56:50 update

# 2020-08-13T09:41:21 update

# 2020-09-10T08:08:18 update

# 2020-10-02T12:22:16 update

# 2020-10-14T13:05:00 update

# 2020-10-19T14:32:13 update

# 2021-02-11T08:23:22 update

# 2021-02-19T19:20:29 update

# 2021-03-24T19:22:02 update

# 2021-09-03T16:39:23 update

# 2021-10-11T10:52:21 update

# 2021-12-13T09:33:23 update

# 2022-01-04T11:11:07 update

# 2022-07-31T15:24:35 update

# 2022-08-05T19:33:09 update

# 2022-10-07T20:08:25 update

# 2022-10-20T09:57:32 update

# 2023-01-06T17:26:45 update

# 2023-01-12T18:21:36 update

# 2023-03-30T19:52:43 update

# 2023-06-06T16:53:33 update

# 2023-09-21T18:21:37 update

# 2024-01-02T10:34:11 update

# 2024-01-04T10:43:54 update

# 2024-03-28T11:14:49 update

# 2024-04-22T10:30:24 update

# 2024-05-16T14:19:27 update

# 2024-06-04T10:50:47 update

# 2024-08-08T20:51:15 update

# 2024-10-14T18:24:05 update

# 2024-10-28T09:06:13 update

# 2024-12-27T18:03:47 update

# 2025-01-03T09:46:58 update

# 2025-01-20T08:28:48 update

# 2025-02-21T20:23:27 update

# 2025-04-25T13:08:47 update

# 2025-06-11T20:55:12 update

# 2025-06-16T17:35:40 update

# 2025-08-01T19:25:37 update

# 2025-08-27T20:53:40 update

# 2026-01-15T13:31:14 update

# 2026-02-06T16:29:56 update

# 2026-04-02T10:52:38 update
