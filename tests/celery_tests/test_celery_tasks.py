import json
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest
from celery.result import AsyncResult

from app.celery_app import celery_app
from app.tasks import callback_task, transform_tasks
from app.tasks.callback_task import CallbackError
from app.utils.pbs_job_status import JobNotFound, WebAPIError
from gdexws.utils.logging import log_format

REQUEST_DICT = {
    "ChainTasks": [
        {
            "Files": ["Web-services/test.nc"],
            "Commands": [{"command": "add_global_meta", "global-attr-name": "gdex_dsid", "global-attr-value": "d99ext9"}],
        },
    ],
    "CallbackUrl": None,
}


@pytest.fixture
def workdir(tmp_path):
    """Point the tasks' WORKDIR (normally /glade/...) at tmp_path."""
    with patch.object(transform_tasks, "WORKDIR", str(tmp_path)):
        yield tmp_path


@pytest.fixture
def mock_db():
    db = MagicMock()
    db.pgadd = MagicMock(return_value=1234)
    with patch.object(transform_tasks, "PgDBI", return_value=db):
        yield db


def _write_jsonl(path, entries):
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))


def _pbs_line(message, level="INFO", **kwargs):
    return {"command": "pbs", "time_of_process": "2026-09-30T12:00:00Z",
            "level": level, "process_message": message, **kwargs}


class TestMapJsonlToCeleryState:
    def test_info_line_is_progress(self):
        entry = log_format("transform", "INFO", "Processing file 1 of 2")
        assert transform_tasks.jsonl_to_celery_state(entry) == "PBS_PROGRESS"

    def test_debug_and_warning_lines_are_progress(self):
        for level in ("DEBUG", "WARNING"):
            entry = log_format("add_global_meta", level, "msg")
            assert transform_tasks.jsonl_to_celery_state(entry) == "PBS_PROGRESS"

    def test_error_line_is_failure_reported(self):
        entry = log_format("add_global_meta", "ERROR", "File not found", file="x.nc")
        assert transform_tasks.jsonl_to_celery_state(entry) == "PBS_FAILURE_REPORTED"


class TestBuildAndUploadArtifacts:
    def test_returns_urls(self):
        with patch.object(transform_tasks, "create_transform_payload", return_value="https://b/payload.json") as payload, \
             patch.object(transform_tasks, "create_pbs_script", return_value="https://b/x.pbs") as pbs:
            result = transform_tasks.create_boreas_artifacts.apply(args=[REQUEST_DICT, "rid"]).get()

        assert result == {"external_job_id": "rid", "payload_url": "https://b/payload.json", "pbs_url": "https://b/x.pbs"}
        request = payload.call_args.args[0]
        assert len(request.chain_tasks) == 1
        assert request.chain_tasks[0].files == ["Web-services/test.nc"]
        assert request.chain_tasks[0].commands[0].model_dump()["global-attr-name"] == "gdex_dsid"
        # no ChainWallTime in the request: the 48h default reaches the PBS script
        pbs.assert_called_once_with("https://b/payload.json", request_id="rid", walltime="48:00:00")

    def test_request_walltime_reaches_pbs_script(self):
        with patch.object(transform_tasks, "create_transform_payload", return_value="https://b/payload.json"), \
             patch.object(transform_tasks, "create_pbs_script", return_value="https://b/x.pbs") as pbs:
            transform_tasks.create_boreas_artifacts.apply(args=[{**REQUEST_DICT, "ChainWallTime": "02:30:00"}, "rid"]).get()

        assert pbs.call_args.kwargs["walltime"] == "02:30:00"


class TestSubmitDscheckDownload:
    def test_inserts_curl_row(self, mock_db):
        artifacts = {"external_job_id": "rid", "payload_url": "p", "pbs_url": "https://b/x.pbs"}
        result = transform_tasks.add_dscheck_download.apply(args=[artifacts, "chiaweih"]).get()

        assert result["cindex_download"] == 1234
        assert result["specialist"] == "chiaweih"
        row = mock_db.pgadd.call_args.args[1]
        assert row["command"] == "curl"
        assert row["argv"].endswith('-o transform.rid.pbs "$DOWNLOAD_URL"')
        assert row["environments"] == "DOWNLOAD_URL=https://b/x.pbs"
        assert row["qoptions"].startswith("-l walltime=")

    def test_argv_fits_dscheck_column_with_a_real_job_id(self, mock_db):
        # dscheck.argv is varchar(100); a UUID job id is 36 chars, so check with a real-length one
        rid = str(uuid.uuid4())
        artifacts = {"external_job_id": rid, "payload_url": "p", "pbs_url": "u"}
        transform_tasks.add_dscheck_download.apply(args=[artifacts, "chiaweih"]).get()
        assert len(mock_db.pgadd.call_args.args[1]["argv"]) <= 100

    def test_never_exits_worker_process(self, mock_db):
        artifacts = {"external_job_id": "rid", "payload_url": "p", "pbs_url": "u"}
        transform_tasks.add_dscheck_download.apply(args=[artifacts, "chiaweih"]).get()
        logact = mock_db.pgadd.call_args.args[2]
        assert not logact & transform_tasks.PgLOG.EXITLG

    def test_duplicate_row_reuses_existing_cindex(self, mock_db):
        # Redelivery: dscheck rejects the (command, argv) duplicate, the row from the first run is found
        mock_db.pgadd.return_value = 0
        mock_db.pgget.return_value = {"cindex": 999}
        artifacts = {"external_job_id": "rid", "payload_url": "p", "pbs_url": "u"}
        result = transform_tasks.add_dscheck_download.apply(args=[artifacts, "chiaweih"]).get()

        assert result["cindex_download"] == 999
        mock_db.pgadd.assert_called_once()
        row = mock_db.pgadd.call_args.args[1]
        condition = mock_db.pgget.call_args.args[2]
        assert condition == f"command = 'curl' AND argv = '{row['argv']}'"

    def test_invalid_cindex_retries_then_fails(self, mock_db):
        mock_db.pgadd.return_value = 0
        mock_db.pgget.return_value = {}
        artifacts = {"external_job_id": "rid", "payload_url": "p", "pbs_url": "u"}
        result = transform_tasks.add_dscheck_download.apply(args=[artifacts, "chiaweih"])
        assert result.state == "FAILURE"
        # 1 initial attempt + max_retries
        assert mock_db.pgadd.call_count == 1 + transform_tasks.add_dscheck_download.max_retries


class TestAddDscheckRowLookup:
    RECORD = {
        "command": "qsub",
        "argv": "-v REQUEST_ID transform.rid.pbs",
    }

    def test_lookup_matches_command_and_argv(self, mock_db):
        mock_db.pgadd.return_value = 0
        mock_db.pgget.return_value = {"cindex": 5}

        assert transform_tasks._add_dscheck_row(self.RECORD) == 5
        assert mock_db.pgget.call_args.args[2] == (
            "command = 'qsub' AND argv = '-v REQUEST_ID transform.rid.pbs'"
        )

    def test_lookup_ignores_qoptions(self, mock_db):
        # a record that still carries qoptions (the curl row) is looked up by command and argv only
        mock_db.pgadd.return_value = 0
        mock_db.pgget.return_value = {"cindex": 6}
        record = {**self.RECORD, "qoptions": "-l walltime=00:01:00,select=1:ncpus=1:mem=1gb"}

        assert transform_tasks._add_dscheck_row(record) == 6
        assert "qoptions" not in mock_db.pgget.call_args.args[2]


class TestWaitForScriptAndSubmitQsub:
    def test_submits_qsub_when_script_exists(self, workdir, mock_db):
        (workdir / "transform.rid.pbs").write_text("#!/bin/bash")
        prev = {"external_job_id": "rid", "specialist": "chiaweih"}
        result = transform_tasks.add_dscheck_qsub.apply(args=[prev]).get()

        assert result["cindex_submit"] == 1234
        row = mock_db.pgadd.call_args.args[1]
        assert row["command"] == "qsub"
        assert row["argv"] == "-v REQUEST_ID transform.rid.pbs"
        assert row["environments"] == "REQUEST_ID=rid"
        assert row["workdir"] == str(workdir)
        # resource limits come from the #PBS lines in the script, not dscheck qoptions
        assert "qoptions" not in row

    def test_qsub_argv_fits_dscheck_column_with_a_real_job_id(self, workdir, mock_db):
        rid = str(uuid.uuid4())
        (workdir / f"transform.{rid}.pbs").write_text("#!/bin/bash")
        prev = {"external_job_id": rid, "specialist": "chiaweih"}
        transform_tasks.add_dscheck_qsub.apply(args=[prev]).get()
        assert len(mock_db.pgadd.call_args.args[1]["argv"]) <= 100

    def test_duplicate_qsub_row_reuses_existing_cindex(self, workdir, mock_db):
        (workdir / "transform.rid.pbs").write_text("#!/bin/bash")
        mock_db.pgadd.return_value = 0
        mock_db.pgget.return_value = {"cindex": 888}
        prev = {"external_job_id": "rid", "specialist": "chiaweih"}
        result = transform_tasks.add_dscheck_qsub.apply(args=[prev]).get()

        assert result["cindex_submit"] == 888
        assert mock_db.pgget.call_args.args[2] == (
            "command = 'qsub' AND argv = '-v REQUEST_ID transform.rid.pbs'"
        )

    def test_missing_script_retries_without_submitting(self, workdir, mock_db):
        prev = {"external_job_id": "rid", "specialist": "chiaweih"}
        result = transform_tasks.add_dscheck_qsub.apply(args=[prev])
        assert result.state == "FAILURE"
        mock_db.pgadd.assert_not_called()


class TestWatchJob:
    @pytest.mark.parametrize("message,level,state", [
        ("PBS job completed", "INFO", "SUCCESS"),
        ("PBS job failed", "ERROR", "PBS_FAILURE_REPORTED"),
    ])
    def test_terminal_line_sets_state(self, workdir, message, level, state):
        # unique id per case: the in-memory backend persists across tests and Celery never
        # overwrites a stored SUCCESS, so a shared id would hide the second case's state
        rid = f"rid-{state}"
        _write_jsonl(workdir / f"{rid}.gdexws.jsonl", [_pbs_line("PBS job started"), _pbs_line(message, level)])
        with patch.object(transform_tasks.notify_callback, "apply_async") as notify:
            transform_tasks.watch_job.apply(args=[rid], task_id=rid)

        # A failed PBS job is PBS_FAILURE_REPORTED (FAILURE is reserved for worker errors);
        # the task ends with Ignore, so the state/meta from update_state are what is stored
        status = AsyncResult(rid, app=celery_app)
        assert status.state == state
        assert str(workdir / f"{rid}.gdexws.jsonl") in status.info["msg"]
        notify.assert_not_called()

    def test_terminal_line_fires_callback_when_provided(self, workdir):
        _write_jsonl(workdir / "rid-2.gdexws.jsonl", [_pbs_line("PBS job completed")])
        with patch.object(transform_tasks.notify_callback, "apply_async") as notify:
            transform_tasks.watch_job.apply(args=["rid-2", "https://portal/cb"], task_id="rid-2")

        notify.assert_called_once()
        assert notify.call_args.kwargs["task_id"] == "rid-2:callback-final"
        payload, url = notify.call_args.kwargs["args"]
        assert url == "https://portal/cb"
        assert payload["status"] == "SUCCESS"
        assert payload["external_job_id"] == "rid-2"
        assert payload["result"]["process_message"] == "PBS job completed"

    def test_in_progress_mirrors_latest_line_and_reschedules(self, workdir):
        entries = [_pbs_line("PBS job started"), log_format("add_global_meta", "INFO", "Added attribute")]
        _write_jsonl(workdir / "rid-3.gdexws.jsonl", entries)
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule:
            transform_tasks.watch_job.apply(args=["rid-3", "https://portal/cb"], task_id="rid-3")

        status = AsyncResult("rid-3", app=celery_app)
        assert status.state == "PBS_PROGRESS"
        assert status.info["process_message"] == "Added attribute"
        reschedule.assert_called_once()
        kwargs = reschedule.call_args.kwargs
        assert kwargs["args"][:3] == ["rid-3", "https://portal/cb", 2]  # [3] is the heartbeat clock
        assert kwargs["task_id"] == "rid-3"

    def test_error_line_reports_failure_state(self, workdir):
        _write_jsonl(workdir / "rid-4.gdexws.jsonl", [log_format("add_global_meta", "ERROR", "bad file")])
        with patch.object(transform_tasks.watch_job, "apply_async"):
            transform_tasks.watch_job.apply(args=["rid-4"], task_id="rid-4")

        assert AsyncResult("rid-4", app=celery_app).state == "PBS_FAILURE_REPORTED"

    def test_resumes_from_last_line(self, workdir):
        _write_jsonl(workdir / "rid-5.gdexws.jsonl", [_pbs_line("PBS job completed"), _pbs_line("PBS job started")])
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule:
            transform_tasks.watch_job.apply(args=["rid-5", None, 1], task_id="rid-5")

        # Line 0 (terminal) was already consumed in a previous poll, so not re-reported
        assert AsyncResult("rid-5", app=celery_app).state == "PBS_PROGRESS"
        assert reschedule.call_args.kwargs["args"][:3] == ["rid-5", None, 2]

    def test_partial_trailing_line_is_left_for_next_poll(self, workdir):
        (workdir / "rid-6.gdexws.jsonl").write_text(json.dumps(_pbs_line("PBS job started")) + '\n{"command": "tra')
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule:
            transform_tasks.watch_job.apply(args=["rid-6"], task_id="rid-6")

        assert AsyncResult("rid-6", app=celery_app).state == "PBS_PROGRESS"
        assert reschedule.call_args.kwargs["args"][:3] == ["rid-6", None, 1]

    def test_missing_log_reschedules_and_stays_pending(self, workdir):
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule:
            transform_tasks.watch_job.apply(args=["rid-7"], task_id="rid-7")

        assert AsyncResult("rid-7", app=celery_app).state == "PENDING"
        assert reschedule.call_args.kwargs["args"][:3] == ["rid-7", None, 0]
        assert reschedule.call_args.kwargs["countdown"] == transform_tasks.SEARCH_JSONL_INT

    def test_poll_carries_start_time_forward(self, workdir):
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule:
            transform_tasks.watch_job.apply(args=["rid-s"], task_id="rid-s")
            first = reschedule.call_args.kwargs["args"][4]
            transform_tasks.watch_job.apply(args=["rid-s", None, 0, None, first], task_id="rid-s")

        assert first is not None
        assert reschedule.call_args.kwargs["args"][4] == first

    def test_gives_up_and_notifies_when_chain_never_ran(self, workdir):
        started = time.time() - transform_tasks.CHAIN_DEADLINE_INT - 1
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks.notify_callback, "apply_async") as notify, \
             patch.object(celery_app.control, "revoke") as revoke:
            transform_tasks.watch_job.apply(
                args=["rid-d", "https://portal/cb", 0, None, started], task_id="rid-d")

        reschedule.assert_not_called()
        revoke.assert_called_once_with(["rid-d:artifacts", "rid-d:download", "rid-d:qsub"])
        assert AsyncResult("rid-d", app=celery_app).state == "FAILURE"
        assert notify.call_args.kwargs["task_id"] == "rid-d:callback-final"
        payload, url = notify.call_args.kwargs["args"]
        assert url == "https://portal/cb"
        assert payload["status"] == "FAILURE"
        assert payload["external_job_id"] == "rid-d"

    def test_keeps_polling_past_deadline_once_artifacts_succeeded(self, workdir):
        # later chain steps are not covered by the deadline: artifacts done means keep watching
        celery_app.backend.mark_as_done("rid-k:artifacts", {"external_job_id": "rid-k"})
        started = time.time() - transform_tasks.CHAIN_DEADLINE_INT - 1
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(celery_app.control, "revoke") as revoke:
            transform_tasks.watch_job.apply(args=["rid-k", None, 0, None, started], task_id="rid-k")

        reschedule.assert_called_once()
        revoke.assert_not_called()
        assert AsyncResult("rid-k", app=celery_app).state == "PENDING"

    def test_gives_up_without_callback_url(self, workdir):
        started = time.time() - transform_tasks.CHAIN_DEADLINE_INT - 1
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks.notify_callback, "apply_async") as notify, \
             patch.object(celery_app.control, "revoke"):
            transform_tasks.watch_job.apply(args=["rid-n", None, 0, None, started], task_id="rid-n")

        reschedule.assert_not_called()
        notify.assert_not_called()
        assert AsyncResult("rid-n", app=celery_app).state == "FAILURE"

    def test_bad_json_line_is_reported_not_fatal(self, workdir):
        # a corrupt line is reported once as a progress entry and the watcher keeps polling
        (workdir / "rid-8.gdexws.jsonl").write_text("not json\n")
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks, "upload_job_log"):
            transform_tasks.watch_job.apply(args=["rid-8"], task_id="rid-8")

        status = AsyncResult("rid-8", app=celery_app)
        assert status.state == "PBS_PROGRESS"
        assert status.info["json_decode_msg"] == "json decode fail at line 1"
        assert reschedule.call_args.kwargs["args"][:3] == ["rid-8", None, 1]


PBS_ID = "7209930.casper-pbs"


def _pbs_info(letter, exit_status=None):
    """A get_job_info() result for the given PBS state letter."""
    finished = letter == "F"
    summary = {"Q": "Queued", "H": "Held (u)", "R": "Running", "UNKNOWN": "Unknown"}.get(
        letter, "Finished OK" if exit_status == 0 else f"Finished with error (exit {exit_status})")
    return {"letter": letter, "summary": summary, "finished": finished,
            "exit_status": exit_status if finished else None}


def _running_log(path, *more):
    """A log whose job has started and reported its PBS job id, plus any extra lines."""
    _write_jsonl(path, [_pbs_line("PBS job started"),
                        _pbs_line("PBS job running", pbs_jobid=PBS_ID, hostname="casper61"),
                        *more])


class TestWatchJobPbsCheck:
    """Phase b of watch_job: once the log gives the PBS job id, PBS is asked whether the job is alive."""

    @pytest.mark.parametrize("letter", ["Q", "H", "R", "UNKNOWN"])
    def test_alive_job_keeps_polling_and_saves_job_id(self, workdir, letter):
        rid = f"rid-pa-{letter}"
        _running_log(workdir / f"{rid}.gdexws.jsonl")
        with patch.object(transform_tasks, "get_job_info", return_value=_pbs_info(letter)) as pbs, \
             patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks, "upload_job_log"):
            transform_tasks.watch_job.apply(args=[rid], task_id=rid)

        pbs.assert_called_once_with(PBS_ID)
        status = AsyncResult(rid, app=celery_app)
        assert status.state == "PBS_PROGRESS"
        assert status.info["pbs_jobid"] == PBS_ID
        reschedule.assert_called_once()
        assert reschedule.call_args.kwargs["args"][5] is not None  # PBS check time carried forward

    def test_finished_without_terminal_line_reports_failure_and_notifies(self, workdir):
        # e.g. killed at its walltime: the script's last echo never ran
        rid = "rid-pk"
        _running_log(workdir / f"{rid}.gdexws.jsonl", log_format("transform", "INFO", "Starting ChainTask 2 of 2"))
        with patch.object(transform_tasks, "get_job_info", return_value=_pbs_info("F", exit_status=271)), \
             patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks.notify_callback, "apply_async") as notify, \
             patch.object(transform_tasks, "upload_job_log"):
            transform_tasks.watch_job.apply(args=[rid, "https://portal/cb"], task_id=rid)

        reschedule.assert_not_called()
        status = AsyncResult(rid, app=celery_app)
        assert status.state == "PBS_FAILURE_REPORTED"
        assert status.info["pbs_jobid"] == PBS_ID
        assert status.info["exit_status"] == 271
        assert PBS_ID in status.info["msg"]
        assert notify.call_args.kwargs["task_id"] == f"{rid}:callback-final"
        payload, url = notify.call_args.kwargs["args"]
        assert url == "https://portal/cb"
        assert payload["status"] == "PBS_FAILURE_REPORTED"
        assert payload["result"]["exit_status"] == 271

    def test_job_not_found_reports_failure(self, workdir):
        rid = "rid-pn"
        _running_log(workdir / f"{rid}.gdexws.jsonl")
        with patch.object(transform_tasks, "get_job_info",
                          side_effect=JobNotFound("gone")), \
             patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks, "upload_job_log"):
            transform_tasks.watch_job.apply(args=[rid], task_id=rid)

        reschedule.assert_not_called()
        status = AsyncResult(rid, app=celery_app)
        assert status.state == "PBS_FAILURE_REPORTED"
        assert status.info["exit_status"] is None
        assert "no record" in status.info["msg"]

    def test_terminal_line_written_before_pbs_check_wins(self, workdir):
        # the job finishes between the log read and the PBS check: the re-read finds its last line
        rid = "rid-pr"
        log_path = workdir / f"{rid}.gdexws.jsonl"
        _running_log(log_path)

        def finish_then_report(_job_id):
            _running_log(log_path, _pbs_line("PBS job completed"))
            return _pbs_info("F", exit_status=0)

        with patch.object(transform_tasks, "get_job_info", side_effect=finish_then_report), \
             patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks.notify_callback, "apply_async") as notify, \
             patch.object(transform_tasks, "upload_job_log") as upload:
            transform_tasks.watch_job.apply(args=[rid, "https://portal/cb"], task_id=rid)

        reschedule.assert_not_called()
        assert AsyncResult(rid, app=celery_app).state == "SUCCESS"
        payload, _ = notify.call_args.kwargs["args"]
        assert payload["status"] == "SUCCESS"
        assert payload["result"]["process_message"] == "PBS job completed"
        # the late last line is uploaded to Boreas too
        assert len(upload.call_args.args[2]) == 3

    def test_webapi_error_keeps_polling(self, workdir):
        rid = "rid-pe"
        _running_log(workdir / f"{rid}.gdexws.jsonl")
        with patch.object(transform_tasks, "get_job_info",
                          side_effect=WebAPIError("Could not reach the server")), \
             patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks.notify_callback, "apply_async") as notify, \
             patch.object(transform_tasks, "upload_job_log"):
            transform_tasks.watch_job.apply(args=[rid, "https://portal/cb"], task_id=rid)

        reschedule.assert_called_once()
        notify.assert_not_called()
        assert AsyncResult(rid, app=celery_app).state == "PBS_PROGRESS"

    def test_pbs_is_not_asked_more_often_than_check_interval(self, workdir):
        rid = "rid-pt"
        _running_log(workdir / f"{rid}.gdexws.jsonl")
        recent = time.time() - 1
        with patch.object(transform_tasks, "get_job_info") as pbs, \
             patch.object(transform_tasks.watch_job, "apply_async") as reschedule, \
             patch.object(transform_tasks, "upload_job_log"):
            transform_tasks.watch_job.apply(args=[rid, None, 0, None, None, recent], task_id=rid)

        pbs.assert_not_called()
        assert reschedule.call_args.kwargs["args"][5] == recent

    def test_known_job_id_replaces_dscheck_check_on_silent_poll(self, workdir):
        # a long job whose dscheck row is gone is still running: PBS, not dscheck, decides
        rid = "rid-pd"
        _running_log(workdir / f"{rid}.gdexws.jsonl")
        celery_app.backend.store_result(rid, {"cindex_submit": 42, "pbs_jobid": PBS_ID}, "PBS_PROGRESS")
        with patch.object(transform_tasks, "_check_dscheck_row", return_value=None) as dscheck, \
             patch.object(transform_tasks, "get_job_info", return_value=_pbs_info("R")) as pbs, \
             patch.object(transform_tasks.watch_job, "apply_async") as reschedule:
            # last_line=2: no new lines, so the job id must come from the saved meta
            transform_tasks.watch_job.apply(args=[rid, None, 2], task_id=rid)

        dscheck.assert_not_called()
        pbs.assert_called_once_with(PBS_ID)
        reschedule.assert_called_once()
        status = AsyncResult(rid, app=celery_app)
        assert status.state == "PBS_PROGRESS"
        assert status.info["pbs_jobid"] == PBS_ID

    def test_missing_dscheck_row_still_fails_before_job_id_is_known(self, workdir):
        # phase a: the job never started (no "PBS job running" line) and its submission is gone
        rid = "rid-pq"
        celery_app.backend.store_result(rid, {"cindex_submit": 43}, "PENDING")
        with patch.object(transform_tasks, "_check_dscheck_row", return_value=None), \
             patch.object(transform_tasks, "get_job_info") as pbs, \
             patch.object(transform_tasks.watch_job, "apply_async") as reschedule:
            transform_tasks.watch_job.apply(args=[rid], task_id=rid)

        pbs.assert_not_called()
        reschedule.assert_not_called()
        status = AsyncResult(rid, app=celery_app)
        assert status.state == "PBS_FAILURE_REPORTED"
        assert "cindex 43" in status.info["msg"]

    def test_log_without_job_id_never_asks_pbs(self, workdir):
        # PBS_JOBID was empty (e.g. script run outside PBS): nothing to ask
        rid = "rid-pz"
        _write_jsonl(workdir / f"{rid}.gdexws.jsonl", [_pbs_line("PBS job running", pbs_jobid="")])
        with patch.object(transform_tasks, "get_job_info") as pbs, \
             patch.object(transform_tasks.watch_job, "apply_async"), \
             patch.object(transform_tasks, "upload_job_log"):
            transform_tasks.watch_job.apply(args=[rid], task_id=rid)

        pbs.assert_not_called()


class TestChainFailed:
    def _fail(self, callback_url):
        request = MagicMock(id="rid-f:download")
        with patch.object(transform_tasks.notify_callback, "apply_async") as notify:
            transform_tasks.chain_failed(request, ValueError("boom"), "tb", "rid-f", callback_url)
        return notify

    def test_marks_request_failed_and_notifies(self):
        notify = self._fail("https://portal/cb")

        status = AsyncResult("rid-f", app=celery_app)
        assert status.state == "FAILURE"
        assert "download" in str(status.info)
        kwargs = notify.call_args.kwargs
        assert kwargs["task_id"] == "rid-f:callback-final"
        payload, url = kwargs["args"]
        assert url == "https://portal/cb"
        assert payload["status"] == "FAILURE"
        assert payload["external_job_id"] == "rid-f"
        assert payload["result"]["step"] == "download"

    def test_no_callback_without_url(self):
        notify = self._fail(None)
        notify.assert_not_called()

    def test_watcher_stops_after_chain_failure(self, workdir):
        self._fail(None)
        with patch.object(transform_tasks.watch_job, "apply_async") as reschedule:
            transform_tasks.watch_job.apply(args=["rid-f"], task_id="rid-f")

        reschedule.assert_not_called()
        assert AsyncResult("rid-f", app=celery_app).state == "FAILURE"


class TestCeleryTransformPublishOrder:
    def test_watcher_published_before_chain(self):
        order = []
        fake_chain = MagicMock()
        fake_chain.return_value.apply_async.side_effect = lambda **kw: order.append("chain")
        with patch.object(transform_tasks, "chain", fake_chain), \
             patch.object(transform_tasks.watch_job, "apply_async",
                          side_effect=lambda **kw: order.append("watcher")):
            transform_tasks.celery_transform(REQUEST_DICT, "rid-o", "chiaweih")

        assert order == ["watcher", "chain"]

    def test_chain_publish_failure_stops_the_watcher(self):
        fake_chain = MagicMock()
        fake_chain.return_value.apply_async.side_effect = RuntimeError("redis down")
        with patch.object(transform_tasks, "chain", fake_chain), \
             patch.object(transform_tasks.watch_job, "apply_async"):
            with pytest.raises(RuntimeError, match="redis down"):
                transform_tasks.celery_transform(REQUEST_DICT, "rid-p", "chiaweih")

        assert AsyncResult("rid-p", app=celery_app).state == "FAILURE"


class TestNotifyCallback:
    def test_posts_result_with_secret_header(self, monkeypatch):
        monkeypatch.setenv("GDEX_SERVICES_CALLBACK_SECRET", "s3cret")
        payload = {"external_job_id": "rid", "status": "SUCCESS"}
        with patch.object(callback_task.httpx, "post") as post:
            post.return_value = MagicMock(status_code=200, raise_for_status=MagicMock())
            result = callback_task.notify_callback.apply(args=[payload, "https://portal/cb"])

        assert result.get() == {"http_status": 200}
        post.assert_called_once_with(
            "https://portal/cb",
            json=payload,
            headers={"Content-Type": "application/json", "X-GDEX-Services-Secret": "s3cret"},
            timeout=10,
        )

    @staticmethod
    def _status_error(code):
        request = callback_task.httpx.Request("POST", "https://portal/cb")
        response = callback_task.httpx.Response(code, request=request)
        return MagicMock(status_code=code, raise_for_status=MagicMock(
            side_effect=callback_task.httpx.HTTPStatusError("err", request=request, response=response)))

    @pytest.mark.parametrize("code", [400, 401, 403, 404])
    def test_4xx_fails_fast_with_http_status(self, monkeypatch, code):
        monkeypatch.setenv("GDEX_SERVICES_CALLBACK_SECRET", "s3cret")
        with patch.object(callback_task.httpx, "post", return_value=self._status_error(code)) as post:
            result = callback_task.notify_callback.apply(args=[{}, "https://portal/cb"])

        assert post.call_count == 1  # no retry
        assert result.state == "FAILURE"
        assert isinstance(result.result, CallbackError)
        assert result.result.args == (f"Portal callback returned HTTP {code}", code)

    @pytest.mark.parametrize("code", [408, 429, 500, 503])
    def test_retryable_status_retries_then_fails_with_http_status(self, monkeypatch, code):
        monkeypatch.setenv("GDEX_SERVICES_CALLBACK_SECRET", "s3cret")
        with patch.object(callback_task.httpx, "post", return_value=self._status_error(code)) as post:
            result = callback_task.notify_callback.apply(args=[{}, "https://portal/cb"])

        assert post.call_count == 1 + callback_task.notify_callback.max_retries
        assert result.state == "FAILURE"
        assert result.result.args[1] == code

    def test_network_error_failure_has_no_http_status(self, monkeypatch):
        monkeypatch.setenv("GDEX_SERVICES_CALLBACK_SECRET", "s3cret")
        with patch.object(callback_task.httpx, "post", side_effect=callback_task.httpx.ConnectError("down")):
            result = callback_task.notify_callback.apply(args=[{}, "https://portal/cb"])

        assert result.state == "FAILURE"
        assert result.result.args[1] is None

    def test_retries_on_http_error(self, monkeypatch):
        monkeypatch.setenv("GDEX_SERVICES_CALLBACK_SECRET", "s3cret")
        with patch.object(callback_task.httpx, "post", side_effect=callback_task.httpx.ConnectError("down")) as post:
            result = callback_task.notify_callback.apply(args=[{}, "https://portal/cb"])

        assert result.state == "FAILURE"
        assert post.call_count == 1 + callback_task.notify_callback.max_retries


class TestStartTransformPipeline:
    def test_watch_job_uses_request_id_and_callback(self):
        with patch.object(transform_tasks, "chain") as chain, \
             patch.object(transform_tasks.watch_job, "apply_async") as watch:
            transform_tasks.celery_transform({**REQUEST_DICT, "CallbackUrl": "https://portal/cb"}, "rid", "chiaweih")

        chain.return_value.apply_async.assert_called_once()
        errback = chain.return_value.apply_async.call_args.kwargs["link_error"]
        assert errback.args == ("rid", "https://portal/cb")
        step_ids = [sig.options["task_id"] for sig in chain.call_args.args]
        assert step_ids == ["rid:artifacts", "rid:download", "rid:qsub"]
        watch.assert_called_once_with(args=["rid", "https://portal/cb"], task_id="rid")
