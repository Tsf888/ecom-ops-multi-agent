"""Run the native interrupt and all three continuations on opposite sides of a real process exit."""
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx

BOOT = """
import sys
import uvicorn
import ecom_ops.workflow
if sys.argv[2] == 'restarted':
    def replayed_data(*args):
        raise AssertionError('The new process re-entered the completed Data Agent.')
    ecom_ops.workflow.collect = replayed_data
uvicorn.run('ecom_ops.api:app', fd=int(sys.argv[1]), log_level='error')
"""


@contextmanager
def worker(state_dir, phase):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        fd = listener.fileno()
        process = subprocess.Popen([sys.executable, "-c", BOOT, str(fd), phase], pass_fds=(fd,),
                                   env={**os.environ, "ECOM_STATE_DIR": str(state_dir), "UPSTREAM_MODE": "mock"})
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            for _ in range(150):
                assert process.poll() is None
                try:
                    if client.get("/api/health").is_success:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            else:
                raise AssertionError("worker did not start")
            yield client, process.pid
    finally:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_new_os_process_resumes_approve_revise_reject_without_upstream(tmp_path):
    with worker(tmp_path, "first") as (first, old_pid):
        pending = [first.post("/api/tickets", json={"scenario": "B"}).raise_for_status().json() for _ in range(3)]
        assert all(t["pending"]["interrupt_id"] and t["receipts"] == [] for t in pending)
    with worker(tmp_path, "restarted") as (second, new_pid):
        assert new_pid != old_pid
        for t, decision, expected_status, cents in zip(pending, ["approve", "revise", "reject"],
                ["completed", "completed", "rejected"], [18000, 8000, 18000]):
            url = f"/api/tickets/{t['thread_id']}"
            assert second.get(url).json()["pending"] == t["pending"]
            request = {"decision": decision, "note": "改为80元" if decision == "revise" else "已复核",
                       "approval_id": t["pending"]["approval_id"]}
            result = second.post(url + "/resume", json=request).raise_for_status().json()
            assert result["thread_id"] == t["thread_id"] and result["status"] == expected_status
            assert result["proposal"]["amount_cents"] == cents
            assert len(result["receipts"]) == (0 if decision == "reject" else 2)
            assert [e["node"] for e in result["trace"]].count("data_agent") == 1
            assert second.post(url + "/resume", json=request).json() == result
        assert second.get("/api/overview").json()["metrics"]["actions"] == 4
