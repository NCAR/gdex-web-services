"""Transform script that executes commands on files based on a payload JSON.

The payload generation comes from the API request, which constructs the JSON
structure that this script consumes. The JSON payload specifies the chain of tasks and commands to execute.
"""
import sys
from gdexws.utils import load_payload, build_command, execute_command, service_log

DESCRIPTION = "Execute commands on files based on a payload JSON"


def transform(payload_path: str) -> None:
    """
    Main transform function that runs each ChainTask in order, processing
    files based on the commands listed in that task.

    payload format:
    {
        "ChainTasks": [
            {
                "Files": ["Web-services/test.nc"],
                "Commands": [
                    {
                    "command": "add_global_meta",
                    "global-attr-name": "gdex_dsid",
                    "global-attr-value": "dPayLoadTest",
                    "debug": true
                    }
                ]
            },
            {
                "Files": [],
                "Commands": [
                    {"command": "create_exchange_dir", "username": "jdoe", "dirname": "d999999"}
                ]
            }
        ]
    }

    The single-task format ({"Files": [...], "Commands": [...]} at the
    top level) is still accepted and treated as one ChainTask.

    The process exits with status 1 at the first failing command, so later
    commands and later ChainTasks do not run.

    Parameters
    ----------
    payload_path : str
        Path to the payload JSON file
    """
    # Load the payload JSON
    try:
        payload = load_payload(payload_path)
    except FileNotFoundError:
        service_log(
            command_name="transform",
            level="ERROR",
            process_message="Payload file not found",
            payload_path=payload_path
        )
        sys.exit(1)
    except Exception as e:
        service_log(
            command_name="transform",
            level="ERROR",
            process_message="Failed to load payload",
            error=str(e)
        )
        sys.exit(1)

    chain_tasks = _get_chain_tasks(payload)

    if not chain_tasks:
        service_log(
            command_name="transform",
            level="ERROR",
            process_message="No ChainTasks specified in payload"
        )
        sys.exit(1)

    # Check every task before running anything, so a bad task late in the
    # chain does not leave the earlier tasks half applied
    for index, task in enumerate(chain_tasks, start=1):
        if not task.get("Commands"):
            service_log(
                command_name="transform",
                level="ERROR",
                process_message=f"No commands specified in ChainTask {index} of {len(chain_tasks)}"
            )
            sys.exit(1)

    for index, task in enumerate(chain_tasks, start=1):
        service_log(
            command_name="transform",
            level="INFO",
            process_message=f"Starting ChainTask {index} of {len(chain_tasks)}"
        )
        _run_chain_task(task)
        service_log(
            command_name="transform",
            level="INFO",
            process_message=f"Finished ChainTask {index} of {len(chain_tasks)}"
        )


def _get_chain_tasks(payload: dict) -> list:
    """
    Return the list of ChainTasks in the payload.

    A payload in the older format (top-level "Files"/"Commands", no
    "ChainTasks") is returned as a single ChainTask.

    Parameters
    ----------
    payload : dict
        The loaded payload JSON

    Returns
    -------
    list
        List of {"Files": [...], "Commands": [...]} dicts
    """
    if "ChainTasks" in payload:
        return payload["ChainTasks"]

    legacy_task = {
        "Files": payload.get("Files", []),
        "Commands": payload.get("Commands", []),
    }
    return [legacy_task]


def _run_chain_task(task: dict) -> None:
    """
    Run every command of one ChainTask on its files.

    Commands run one after another, in order. Each command finishes on every
    file before the next command starts, so a command can rely on the earlier
    command having run on all files (e.g. add metadata to every file, then
    archive them all).

    Parameters
    ----------
    task : dict
        One {"Files": [...], "Commands": [...]} entry of the payload
    """
    files = task.get("Files", [])
    commands = task.get("Commands", [])

    for command_spec in commands:
        # Commands that do not have any files specified run once, with no --file
        if not files:
            _run_command(command_spec, None)
            continue

        # NOTE (parallelization entry point): one command, many files.
        # The runs of a single command on different files do not depend on each
        # other, so this inner loop is where files can be processed in parallel
        # (e.g. a concurrent.futures pool calling _run_command for each file).
        # Wait for every file to finish before moving to the next command, so the
        # order between commands stays the same. Things to handle when doing this:
        #   - _run_command calls sys.exit(1) on failure; a parallel version must
        #     collect return codes instead and fail after the batch (or cancel the rest)
        #   - each child process writes service_log lines to the same stdout (the
        #     PBS job's .jsonl); lines must not interleave mid-line
        #   - the PBS script requests ncpus=1 (app/utils/pbs.py) and the request's
        #     ChainWallTime as walltime (default 48:00:00, app/schemas/models.py);
        #     the worker count should match the ncpus requested
        for file_path in files:
            service_log(
                command_name="transform",
                level="INFO",
                process_message="Processing file",
                file_path=file_path,
                cli_command=command_spec.get("command")
            )
            _run_command(command_spec, file_path)


def _run_command(command_spec: dict, file_path: str | None) -> None:
    """
    Build and execute a single command from its spec.

    Exits the process with status 1 if the spec is missing the
    'command' key or if the command returns a non-zero exit code.

    Parameters
    ----------
    command_spec : dict
        Command specification from a ChainTask's "Commands" list
    file_path : str or None
        File to run the command on, or None for commands that take no file
    """
    if "command" not in command_spec:
        service_log(
            command_name="transform",
            level="ERROR",
            process_message=f"Command spec missing 'command' key: {command_spec}"
        )
        sys.exit(1)

    # Convert underscore to hyphen for CLI command name
    cli_command = command_spec["command"].replace("_", "-")

    cmd = build_command(cli_command, command_spec, file_path)
    return_code = execute_command(cmd)

    if return_code != 0:
        service_log(
            command_name="transform",
            level="ERROR",
            process_message=f"Command failed with return code {return_code}",
            exec_command=" ".join(cmd)
        )
        sys.exit(1)


def add_arguments(parser):
    """Declare CLI arguments on the `transform` subparser."""
    parser.add_argument("-p", "--payload", help="Path or URL of the payload JSON file", required=True)


def run(args):
    """Execute the composer with parsed arguments."""
    service_log(
        command_name="transform",
        level="INFO",
        process_message="composer.transform started",
        payload_path=args.payload
    )
    transform(args.payload)
