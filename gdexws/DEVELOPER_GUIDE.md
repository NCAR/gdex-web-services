# gdexws Developer Guide

How to add a tool to the `gdexws` command line. For installing the developer version, see
[README.md](README.md#developer-version-github).

## Package layout

| Path | What it holds |
|---|---|
| [cli.py](cli.py) | The `gdexws` entry point. Finds the tools and builds the argument parser. |
| `tools/` | One module per single-purpose command (see the table below). |
| `composers/` | Commands that run other commands. Today only `transform`. |
| `utils/` | Shared helpers, not commands (see [Shared helpers](#shared-helpers)). |
| `schemas/` | Shared data definitions. `file_format.py` lists the data formats `dsarch-archived` accepts. |
| `pbs/transform.pbs` | Example PBS job that runs `gdexws transform` and writes the `.jsonl` log. |
| [pyproject.toml](pyproject.toml) | Package metadata: dependencies, the `hpc` extra and the package list. |
| `requirements_hpc.txt` | **Deprecated.** Install `gdexws[hpc]` instead. Kept only for reference. |

Current commands:

| Command | Module | What it does |
|---|---|---|
| `add-global-meta` | `tools/add_global_meta.py` | Add a global attribute to a netCDF file. |
| `create-exchange-dir` | `tools/create_exchange_dir.py` | Create an exchange directory and give an HPC user access through ACLs (`setfacl`). |
| `copy-files` | `tools/copy_files.py` | Copy files or directories into an existing exchange directory with `gdexcp`. |
| `create-group` | `tools/create_group.py` | Scan a source directory and write the group settings JSON. |
| `exchange-to-archive` | `tools/exchange_to_archive.py` | Copy the files in each group from the exchange area to the archive (GLADE or Boreas) with `gdexcp`. |
| `dsarch-archived` | `tools/dsarch_archived.py` | Register the archived files and groups in dsarch. |
| `transform` | `composers/transform.py` | Run the commands listed in a payload. |

`create-group`, `exchange-to-archive` and `dsarch-archived` all read the same group settings
JSON, so they are run in that order: `create-group` writes the JSON, `exchange-to-archive`
copies the files, and `dsarch-archived` registers them.

## How tools are discovered

`gdexws` has no list of tools to maintain. On every run, [cli.py](cli.py) scans the packages
in `TOOL_PACKAGES`:

```python
TOOL_PACKAGES = ["gdexws.tools", "gdexws.composers"]
```

and turns each qualifying module into a subcommand:

| File | Command |
|---|---|
| `tools/add_global_meta.py` | `gdexws add-global-meta` |
| `tools/create_exchange_dir.py` | `gdexws create-exchange-dir` |
| `composers/transform.py` | `gdexws transform` |

- **`tools/`**: single-purpose operations (on a file, a directory, etc.).
- **`composers/`**: tools that orchestrate other tools, such as `transform`, which runs the
  commands listed in a payload.

A module becomes a command when **all** of these hold:

1. It is a `.py` file directly inside `tools/` or `composers/`. Subfolders are skipped.
2. Its file name does not start with `_`. Use this for private helpers, e.g. `tools/_common.py`.
3. It defines both `add_arguments` and `run` at module level.

A module that doesn't meet rule 3 is skipped **silently**. If you misspell
`add_arguments` (for example `add_argument`), your tool simply won't appear in `gdexws --help`,
and there's no error.

The command name is the file name with `_` replaced by `-`. It must be unique across **both**
folders. `tools/foo.py` and `composers/foo.py` together make every `gdexws` command fail with
`RuntimeError: Duplicate tool name`.

## What a tool module needs

| Name | Required | Purpose |
|---|---|---|
| `add_arguments(parser)` | yes | Declare the tool's command-line options. |
| `run(args)` | yes | Do the work, using the parsed options. |
| `DESCRIPTION` | recommended | One-line summary shown in `gdexws --help` and `gdexws <tool> --help`. |
| Module docstring | fallback | Used as the description if `DESCRIPTION` is missing. |

### `DESCRIPTION`

```python
DESCRIPTION = "Add a global attribute to a netCDF file"
```

A short string of one line, with no trailing period. Without it (and without a module
docstring), the tool shows up in `gdexws --help` with no description.

### `add_arguments(parser)`

`parser` is an `argparse.ArgumentParser` created just for your tool. Add your options to it
and return nothing:

```python
def add_arguments(parser):
    """Declare CLI arguments on the `my-tool` subparser."""
    parser.add_argument("-f", "--file", required=True, help="Path to the input file")
    parser.add_argument("--count", type=int, default=1, help="How many times to repeat")
```

Every argument must be a **named option** (`--name`, optionally with a short form like `-n`),
never a positional argument. Payloads pass every value as `--key value`, so a positional
argument can't be filled from a payload. Use `required=True` for inputs that must be given:

```python
parser.add_argument("username")                          # wrong: positional
parser.add_argument("-u", "--username", required=True)   # right: named and required
```

Names you must **not** use, because the CLI already defines them:

| Name | Used by |
|---|---|
| `-d` / `--debug` | Added to every tool automatically; read it as `args.debug`. |
| `-h` / `--help` | argparse's help option. |
| an option stored as `tool` (e.g. `--tool`) | The CLI stores the chosen command name in `args.tool`. |
| an option stored as `func` (e.g. `--func`) | The CLI stores your `run` function in `args.func`. |

argparse turns `--global-attr-name` into `args.global_attr_name`. Hyphens become underscores.

### `run(args)`

`args` is the `argparse.Namespace` holding your options plus `args.debug`. Keep `run` thin:
read `args`, call a plain function that does the work, and handle errors.

```python
def run(args):
    """Execute the tool with parsed arguments."""
    try:
        my_tool(args.file, args.count, debug=args.debug)
    except MyToolError as exc:
        service_log(COMMAND_NAME, "ERROR", str(exc))
        sys.exit(1)
```

**Exit code.** The CLI ignores what `run` returns. The process exit code is:

| `run` ... | Exit code |
|---|---|
| returns normally | `0` (success), even if you `return 1` |
| calls `sys.exit(n)` | `n` |
| raises an uncaught exception | `1`. `cli.main()` logs it as one `ERROR` line through `service_log`, with the full traceback in a `traceback` key |

To report failure, **call `sys.exit(1)`**. `transform` and PBS jobs rely on the exit code to
detect failures. Catch the errors you expect (your own `MyToolError`), log a clear message and
exit with 1. Leave the unexpected ones to `cli.main()`. The traceback then goes to stdout and
ends up in the PBS job's `.jsonl` instead of being lost on stderr.

## Template

Save as `tools/my_tool.py` to get `gdexws my-tool`:

```python
"""One-line summary of what my-tool does."""
import sys

from gdexws.utils import service_log

COMMAND_NAME = "my-tool"  # must match the file name with '_' -> '-'
DESCRIPTION = "One-line summary of what my-tool does"


class MyToolError(Exception):
    """Raised when my-tool cannot complete."""


def my_tool(file_path, count=1, debug=False):
    """Do the work. Plain function: easy to call from tests and other tools."""
    import netCDF4  # heavy imports go here, not at the top of the module (see below)

    if debug:
        service_log(COMMAND_NAME, "DEBUG", "Starting", file_path=file_path, count=count)
    ...
    service_log(COMMAND_NAME, "INFO", "Done", file_path=file_path)


def add_arguments(parser):
    """Declare CLI arguments on the `my-tool` subparser."""
    parser.add_argument("-f", "--file", required=True, help="Path to the input file")
    parser.add_argument("--count", type=int, default=1, help="How many times to repeat")


def run(args):
    """Execute the tool with parsed arguments."""
    try:
        my_tool(args.file, args.count, debug=args.debug)
    except MyToolError as exc:
        service_log(COMMAND_NAME, "ERROR", str(exc), file=args.file)
        sys.exit(1)
```

`COMMAND_NAME` is a convention for log messages only; the CLI doesn't read it. Keep it equal
to the command name so logs match what the user typed.

## Rules that keep the whole CLI working

The CLI **imports every tool module on every run**, including `gdexws --help`. That makes
module-level code in one tool affect every other tool.

- **Nothing at module level should be able to fail.** A missing package or a syntax error in
  your module breaks *every* `gdexws` command, not just yours. Before opening a PR, run
  `gdexws --help`.
- **No side effects at module level.** Don't read files, contact servers or create
  directories at import time. That code would run on every `gdexws` call.
- **Put heavy imports inside functions.** `netCDF4`, `numpy`, `xarray` and similar are slow to
  import. Put them in the function that uses them (see `add_global_meta.py`) so
  `gdexws --help` stays fast.

## Logging

Use `service_log` from `gdexws.utils` instead of `print`. It writes one JSON object per line to
stdout, which the PBS job collects into a `.jsonl` log:

```python
from gdexws.utils import service_log

service_log(COMMAND_NAME, "INFO", "Processed file", file_path=path, n_vars=12)
# {"command": "my-tool", "time_of_process": "...", "level": "INFO",
#  "process_message": "Processed file", "file_path": "...", "n_vars": 12}
```

- `level` must be one of `ERROR`, `WARNING`, `INFO` or `DEBUG`; anything else raises
  `ValueError`.
- Extra keyword arguments become extra keys. Pass only values `json.dumps` can handle (str,
  int, float, bool, None, lists, dicts); convert paths with `str()`.
- Log `DEBUG` messages only when `args.debug` is set.

## Shared helpers

Use these before writing your own:

| Helper | Import from | Use |
|---|---|---|
| `service_log` | `gdexws.utils` | Structured logging (see [Logging](#logging)). |
| `relpath_validate`, `PathValidationError` | `gdexws.utils.file_validation` | Keep user paths inside an allowed root (see below). |
| `s3_client`, `object_exists` | `gdexws.utils` | Boreas object store client, using `gdexdata`'s `boreas` profile. |
| `is_excluded`, `create` | `gdexws.utils.auto_group_creation` | Match paths against exclude patterns. Build group settings JSON. |
| `load_payload`, `build_command`, `execute_command` | `gdexws.utils` | Used by `transform`. |
| `get_file_formats`, `FORMATS`, `FILE_FORMATS` | `gdexws.schemas.file_format` | Known data formats and their extensions. To add a format, edit only `FORMATS`. |
| `EXCHANGE_DIR` | `gdexws.tools.create_exchange_dir` | Exchange area root, `/glade/campaign/collections/gdex/data/exchange`. |
| `DEFAULT_BUCKET` | `gdexws.tools.exchange_to_archive` | Default Boreas bucket, `gdex-data`. |

Note that `gdexws.utils` imports `boto3` (through `utils/boreas.py`), so `boto3` is loaded on
every `gdexws` run.

### File paths under the exchange area

Tools that take a path from a user or a payload should restrict it to the exchange area with
`relpath_validate` from `gdexws.utils.file_validation`. It resolves the path relative to
`/glade/campaign/collections/gdex/data/exchange/` and refuses anything that escapes it (such as
`../../etc`). It takes a list and returns a list, so take `[0]` for a single path.

To allow other roots, pass `base_dir=` and try each allowed root in turn, as
`_validate_target` in `copy_files.py` and `_confirm_source_root` in `exchange_to_archive.py`
do. `relpath_validate` raises `PathValidationError` (a `ValueError`) and logs nothing. Catch
it in `run` and log it like your other errors.

### External programs

Several tools run HPC programs instead of Python code:

| Program | Used by | Comes from |
|---|---|---|
| `setfacl`, `getfacl` | `create-exchange-dir` | OS package `acl` |
| `gdexcp` | `copy-files`, `exchange-to-archive` | `rda-python-*` packages (the `hpc` extra), run through the setuid `pywrapper` |
| `dsarch` | `dsarch-archived` | Same as `gdexcp` |

Follow the pattern these tools already use:

- Find the program with `shutil.which()` inside the work function, not at import time. If it
  is missing, raise your tool's error with a clear message.
- Run it with `subprocess.run([...], capture_output=True, text=True, check=False)`, using an
  argument list (never `shell=True`), and check `returncode` yourself.
- Add a `--dry-run` option that logs the commands (with `shlex.join`) without running them.
  With `--dry-run`, skip the `shutil.which()` check, so the tool can be tried on a machine
  without the program.

## Making a tool usable from `transform` payloads

`gdexws transform -p payload.json` runs the entries of `ChainTasks` in order. For each
one, it runs each entry in its `Commands`, in order, against every entry in its `Files`,
by running `gdexws <command> ...` as a separate process. A command finishes on all files
before the next command starts. The first failing command stops the whole chain:

```json
{
  "ChainTasks": [
    {
      "Files": ["Web-services/test.nc"],
      "Commands": [
        {"command": "add_global_meta", "global-attr-name": "gdex_dsid",
         "global-attr-value": "d123456", "debug": true}
      ]
    }
  ]
}
```

A payload in the older format, with `Files` and `Commands` at the top level and no
`ChainTasks`, still runs as a single ChainTask.

becomes:

```bash
gdexws add-global-meta -f Web-services/test.nc --global-attr-name gdex_dsid --global-attr-value d123456 --debug
```

For your tool to work in a payload, it must follow how `build_command` in
[utils/parse_payload.py](utils/parse_payload.py) builds that command:

| Rule | Why |
|---|---|
| A tool that works on one file takes it as **`-f` / `--file`** | `transform` passes each `"Files"` entry as `--file <file>`. |
| Every other input is a **long option** (`--name`), not a positional argument | Each payload key `k` becomes `--k`. |
| Boolean options use `action="store_true"` | `true` adds the flag, `false` leaves it out. |
| Use `type=int`, `type=float`, etc. for non-string options | Values arrive as strings (`str(value)`). |
| Lists repeat the option; use `action="append"` | `{"include": ["a", "b"]}` → `--include a --include b`. |
| Don't take dict values | They would arrive as their Python text form, e.g. `"{'a': 1}"`. |

Underscores in payload keys become hyphens (`global_attr_name` → `--global-attr-name`), and
`"command"` can use either `add_global_meta` or `add-global-meta`.

Positional arguments are not allowed in any tool (see [`add_arguments`](#add_argumentsparser)).

### `-f/--file` is reserved for single-file tools

`-f/--file` has one meaning: **the single file this run of the tool works on.** The API
server's payload lists those files in a ChainTask's `"Files"`, and `transform` fills in `--file` for you:

- **`"Files"` has entries:** each command runs once per file, with `--file <file>` added.
  `{"Files": ["a.nc", "b.nc"]}` runs `gdexws add-global-meta --file a.nc ...`, then
  `--file b.nc`, and only then the next command. Don't rely on the order of files within
  one command: that loop may run files in parallel later.
- **`"Files"` is empty:** each command runs once, with no `--file`.

So:

- Declare `-f/--file` only if your tool works on exactly one file per run (like
  `add-global-meta`). Make it `required=True`.
- Don't use `-f/--file` for anything else, such as a source directory or an output path.
  Use a different name (`copy-files` uses `--source` and `--target`).
- A tool that doesn't work on a single file (like `copy-files` or `create-exchange-dir`)
  should not declare `-f/--file`. Put it in a ChainTask with an empty `"Files"` list.
- Payload users shouldn't put a `"file"` key in a command. Files go in `"Files"`.

`transform` finds `gdexws` through `PATH`, so the venv must be activated (or its `bin/` on
`PATH`) where `transform` runs. The PBS script does this with `source .../bin/activate`.

## Dependencies

If your tool needs a package that isn't already a dependency, add it to `dependencies` in
[pyproject.toml](pyproject.toml):

```toml
dependencies = [
    "netCDF4>=1.5.0",
    "httpx>=0.24.0",
    "boto3>=1.43.47",
    "xarray>=2023.1",   # new
]
```

Without this, the tool works in your own venv but fails for everyone who installs the release
from PyPI. Dependencies are also imported every time `gdexws` runs (see
[Rules](#rules-that-keep-the-whole-cli-working)), so prefer the standard library when it's
enough.

Packages that only work on the NCAR HPC go in the `hpc` extra instead:

```toml
[project.optional-dependencies]
hpc = [
    "rda-python-common>=3.0.28",
    "rda-python-dsarch>=3.0.17",
    "rda-python-miscs>=3.0.11",
]
```

These install the `gdexcp`, `dsarch` and `pywrapper-install` programs. On the HPC, gdexws is
installed with `pip install "gdexws[hpc]"` (see
[README.md](README.md#hpc-setup-and-continuous-update)). Plain `pip install gdexws` and CI do
**not** install the extra. Never import these packages at module level, and mock the programs
in tests.

External programs (like `setfacl`) can't be listed in `pyproject.toml`. Check for them with
`shutil.which()` (see [External programs](#external-programs)), and mention them in the README.

Don't add packages to `requirements_hpc.txt`. It is deprecated, and the publish workflow
ignores changes to it.

### Python version

The HPC venv runs Python 3.11 and CI tests on 3.12. Write code that runs on 3.11. Existing
tools already use `X | None` type hints, which need Python 3.10 or later.

## New folders and files

The installed package includes **only** the packages listed in [pyproject.toml](pyproject.toml):

```toml
[tool.setuptools]
packages = ["gdexws", "gdexws.tools", "gdexws.utils", "gdexws.composers", "gdexws.schemas"]
package-dir = {"gdexws" = "."}
```

`package-dir` maps the `gdexws/` folder itself to the `gdexws` package, because
`pyproject.toml` lives inside that folder.

- **A new tool in `tools/` or `composers/`:** nothing to change.
- **A new package folder** (e.g. `gdexws/readers/`): add `__init__.py` to it **and** add
  `"gdexws.readers"` to `packages`. Otherwise it works in your editable install but is missing
  from the PyPI release, and imports of it fail.
- **A new folder of tools** (a third place to scan): also add it to `TOOL_PACKAGES` in
  [cli.py](cli.py).
- **Non-Python files** (templates, JSON, etc.) aren't included in the release. Avoid them or
  ask a maintainer to set up `package-data`. Small defaults can go in the code as constants
  instead, as `DEFAULT_EXCLUDE` does in `create_group.py`. The same applies to
  `pbs/transform.pbs`: it is in the repository, but not in the installed package.

## Testing

Put tests in `tests/gdexws_tests/test_<tool>.py`, starting from the repository root. (The
other folders under `tests/` are for the API server in `app/`.) Test the plain function
directly, and test the command line through `cli.main()`:

```python
from unittest.mock import patch

from gdexws import cli
from gdexws.tools import my_tool


def test_my_tool(tmp_path):
    ...  # call my_tool.my_tool(...) directly


def test_cli_runs_my_tool():
    with patch("sys.argv", ["gdexws", "my-tool", "-f", "x.nc"]), \
         patch.object(my_tool, "my_tool") as fake:
        cli.main()
    fake.assert_called_once_with("x.nc", 1, debug=False)
```

Tests run on a laptop or in GitHub CI, not on the HPC, so they must not need GLADE paths,
Boreas, `gdexcp`, `dsarch` or `setfacl`:

- Use `tmp_path` in place of the exchange or archive root, and pass it in through a parameter
  (for example `create_exchange_dir(..., exchange_dir=...)`) or patch the module constant.
- Mock external programs by patching `shutil.which` and `subprocess.run` in your module, or
  test with `--dry-run`.
- Mock `s3_client` instead of contacting Boreas.

See `tests/gdexws_tests/test_create_exchange_dir.py` and `test_dsarch_archived.py` for
examples.

Run them from the repository root:

```bash
pip install pytest
pytest tests/gdexws_tests -v                      # all gdexws tests, as CI runs them
pytest tests/gdexws_tests/test_my_tool.py -v      # just yours
```

CI runs the whole `tests/gdexws_tests` folder, so a new test file there is picked up without
any workflow change:

- `.github/workflows/test-gdexws.yaml` runs on every PR into `main` that touches `gdexws/` or
  `tests/gdexws_tests/`. It installs `./gdexws` without the `hpc` extra.
- `.github/workflows/publish-gdexws.yaml` runs the tests again after the merge, before it
  publishes.

## Releases

Merging a PR into `main` that changes anything under `gdexws/` (except
`requirements_hpc.txt`) publishes a new release to PyPI. The version is the next patch after
the latest `vX.Y.Z` git tag, and the tag is pushed only after the upload succeeds. For a minor
or major release, push a `vX.Y.0` tag by hand. Later merges continue from that tag.

Changes to `DEVELOPER_GUIDE.md` or `README.md` also count, so a docs-only PR publishes a release
too. The HPC venv picks up the new version at its daily 03:00 upgrade.

## Checklist before opening a PR

### Critical

If any of these is missed, the tool, the whole `gdexws` command, or the PyPI release breaks.

- [ ] File is directly in `tools/` or `composers/`, name doesn't start with `_`, and the
      command name doesn't clash with an existing one.
- [ ] Module defines both `add_arguments(parser)` and `run(args)`, spelled exactly.
- [ ] No `-d`/`--debug`, `-h`/`--help`, `--tool` or `--func` options.
- [ ] No positional arguments: every input is a named option (`--name`), with
      `required=True` where it must be given.
- [ ] Nothing at module level can fail or has side effects.
- [ ] Failures call `sys.exit(1)`, so `transform` and PBS jobs can detect them.
- [ ] New packages added to `dependencies`, and new package folders to `packages`, in
      `pyproject.toml`.
- [ ] `gdexws --help` still works and lists the tool, and `gdexws my-tool --help` shows its
      options.
- [ ] `-f/--file` is declared only if the tool works on one file per run, and never used for
      anything else.
- [ ] If it should work in payloads: was run once through `gdexws transform`.
- [ ] If it takes paths from users or payloads: they're checked with `relpath_validate`.
- [ ] External programs are found with `shutil.which()` inside the work function, and tests
      mock them.

### Good to have

These keep the tool easy to use, maintain and debug.

- [ ] `DESCRIPTION` is set, so the tool has a summary in `gdexws --help`.
- [ ] Heavy imports (`netCDF4`, `numpy`, ...) are inside functions, so `gdexws --help` stays
      fast.
- [ ] Messages go through `service_log` (not `print`), errors are logged at `ERROR` before
      `sys.exit(1)`, and `DEBUG` messages only appear with `--debug`.
- [ ] `COMMAND_NAME` matches the command name, so log entries match what the user typed.
- [ ] `run` is thin, and the work is done in a plain function that tests can call directly.
- [ ] Tests added in `tests/gdexws_tests/`, and `pytest tests/gdexws_tests` passes.
- [ ] Tools that run external programs have a `--dry-run` option.
- [ ] README's **CLI Commands** section has an entry for the tool.
- [ ] This guide's [command table](#package-layout) lists the tool.

Merging a PR into `main` that changes `gdexws/` publishes a new release to PyPI automatically
(see [Releases](#releases)).
