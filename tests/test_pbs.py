"""Tests for the generated PBS script (app.utils.pbs)."""
import json
import os
import shutil
import socket
import subprocess

import pytest

from app.utils.job_log import job_log_url
from app.utils.pbs import _generate_pbs_script

JSONL_DIR = "/glade/campaign/collections/gdex/data/exchange/Web-services/"


def _run_script(tmp_path, env_extra, gdexws_exit=0):
    """Run the generated script with bash and return the JSONL lines it wrote.

    `module` and `gdexws` are replaced by stubs, and the JSONL directory is
    pointed at tmp_path, so the script runs anywhere.
    """
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    for name, body in (("module", "exit 0"),
                       ("gdexws", f"echo '{{\"command\": \"transform\", \"level\": \"INFO\"}}'; exit {gdexws_exit}")):
        stub = stub_bin / name
        stub.write_text(f"#!/bin/bash\n{body}\n")
        stub.chmod(0o755)

    script = _generate_pbs_script("https://b/payload.json", request_id="rid", env_activation="true")
    script = script.replace(JSONL_DIR, f"{tmp_path}/")
    script_path = tmp_path / "transform.rid.pbs"
    script_path.write_text(script)

    env = {**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}", "REQUEST_ID": "rid", **env_extra}
    subprocess.run(["bash", str(script_path)], env=env, check=True, capture_output=True)

    lines = (tmp_path / "rid.gdexws.jsonl").read_text().splitlines()
    # every line must be valid JSON, or watch_job cannot parse the log
    return [json.loads(line) for line in lines]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestPbsScript:
    def test_logs_pbs_jobid_and_hostname(self, tmp_path):
        entries = _run_script(tmp_path, {"PBS_JOBID": "1234567.desched1"})

        running = [e for e in entries if e.get("process_message") == "PBS job running"]
        assert len(running) == 1
        assert running[0]["command"] == "pbs"
        assert running[0]["level"] == "INFO"
        assert running[0]["pbs_jobid"] == "1234567.desched1"
        assert running[0]["hostname"] == socket.gethostname()

    def test_jobid_line_comes_before_transform_output(self, tmp_path):
        entries = _run_script(tmp_path, {"PBS_JOBID": "1234567.desched1"})
        messages = [e.get("process_message") for e in entries]

        assert messages[0] == "PBS job started"
        assert messages.index("PBS job running") < next(
            i for i, e in enumerate(entries) if e["command"] == "transform")
        assert messages[-1] == "PBS job completed"

    def test_logs_boreas_log_location_after_jsonl_location(self, tmp_path):
        entries = _run_script(tmp_path, {"PBS_JOBID": "1234567.desched1"})
        messages = [e.get("process_message") for e in entries]

        jsonl_idx = next(i for i, m in enumerate(messages) if m.startswith("jsonl location: "))
        boreas = entries[jsonl_idx + 1]
        assert boreas["command"] == "pbs"
        assert boreas["level"] == "INFO"
        # same URL watch_job uploads the log to
        assert boreas["process_message"] == f"boreas log location: {job_log_url('transform', 'rid')}"

    def test_missing_jobid_still_writes_valid_json(self, tmp_path):
        env = {"PBS_JOBID": ""}
        entries = _run_script(tmp_path, env, gdexws_exit=1)

        running = next(e for e in entries if e.get("process_message") == "PBS job running")
        assert running["pbs_jobid"] == ""
        assert entries[-1]["process_message"] == "PBS job failed"
