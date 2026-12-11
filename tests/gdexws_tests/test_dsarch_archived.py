import argparse
import json
import shlex
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from gdexws import cli
from gdexws.tools import dsarch_archived as da
from gdexws.tools.dsarch_archived import DsarchArchivedError, dsarch_archived

DSID = "d430681"
NC4 = ["netcdf4"]


@pytest.fixture(autouse=True)
def log():
    """Capture service_log calls instead of writing the jsonl log."""
    with patch.object(da, "service_log") as mock:
        yield mock


@pytest.fixture(autouse=True)
def inputdir(tmp_path):
    """dsarch input files go to a temporary folder instead of DSARCH_INPUTFILE_DIR."""
    folder = tmp_path / "dsarch_inputfiles"
    folder.mkdir()
    with patch.object(da, "DSARCH_INPUTFILE_DIR", folder):
        yield folder


# tools a test leaves off PATH; the which fixture finds every other tool as /bin/<name>
MISSING_TOOLS = set()


def _fake_which(name):
    if name in MISSING_TOOLS:
        return None
    return f"/bin/{name}"


@pytest.fixture(autouse=True)
def which():
    """dsarch and scm are found on PATH (as /bin/<name>) unless a test adds them to MISSING_TOOLS."""
    MISSING_TOOLS.clear()
    with patch.object(da.shutil, "which", side_effect=_fake_which) as mock:
        yield mock
    MISSING_TOOLS.clear()


@pytest.fixture
def archive(tmp_path):
    """Temporary /gdex/data stand-in holding runA and runB files for DSID."""
    root = tmp_path / "gdexdata"
    dataset = root / DSID
    for rel in ["runA/diag.1.nc", "runA/diag.2.nc", "runA/hist.1.nc", "runB/diag.1.nc"]:
        (dataset / rel).parent.mkdir(parents=True, exist_ok=True)
        (dataset / rel).touch()
    with patch.object(da, "GLADE_DIR", root):
        yield dataset


class FakeDsarch:
    """Stands in for subprocess.run: records dsarch argument lists and input files."""

    def __init__(self, existing_groups=(), fail_on=None, dataset_exists=True, gd_result=None):
        self.commands = []
        self.inputfiles = []
        self.existing_groups = existing_groups
        self.fail_on = fail_on
        self.dataset_exists = dataset_exists
        self.gd_result = gd_result  # (returncode, stdout, stderr) to override -gd

    def __call__(self, command, **kwargs):
        # command is ["/bin/dsarch" or "/bin/scm", <args>...], run without a shell;
        # it is recorded as ["dsarch" or "scm", <args>...]
        assert command[0] in ("/bin/dsarch", "/bin/scm")
        args = [command[0].split("/")[-1], *command[1:]]
        dsarch_part = shlex.join(args) + " "
        self.commands.append(args)
        if "-if" in args:
            self.inputfiles.append(Path(args[args.index("-if") + 1]).read_text().splitlines())
        if "-gd" in args:
            if self.gd_result is not None:
                return subprocess.CompletedProcess(command, *self.gd_result)
            if self.dataset_exists:
                return subprocess.CompletedProcess(command, 0, "", "")
            dsid = args[args.index("-ds") + 1]
            message = f"ABORTS host dsarch -gd -ds {dsid}\n{dsid} not exists in RDADB!; Exit 1"
            return subprocess.CompletedProcess(command, 1, "", message)
        if "-gg" in args:
            group_index = args[args.index("-gi") + 1]
            if group_index in self.existing_groups:
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 1, "", "no group")
        if self.fail_on and self.fail_on in dsarch_part:
            return subprocess.CompletedProcess(command, 1, "", "boom")
        return subprocess.CompletedProcess(command, 0, "", "")

    def with_flag(self, flag):
        found = []
        for args in self.commands:
            if flag in args:
                found.append(args)
        return found


@pytest.fixture
def dsarch():
    fake = FakeDsarch()
    with patch.object(da.subprocess, "run", side_effect=fake):
        yield fake


def _group(index, name, patterns, parent=0):
    return {"group_index": index, "group_name": f"{name}_gidx_{index}", "parent_index": parent,
            "title": f"Group {index} - {name}", "web_path": name, "save_path": name,
            "file_pattern": patterns}


def _json(tmp_path, groups=None) -> Path:
    if groups is None:
        groups = {"runA": _group(1, "runA", ["runA/diag.*.nc"]),
                  "runB": _group(2, "runB", ["runB/*"])}
    path = tmp_path / "groups.json"
    path.write_text(json.dumps(groups))
    return path


class TestRegister:
    def test_store_folder_not_walked(self, archive, tmp_path, dsarch):
        (archive / "runA/store.zarr/t").mkdir(parents=True)
        (archive / "runA/store.zarr/t/chunk.nc").touch()
        groups = {"runA": _group(1, "runA", ["runA/*", "runA/*/*", "runA/*/*/*"])}
        registered = dsarch_archived(_json(tmp_path, groups), DSID, "glade", NC4 + ["zarr"])
        assert registered == ["runA/diag.1.nc", "runA/diag.2.nc", "runA/hist.1.nc", "runA/store.zarr"]
        assert da._list_glade(archive).get("runA/store.zarr/t") is None


    def test_sets_dataset_groups_and_webfiles(self, archive, tmp_path, dsarch):
        registered = dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert registered == ["runA/diag.1.nc", "runA/diag.2.nc", "runB/diag.1.nc"]
        assert dsarch.commands[1] == ["dsarch", "-sd", "-ds", DSID, "-bf", "D", "-da", "B", "-lc", "G"]
        assert dsarch.with_flag("-sg")[0] == [
            "dsarch", DSID, "-sg", "-gi", "1", "-pi", "0", "-gn", "runA_gidx_1",
            "-ti", "Group 1 - runA", "-sp", "runA", "-wp", "runA"]
        assert dsarch.inputfiles == [
            [f"Dataset<=>{DSID}", "WebFile<:>GroupIndex<:>DataFormat<:>",
             "runA/diag.1.nc<:>1<:>hdf5nc4<:>", "runA/diag.2.nc<:>1<:>hdf5nc4<:>"],
            [f"Dataset<=>{DSID}", "WebFile<:>GroupIndex<:>DataFormat<:>",
             "runB/diag.1.nc<:>2<:>hdf5nc4<:>"],
        ]
        sw = dsarch.with_flag("-sw")[0]
        assert sw[:6] == ["dsarch", DSID, "-sw", "-gx", "-rs", "-if"]
        assert sw[-2:] == ["-wt", "D"]
        assert Path(sw[6]).name.startswith(f"{DSID}.")

    def test_input_file_removed(self, archive, tmp_path, dsarch, inputdir):
        dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        for args in dsarch.with_flag("-if"):
            input_file = Path(args[args.index("-if") + 1])
            assert input_file.parent == inputdir
            assert not input_file.exists()
        assert list(inputdir.iterdir()) == []

    def test_input_folder_missing_fails_group(self, archive, tmp_path, dsarch, inputdir):
        inputdir.rmdir()
        with pytest.raises(DsarchArchivedError, match="2 group"):
            dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert dsarch.with_flag("-sw") == []

    def test_input_file_readable_by_gdexdata(self, archive, tmp_path):
        modes = []

        def fake_run(command, **kwargs):
            if "-if" in command:
                modes.append(Path(command[command.index("-if") + 1]).stat().st_mode & 0o777)
            if "-gg" in command:
                return subprocess.CompletedProcess(command, 1, "", "no group")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(da.subprocess, "run", side_effect=fake_run):
            dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert modes == [0o644, 0o644]

    def test_input_file_not_writable_fails_group(self, archive, tmp_path, dsarch):
        with patch.object(da.tempfile, "NamedTemporaryFile", side_effect=PermissionError("denied")):
            with pytest.raises(DsarchArchivedError, match="2 group"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert dsarch.with_flag("-sw") == []

    def test_existing_group_not_created(self, archive, tmp_path):
        fake = FakeDsarch(existing_groups=("1",))
        with patch.object(da.subprocess, "run", side_effect=fake):
            dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        created = []
        for args in fake.with_flag("-sg"):
            created.append(args[args.index("-gi") + 1])
        assert created == ["2"]

    def test_group_without_pattern_only_created(self, archive, tmp_path, dsarch):
        groups = {"top": _group(1, "top", None), "runA": _group(2, "runA", ["runA/diag.*.nc"], parent=1)}
        registered = dsarch_archived(_json(tmp_path, groups), DSID, "glade", NC4)
        assert len(dsarch.with_flag("-sg")) == 2
        assert len(dsarch.with_flag("-sw")) == 1
        assert registered == ["runA/diag.1.nc", "runA/diag.2.nc"]

    def test_options(self, archive, tmp_path, dsarch):
        dsarch_archived(_json(tmp_path), DSID, "glade", ["netcdf3"], backup_flag="B", data_access="C",
                        gatherxml=False)
        assert dsarch.commands[1] == ["dsarch", "-sd", "-ds", DSID, "-bf", "B", "-da", "C", "-lc", "G"]
        sw = dsarch.with_flag("-sw")[0]
        assert "-gx" not in sw
        assert dsarch.inputfiles[0][2] == "runA/diag.1.nc<:>1<:>cfnetcdf<:>"

    def test_exclude_and_duplicates(self, archive, tmp_path, dsarch):
        group = _group(1, "runA", ["runA/*.nc", "runA/diag.*.nc"])
        group["exclude_pattern"] = ["hist.*"]
        registered = dsarch_archived(_json(tmp_path, {"runA": group}), DSID, "glade", NC4)
        assert registered == ["runA/diag.1.nc", "runA/diag.2.nc"]

    def test_other_format_skipped(self, archive, tmp_path, dsarch):
        (archive / "runA/notes.txt").touch()
        (archive / "runA/table.csv").touch()
        registered = dsarch_archived(_json(tmp_path, {"runA": _group(1, "runA", ["runA/*"])}), DSID, "glade", NC4)
        assert "runA/notes.txt" not in registered
        assert "runA/table.csv" not in registered

    def test_several_formats(self, archive, tmp_path, dsarch):
        (archive / "runA/table.csv").touch()
        (archive / "runA/extra.nc4").touch()
        (archive / "runA/store.zarr/.zattrs").parent.mkdir()
        (archive / "runA/store.zarr/.zattrs").touch()
        (archive / "runA/plain_folder").mkdir()
        registered = dsarch_archived(_json(tmp_path, {"runA": _group(1, "runA", ["runA/*"])}), DSID, "glade",
                                     ["netcdf4", "CSV", "zarr"])
        assert registered == ["runA/diag.1.nc", "runA/diag.2.nc", "runA/extra.nc4", "runA/hist.1.nc",
                              "runA/store.zarr", "runA/table.csv"]
        assert dsarch.inputfiles[0][2:] == [
            "runA/diag.1.nc<:>1<:>hdf5nc4<:>", "runA/diag.2.nc<:>1<:>hdf5nc4<:>",
            "runA/extra.nc4<:>1<:>hdf5nc4<:>", "runA/hist.1.nc<:>1<:>hdf5nc4<:>",
            "runA/store.zarr<:>1<:>zarr<:>", "runA/table.csv<:>1<:>csv<:>"]

    def test_zarr_only_takes_folders(self, archive, tmp_path, dsarch):
        (archive / "runA/file.zarr").touch()
        with pytest.raises(DsarchArchivedError, match="No archived files"):
            dsarch_archived(_json(tmp_path, {"runA": _group(1, "runA", ["runA/*"])}), DSID, "glade", ["zarr"])

    def test_symlink_skipped(self, archive, tmp_path, dsarch):
        (archive / "runA/link.nc").symlink_to(archive / "runA/diag.1.nc")
        registered = dsarch_archived(_json(tmp_path, {"runA": _group(1, "runA", ["runA/*.nc"])}), DSID, "glade", NC4)
        assert "runA/link.nc" not in registered

    def test_dry_run_only_checks_dataset(self, archive, tmp_path, dsarch):
        """A dry run runs the read-only dsarch -gd and nothing else."""
        registered = dsarch_archived(_json(tmp_path), DSID, "glade", NC4, dry_run=True)
        assert dsarch.commands == [["dsarch", "-gd", "-ds", DSID]]
        assert len(registered) == 3

    def test_dry_run_missing_dataset_fails(self, archive, tmp_path):
        fake = FakeDsarch(dataset_exists=False)
        with patch.object(da.subprocess, "run", side_effect=fake):
            with pytest.raises(DsarchArchivedError, match="does not exist"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4, dry_run=True)
        assert fake.commands == [["dsarch", "-gd", "-ds", DSID]]

    def test_dry_run_needs_dsarch_on_path(self, archive, tmp_path):
        MISSING_TOOLS.add("dsarch")
        with patch.object(da.subprocess, "run") as run:
            with pytest.raises(DsarchArchivedError, match="not found on PATH"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4, dry_run=True)
        run.assert_not_called()

    def test_missing_dataset_errors_out(self, archive, tmp_path, log):
        """A dataset not in dsarch stops the run before -sd; nothing is changed."""
        fake = FakeDsarch(dataset_exists=False)
        with patch.object(da.subprocess, "run", side_effect=fake):
            with pytest.raises(DsarchArchivedError, match=f"Dataset {DSID} does not exist"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert fake.commands == [["dsarch", "-gd", "-ds", DSID]]

    def test_existing_dataset_warns(self, archive, tmp_path, log):
        fake = FakeDsarch(dataset_exists=True)
        with patch.object(da.subprocess, "run", side_effect=fake):
            dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        warnings = []
        for call in log.call_args_list:
            if call.args[1] == "WARNING" and "already exists in dsarch" in call.args[2]:
                warnings.append(call)
        assert len(warnings) == 1
        assert f"belongs to {DSID}" in warnings[0].args[2]
        assert fake.commands[0] == ["dsarch", "-gd", "-ds", DSID]
        assert len(fake.with_flag("-sw")) == 2  # still proceeds

    def test_title_with_spaces_is_one_argument(self, archive, tmp_path, dsarch):
        dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        create = dsarch.with_flag("-sg")[0]
        assert create[create.index("-ti") + 1] == "Group 1 - runA"


class TestFailures:
    def test_set_dataset_failure_stops(self, archive, tmp_path):
        fake = FakeDsarch(fail_on="-sd")
        with patch.object(da.subprocess, "run", side_effect=fake):
            with pytest.raises(DsarchArchivedError, match="metadata manager"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert len(fake.commands) == 2  # -gd, -sd

    def test_dataset_check_unknown_failure_stops(self, archive, tmp_path):
        fake = FakeDsarch(gd_result=(2, "", "cannot connect to RDADB"))
        with patch.object(da.subprocess, "run", side_effect=fake):
            with pytest.raises(DsarchArchivedError, match="cannot connect"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert fake.commands == [["dsarch", "-gd", "-ds", DSID]]

    def test_one_group_fails_others_continue(self, archive, tmp_path):
        fake = FakeDsarch(fail_on="-gi 1 ")
        with patch.object(da.subprocess, "run", side_effect=fake):
            with pytest.raises(DsarchArchivedError, match="1 group"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert len(fake.with_flag("-sw")) == 1  # runB still set

    def test_sw_failure(self, archive, tmp_path):
        fake = FakeDsarch(fail_on="-sw")
        with patch.object(da.subprocess, "run", side_effect=fake):
            with pytest.raises(DsarchArchivedError, match="2 group"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)

    def test_sw_input_file_deleted_on_success(self, inputdir, dsarch):
        ok = da._set_group_webfiles("/bin/dsarch", DSID, "runA", 1, [("runA/diag.1.nc", "hdf5nc4")],
                                    False, False, False)
        assert ok
        assert len(dsarch.inputfiles) == 1
        assert list(inputdir.iterdir()) == []

    def test_sw_input_file_location_logged(self, inputdir, dsarch, log):
        da._set_group_webfiles("/bin/dsarch", DSID, "runA", 1, [("runA/diag.1.nc", "hdf5nc4")],
                               False, False, False)
        wrote = []
        for call in log.call_args_list:
            if call.args[1] == "INFO" and call.args[2] == "Wrote dsarch input file":
                wrote.append(call)
        assert len(wrote) == 1
        listing = Path(dsarch.commands[0][dsarch.commands[0].index("-if") + 1])
        assert wrote[0].kwargs["inputfile"] == str(listing)
        assert listing.parent == inputdir

    def test_sw_input_file_kept_on_failure(self, inputdir, log):
        fake = FakeDsarch(fail_on="-sw")
        with patch.object(da.subprocess, "run", side_effect=fake):
            ok = da._set_group_webfiles("/bin/dsarch", DSID, "runA", 1,
                                        [("runA/diag.1.nc", "hdf5nc4")], False, False, False)
        assert not ok
        kept = list(inputdir.iterdir())
        assert len(kept) == 1
        assert kept[0].read_text().splitlines()[2] == "runA/diag.1.nc<:>1<:>hdf5nc4<:>"
        assert log.call_args.args[1] == "ERROR"
        assert log.call_args.kwargs["inputfile"] == str(kept[0])
        assert log.call_args.kwargs["command_line_failed"] == (
            f"/bin/dsarch {DSID} -sw -if {kept[0]} -wt D")

    def test_sw_input_file_kept_when_dsarch_cannot_start(self, inputdir):
        with patch.object(da.subprocess, "run", side_effect=OSError("no such file")):
            ok = da._set_group_webfiles("/bin/dsarch", DSID, "runA", 1,
                                        [("runA/diag.1.nc", "hdf5nc4")], False, False, False)
        assert not ok
        assert len(list(inputdir.iterdir())) == 1

    def test_nothing_matched(self, archive, tmp_path, dsarch):
        with pytest.raises(DsarchArchivedError, match="No archived files"):
            dsarch_archived(_json(tmp_path, {"runA": _group(1, "runA", ["runA/none*"])}), DSID, "glade", NC4)

    def test_pattern_escaping_fails_group(self, archive, tmp_path, dsarch):
        with pytest.raises(DsarchArchivedError, match="1 group"):
            dsarch_archived(_json(tmp_path, {"runA": _group(1, "runA", ["../x/*"])}), DSID, "glade", NC4)

    def test_missing_group_key(self, archive, tmp_path, dsarch):
        group = _group(1, "runA", ["runA/*"])
        del group["title"]
        with pytest.raises(DsarchArchivedError, match="1 group"):
            dsarch_archived(_json(tmp_path, {"runA": group}), DSID, "glade", NC4)

    @pytest.mark.parametrize("dsid", ["430681", "d43068", "x430681"])
    def test_bad_dataset_id(self, tmp_path, dsid):
        with pytest.raises(DsarchArchivedError, match="Dataset ID"):
            dsarch_archived(tmp_path / "g.json", dsid, "glade", NC4)

    @pytest.mark.parametrize("formats, message", [
        (["grib"], "Unknown data format"),
        ([], "At least one"),
        (["netcdf3", "netcdf4"], "both look for '.nc'"),
    ])
    def test_bad_data_format(self, archive, tmp_path, dsarch, formats, message):
        with pytest.raises(DsarchArchivedError, match=message):
            dsarch_archived(_json(tmp_path), DSID, "glade", formats)
        assert dsarch.commands == []

    def test_missing_archive_folder(self, archive, tmp_path):
        with pytest.raises(DsarchArchivedError, match="Archive folder"):
            dsarch_archived(_json(tmp_path), "d999999", "glade", NC4)

    def test_dsarch_not_on_path(self, archive, tmp_path):
        MISSING_TOOLS.add("dsarch")
        with patch.object(da.subprocess, "run") as run:
            with pytest.raises(DsarchArchivedError, match="'dsarch' was not found"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        run.assert_not_called()

    def test_bad_json(self, archive, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{")
        with pytest.raises(DsarchArchivedError, match="Could not read"):
            dsarch_archived(bad, DSID, "glade", NC4)


SCM = ["scm", "-d", DSID, "-rw", "all"]


class TestScmRefresh:
    """scm -d <dsid> -rw all runs once, after every dsarch -sw, only with -gx -rs."""

    def test_runs_once_after_all_sw_with_gatherxml(self, archive, tmp_path, dsarch):
        dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        sw_commands = dsarch.with_flag("-sw")
        assert len(sw_commands) == 2
        for args in sw_commands:
            assert "-gx" in args and "-rs" in args
        assert dsarch.commands.count(SCM) == 1
        assert dsarch.commands[-1] == SCM  # after every -sw

    def test_not_run_without_gatherxml(self, archive, tmp_path, dsarch):
        dsarch_archived(_json(tmp_path), DSID, "glade", NC4, gatherxml=False)
        for args in dsarch.with_flag("-sw"):
            assert "-gx" not in args
        assert SCM not in dsarch.commands

    def test_scm_not_needed_on_path_without_gatherxml(self, archive, tmp_path, dsarch):
        MISSING_TOOLS.add("scm")
        assert dsarch_archived(_json(tmp_path), DSID, "glade", NC4, gatherxml=False)

    def test_scm_missing_fails_before_dsarch_runs(self, archive, tmp_path, dsarch):
        MISSING_TOOLS.add("scm")
        with pytest.raises(DsarchArchivedError, match="'scm' was not found on PATH"):
            dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert dsarch.commands == []

    def test_dry_run_does_not_run_scm(self, archive, tmp_path, dsarch, log):
        dsarch_archived(_json(tmp_path), DSID, "glade", NC4, dry_run=True)
        assert dsarch.commands == [["dsarch", "-gd", "-ds", DSID]]
        dry = []
        for call in log.call_args_list:
            if call.args[2] == "Dry run: would run command /bin/scm -d d430681 -rw all":
                dry.append(call)
        assert len(dry) == 1

    def test_scm_failure_fails_run(self, archive, tmp_path, log):
        fake = FakeDsarch(fail_on="scm -d")
        with patch.object(da.subprocess, "run", side_effect=fake):
            with pytest.raises(DsarchArchivedError, match=f"scm -d {DSID} -rw all failed"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert len(fake.with_flag("-sw")) == 2  # web files were still set
        errors = []
        for call in log.call_args_list:
            if call.args[1] == "ERROR" and call.args[2] == "scm -rw failed":
                errors.append(call)
        assert len(errors) == 1
        assert errors[0].kwargs["command_line_failed"] == f"/bin/scm -d {DSID} -rw all"

    def test_runs_for_the_groups_that_succeeded(self, archive, tmp_path):
        fake = FakeDsarch(fail_on="-gi 1 ")  # runA fails, runB is set
        with patch.object(da.subprocess, "run", side_effect=fake):
            with pytest.raises(DsarchArchivedError, match="1 group"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)
        assert fake.commands[-1] == SCM

    def test_group_and_scm_failures_both_reported(self, archive, tmp_path):
        fake = FakeDsarch(fail_on="-gi 1 ")
        original = fake.__call__

        def fail_scm_too(command, **kwargs):
            if command[0] == "/bin/scm":
                fake.commands.append(["scm", *command[1:]])
                return subprocess.CompletedProcess(command, 1, "", "scm boom")
            return original(command, **kwargs)

        with patch.object(da.subprocess, "run", side_effect=fail_scm_too):
            with pytest.raises(DsarchArchivedError, match="1 group.*scm -rw also failed"):
                dsarch_archived(_json(tmp_path), DSID, "glade", NC4)

    def test_not_run_when_nothing_was_set(self, archive, tmp_path, dsarch):
        with pytest.raises(DsarchArchivedError, match="No archived files"):
            dsarch_archived(_json(tmp_path, {"runA": _group(1, "runA", ["runA/none*"])}),
                            DSID, "glade", NC4)
        assert SCM not in dsarch.commands


class FakeS3:
    """Stands in for the boreas client: list_objects_v2 pages over a fixed key list.

    With ``Delimiter="/"`` keys below the next ``/`` are rolled up into
    ``CommonPrefixes``, as S3 does.
    """

    def __init__(self, keys, page_size=2, error=None):
        self.keys = keys
        self.page_size = page_size
        self.error = error
        self.calls = []

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix, Delimiter=None):
        self.calls.append((Bucket, Prefix))
        if self.error:
            raise self.error
        contents = []
        prefixes = []
        for key in self.keys:
            if not key.startswith(Prefix):
                continue
            rest = key[len(Prefix):]
            if Delimiter and Delimiter in rest:
                common = Prefix + rest.split(Delimiter)[0] + Delimiter
                if common not in prefixes:
                    prefixes.append(common)
                continue
            contents.append({"Key": key})
        if not contents and not prefixes:
            yield {}
            return
        # one page per page_size objects; the prefixes come on the first page
        pages = []
        for start in range(0, max(len(contents), 1), self.page_size):
            pages.append({"Contents": contents[start:start + self.page_size]})
        prefix_list = []
        for common in prefixes:
            prefix_list.append({"Prefix": common})
        pages[0]["CommonPrefixes"] = prefix_list
        for page in pages:
            yield page

    def listed_prefixes(self):
        listed = []
        for _, prefix in self.calls:
            listed.append(prefix)
        return sorted(listed)


OBJECT_KEYS = [f"{DSID}/runA/diag.1.nc", f"{DSID}/runA/diag.2.nc", f"{DSID}/runA/hist.1.nc",
               f"{DSID}/runA/out/deep.nc", f"{DSID}/runA/.hidden.nc", f"{DSID}/runB/diag.1.nc",
               f"{DSID}/runB/table.csv", f"{DSID}/runB/store.zarr/.zattrs",
               f"{DSID}/runB/store.zarr/t/0.0", "d000001/runA/other.nc"]


@pytest.fixture
def s3():
    fake = FakeS3(OBJECT_KEYS)
    with patch.object(da, "s3_client", return_value=fake):
        yield fake


class TestObjectStorage:
    def test_sets_location_and_webfiles(self, tmp_path, s3, dsarch):
        registered = dsarch_archived(_json(tmp_path), DSID, "object", NC4, bucket="my-bucket")
        for bucket, _ in s3.calls:
            assert bucket == "my-bucket"
        # runB/* also matches the csv file and the zarr folder, which are other formats
        assert registered == ["runA/diag.1.nc", "runA/diag.2.nc", "runB/diag.1.nc"]
        assert dsarch.commands[1] == ["dsarch", "-sd", "-ds", DSID, "-bf", "D", "-da", "B", "-lc", "O"]
        assert dsarch.inputfiles[0][2:] == ["runA/diag.1.nc<:>1<:>hdf5nc4<:>",
                                            "runA/diag.2.nc<:>1<:>hdf5nc4<:>"]

    def test_default_bucket(self, tmp_path, s3, dsarch):
        dsarch_archived(_json(tmp_path), DSID, "object", NC4)
        assert s3.calls[0] == ("gdex-data", f"{DSID}/")

    def test_store_prefix_not_opened(self, tmp_path, s3, dsarch):
        groups = {"runB": _group(2, "runB", ["runB/*", "runB/*/*", "runB/*/*/*"])}
        registered = dsarch_archived(_json(tmp_path, groups), DSID, "object", NC4 + ["zarr"])
        # the store is one web file; nothing below it is listed or registered
        assert registered == ["runB/diag.1.nc", "runB/store.zarr"]
        assert s3.listed_prefixes() == [f"{DSID}/", f"{DSID}/runA/", f"{DSID}/runA/out/", f"{DSID}/runB/"]

    def test_star_does_not_cross_folders_or_match_hidden(self, tmp_path, s3, dsarch):
        groups = {"runA": _group(1, "runA", ["runA/*.nc"])}
        registered = dsarch_archived(_json(tmp_path, groups), DSID, "object", NC4)
        assert registered == ["runA/diag.1.nc", "runA/diag.2.nc", "runA/hist.1.nc"]

    def test_several_formats_and_zarr_prefix(self, tmp_path, s3, dsarch):
        groups = {"runB": _group(2, "runB", ["runB/*"])}
        registered = dsarch_archived(_json(tmp_path, groups), DSID, "object", ["netcdf4", "csv", "zarr"])
        assert registered == ["runB/diag.1.nc", "runB/store.zarr", "runB/table.csv"]
        assert dsarch.inputfiles[0][2:] == ["runB/diag.1.nc<:>2<:>hdf5nc4<:>",
                                            "runB/store.zarr<:>2<:>zarr<:>",
                                            "runB/table.csv<:>2<:>csv<:>"]

    def test_exclude(self, tmp_path, s3, dsarch):
        group = _group(1, "runA", ["runA/*.nc"])
        group["exclude_pattern"] = ["hist.*"]
        registered = dsarch_archived(_json(tmp_path, {"runA": group}), DSID, "object", NC4)
        assert registered == ["runA/diag.1.nc", "runA/diag.2.nc"]

    def test_glade_folder_not_needed(self, tmp_path, s3, dsarch):
        with patch.object(da, "GLADE_DIR", tmp_path / "missing"):
            assert dsarch_archived(_json(tmp_path), DSID, "object", NC4)

    def test_dry_run_lists_but_only_checks_dataset(self, tmp_path, s3, dsarch):
        registered = dsarch_archived(_json(tmp_path), DSID, "object", NC4, dry_run=True)
        assert dsarch.commands == [["dsarch", "-gd", "-ds", DSID]]
        assert len(registered) == 3

    def test_no_objects(self, tmp_path, dsarch):
        with patch.object(da, "s3_client", return_value=FakeS3([])):
            with pytest.raises(DsarchArchivedError, match="No objects under gdex-data/d430681/"):
                dsarch_archived(_json(tmp_path), DSID, "object", NC4)
        assert dsarch.commands == []

    def test_list_error(self, tmp_path, dsarch):
        error = da.ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "ListObjectsV2")
        with patch.object(da, "s3_client", return_value=FakeS3(OBJECT_KEYS, error=error)):
            with pytest.raises(DsarchArchivedError, match="Could not list"):
                dsarch_archived(_json(tmp_path), DSID, "object", NC4)
        assert dsarch.commands == []

    def test_bad_storage(self, tmp_path):
        with pytest.raises(DsarchArchivedError, match="storage must be"):
            dsarch_archived(_json(tmp_path), DSID, "s3", NC4)


@pytest.mark.parametrize("pattern, path, expected", [
    ("runA/*.nc", "runA/diag.1.nc", True),
    ("runA/*.nc", "runA/out/diag.1.nc", False),
    ("runA/*/*.nc", "runA/out/diag.1.nc", True),
    ("runA/*", "runA/.hidden", False),
    ("runA/.*", "runA/.hidden", True),
    ("runA/diag.[12].nc", "runA/diag.2.nc", True),
    ("runA/*.NC", "runA/diag.1.nc", False),
])
def test_glob_match(pattern, path, expected):
    assert da._glob_match(pattern, path) is expected


class TestCli:
    def _run(self, *argv):
        parser = argparse.ArgumentParser()
        parser.add_argument("--debug", action="store_true")
        da.add_arguments(parser)
        args = parser.parse_args(list(argv))
        with patch.object(da, "dsarch_archived") as mock:
            da.run(args)
        return mock

    def test_object_storage_and_bucket(self):
        mock = self._run("-g", "G", "-i", DSID, "--storage", "object", "--bucket", "b",
                         "--data-format", "netcdf4")
        mock.assert_called_once_with(Path("G"), DSID, "object", ["netcdf4"], bucket="b",
                                     backup_flag="D", data_access="B", gatherxml=True,
                                     dry_run=False, debug=False)

    def test_default_bucket(self):
        mock = self._run("-g", "G", "-i", DSID, "--storage", "glade", "--data-format", "csv")
        assert mock.call_args.kwargs["bucket"] == "gdex-data"

    @pytest.mark.parametrize("argv", [
        ["-g", "G", "-i", DSID, "--data-format", "netcdf4"],                     # --storage missing
        ["-g", "G", "-i", DSID, "--storage", "s3", "--data-format", "netcdf4"],  # not a choice
    ])
    def test_bad_storage_argument(self, argv):
        with pytest.raises(SystemExit):
            self._run(*argv)

    def test_no_short_form_for_data_format(self):
        """-f is reserved for single-file tools (see DEVELOPER_GUIDE.md)."""
        with pytest.raises(SystemExit):
            self._run("-g", "G", "-i", DSID, "--storage", "glade", "-f", "netcdf4")

    def test_same_storage_options_as_exchange_to_archive(self):
        from gdexws.tools import exchange_to_archive as eta
        options = {}
        for module in (da, eta):
            parser = argparse.ArgumentParser()
            module.add_arguments(parser)
            found = {}
            for action in parser._actions:
                if action.dest in ("storage", "bucket"):
                    found[action.dest] = (action.option_strings, action.choices, action.default,
                                          action.required)
            options[module.COMMAND_NAME] = found
        assert options["dsarch-archived"] == options["exchange-to-archive"]


def test_cli_registered():
    assert "dsarch-archived" in cli.discover()
