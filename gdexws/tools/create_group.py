"""Generate the group settings JSON for a dataset by scanning its source directory.

Each subdirectory where the tree branches becomes a group. Files matching the
``--include`` wildcards (e.g. ``diag.*.nc``) are attached to the group of the
directory that holds them.

TODO: create or update the group index in dsarch from the generated settings.
"""
import argparse
import sys
from pathlib import Path

from gdexws.utils import service_log
from gdexws.utils.auto_group_creation import create

COMMAND_NAME = "create-group"
DESCRIPTION = "Generate the group settings JSON for a dataset by scanning its source directory"

# Always left out, on top of any --exclude patterns: the group settings file itself
# may sit in the source directory and must not be grouped or archived.
OUTPUT_FILENAME = "group_settings.json"
DEFAULT_EXCLUDE = [OUTPUT_FILENAME]


class CreateGroupError(Exception):
    """Raised when the group settings cannot be generated or saved."""


def create_group(source: Path, output_dir: Path, existing_dir: Path | None = None, include=None,
                 exclude=None, one_group: bool = False, debug: bool = False) -> dict:
    """Scan ``source`` and save its group settings to ``output_dir/group_settings.json``.

    Parameters
    ----------
    source : pathlib.Path
        Absolute path to the root directory of the dataset's original data; it is
        saved in each group's ``scan_root_path``.
    output_dir : pathlib.Path
        Absolute path to an existing directory to write the settings into. The file name is always
        ``group_settings.json`` (``OUTPUT_FILENAME``); an existing file is overwritten.
    existing_dir : pathlib.Path, optional
        Absolute path to the directory holding the ``group_settings.json`` from an
        earlier run. Groups already in it keep their ``group_index``; new groups are
        numbered after the highest one. It may be the same as ``output_dir``, in which
        case that file is updated in place.
        Default: None (start from an empty settings, indices from 1).
    include : list of str, optional
        Wildcards for the files to put in each group, e.g. ``["diag.*.nc"]``.
        Default: every file (``["*"]``).
    exclude : list of str, optional
        Folders or files to leave out, e.g. ``["tmp*", "*.log", "runA/scratch"]``.
        A pattern without ``/`` matches a name at any depth; one with ``/`` matches
        that path relative to ``source``. Excluded folders are not scanned, so they
        never become groups. The patterns are saved in each group as
        ``exclude_pattern``, and ``exchange-to-archive`` skips those files too.
        ``DEFAULT_EXCLUDE`` (``group_settings.json``) is always added in front.
        Default: only ``DEFAULT_EXCLUDE``.
    one_group : bool
        Treat the whole source as a single group.
    debug : bool
        Emit DEBUG log lines.

    Returns
    -------
    dict
        The group settings that were saved.

    Raises
    ------
    CreateGroupError
        If ``source``, ``output_dir`` or ``existing_dir`` is not an absolute path,
        ``source`` or ``output_dir`` is not a directory, ``existing_dir`` holds no
        ``group_settings.json``, the tree can't be grouped, or the JSON can't be written.

    Examples
    --------
    $ gdexws create-group --source /lustre/desc1/gdex/work/jdoe/d430681.cckw --output /glade/work/jdoe/d430681 --include 'diag.*.nc' --include 'history.*.nc'
    $ gdexws create-group -s <source> -o <output_dir> --exclude 'tmp*' --exclude 'runA/scratch'
    """
    # both must be absolute: scan_root_path is saved from source, and exchange-to-archive
    # would read a relative one against the exchange directory, not the cwd
    if not source.is_absolute():
        raise CreateGroupError(f"Source must be an absolute path: {source}")
    if not output_dir.is_absolute():
        raise CreateGroupError(f"Output must be an absolute path: {output_dir}")
    if existing_dir is not None and not existing_dir.is_absolute():
        raise CreateGroupError(f"Existing directory must be an absolute path: {existing_dir}")
    if not source.is_dir():
        raise CreateGroupError(f"Source is not a directory: {source}")
    if not output_dir.is_dir():
        raise CreateGroupError(f"Output is not a directory: {output_dir}")
    output = output_dir / OUTPUT_FILENAME
    existing = None
    if existing_dir is not None:
        existing = existing_dir / OUTPUT_FILENAME
        if not existing.is_file():
            raise CreateGroupError(f"Existing group settings JSON not found: {existing}")

    exclude_list = list(DEFAULT_EXCLUDE)
    if exclude is not None:
        for pattern in exclude:
            if pattern not in exclude_list:
                exclude_list.append(pattern)

    if debug:
        service_log(COMMAND_NAME, "DEBUG", "Scanning source", source=str(source),
                    existing=str(existing) if existing else None,
                    include=include, exclude=exclude_list, one_group=one_group)
    try:
        groups = create(
            orignal_data_location=source,
            exist_group_json=existing,
            new_group_json=output,
            filename_wcard_list=include,
            one_group=one_group,
            exclude_list=exclude_list,
        )
    except ValueError as exc:  # e.g. --one-group with several subdirectories
        raise CreateGroupError(str(exc)) from exc
    except OSError as exc:
        raise CreateGroupError(f"Could not write {output}: {exc}") from exc

    service_log(COMMAND_NAME, "INFO", f"Saved {len(groups)} group(s)", output=str(output))
    return groups


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Declare CLI arguments on the `create-group` subparser."""
    parser.add_argument("-s", "--source", required=True,
                        help="Absolute path to the root directory of the dataset's original data "
                             "to scan. Make sure data source directory is in the exchange space "
                             "if exchange-to-archive is going to use the group_settings.json "
                             "file to copy and archive the files")
    parser.add_argument("-o", "--output", required=True,
                        help="Absolute path to the directory to write the group settings into; the file is "
                             "always named group_settings.json (overwritten if it exists)")
    parser.add_argument("-e", "--existing-dir", default=None,
                        help="Absolute path to the directory holding the group_settings.json from "
                             "an earlier run; its groups keep their group_index (may be the same "
                             "as --output; default: none, indices start at 1)")
    parser.add_argument("--include", action="append", metavar="PATTERN",
                        help="Wildcard for files to put in each group, e.g. 'diag.*.nc' "
                             "(repeatable; quote it; default: every file)")
    parser.add_argument("--exclude", action="append", metavar="PATTERN",
                        help="Folder or file to leave out, e.g. 'tmp*', '*.log' or 'runA/scratch' "
                             "(a name matches at any depth, a path with '/' is relative to "
                             "--source; repeatable; quote it; group_settings.json is always excluded)")
    parser.add_argument("--one-group", action="store_true",
                        help="Treat the whole source as a single group")


def run(args: argparse.Namespace) -> None:
    """Execute the tool with parsed arguments."""
    try:
        existing_dir = None
        if args.existing_dir:
            existing_dir = Path(args.existing_dir)
        create_group(Path(args.source), Path(args.output), existing_dir=existing_dir,
                     include=args.include, exclude=args.exclude, one_group=args.one_group,
                     debug=args.debug)
    except CreateGroupError as exc:
        service_log(COMMAND_NAME, "ERROR", str(exc), source=args.source, output=args.output)
        sys.exit(1)
