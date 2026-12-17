"""
Celery tasks for the POST /compose/transform pipeline.

These wrap the existing utils (payload/PBS upload, dscheck inserts) so the
work runs on the celery worker Deployment instead of the API request thread.

Pipeline (started by celery_transform task):

    create_boreas_artifacts -> add_dscheck_download -> add_dscheck_qsub

plus, in parallel, watch_job (task_id == external_job_id), which tails
{external_job_id}.gdexws.jsonl and mirrors it into Celery state for
GET /compose/status/{external_job_id}, then fires notify_callback if a
callback URL was supplied.
"""
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from celery import chain
from celery.result import AsyncResult
from celery.exceptions import Ignore

from rda_python_common.pg_dbi import PgDBI
from rda_python_common.pg_log import PgLOG

from app.celery_app import celery_app
from app.schemas.models import TransformRequest
from app.tasks.callback_task import notify_callback, mark_callback_waiting
from app.tasks.portal.common import job_response
from app.utils import create_transform_payload, create_pbs_script, upload_job_log
from app.utils.pbs_job_status import JobNotFound, get_job_info

logger = logging.getLogger(__name__)

# Tracked tasks run under task_id "{external_job_id}:{name}" (watch_job keeps the bare external_job_id).
# GET /compose/status/{external_job_id} reports the state of each of these.
STEP_NAMES = ["artifacts", "download", "qsub", "callback-final"]

WORKDIR = str(Path("/glade/campaign/collections/gdex/data/exchange/Web-services/"))

# Terminal process_message values echoed by the PBS script (app/utils/pbs.py)
PBS_COMPLETED = "PBS job completed"
PBS_FAILED = "PBS job failed"
# First line the running job writes; carries pbs_jobid, which the watcher uses to ask PBS
PBS_RUNNING = "PBS job running"

# Custom Celery states. 
# Only PENDING/STARTED/SUCCESS/FAILURE/RETRY/REVOKED are Celery built-ins.
STATE_PBS_PROGRESS = "PBS_PROGRESS"
STATE_PBS_FAILURE_REPORTED = "PBS_FAILURE_REPORTED"

READ_JSONL_INT = 15        # seconds between JSONL reads once the log exists
SEARCH_JSONL_INT = 10        # seconds between checks while the log does not exist yet
# Silent polls never write to Redis, so the result key's TTL (result_expires) would run out
# on a long quiet job. Re-save the current state this often; keep it well under result_expires.
HEARTBEAT_INT = 12 * 60 * 60  # seconds
# create_boreas_artifacts retries for seconds, so a request whose ":artifacts" step still has not
# succeeded after this long never got its chain run: the watcher fails it and stops.
CHAIN_DEADLINE_INT = 10 * 60  # seconds
# How often the watcher asks the PBS WebAPI about the job once it knows the PBS job id.
# The log is still read every READ_JSONL_INT; PBS only needs asking now and then.
PBS_CHECK_INT = 60  # seconds

# pgadd/pgget log flags: log errors but never EXITLG — sys.exit(1) would kill the
# worker process (WorkerLostError) instead of failing/retrying the task normally.
DSCHECK_LOGACT = PgLOG.LOGERR


def _sql_str(value: str) -> str:
    """Quote a value as a SQL string literal (pgget takes a raw condition string).

    Wraps the value in single quotes and doubles any single quote inside it, so the
    value cannot end the string early.

    Examples
    --------
    >>> _sql_str("qsub")
    "'qsub'"
    >>> _sql_str("-v REQUEST_ID transform.rid.pbs")
    "'-v REQUEST_ID transform.rid.pbs'"
    >>> _sql_str("it's")
    "'it''s'"
    """
    return "'" + value.replace("'", "''") + "'"


def _add_dscheck_row(record: dict) -> int:
    """Insert a dscheck row, or return the cindex of the one already there.

    dscheck is unique on (command, argv), and argv embeds external_job_id, so a
    rejected insert means this request's row was added by an earlier run of
    the same task (e.g. redelivered after a worker died before acking). Reusing
    that row's cindex makes the insert safe to repeat. The record must carry command,
    argv; the lookup matches both, e.g.
        command = 'qsub' AND 
        argv = '-v REQUEST_ID transform.rid.pbs'

    Returns 0 if the insert failed and no matching row exists.
    """
    db = PgDBI()
    cindex = db.pgadd("dscheck", record, DSCHECK_LOGACT | PgLOG.AUTOID | PgLOG.DODFLT)
    if cindex and cindex > 0:
        return cindex
    # failed dscheck add due to possible celery worker die but the row might already exist
    # return the cindex of the existing row if found, otherwise 0
    condition = " AND ".join(f"{col} = {_sql_str(record[col])}" for col in ("command", "argv"))
    existing = db.pgget("dscheck", "cindex", condition, DSCHECK_LOGACT)
    return existing.get("cindex", 0) if existing else 0

def _check_dscheck_row(cindex: int) -> int:
    """Check if a dscheck row exists for the given command and argv."""
    db = PgDBI()
    condition = f"cindex = {cindex}"
    existing = db.pgget("dscheck", "status", condition, DSCHECK_LOGACT)
    # pgget returns an empty result (not a dict with the key) when no row matches
    return existing.get("status") if existing else None


@celery_app.task(bind=True, max_retries=3, default_retry_delay=5)
def create_boreas_artifacts(self, request_dict: dict, external_job_id: str) -> dict:
    """Upload payload.json and the PBS script to Boreas.

    Idempotent: re-running just re-uploads to the same S3 key, so a retry
    after a crash is safe.
    """
    request = TransformRequest(**request_dict)
    try:
        #generate payload url first to put in the PBS script
        payload_url = create_transform_payload(request, request_id=external_job_id)
        # if other pbs script parameters are needed, they can be added here
        pbs_url = create_pbs_script(payload_url, request_id=external_job_id, walltime=request.chain_walltime)
    except Exception as exc:
        raise self.retry(exc=exc) # handle exception and retry
    return {"external_job_id": external_job_id, "payload_url": payload_url, "pbs_url": pbs_url}


@celery_app.task(bind=True, max_retries=3, default_retry_delay=5)
def add_dscheck_download(self, artifacts: dict, specialist: str) -> dict:
    """Insert the dscheck row that tells the HPC daemon to curl the PBS script.

    Safe to redeliver: if this request's curl row already exists, its cindex
    is reused and the chain continues (see _add_dscheck_row).
    """
    external_job_id = artifacts["external_job_id"]
    dict_dscheck_post = {
        "command": "curl",
        "specialist": specialist,
        # Download PBS script and save locally as: transform.{external_job_id}.pbs
        # dscheck.argv is varchar(100): with a 36-char job id this is 91 chars, keep it short
        "argv": f'-fsSL -m 60 --retry 3 -o transform.{external_job_id}.pbs "$DOWNLOAD_URL"',
        "environments": f"DOWNLOAD_URL={artifacts['pbs_url']}",
        "workdir": WORKDIR,
        # force curl to have a timeout and resource limits
        "qoptions": "-l walltime=00:01:00,select=1:ncpus=1:mem=1gb"
    }
    cindex_download = _add_dscheck_row(dict_dscheck_post)
    if cindex_download <= 0:
        raise self.retry(exc=RuntimeError("dscheck returned invalid cindex for PBS download"))
    return {**artifacts, "specialist": specialist, "cindex_download": cindex_download}


@celery_app.task(bind=True, max_retries=18, default_retry_delay=10)
def add_dscheck_qsub(self, prev: dict) -> dict:
    """Wait for the downloaded PBS script, then insert the qsub dscheck row.

    Same ~3-minute timeout (18 retries * 10s), but each wait is a re-queue rather than a worker
    sleeping, and it survives a worker restart. Safe to redeliver, same as
    add_dscheck_download.

    TODO: hardcode the resource limits for qsub; consider making them configurable
    """

    # retry till the PBS script is downloaded
    external_job_id = prev["external_job_id"]
    pbs_script_path = Path(WORKDIR) / f"transform.{external_job_id}.pbs"
    if not pbs_script_path.exists():
        raise self.retry(exc=RuntimeError(f"PBS script not downloaded yet at {pbs_script_path}"))

    # REQUEST_ID is passed as env var to PBS script for JSONL filename
    dict_dscheck_post = {
        "command": "qsub",
        "specialist": prev["specialist"],
        "argv": f"-v REQUEST_ID transform.{external_job_id}.pbs",
        "environments": f"REQUEST_ID={external_job_id}",
        "workdir": WORKDIR
    }
    cindex_submit = _add_dscheck_row(dict_dscheck_post)
    if cindex_submit <= 0:
        raise self.retry(exc=RuntimeError("dscheck returned invalid cindex for qsub"))
    return {**prev, "cindex_submit": cindex_submit}


def jsonl_to_celery_state(entry: Dict[str, Any]) -> str:
    """Turn JSONL line (gdexws log_format dict) into a Celery state."""
    if entry.get("level") == "ERROR":
        # "the job reported an error" — not a Celery-level failure but PBS level failure
        # and not the final completion of the job that show "PBS job failed"
        # this is catching the ERROR line produced by the service_log in gdexws cli
        return STATE_PBS_FAILURE_REPORTED
    return STATE_PBS_PROGRESS


def _read_complete_jsons(log_path: Path) -> list:
    """Return the parsed newline-terminated lines of the log, one slot per line.

    A line the PBS job is still appending (no trailing newline) is left for the
    next poll. A blank line comes back as {"json_msg": "empty line"} and an undecodable one as
    {"json_msg": "json decode fail at line N"}, so the list length still equals the
    number of complete lines (the caller's last_line index); a corrupt line never
    heals, so it is reported once and not retried."""
    entries = log_path.read_text().split("\n")
    # split() leaves the trailing fragment (or "" if text ends with "\n") last
    # test all lines are json-decodable
    json_lines = []
    for number, jline in enumerate(entries[:-1], start=1):
        if not jline.strip():
            json_lines.append({"json_decode_msg": "empty line"})
            continue
        try:
            json_lines.append(json.loads(jline))
        except json.JSONDecodeError:
            json_lines.append({"json_decode_msg": f"json decode fail at line {number}"})
    return json_lines


def _find_terminal_line(json_lines: list) -> Optional[dict]:
    """Return the first "PBS job completed"/"PBS job failed" line, or None."""
    for jline in json_lines:
        if jline.get("process_message") in (PBS_COMPLETED, PBS_FAILED):
            return jline
    return None


def _send_final_callback(external_job_id: str, callback_url: Optional[str], status: str, result: dict) -> None:
    """Queue the one final portal callback for this request (no-op without a callback URL)."""
    if not callback_url:
        return
    call_back_json = job_response(
        task_id=external_job_id, status=status, result=result,
        job_type="transform", completed=datetime.now(timezone.utc).isoformat(),
    )
    notify_callback.apply_async(
        args=[call_back_json, callback_url],
        task_id=f"{external_job_id}:callback-final",
    )


def _pbs_job_ended(pbs_jobid: str) -> Optional[dict]:
    """Ask the PBS WebAPI whether the job has ended.

    Returns None while the job is alive (queued, held, running, or a state PBS reports
    inconsistently), and a dict describing the end once it is over:
        {"summary": ..., "exit_status": ...}   finished (letter "F")
        {"summary": "...not found...", "exit_status": None}   PBS has no record of it
    A WebAPI problem (down, bad token, GraphQL error) also returns None: it says nothing
    about the job, so the watcher keeps polling rather than failing a healthy job.
    """
    try:
        info = get_job_info(pbs_jobid)
    except JobNotFound:
        return {"summary": "PBS has no record of the job (purged from history?)", "exit_status": None}
    except Exception:
        # WebAPIError, a missing token, or anything else from the WebAPI call
        logger.warning(f"Could not check PBS job {pbs_jobid}; will try again", exc_info=True)
        return None
    if info["letter"] == "F":
        return {"summary": info["summary"], "exit_status": info["exit_status"]}
    return None


@celery_app.task
def chain_failed(request, exc, traceback, external_job_id: str, callback_url: Optional[str] = None) -> None:
    """Error handler (link_error) for the build -> curl -> qsub chain.

    Runs when a chain step fails for good (after its retries). Celery already
    skips the steps after the failed one; this marks the request FAILURE on the
    external_job_id key (what GET /compose/status/{external_job_id} reads, and what makes
    watch_job stop polling) and sends the final callback so the portal is told.
    The failing step is the suffix of its task id ("{external_job_id}:{step}").

    A duplicate run of the chain (redelivered message) can fail after another run already
    got the job going. Only act while the request is still PENDING (watch_job has seen no
    log yet); any other state means the job is tracked, finished, or already failed.
    """
    step = request.id.rsplit(":", 1)[-1]
    current = AsyncResult(external_job_id, app=celery_app).state
    
    # This is to prevent duplicate task execution for the same external_job_id
    #  the external_job_id should be in PENDING state before the chain finishes
    #  if it is not PENDING, it means the job has already been processed or failed
    if current != "PENDING":
        logger.warning(
            f"Ignoring failure of step '{step}' for external_job_id={external_job_id}: "
            f"request already in state {current} (duplicate chain run?)"
        )
        return
    
    # Failure handling for the chain step
    msg = f"Step '{step}' failed: {exc!r}"
    celery_app.backend.mark_as_failure(external_job_id, RuntimeError(msg), traceback=traceback)

    if callback_url:
        call_back_json = job_response(
            task_id=external_job_id, status="FAILURE", result={"step": step, "msg": msg},
            job_type="transform", completed=datetime.now(timezone.utc).isoformat(),
        )
        notify_callback.apply_async(
            args=[call_back_json,callback_url],
            task_id=f"{external_job_id}:callback-final",
        )


@celery_app.task(bind=True, track_started=False)
def watch_job(self, external_job_id: str, callback_url: Optional[str] = None, last_line: int = 0,
              last_refresh: Optional[float] = None, started_at: Optional[float] = None,
              last_pbs_check: Optional[float] = None):
    """Tail {external_job_id}.gdexws.jsonl and mirror it into this task's state.

    Each run is one jsonl file read: if the job hasn't finished, the task
    re-schedules itself under the SAME task id and exits, so a worker slot
    is never held for the whole PBS wait+execution.
    
    Implementation details:
        The re-schedule is done with
        apply_async + Ignore rather than self.retry(), because retry() would
        overwrite the PROGRESS state/meta with RETRY on every poll.
        track_started is off for the same reason (STARTED would clobber meta).

    States seen by GET /compose/status/{external_job_id}:
      PENDING           log file not written yet (or unknown external_job_id)
      PBS_PROGRESS          latest JSONL line, level != ERROR (info/meta = json line)
      PBS_FAILURE_REPORTED  latest JSONL line, level == ERROR (info/meta = json ERROR line), PBS job error reported
      SUCCESS           terminal line seen
      FAILURE           the celery worker/watcher itself broke (bad JSON, I/O error, bug),
                        or a chain step failed (set by chain_failed; polling then stops)

    Detailed celery worker meta information
    1. if log file not exist 
       - state = PENDING
       - meta.msg = "log file not written yet"
    2. if new entries exist but none are terminal
       - state = PBS_PROGRESS
       - meta.msg = latest JSONL line
    3. if new entries exist but none are terminal WITH error in json in jsonl with "level" : "ERROR"
       - state = PBS_FAILURE_REPORTED
       - meta.msg = latest JSONL line with "level" : "ERROR"
    4. if a terminal line is found (i.e. PBS_COMPLETED or PBS_FAILED)
       - state = SUCCESS|PBS_FAILURE_REPORTED
       - meta.msg = where the log file is, e.g. "Completed successfully/Failed. Check the {log_path} for details."


    Possible task handling issues:
    1. The task keeps rescheduling if the PBS job never writes a terminal line, potentially leading to an infinite loop
       (e.g. PBS kills it at its walltime, it is qdel'ed, or its node fails: the script's last echo never runs).
        Solution: check the PBS job is still alive before rescheduling, in two phases:
          a. Before the PBS job id is known (job queued, log not written yet): the qsub dscheck row
             (cindex_submit) must still exist; a missing row means the submission is gone.
          b. Once the job's "PBS job running" line gives pbs_jobid (saved in meta, like cindex_submit):
             ask the PBS WebAPI (app/utils/pbs_job_status.py) at most every PBS_CHECK_INT. The dscheck
             row is no longer checked: it does not reliably last as long as a long-running job.
             If PBS says the job finished (or has no record of it) and the log still has no terminal
             line after a re-read, the job ended without finishing: PBS_FAILURE_REPORTED (with the
             PBS exit status), final callback, stop. A WebAPI error is not treated as a job failure:
             the watcher logs it and keeps polling.
        Phase a needs cindex_submit, so a request whose chain never ran has no PBS job to
        check: if CHAIN_DEADLINE_INT after the first poll the ":artifacts" step has still not
        succeeded (and no PBS job was submitted), the watcher marks the request FAILURE,
        sends the final callback, revokes the chain steps and stops. Later chain steps are
        not part of this deadline. started_at (first poll time) travels through the
        reschedules to measure it; a poll queued before this field existed starts its clock
        on its next run.
    2. The task may never notify the portal if it crashes due to an unhandled exception (bad JSON line, I/O error, bug).
        Solution: 
            1. JSON decode errors handled in json parsing `_read_complete_jsons()`
            2. task other error is handled by the try-except blocks surrounding the main logic which return 503 HTTP status code
            3. chain failures are handled separately by the `chain_failed` function, which marks the request as FAILURE and notifies the callback.
            4. watcher failures are handled by the try-except blocks within the watcher task itself
            ensuring that unexpected exceptions are caught and the task is marked as FAILURE appropriately.
    3. The task is taking a long time for each update if the PBS job is slow to write new entries, 
       potentially causing task result is removed due to timeout or other resource constraints.
        Solution: The remove of task result in redis is one day. A half-day heartbeat interval ensures 
        that the task result is refreshed periodically, preventing it from being removed prematurely.
        set HEARTBEAT_INT to half a day (e.g., 12 * 60 * 60 seconds) to ensure periodic refresh of the task result.

    """
    # Define jsonl log path
    log_path = Path(WORKDIR) / f"{external_job_id}.gdexws.jsonl"

    # a chain step failed: chain_failed already marked this request FAILURE and notified
    # the callback, so stop polling and keep that state
    if self.AsyncResult(external_job_id).state == "FAILURE":
        raise Ignore()

    # cindex_submit (the dscheck row of the qsub step) is kept in this task's meta so it
    # outlives the "{external_job_id}:qsub" result key; every update_state below carries it via _meta()
    prev_result = self.AsyncResult(external_job_id)
    prev_meta = prev_result.info
    cindex_submit = prev_meta.get("cindex_submit") if isinstance(prev_meta, dict) else None
    # PBS job id, learned from the job's "PBS job running" line and kept in meta the same way
    pbs_jobid = prev_meta.get("pbs_jobid") if isinstance(prev_meta, dict) else None

    def _meta(meta: dict) -> dict:
        # reads cindex_submit/pbs_jobid when called, so a value learned later in this poll is kept
        result = dict(meta)
        if cindex_submit is not None:
            result["cindex_submit"] = cindex_submit
        if pbs_jobid is not None:
            result["pbs_jobid"] = pbs_jobid
        return result

    # Phase a (see docstring): until the PBS job id is known, check the qsub dscheck row still
    # exists. This runs even while the log is not written yet, so a submission cancelled while
    # still queued is caught too. Until the ":qsub" step has finished there is no cindex_submit
    # and nothing to check. Once pbs_jobid is known, PBS itself is asked instead (below).
    try:
        if cindex_submit is None:
            check_qsub = AsyncResult(f"{external_job_id}:qsub", app=celery_app)
            if check_qsub.successful():
                cindex_submit = check_qsub.result["cindex_submit"]
                # first time we see it: save it now, keeping the current state and meta, so
                # later polls read it from here once the ":qsub" result key has expired
                self.update_state(
                    state=prev_result.state,
                    meta=_meta(prev_meta if isinstance(prev_meta, dict) else {}),
                )

        # qsub exists but the job has not reported its PBS job id yet: check the dscheck row
        if cindex_submit is not None and pbs_jobid is None:
            dscheck_status = _check_dscheck_row(cindex_submit)

            # If dscheck_status is None, it means the row for this cindex_submit is not found
            if dscheck_status is None:
                msg = f"Did not find dscheck row for cindex {cindex_submit} for PBS job"
                self.update_state(state=STATE_PBS_FAILURE_REPORTED, meta=_meta({"msg": msg}))
                # tell the portal too, otherwise a job cancelled in the background is never reported
                _send_final_callback(external_job_id, callback_url, STATE_PBS_FAILURE_REPORTED, {"msg": msg})
                raise Ignore()
    except Ignore:
        # re-raise the Ignore exception to avoid get caught by the generic Exception handler
        raise
    except Exception as e:
        # Handle the case where checking the PBS job fails
        self.update_state(
            state="FAILURE",
            meta=_meta({"msg": f"Failed to check PBS job: {str(e)}"})
        )
        raise Ignore()

    # the chain never started (message lost, worker died, watcher started without a chain):
    # nothing will ever write a log, so fail the request and tell the portal. cindex_submit
    # guards a long job whose ":artifacts" result key has expired (results live one day).
    if started_at is None:
        started_at = time.time()
    if (time.time() - started_at >= CHAIN_DEADLINE_INT and cindex_submit is None
            and not AsyncResult(f"{external_job_id}:artifacts", app=celery_app).successful()):
        msg = (f"The artifacts step did not succeed within {CHAIN_DEADLINE_INT // 60} mins "
               "(the chain did not run); the watcher stopped.")
        # mark_as_failure (as chain_failed does) stores a FAILURE Celery can read back;
        # update_state(FAILURE, {"msg": ...}) lacks the exception type and breaks the status read
        celery_app.backend.mark_as_failure(external_job_id, RuntimeError(msg))
        # best effort: keep a late chain step from submitting a job the portal was told failed
        try:
            celery_app.control.revoke([f"{external_job_id}:{step}" for step in STEP_NAMES[:3]])
        except Exception:
            logger.exception(f"Could not revoke the chain steps of external_job_id={external_job_id}")
        _send_final_callback(external_job_id, callback_url, "FAILURE", {"msg": msg})
        raise Ignore()

    # if log does not exist
    if not log_path.exists():
        # change state to PENDING
        self.update_state(state="PENDING", meta=_meta({"msg": "log file not written yet"}))
        # reschedule the watch to check again later (the write above refreshed the TTL)
        _reschedule_watch(self, external_job_id, callback_url, last_line, SEARCH_JSONL_INT, time.time(),
                          started_at, last_pbs_check)

    # Read the new log entries from the last processed line onward
    json_lines = _read_complete_jsons(log_path)
    new_json_lines = json_lines[last_line:]
    new_last_line = len(json_lines)

    # If there is new json line, re-upload the whole log to Boreas.
    if new_json_lines:
        _upload_whole_log_boreas(external_job_id, json_lines)

    # learn the PBS job id from the job's "PBS job running" line (saved via _meta below)
    for jline in new_json_lines:
        if jline.get("process_message") == PBS_RUNNING and jline.get("pbs_jobid"):
            pbs_jobid = jline["pbs_jobid"]

    # identify terminal lines (PBS_COMPLETED or PBS_FAILED) for PBS job completion state
    terminal = _find_terminal_line(new_json_lines)

    # Phase b (see docstring): no terminal line yet, so ask PBS (at most every PBS_CHECK_INT)
    # whether the job is still alive
    if (terminal is None and pbs_jobid
            and (last_pbs_check is None or time.time() - last_pbs_check >= PBS_CHECK_INT)):
        last_pbs_check = time.time()
        ended = _pbs_job_ended(pbs_jobid)
        if ended is not None:
            # the job may have written its terminal line between the read above and the PBS check
            json_lines = _read_complete_jsons(log_path)
            if len(json_lines) > new_last_line:
                _upload_whole_log_boreas(external_job_id, json_lines)
            terminal = _find_terminal_line(json_lines[new_last_line:])
            if terminal is None:
                # the job is over but never wrote its last line: it was stopped from outside
                msg = (f"PBS job {pbs_jobid} ended ({ended['summary']}) without writing "
                       f"'{PBS_COMPLETED}' or '{PBS_FAILED}' to {log_path}; it was likely killed "
                       "(walltime limit, qdel, or node failure).")
                result = {"msg": msg, "pbs_jobid": pbs_jobid, "exit_status": ended["exit_status"]}
                self.update_state(state=STATE_PBS_FAILURE_REPORTED, meta=_meta(result))
                _send_final_callback(external_job_id, callback_url, STATE_PBS_FAILURE_REPORTED, result)
                raise Ignore()

    if terminal is not None:
        # Terminal line: the PBS job has finished, successfully or not
        if terminal.get("process_message") == PBS_COMPLETED:
            job_status = "SUCCESS"
            self.update_state(
                state=job_status,
                meta=_meta({"msg": f"Completed successfully. Check the {log_path} for details."})
            )
        else:
            job_status = STATE_PBS_FAILURE_REPORTED
            self.update_state(
                state=job_status,  # FAILURE state is reserved for celery worker errors
                meta=_meta({"msg": f"Completed with exit code 1 during transform. Check the {log_path} for details."})
            )

        # the "job_status" is the same state name written above (SUCCESS or PBS_FAILURE_REPORTED)
        # which is what we report back to the callback and ultimately to the client
        # result is the JSONL line itself (command, time_of_process, level, ...)
        _send_final_callback(external_job_id, callback_url, job_status, terminal)
        # after notifying the callback, we can stop watching as the job has reached a terminal state
        # Ignore (no reschedule) keeps the state/meta written above; a return would overwrite them with SUCCESS
        raise Ignore()

    # new entries but none terminal: mirror the latest one into the state
    if new_json_lines:
        latest = new_json_lines[-1]
        self.update_state(state=jsonl_to_celery_state(latest), meta=_meta(latest))
        _reschedule_watch(self, external_job_id, callback_url, new_last_line, READ_JSONL_INT, time.time(),
                          started_at, last_pbs_check)

    # no new json lines: keep the state; only re-save it every HEARTBEAT_INT so the
    # result key's TTL does not expire while the job is silent
    now = time.time()
    if last_refresh is None:
        last_refresh = now  # first silent poll: start the heartbeat clock
    elif now - last_refresh >= HEARTBEAT_INT:
        prev = self.AsyncResult(external_job_id)
        # PENDING can be real (log exists but has no complete line yet, state written by
        # the "log file not written yet" branch, with meta) or an expired/missing key
        # (no meta). Only the first has anything to restore.
        if prev.info:
            self.update_state(
                state=prev.state,
                meta={**(prev.info or {}),
                      "last_polled_at": datetime.now(timezone.utc).isoformat()},
            )
        last_refresh = now
    _reschedule_watch(self, external_job_id, callback_url, last_line, READ_JSONL_INT, last_refresh,
                      started_at, last_pbs_check)


def _upload_whole_log_boreas(external_job_id: str, json_lines: list) -> None:
    """Re-upload the whole log to Boreas. Best effort: a Boreas problem must not fail a healthy job."""
    try:
        upload_job_log("transform", external_job_id, json_lines)
    except Exception:
        logger.exception(f"Failed to upload log to Boreas for external_job_id={external_job_id}")


def _reschedule_watch(task, external_job_id: str, callback_url: Optional[str], last_line: int, countdown: int,
                      last_refresh: Optional[float] = None, started_at: Optional[float] = None,
                      last_pbs_check: Optional[float] = None):
    """Queue the next watch_job poll (a manual retry) under the same task id, then stop this
    run without writing a result ("Ignore()" keeps the current state/meta)."""
    watch_job.apply_async(
        args=[external_job_id, callback_url, last_line, last_refresh, started_at, last_pbs_check],
        task_id=task.request.id,
        countdown=countdown,
    )
    raise Ignore()


def celery_transform(request_dict: dict, external_job_id: str, specialist: str) -> None:
    """Called from the router. Fires the build -> curl -> qsub chain and starts
    the watcher under task_id=external_job_id, so AsyncResult(external_job_id) is the
    status lookup and no external_job_id <-> task_id mapping is needed.

    request_dict is TransformRequest.model_dump(by_alias=True).
    callback_url only ever travels to watch_job — the chain, the dscheck rows
    and the PBS script never see it.
    """
    callback_url = request_dict.get("CallbackUrl")

    # record that a callback is expected before anything can finish and fire it
    if callback_url:
        mark_callback_waiting(external_job_id)

    # Watcher first: it idles in PENDING until the job log appears, so starting it early is
    # harmless. If the chain publish then fails, the stray watcher is stopped below; the
    # other order could leave a running job that nothing tracks.
    try:
        watch_job.apply_async(args=[external_job_id, callback_url], task_id=external_job_id)
    except Exception as exc:
        try:
            celery_app.backend.mark_as_failure(external_job_id, exc)
            if callback_url:
                    call_back_json = job_response(
                        task_id=external_job_id, status="FAILURE", result={"msg": "watcher failed"},
                        job_type="transform", completed=datetime.now(timezone.utc).isoformat(),
                    )
                    notify_callback.apply_async(
                        args=[call_back_json,callback_url],
                        task_id=f"{external_job_id}:callback-final",
                    )
        except Exception:
            logger.exception(f"Failed to start watcher for external_job_id={external_job_id} with exception: {exc}")
        raise
        

    try:
        chain(
            create_boreas_artifacts.s(request_dict, external_job_id).set(task_id=f"{external_job_id}:artifacts"),
            # the first arg is the return of the previous task
            add_dscheck_download.s(specialist).set(task_id=f"{external_job_id}:download"),
            add_dscheck_qsub.s().set(task_id=f"{external_job_id}:qsub"),
        ).apply_async(link_error=chain_failed.s(external_job_id, callback_url))
    except Exception as exc:
        # nothing will run: stop the watcher (it checks for FAILURE on every poll).
        try:
            celery_app.backend.mark_as_failure(external_job_id, exc)
        except Exception:
            logger.exception(f"Could not mark external_job_id={external_job_id} failed after chain publish error")
        raise
