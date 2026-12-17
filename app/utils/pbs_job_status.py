#!/usr/bin/env python3
"""Check a PBS job through the GraphQL WebAPI.

Command line:
    ./pbs_job_status.py 6432551.casper-pbs            # prints one PBS state letter: Q, H, R or F
    ./pbs_job_status.py 6432551                       # ".casper-pbs" is added for you
    ./pbs_job_status.py 6432551 --full-report         # prints the full status / detail / resources report

As a function (for example inside an API server):
    from app.utils.pbs_job_status import get_job_state, JobNotFound, WebAPIError

    letter = get_job_state("6432551.casper-pbs")      # -> "R"

State letters (the same letters PBS shows in the qstat "S" column):
    Q  queued          H  held          R  running          F  finished
    UNKNOWN            the signals disagree, so no letter is guessed

The token is read from the WEBAPI_TOKEN environment variable (the Celery worker gets it from a
Kubernetes secret), or you can pass token=... directly. Only the command line also looks for a
casper.token file next to this script (or --token-file); library calls never read a file, so a
stray token file can never end up used, or baked into the container image.
Only https:// WebAPI URLs are accepted, so the token is never sent unencrypted.
Needs only the Python 3 standard library.
"""
import argparse
import json
import os
import re
import signal
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

DEFAULT_HOST = "https://casper-pbs.hpc.ucar.edu:8080/graphql"
DEFAULT_SUFFIX = "casper-pbs"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# Seconds to wait for the WebAPI. Short on purpose: watch_job calls it from a Celery worker,
# and a hanging WebAPI must not tie up worker slots.
REQUEST_TIMEOUT = 10

# Fields confirmed on this server
STATUS_FIELDS = "jobId comment holdType startTime endTime status { state exitStatus }"
FULL_FIELDS = (
    "jobId name owner accountingId queue { name } "
    "submitHost workDir outputPath errorPath joinFiles keepFiles holdType comment "
    "submitTime startTime endTime status { state exitStatus }"
)


# ---------- Errors (raised, never sys.exit, so an API server can handle them) ----------
class WebAPIError(Exception):
    """Could not talk to the PBS WebAPI (unreachable, bad token, bad response), or GraphQL rejected the request."""


class JobNotFound(WebAPIError):
    """PBS has no record of the job (wrong ID, or purged from history)."""


# ---------- Input helpers ----------
def normalize_job_id(job_id, suffix=DEFAULT_SUFFIX):
    """PBS job IDs look like <number>.<server>; add the server part if missing."""
    job_id = str(job_id).strip()
    if "." not in job_id:
        job_id = "%s.%s" % (job_id, suffix)
    # The ID is placed inside a GraphQL string, so only allow safe characters
    if not re.fullmatch(r"[A-Za-z0-9._\[\]-]+", job_id):
        raise ValueError("Invalid job ID: %s" % job_id)
    return job_id


def read_token(token_file=None):
    """Return the WebAPI token: from token_file if one is given, otherwise from WEBAPI_TOKEN.

    No file is looked for by default, so a token file left in the source folder is never read
    by the worker (see main() for the command line's casper.token convenience).
    """
    if token_file:
        if not os.path.isfile(token_file):
            raise WebAPIError("Token file not found: %s" % token_file)
        with open(token_file) as f:
            return "".join(f.read().split())  # strip newline and stray spaces
    token = (os.environ.get("WEBAPI_TOKEN") or "").strip()
    if not token:
        raise WebAPIError("WEBAPI_TOKEN is not set")
    return token


# ---------- Talking to the server ----------
def gql(host, token, query, verify_tls=False, timeout=REQUEST_TIMEOUT):
    """POST one GraphQL query and return the parsed JSON.

    Only https:// URLs are accepted: the token travels in the request, and urlopen would also
    follow other schemes (http:// sends it unencrypted, file:// reads local files).
    """
    if urllib.parse.urlparse(host).scheme != "https":
        raise WebAPIError("The WebAPI URL must start with https:// (got %r)" % host)
    body = json.dumps({"query": query}).encode()
    req = urllib.request.Request(
        host,
        data=body,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    ctx = None
    if not verify_tls:
        ctx = ssl._create_unverified_context()  # same as curl -k
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
            raw = r.read().decode()
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
    except Exception as e:
        raise WebAPIError("Could not reach the server: %s" % e)
    try:
        return json.loads(raw)
    except ValueError:
        raise WebAPIError("Server did not return valid JSON: %s" % raw[:300])


def job_query(job_id, selection):
    # withHistoryJobs lets us find jobs that already finished
    return (
        "{ jobs(filter: { jobIds: [%s], withHistoryJobs: true }) "
        "{ edges { node { %s } } } }" % (json.dumps(job_id), selection)
    )


def fetch_job_node(job_id, selection, host, token, verify_tls):
    """Return the job's fields, or raise JobNotFound / WebAPIError."""
    resp = gql(host, token, job_query(job_id, selection), verify_tls)
    if "errors" in resp:
        raise WebAPIError("GraphQL rejected the request: " + json.dumps(resp["errors"]))
    edges = (((resp.get("data") or {}).get("jobs")) or {}).get("edges") or []
    if not edges:
        raise JobNotFound("Job %s not found (wrong ID, or purged from PBS history)." % job_id)
    return edges[0]["node"]


# ---------- Deciding the state ----------
def has_time(v):
    """This server returns 0 (not null) for a time that has not happened yet."""
    return v not in (None, "", 0, "0")


# Signals that PBS typically sends to end a job; the hint is shown next to the signal name
_SIGNAL_HINTS = {
    signal.SIGTERM: "usually a walltime limit or qdel",
    signal.SIGKILL: "usually a memory limit or a forced kill",
}


def describe_exit(code):
    """Explain a finished job's exit status in words, using the PBS Pro convention:

        0         the job script succeeded
        1-255     the job script's own exit status (here: what the script's last command returned)
        256 + N   the job was killed by signal N (271 = SIGTERM, 265 = SIGKILL)
        negative  PBS itself could not run the job (a PBS-internal code)

    Assumes the WebAPI reports PBS's raw Exit_status. Codes are not listed one by one, so any
    code gets an explanation; check a real killed job with --full-report to confirm.
    """
    if code is None:
        return "exit status unknown"
    if code < 0:
        return "exit %s: PBS could not run the job (PBS code %s)" % (code, code)
    if code >= 256:
        number = code - 256
        try:
            sig = signal.Signals(number)
            hint = _SIGNAL_HINTS.get(sig)
            name = "%s %s%s" % (number, sig.name, ", " + hint if hint else "")
        except ValueError:
            name = str(number)
        return "exit %s: killed by signal %s" % (code, name)
    return "exit %s: job script exited with status %s" % (code, code)


def classify(node):
    """Return {"letter", "summary", "finished", "exit_status", "failed"} for a job.

    failed is True only for a finished job whose exit status is not 0.

    Evidence from this server:
      - running job:  state 7, startTime set, endTime 0, exitStatus 0 (placeholder), no "finished" in comment
      - finished job: state 10, comment ends with "and finished"
    The summary text is derived, not an official PBS name.
    """
    status = node.get("status") or {}
    state = status.get("state")
    comment = (node.get("comment") or "").lower()
    ended = has_time(node.get("endTime")) or "finished" in comment
    started = has_time(node.get("startTime"))

    if state == 7 and ended:
        return {"letter": "UNKNOWN", "summary": "Unknown (state 7 but end signals present)",
                "finished": False, "exit_status": None, "failed": False}
    if ended or state == 10:
        code = status.get("exitStatus")
        text = "Finished OK" if code == 0 else "Finished with error (%s)" % describe_exit(code)
        return {"letter": "F", "summary": text, "finished": True, "exit_status": code,
                "failed": code != 0}
    if node.get("holdType"):
        return {"letter": "H", "summary": "Held (%s)" % node["holdType"],
                "finished": False, "exit_status": None, "failed": False}
    if started or state == 7:
        return {"letter": "R", "summary": "Running", "finished": False, "exit_status": None, "failed": False}
    return {"letter": "Q", "summary": "Queued", "finished": False, "exit_status": None, "failed": False}


# ---------- Public function for an API server ----------
def get_job_info(job_id, host=None, token=None, verify_tls=False, suffix=DEFAULT_SUFFIX):
    """Return the classify() result for a job:
    {"letter", "summary", "finished", "exit_status"}.

    exit_status is only set once the job has finished (letter "F").
    Raises the same errors as get_job_state.
    """
    job_id = normalize_job_id(job_id, suffix)
    host = host or os.environ.get("PBS_WEBAPI_URL", DEFAULT_HOST)
    token = token or read_token()
    node = fetch_job_node(job_id, STATUS_FIELDS, host, token, verify_tls)
    return classify(node)


def get_job_state(job_id, host=None, token=None, verify_tls=False, suffix=DEFAULT_SUFFIX):
    """Return the PBS state letter for a job: "Q", "H", "R", "F" (or "UNKNOWN").

    Raises JobNotFound if PBS has no record of the job, WebAPIError for connection or
    GraphQL problems, and ValueError for a job ID with unsafe characters.
    """
    return get_job_info(job_id, host, token, verify_tls, suffix)["letter"]


# ---------- Formatting for the full report ----------
def fmt_time(v):
    if not has_time(v):
        return "-"
    try:
        n = float(v)
        if n > 1e14:      # microseconds (what this server returns)
            n /= 1e6
        elif n > 1e11:    # milliseconds
            n /= 1e3
        return datetime.fromtimestamp(n).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return str(v)


def fmt_walltime(sec):
    if sec is None:
        return "-"
    sec = int(sec)
    return "%d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


def fmt_mem(kb):
    if kb is None:
        return "-"
    kb = int(kb)
    return "%.2f GB (%d KB)" % (kb / 1048576, kb)


def show(v):
    return "-" if v in (None, "") else str(v)


def build_full_report(job_id, host=None, token=None, verify_tls=False, suffix=DEFAULT_SUFFIX):
    """Return the full status / detail / resources report as text."""
    job_id = normalize_job_id(job_id, suffix)
    host = host or os.environ.get("PBS_WEBAPI_URL", DEFAULT_HOST)
    token = token or read_token()

    node = fetch_job_node(job_id, FULL_FIELDS, host, token, verify_tls)
    info = classify(node)
    status = node.get("status") or {}
    comment = node.get("comment") or ""

    lines = []

    def row(label, value):
        lines.append("  %-18s%s" % (label, value))

    def header(title):
        lines.extend(["", title, "-" * 64])

    header("JOB STATUS  " + node.get("jobId", job_id))
    row("State letter", info["letter"])
    row("Summary", info["summary"])
    row("State code", show(status.get("state")))
    # exitStatus is a placeholder 0 until the job ends, so only show it when finished
    row("Exit status", show(info["exit_status"]) if info["finished"] else "- (not finished yet)")
    row("Hold type", show(node.get("holdType")))
    row("PBS comment", show(comment))
    row("Submitted", fmt_time(node.get("submitTime")))
    row("Started", fmt_time(node.get("startTime")))
    row("Ended", fmt_time(node.get("endTime")))

    header("JOB DETAIL")
    row("Name", show(node.get("name")))
    row("Owner", show(node.get("owner")))
    row("Account", show(node.get("accountingId")))
    row("Queue", show((node.get("queue") or {}).get("name")))
    row("Submit host", show(node.get("submitHost")))
    row("Work dir", show(node.get("workDir")))
    row("Output path", show(node.get("outputPath")))
    row("Error path", show(node.get("errorPath")))
    row("Join out/err", show(node.get("joinFiles")))
    row("Keep files", show(node.get("keepFiles")))

    # Resource sections are optional: a failure here never hides the sections above
    header("RESOURCES")
    try:
        used = fetch_job_node(job_id, "resourcesUsed { jobResources { wallClockTime } }",
                              host, token, verify_tls)
        wt = (((used.get("resourcesUsed") or {}).get("jobResources")) or {}).get("wallClockTime")
        row("Walltime used", fmt_walltime(wt))
    except WebAPIError:
        row("Walltime used", "(not available)")
    try:
        req = fetch_job_node(job_id, "resourcesRequested { jobResources { slots physicalMemory wallClockTime } }",
                             host, token, verify_tls)
        jr = ((req.get("resourcesRequested") or {}).get("jobResources")) or {}
        row("CPUs requested", show(jr.get("slots")))
        row("Memory requested", fmt_mem(jr.get("physicalMemory")))
        row("Walltime req.", fmt_walltime(jr.get("wallClockTime")))
    except WebAPIError:
        row("Requested", "(not available)")

    lines.append("")
    return "\n".join(lines)


# ---------- Command line ----------
def main():
    parser = argparse.ArgumentParser(
        description="Print the PBS state letter (Q, H, R, F) of a job via the GraphQL WebAPI.")
    parser.add_argument("job_id", help="PBS job ID, e.g. 6432551.casper-pbs (or just 6432551)")
    parser.add_argument("--full-report", action="store_true",
                        help="print the full status, detail and resources report instead of just the letter")
    parser.add_argument("--host", default=os.environ.get("PBS_WEBAPI_URL", DEFAULT_HOST), help="GraphQL endpoint URL")
    parser.add_argument("--token-file", default=None,
                        help="file holding the token (default: casper.token next to this script if it "
                             "exists, otherwise the WEBAPI_TOKEN environment variable)")
    parser.add_argument("--suffix", default=os.environ.get("PBS_SERVER_SUFFIX", DEFAULT_SUFFIX),
                        help="server part added when the job ID has no dot")
    parser.add_argument("--verify-tls", action="store_true", help="verify the server certificate (off by default)")
    args = parser.parse_args()

    try:
        token_file = args.token_file
        default_file = os.path.join(SCRIPT_DIR, "casper.token")
        if token_file is None and os.path.isfile(default_file):
            token_file = default_file  # command line convenience only; library calls use the env var
        token = read_token(token_file)
        if args.full_report:
            print(build_full_report(args.job_id, args.host, token, args.verify_tls, args.suffix))
        else:
            print(get_job_state(args.job_id, args.host, token, args.verify_tls, args.suffix))
    except JobNotFound as e:
        print(e, file=sys.stderr)
        sys.exit(1)
    except (WebAPIError, ValueError) as e:
        print("Error: %s" % e, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()