"""Register a dataset's archived files in dsarch, group by group.

Run this after ``gdexws exchange-to-archive`` has copied the files into the
archive, with the same ``--storage`` (and ``--bucket``) given to both. What to
register comes from the same group settings JSON made by ``gdexws create-group``.
The steps are:

1. Check that the dataset is already in dsarch (``dsarch -gd``, also in a dry run): a
   missing dataset (dsarch aborts with ``... not exists in RDADB!``, exit 1) stops the
   run, since it must first be created from the metadata manager; an existing one gets
   a warning to make sure the archived data belongs to it.
   Then set the dataset level properties (``dsarch -sd``): backup flag, data access and
   location.
2. For each group, create its group index (``dsarch -sg``) unless it already exists
   (``dsarch -gg``). Parent groups must come before their children in the JSON, as
   ``create-group`` writes them.
3. For each group with a ``file_pattern``, find its files in the archive (folder or
   bucket prefix), write a dsarch input file listing them, and set them as web files with
   ``dsarch -sw -if <input file>`` (gathering the XML metadata by default).
4. If the XML metadata was gathered (``-gx -rs``, i.e. without ``--no-gatherxml``) and
   at least one group's files were set, refresh the dataset's web summary once with
   ``scm -d <dataset-id> -rw all``.

The input file has the form (its name starts with the dataset ID)::

    Dataset<=>d430681
    WebFile<:>GroupIndex<:>DataFormat<:>
    runA/diag.1.nc<:>1<:>hdf5nc4<:>

Which files are taken, and the dsarch format each gets, come from the entered data
format(s) (``--data-format``), defined in ``gdexws/schemas/file_format.py``: e.g.
``netcdf4`` looks for ``.nc``/``.nc4`` files, ``csv`` for ``.csv`` files and ``zarr``
for folders ending in ``.zarr``.

Archive locations (``--storage``, as in ``exchange-to-archive``):

1. ``glade``  : POSIX, ``/gdex/data/<dataset-id>/`` (dsarch location ``G``)
2. ``object`` : Boreas object storage, ``<bucket>/<dataset-id>/`` (dsarch location ``O``).
   The objects are listed from ``--bucket``; for dsarch only the dataset location
   ``O`` and each file's data format are needed.

In both, the web file is the path below the dataset folder or prefix, e.g.
``runA/diag.1.nc`` for ``/gdex/data/d430681/runA/diag.1.nc`` or
``gdex-data/d430681/runA/diag.1.nc``.
"""
import argparse
import fnmatch
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Literal, Sequence, Tuple

from botocore.exceptions import BotoCoreError, ClientError

from gdexws.schemas.file_format import FILE_FORMATS, FORMATS, FileFormat, find_name_format, get_file_formats
from gdexws.tools.exchange_to_archive import DEFAULT_BUCKET
from gdexws.utils import s3_client, service_log
from gdexws.utils.auto_group_creation import is_excluded

COMMAND_NAME = "dsarch-archived"
DESCRIPTION = "Register a dataset's archived files and groups in dsarch from a group settings JSON"

GLADE_DIR = Path("/gdex/data/")

# Where the dsarch -sw input files are written (and deleted once dsarch is done):
# a fixed folder that gdexdata, which dsarch runs as, can read whoever runs the tool.
DSARCH_INPUTFILE_DIR = Path("/gdex/data/exchange/Web-services/dsarch_inputfiles")

# --storage choice -> dsarch location flag (dsarch -sd -lc)
STORAGE_LOCATIONS = {"glade": "G", "object": "O"}

# dsarch -sd choices
BACKUP_FLAGS = ("B", "D")        # B: backed up (copy outside GDEX); D: disaster recovery only
DATA_ACCESS = ("B", "C", "F")    # B: both file lists; C: complete list only; F: facet/group list only

_DATASET_ID_RE = re.compile(r"^d\d{6}$")


class DsarchArchivedError(Exception):
    """Raised when the dataset or its groups cannot be registered in dsarch."""


def _confirm_relative(path: str, what: str) -> str:
    """Return ``path`` normalized, if it is relative and stays inside its root.

    ``file_pattern`` comes from a JSON file, so it is checked before being joined
    to the archive directory.

    Raises
    ------
    DsarchArchivedError
        If ``path`` is absolute or climbs out with ``..``.
    """
    norm = posixpath.normpath(path)
    if posixpath.isabs(norm) or norm == ".." or norm.startswith("../"):
        raise DsarchArchivedError(f"{what} must be a relative path that stays inside: {path!r}")
    return norm


def _run_gdex_tool(exe: str, args: List[str], dry_run: bool, debug: bool) -> Tuple[bool, str]:
    """Run one external tool command (dsarch or scm), without a shell.

    Parameters
    ----------
    exe : str
        Executable: dsarch (from the gdexws environment, installed by ``gdexws[hpc]``),
        or scm (the system setuid tool, for ``_refresh_web_summary``).
    args : list of str
        Arguments, without the executable itself.
    dry_run, debug : bool
        See ``dsarch_archived``.

    Returns
    -------
    tuple of (bool, str)
        Whether it succeeded, and its output (stderr on failure).
    """
    # No shell: every argument (group names and titles with spaces included)
    # reaches the tool as one argument. shlex.join is only for the log line.
    command = [exe, *args]
    if dry_run:
        service_log(COMMAND_NAME, "INFO", "Dry run: would run command " + shlex.join(command))
        return True, ""
    if debug:
        service_log(COMMAND_NAME, "DEBUG", "Running command " + shlex.join(command))

    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as exc:
        return False, str(exc)
    if result.returncode != 0:
        error = result.stderr.strip()
        if not error:
            error = f"exit code {result.returncode}"
        return False, error
    return True, result.stdout.strip()


def _check_dataset_exists(dsarch_exe: str, dataset_id: str, debug: bool) -> bool:
    """Whether the dataset is already in dsarch (RDADB), asked with ``dsarch -gd``.

    ``-gd`` only reads, so it runs in a dry run too. For a missing dataset dsarch
    aborts with exit code 1 and a message such as ``d640105 not exists in RDADB!``.
    Exit code 0 means the dataset is there.

    Returns
    -------
    bool
        True if the dataset exists, False if it does not.

    Raises
    ------
    DsarchArchivedError
        If dsarch fails in any other way, so it is unknown whether the dataset exists.
    """
    command = [dsarch_exe, "-gd", "-ds", dataset_id]
    if debug:
        service_log(COMMAND_NAME, "DEBUG", "Running command " + shlex.join(command))

    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise DsarchArchivedError(f"Could not check dataset {dataset_id} in dsarch: {exc}") from exc

    if result.returncode == 0:
        return True

    # dsarch may print the ABORTS message to either stream
    output = (result.stdout + "\n" + result.stderr).strip()
    if result.returncode == 1 and "not exists in RDADB" in output:
        return False
    if not output:
        output = f"exit code {result.returncode}"
    raise DsarchArchivedError(f"Could not check whether dataset {dataset_id} exists in dsarch: {output}")


def _set_dataset(dsarch_exe, dataset_id, backup_flag, data_access, location, dry_run, debug) -> None:
    """Set the dataset level properties with ``dsarch -sd``.

    Raises
    ------
    DsarchArchivedError
        If dsarch fails (usually the dataset is not yet in the metadata manager).
    """
    args = ["-sd", "-ds", dataset_id,
            "-bf", backup_flag, "-da", data_access, "-lc", location]
    ok, output = _run_gdex_tool(dsarch_exe, args, dry_run, debug)
    if not ok:
        raise DsarchArchivedError(
            f"Could not set dataset {dataset_id} in dsarch (is it created in the metadata manager?): {output}")
    service_log(COMMAND_NAME, "INFO", "Dataset set in dsarch", dataset_id=dataset_id,
                backup_flag=backup_flag, data_access=data_access, location=location)


def _check_create_group(dsarch_exe, dataset_id, group_key, group, dry_run, debug) -> None:
    """Create the group's index with ``dsarch -sg`` unless ``dsarch -gg`` finds it.

    Raises
    ------
    DsarchArchivedError
        If the group is missing a required key or dsarch cannot create it.
    """
    required = ("group_index", "group_name", "parent_index", "title")
    for key in required:
        if group.get(key) is None:
            raise DsarchArchivedError(f"Group '{group_key}' has no {key}")
    group_index = str(group["group_index"])

    # in a dry run nothing is checked, so the create command is always shown
    if not dry_run:
        exists, _ = _run_gdex_tool(dsarch_exe, [dataset_id, "-gg", "-gi", group_index], dry_run, debug)
        if exists:
            service_log(COMMAND_NAME, "INFO", "Group index already exists", group=group_key,
                        group_index=group_index)
            return

    args = [dataset_id, "-sg", "-gi", group_index, "-pi", str(group["parent_index"]),
            "-gn", str(group["group_name"]), "-ti", str(group["title"])]
    if group.get("save_path"):
        args.extend(["-sp", str(group["save_path"])])
    if group.get("web_path"):
        args.extend(["-wp", str(group["web_path"])])

    ok, output = _run_gdex_tool(dsarch_exe, args, dry_run, debug)
    if not ok:
        raise DsarchArchivedError(f"Could not create group index {group_index}: {output}")
    service_log(COMMAND_NAME, "INFO", "Group index created", group=group_key, group_index=group_index)


def _glob_match(pattern: str, path: str) -> bool:
    """Whether ``path`` matches ``pattern`` the way ``glob.glob`` would match it.

    Used on the listed entries of both storages (object keys cannot be globbed):
    the pattern and the path are compared folder by folder, so ``*`` does not cross a ``/``, and a name
    starting with ``.`` is only matched by a pattern part starting with ``.``.
    """
    pattern_parts = pattern.split("/")
    path_parts = path.split("/")
    if len(pattern_parts) != len(path_parts):
        return False
    for pattern_part, path_part in zip(pattern_parts, path_parts):
        if path_part.startswith(".") and not pattern_part.startswith("."):
            return False
        if not fnmatch.fnmatchcase(path_part, pattern_part):
            return False
    return True


def _is_store(name: str) -> bool:
    """Whether a folder called ``name`` is one dataset "file", e.g. a Zarr store (``*.zarr``).

    Checked against every folder format in ``FORMATS``, entered or not, so the
    insides of a store (chunks, ``.zattrs``) are never listed or registered.
    """
    for file_format in FORMATS:
        if file_format.is_directory and file_format.matches_name(name, True):
            return True
    return False


def _list_glade(archive_dir: Path) -> Dict[str, bool]:
    """Return every entry under ``archive_dir`` as ``{webfile: is_dir}``.

    The web file is the path below the dataset folder. Symlinks are skipped with a
    log line and not followed, so nothing outside the dataset folder is listed.
    A store folder (``runA/store.zarr``) is listed, but not what is inside it.
    """
    entries: Dict[str, bool] = {}
    for folder, dirnames, filenames in os.walk(archive_dir):
        folder_path = Path(folder)
        kept_dirs = []
        for name in sorted(dirnames):
            path = folder_path / name
            if path.is_symlink():
                service_log(COMMAND_NAME, "WARNING", "Skipping symlink", path=str(path))
                continue
            entries[path.relative_to(archive_dir).as_posix()] = True
            if _is_store(name):
                continue
            kept_dirs.append(name)
        # os.walk descends only into the folders left in dirnames
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            path = folder_path / name
            if path.is_symlink():
                service_log(COMMAND_NAME, "WARNING", "Skipping symlink", path=str(path))
                continue
            entries[path.relative_to(archive_dir).as_posix()] = False
    return entries


def _list_objects(client, bucket: str, dataset_id: str) -> Dict[str, bool]:
    """Return every entry under ``<bucket>/<dataset_id>/`` as ``{webfile: is_dir}``.

    The prefix is listed one folder level at a time (``Delimiter="/"``): each object
    gives its key below the dataset prefix (``is_dir`` False) and each sub-prefix
    gives a folder (``is_dir`` True), so the result has the same form as
    ``_list_glade``. A store prefix (``runA/store.zarr/``) is listed as one folder
    and not opened, so its chunk objects are never listed.

    Raises
    ------
    DsarchArchivedError
        If the bucket cannot be listed.
    """
    dataset_prefix = f"{dataset_id}/"
    entries: Dict[str, bool] = {}
    to_list = [dataset_prefix]
    try:
        paginator = client.get_paginator("list_objects_v2")
        while to_list:
            prefix = to_list.pop()
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
                for item in page.get("Contents", []):
                    key = item["Key"]
                    # a key ending in "/" is a folder marker, not a file
                    if key.endswith("/"):
                        continue
                    entries[key[len(dataset_prefix):]] = False
                for common in page.get("CommonPrefixes", []):
                    sub_prefix = common["Prefix"]
                    folder = sub_prefix[len(dataset_prefix):].rstrip("/")
                    if not folder:
                        continue
                    entries[folder] = True
                    if _is_store(folder):
                        continue
                    to_list.append(sub_prefix)
    except (BotoCoreError, ClientError) as exc:
        raise DsarchArchivedError(f"Could not list {bucket}/{dataset_prefix}: {exc}") from exc
    return entries


def _match(entries: Dict[str, bool], pattern: str) -> List[Tuple[str, bool]]:
    """Return ``(webfile, is_dir)`` for the listed entries matching ``pattern``, sorted."""
    matched: List[Tuple[str, bool]] = []
    for webfile in sorted(entries):
        if _glob_match(pattern, webfile):
            matched.append((webfile, entries[webfile]))
    return matched


def _get_group_webfiles(group_key, group, entries: Dict[str, bool],
                        formats: Sequence[FileFormat]) -> List[Tuple[str, str]]:
    """Return ``(webfile, data format)`` for every archived file the group's patterns match.

    ``file_pattern`` is relative to the group's ``scan_root_path`` in the exchange
    directory, and ``exchange-to-archive`` keeps that layout under
    ``/gdex/data/<dataset-id>/`` (glade) and ``<bucket>/<dataset-id>/`` (object),
    so the same pattern finds the archived files. The web file is the path relative
    to the dataset folder or prefix.

    Only paths that one of ``formats`` matches are taken (a file with one of its
    extensions, or a folder for a folder format such as Zarr); the first format
    that matches gives the dsarch data format. Files matching the group's
    ``exclude_pattern``, symlinks, paths outside the dataset folder and files of
    other formats are skipped with a log line. A path matched by several patterns
    is listed once.

    Parameters
    ----------
    entries : dict of str to bool
        The dataset's archived entries, ``{webfile: is_dir}``, from ``_list_glade``
        or ``_list_objects``.
    """
    exclude_list = group.get("exclude_pattern") or []
    webfiles: List[Tuple[str, str]] = []
    seen = set()
    for pattern in group["file_pattern"]:
        pattern = _confirm_relative(pattern, "file_pattern")
        matched = _match(entries, pattern)
        if not matched:
            service_log(COMMAND_NAME, "WARNING", "No archived files matched", group=group_key,
                        pattern=pattern)
            continue
        service_log(COMMAND_NAME, "INFO", f"Pattern '{pattern}': {len(matched)} file(s)", group=group_key)

        for webfile, is_dir in matched:
            if webfile in seen:
                continue
            seen.add(webfile)
            file_format = find_name_format(webfile, is_dir, formats)
            if file_format is None:
                # folders that are not a folder format (e.g. runA/out/) are skipped quietly
                if not is_dir:
                    service_log(COMMAND_NAME, "INFO", "Skipping file not in the data format(s)",
                                group=group_key, path=webfile)
                continue
            if is_excluded(webfile, exclude_list):
                service_log(COMMAND_NAME, "INFO", "Skipping excluded file", group=group_key, path=webfile)
                continue
            webfiles.append((webfile, file_format.dsarch_format))
    return webfiles


def _refresh_web_summary(scm_exe: str, dataset_id: str, dry_run: bool, debug: bool) -> bool:
    """Refresh the dataset's web summary with ``scm -d <dataset_id> -rw all``.

    Run once after the ``dsarch -sw -gx -rs`` calls, so the summary includes the
    XML metadata they gathered.
    Only needed when -gx & -rs are used to gather XML metadata.

    Returns
    -------
    bool
        Whether scm succeeded.
    """
    args = ["-d", dataset_id, "-rw", "all"]
    ok, output = _run_gdex_tool(scm_exe, args, dry_run, debug)
    if not ok:
        service_log(COMMAND_NAME, "ERROR", "scm -rw failed", dataset_id=dataset_id,
                    command_line_failed=shlex.join([scm_exe, *args]), error=output)
        return False
    service_log(COMMAND_NAME, "INFO", "Refreshed the web summary with scm", dataset_id=dataset_id)
    return True


def _set_group_webfiles(dsarch_exe, dataset_id, group_key, group_index, webfiles, gatherxml,
                        dry_run, debug) -> bool:
    """Write one dsarch inputfile for the group and run ``dsarch -sw -if`` on it.

    Returns
    -------
    bool
        Whether dsarch succeeded.
    """
    # dsarch wants the input file name to start with the dataset ID. The file goes in
    # DSARCH_INPUTFILE_DIR with a unique name. It is deleted once dsarch succeeds, and
    # kept (its path logged) if dsarch fails, so the failed input can be checked.
    try:
        with tempfile.NamedTemporaryFile(
                "w", prefix=f"{dataset_id}.", suffix=".sw_list.txt", dir=DSARCH_INPUTFILE_DIR,
                delete=False, encoding="utf-8") as listing:
            listing.write(f"Dataset<=>{dataset_id}\n")
            listing.write("WebFile<:>GroupIndex<:>DataFormat<:>\n")
            for webfile, file_format in webfiles:
                listing.write(f"{webfile}<:>{group_index}<:>{file_format}<:>\n")
    except OSError as exc:
        service_log(COMMAND_NAME, "ERROR", "Could not write the dsarch input file", group=group_key,
                    folder=str(DSARCH_INPUTFILE_DIR), error=str(exc))
        return False

    # output inputfile path for debugging purposes
    service_log(COMMAND_NAME, "INFO", "Wrote dsarch input file", group=group_key,
                files=len(webfiles), inputfile=listing.name)

    args = [dataset_id, "-sw"]
    if gatherxml:
        # -rs: the faster XML gathering
        args.extend(["-gx", "-rs"])
    args.extend(["-if", listing.name, "-wt", "D"])

    ok = False
    try:
        # dsarch runs as gdexdata through the setuid wrapper, so the file must be
        # readable by it (NamedTemporaryFile makes it 0600), as in exchange-to-archive.
        os.chmod(listing.name, 0o644)
        if dry_run:
            service_log(COMMAND_NAME, "INFO", f"Dry run: {len(webfiles)} file(s) in the input file",
                        group=group_key)
        ok, output = _run_gdex_tool(dsarch_exe, args, dry_run, debug)
    finally:
        # also reached if something above raises: the file is then kept as well
        if ok:
            os.unlink(listing.name)

    if not ok:
        # the full command, quoted as a shell would need it, so it can be rerun by hand
        service_log(COMMAND_NAME, "ERROR", "dsarch -sw failed; input file kept for debugging",
                    group=group_key, files=len(webfiles), inputfile=listing.name,
                    command_line_failed=shlex.join([dsarch_exe, *args]), error=output)
        return False
    return True


def dsarch_archived(
    group_json: Path,
    dataset_id: str,
    storage: Literal["glade", "object"],
    data_formats: Sequence[str],
    bucket: str = DEFAULT_BUCKET,
    backup_flag: str = "D",
    data_access: str = "B",
    gatherxml: bool = True,
    dry_run: bool = False,
    debug: bool = False,
) -> List[str]:
    """Register the groups in ``group_json`` and their archived files in dsarch.

    - The dataset is checked first (``dsarch -gd``, also in a dry run): the run stops
      if it is not in dsarch, and a warning is logged if it is. It is then set
      (``dsarch -sd``); if either fails nothing else runs.
    - Every group's index is created if missing, including groups without a
      ``file_pattern`` (they are usually parents of other groups).
    - Groups with a ``file_pattern`` have their files under
      ``/gdex/data/<dataset_id>/`` (glade) or ``<bucket>/<dataset_id>/`` (object)
      set as web files with one ``dsarch -sw`` call each.
    - Every group is attempted even if an earlier one fails; failures are reported
      together at the end.

    Parameters
    ----------
    group_json : pathlib.Path
        Group settings JSON from ``gdexws create-group``.
    dataset_id : str
        Dataset ID such as ``d430681``.
    storage : {"glade", "object"}
        Archive the files were copied into by ``exchange-to-archive``; also the
        dsarch location (``G`` or ``O``).
    data_formats : sequence of str
        Data format name(s) from ``FILE_FORMATS`` in ``gdexws/schemas/file_format.py``,
        e.g. ``["netcdf4"]`` or ``["netcdf4", "csv"]``. Only files of these formats
        are registered. Two formats that look for the same extension (``netcdf3``
        and ``netcdf4``) cannot be given together.
    bucket : str
        Object storage bucket (``storage="object"`` only). Default: ``gdex-data``.
    backup_flag : {"B", "D"}
        ``B`` backed up (a copy exists outside GDEX) or ``D`` disaster recovery only.
        Default: ``D``.
    data_access : {"B", "C", "F"}
        File lists open on the GDEX UI: ``B`` both, ``C`` complete list only,
        ``F`` facet/group list only. Default: ``B``.
    gatherxml : bool
        Gather the XML metadata (``-gx -rs``), then refresh the web summary once with
        ``scm -d <dataset_id> -rw all`` (scm must be on PATH). Default: True.
    dry_run : bool
        Log the dsarch commands that would change dsarch without running them. The
        read-only dataset check (``dsarch -gd``) still runs, so dsarch must be on PATH.
    debug : bool
        Emit DEBUG log lines.

    Returns
    -------
    list of str
        Web files set in dsarch (paths relative to the dataset folder).

    Raises
    ------
    DsarchArchivedError
        If the dataset ID, options or JSON are invalid, the dataset is not in dsarch
        (also in a dry run), the dataset cannot be set, any group fails, scm fails
        or is not on PATH (with ``gatherxml``), or no file
        was found.

    Examples
    --------
    $ gdexws dsarch-archived --group-json group_settings.json --dataset-id d430681 --storage glade \\
          --data-format netcdf4
    $ gdexws dsarch-archived -g group_settings.json -i d430681 --storage object --bucket gdex-data \\
          --data-format netcdf4 csv --backup-flag B --dry-run
    """
    if not _DATASET_ID_RE.match(dataset_id):
        raise DsarchArchivedError(f"Dataset ID must look like d123456: {dataset_id}")
    if storage not in STORAGE_LOCATIONS:
        raise DsarchArchivedError(f"storage must be 'glade' or 'object', got '{storage}'")
    if storage == "object" and not bucket:
        raise DsarchArchivedError("bucket is needed for object storage")
    if backup_flag not in BACKUP_FLAGS:
        raise DsarchArchivedError(f"backup_flag must be one of {BACKUP_FLAGS}, got '{backup_flag}'")
    if data_access not in DATA_ACCESS:
        raise DsarchArchivedError(f"data_access must be one of {DATA_ACCESS}, got '{data_access}'")
    try:
        formats = get_file_formats(data_formats)
    except ValueError as exc:
        raise DsarchArchivedError(str(exc)) from exc

    try:
        groups = json.loads(Path(group_json).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DsarchArchivedError(f"Could not read group settings {group_json}: {exc}") from exc
    if not isinstance(groups, dict) or not groups:
        raise DsarchArchivedError(f"No groups in {group_json}")

    # The dataset's archive is listed once (read only, so also in a dry run) as
    # {webfile: is_dir}, and every group's patterns are matched against it.
    if storage == "glade":
        archive_dir = GLADE_DIR / dataset_id
        if not archive_dir.is_dir():
            raise DsarchArchivedError(f"Archive folder does not exist: {archive_dir}")
        entries = _list_glade(archive_dir)
    else:
        entries = _list_objects(s3_client(), bucket, dataset_id)
        if not entries:
            raise DsarchArchivedError(f"No objects under {bucket}/{dataset_id}/")

    # check if the dsarch executable is available on PATH (gdexws[hpc] installs it);
    # needed in a dry run too, for the read-only dataset check below
    dsarch_exe = shutil.which("dsarch")
    if dsarch_exe is None:
        raise DsarchArchivedError("Required tool 'dsarch' was not found on PATH")
    # scm refreshes the web summary after -gx -rs; it is a system setuid tool, not
    # part of gdexws[hpc]. Checked up front so a missing scm fails before dsarch changes anything.
    scm_exe = None
    if gatherxml:
        scm_exe = shutil.which("scm")
        if scm_exe is None:
            raise DsarchArchivedError("Required tool 'scm' was not found on PATH "
                                      "(needed to refresh the web summary; or use --no-gatherxml)")

    # safety check: the dataset must already be in dsarch before -sd touches it
    # (read only, so it also runs in a dry run)
    dataset_exists = _check_dataset_exists(dsarch_exe, dataset_id, debug)
    if dataset_exists:
        service_log(COMMAND_NAME, "WARNING",
                    f"Dataset {dataset_id} already exists in dsarch; make sure the archived data "
                    f"belongs to {dataset_id}", dataset_id=dataset_id)
    else:
        # error out if the dataset does not exist
        raise DsarchArchivedError(f"Dataset {dataset_id} does not exist. Need dataset ID creation from Metadata manager first")

    # dataset level settings
    _set_dataset(dsarch_exe, dataset_id, backup_flag, data_access, STORAGE_LOCATIONS[storage],
                 dry_run, debug)

    registered: List[str] = []
    failed: List[str] = []
    for group_key, group in groups.items():
        service_log(COMMAND_NAME, "INFO", f"Processing group '{group_key}'")
        try:
            _check_create_group(dsarch_exe, dataset_id, group_key, group, dry_run, debug)
        except DsarchArchivedError as exc:
            # A bad group must not stop the others; it still fails the run at the end.
            service_log(COMMAND_NAME, "ERROR", str(exc), group=group_key)
            failed.append(group_key)
            continue

        if not group.get("file_pattern"):
            service_log(COMMAND_NAME, "WARNING", "No file pattern, no files to set", group=group_key)
            continue

        try:
            webfiles = _get_group_webfiles(group_key, group, entries, formats)
        except DsarchArchivedError as exc:
            service_log(COMMAND_NAME, "ERROR", str(exc), group=group_key)
            failed.append(group_key)
            continue
        if not webfiles:
            service_log(COMMAND_NAME, "WARNING", "No archived files to set", group=group_key)
            continue

        ok = _set_group_webfiles(dsarch_exe, dataset_id, group_key, group["group_index"], webfiles,
                                 gatherxml, dry_run, debug)
        if not ok:
            failed.append(group_key)
            continue
        for webfile, _ in webfiles:
            registered.append(webfile)
        service_log(COMMAND_NAME, "INFO", f"Set {len(webfiles)} web file(s)", group=group_key)

    # only when -gx -rs was in the dsarch -sw commands, and at least one of them succeeded
    scm_ok = True
    if gatherxml and registered:
        scm_ok = _refresh_web_summary(scm_exe, dataset_id, dry_run, debug)

    if failed:
        message = f"{len(failed)} group(s) failed in dsarch: {', '.join(failed)}"
        if not scm_ok:
            message = message + "; scm -rw also failed"
        raise DsarchArchivedError(message + "; check the log")
    if not scm_ok:
        raise DsarchArchivedError(f"scm -d {dataset_id} -rw all failed; check the log")
    if not registered:
        # Usually a wrong JSON or pattern, or exchange-to-archive not run yet.
        raise DsarchArchivedError(f"No archived files found for the groups in {group_json}")

    service_log(COMMAND_NAME, "INFO", f"dsarch set {len(registered)} web file(s)", dataset_id=dataset_id,
                storage=storage)
    return registered


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Declare CLI arguments on the `dsarch-archived` subparser."""
    parser.add_argument("-g", "--group-json", required=True,
                        help="Group settings JSON from 'gdexws create-group'")
    parser.add_argument("-i", "--dataset-id", required=True,
                        help="Dataset ID, e.g. d430681")
    # same names and choices as exchange-to-archive, so both steps take the same values
    parser.add_argument("--storage", required=True, choices=tuple(STORAGE_LOCATIONS),
                        help="Archive the files were copied into: glade (/gdex/data/<dataset-id>, "
                             "dsarch location G) or object (Boreas, dsarch location O)")
    parser.add_argument("--bucket", default=DEFAULT_BUCKET,
                        help=f"Object storage bucket, --storage object only (default: {DEFAULT_BUCKET})")
    parser.add_argument("--backup-flag", default="D", choices=BACKUP_FLAGS,
                        help="B: backed up outside GDEX; D: disaster recovery only (default: D)")
    parser.add_argument("--data-access", default="B", choices=DATA_ACCESS,
                        help="B: both file lists; C: complete list only; F: facet/group list only (default: B)")
    # the help lists every format in file_format.FORMATS, so a new format shows up by itself
    looks_for = []
    for file_format in FORMATS:
        extensions = "/".join(file_format.extensions)
        if file_format.is_directory:
            extensions = extensions + " folders"
        looks_for.append(f"{file_format.name}: {extensions}")
    parser.add_argument("--data-format", required=True, nargs="+", type=str.lower,
                        choices=sorted(FILE_FORMATS), metavar="FORMAT",
                        help="Data format(s) of the files to register; each looks for its own "
                             "extensions (" + ", ".join(looks_for) + ")")
    parser.add_argument("--no-gatherxml", action="store_true",
                        help="Do not gather the XML metadata (-gx -rs); scm -rw all is then "
                             "not run either")
    parser.add_argument("--dry-run", action="store_true", help="Log the dsarch commands without running them "
                             "(the read-only dataset check still runs; dsarch must be on PATH)")


def run(args: argparse.Namespace) -> None:
    """Execute the tool with parsed arguments."""
    try:
        dsarch_archived(Path(args.group_json), args.dataset_id, args.storage, args.data_format,
                        bucket=args.bucket, backup_flag=args.backup_flag, data_access=args.data_access,
                        gatherxml=not args.no_gatherxml,
                        dry_run=args.dry_run, debug=args.debug)
    except DsarchArchivedError as exc:
        service_log(COMMAND_NAME, "ERROR", str(exc), group_json=args.group_json,
                    dataset_id=args.dataset_id)
        sys.exit(1)
