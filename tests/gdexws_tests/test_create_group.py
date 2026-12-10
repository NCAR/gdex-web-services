import json
from pathlib import Path
from unittest.mock import patch

import pytest

from gdexws import cli
from gdexws.tools import create_group as cg
from gdexws.tools.create_group import CreateGroupError, create_group
from gdexws.utils import auto_group_creation as agc
from gdexws.utils.auto_group_creation import is_excluded


@pytest.fixture(autouse=True)
def log():
    """Capture service_log calls instead of writing the jsonl log."""
    with patch.object(cg, "service_log") as mock:
        yield mock


@pytest.fixture(autouse=True)
def agc_log():
    """Capture the service_log calls made inside auto_group_creation.create()."""
    with patch.object(agc, "service_log") as mock:
        yield mock


def _make_tree(root: Path, rel_files):
    """Create empty files at the given paths relative to ``root``."""
    for rel in rel_files:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()


def _out(tmp_path: Path, name: str = "out") -> Path:
    """Create and return an output directory for create_group."""
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    return d


def _settings(out_dir: Path) -> Path:
    """The settings file create_group writes in ``out_dir``."""
    return out_dir / "group_settings.json"


def _indices(out_dir: Path) -> dict:
    """Return {group_key: group_index} from the settings JSON saved in ``out_dir``."""
    return {k: v["group_index"] for k, v in json.loads(_settings(out_dir).read_text()).items()}


@pytest.fixture
def source(tmp_path):
    """Source with two branching runs: runA, runB."""
    src = tmp_path / "src"
    _make_tree(src, ["runA/diag.1.nc", "runA/hist.1.nc", "runB/diag.1.nc"])
    return src


class TestFreshRun:
    def test_one_group_per_branch_sorted_from_1(self, source, tmp_path):
        out = _out(tmp_path, "groups")
        groups = create_group(source, out)
        assert _indices(out) == {"runA": 1, "runB": 2}
        assert json.loads(_settings(out).read_text()) == groups
        assert groups["runA"]["parent_index"] == 0
        assert groups["runA"]["group_name"] == "runA_gidx_1"

    def test_default_include_is_every_file(self, source, tmp_path):
        groups = create_group(source, _out(tmp_path, "groups"))
        assert groups["runA"]["file_pattern"] == ["runA/*"]

    def test_include_patterns(self, source, tmp_path):
        groups = create_group(source, _out(tmp_path, "groups"), include=["diag.*.nc", "hist.*.nc"])
        assert groups["runA"]["file_pattern"] == ["runA/diag.*.nc", "runA/hist.*.nc"]
        assert groups["runA"]["webfile_pattern"] == ["runA/diag.*.nc", "runA/hist.*.nc"]

    def test_nested_branch_chains_parent_index(self, tmp_path):
        src = tmp_path / "src"
        _make_tree(src, ["a/x/f.nc", "a/y/f.nc", "b/f.nc"])
        groups = create_group(src, _out(tmp_path, "groups"))
        assert {k: (v["group_index"], v["parent_index"]) for k, v in groups.items()} == {
            "a": (1, 0), "b": (2, 0), "a_x": (3, 1), "a_y": (4, 1),
        }

    def test_single_child_dir_is_not_a_new_group(self, tmp_path):
        """runA/out holds the files; it is runA's only subdir, so files join group runA."""
        src = tmp_path / "src"
        _make_tree(src, ["runA/out/f.nc", "runB/f.nc"])
        groups = create_group(src, _out(tmp_path, "groups"))
        assert set(groups) == {"runA", "runB"}
        assert groups["runA"]["file_pattern"] == ["runA/out/*"]

    def test_files_under_root_are_skipped_with_warning(self, source, tmp_path, agc_log):
        (source / "stray.nc").touch()
        groups = create_group(source, _out(tmp_path, "groups"))
        assert set(groups) == {"runA", "runB"}
        warnings = []
        for call in agc_log.call_args_list:
            if call.kwargs["level"] == "WARNING":
                warnings.append(call)
        assert len(warnings) == 1
        assert "directly under scan root" in warnings[0].kwargs["process_message"]

    def test_existing_output_is_overwritten_without_existing_json(self, source, tmp_path):
        out = _out(tmp_path, "groups")
        _settings(out).write_text(json.dumps({"old": {"group_index": 7}}))
        create_group(source, out)
        assert _indices(out) == {"runA": 1, "runB": 2}


class TestExistingDir:
    @pytest.fixture
    def first(self, source, tmp_path):
        """Directory holding the settings from a first run over runA/runB."""
        first_dir = _out(tmp_path, "first")
        create_group(source, first_dir)
        return first_dir

    def test_different_output_creates_new_file_and_keeps_old(self, source, tmp_path, first):
        before = _settings(first).read_text()
        _make_tree(source, ["runC/diag.1.nc"])
        out = _out(tmp_path, "second")

        create_group(source, out, existing_dir=first)

        assert _settings(out).exists()
        assert _indices(out) == {"runA": 1, "runB": 2, "runC": 3}
        assert _settings(first).read_text() == before  # old JSON untouched

    def test_same_dir_overwrites_old_file(self, source, first):
        _make_tree(source, ["runC/diag.1.nc"])

        create_group(source, first, existing_dir=first)

        assert _indices(first) == {"runA": 1, "runB": 2, "runC": 3}

    def test_existing_indices_win_over_sort_order(self, source, tmp_path, first):
        """A new dir that sorts first (0new) still gets the next index, not 1."""
        _make_tree(source, ["0new/f.nc"])
        out = _out(tmp_path, "second")
        create_group(source, out, existing_dir=first)
        assert _indices(out) == {"runA": 1, "runB": 2, "0new": 3}

    def test_new_index_follows_highest_existing(self, source, tmp_path):
        old = _out(tmp_path, "old")
        _settings(old).write_text(json.dumps({"legacy": {"group_index": 10,
                                                         "file_pattern": ["legacy/*"],
                                                         "webfile_pattern": ["legacy/*"]}}))
        out = _out(tmp_path, "new")
        create_group(source, out, existing_dir=old)
        assert _indices(out) == {"legacy": 10, "runA": 11, "runB": 12}

    def test_groups_missing_from_source_are_kept(self, source, tmp_path, first):
        import shutil
        shutil.rmtree(source / "runB")
        _make_tree(source, ["runC/f.nc"])
        out = _out(tmp_path, "second")
        create_group(source, out, existing_dir=first)
        assert _indices(out) == {"runA": 1, "runB": 2, "runC": 3}

    def test_existing_patterns_are_not_replaced(self, source, tmp_path, first):
        """file_pattern already set in the old JSON is kept even with new --include."""
        out = _out(tmp_path, "second")
        groups = create_group(source, out, existing_dir=first, include=["diag.*.nc"])
        assert groups["runA"]["file_pattern"] == ["runA/*"]

    @pytest.mark.parametrize("make_existing", [
        lambda tmp: tmp / "no_such_dir",   # directory missing
        lambda tmp: _out(tmp, "empty"),    # directory without group_settings.json
    ])
    def test_missing_existing_json_fails_and_writes_nothing(self, source, tmp_path, make_existing):
        out = _out(tmp_path, "groups")
        with pytest.raises(CreateGroupError, match="not found"):
            create_group(source, out, existing_dir=make_existing(tmp_path))
        assert not _settings(out).exists()

    def test_existing_dir_reads_group_settings_json_only(self, source, tmp_path):
        """Another JSON in the directory is ignored; group_settings.json is the one read."""
        old = _out(tmp_path, "old")
        (old / "other.json").write_text(json.dumps({"other": {"group_index": 50}}))
        _settings(old).write_text(json.dumps({"legacy": {"group_index": 10}}))
        out = _out(tmp_path, "new")
        create_group(source, out, existing_dir=old)
        assert _indices(out) == {"legacy": 10, "runA": 11, "runB": 12}


class TestOneGroup:
    def test_whole_source_is_one_group(self, tmp_path):
        src = tmp_path / "src"
        _make_tree(src, ["run/a.nc", "run/b.nc"])
        out = _out(tmp_path, "groups")
        groups = create_group(src, out, one_group=True)
        assert _indices(out) == {"run": 1}
        assert groups["run"]["file_pattern"] == ["run/*"]

    def test_descends_through_single_child_dirs(self, tmp_path):
        src = tmp_path / "src"
        _make_tree(src, ["outer/inner/a.nc"])
        groups = create_group(src, _out(tmp_path, "groups"), one_group=True)
        assert set(groups) == {"inner"}

    def test_several_subdirs_fail(self, source, tmp_path):
        with pytest.raises(CreateGroupError, match="Multiple subdirectories"):
            create_group(source, _out(tmp_path, "groups"), one_group=True)

    def test_existing_index_is_kept(self, tmp_path):
        src = tmp_path / "src"
        _make_tree(src, ["run/a.nc"])
        old = _out(tmp_path, "old")
        create_group(src, old, one_group=True)
        create_group(src, old, existing_dir=old, one_group=True)
        assert _indices(old) == {"run": 1}

    def test_new_group_follows_highest_existing(self, tmp_path):
        """A one-group source not in the old JSON is numbered after its highest index."""
        src = tmp_path / "src"
        _make_tree(src, ["run/a.nc"])
        old = _out(tmp_path, "old")
        _settings(old).write_text(json.dumps({"legacy": {"group_index": 4}}))
        out = _out(tmp_path, "new")
        create_group(src, out, existing_dir=old, one_group=True)
        assert _indices(out) == {"legacy": 4, "run": 5}


class TestExclude:
    @pytest.mark.parametrize("rel,patterns,expected", [
        ("runA/tmp/diag.1.nc", ["tmp"], True),           # folder name at any depth
        ("runA/tmp", ["tmp*"], True),
        ("runA/diag.1.log", ["*.log"], True),            # file name
        ("runA/scratch/x.nc", ["runA/scratch"], True),   # path from the source
        ("runB/scratch/x.nc", ["runA/scratch"], False),  # same name, other path
        ("runA/scratch/x.nc", ["scratch/x.nc"], False),  # paths start at the source
        ("runA/diag.1.nc", ["Diag*"], False),            # case-sensitive
        ("runA/diag.1.nc", [], False),
        ("runA/diag.1.nc", None, False),
    ])
    def test_is_excluded(self, rel, patterns, expected):
        assert is_excluded(rel, patterns) is expected

    def test_excluded_folder_is_not_a_group(self, tmp_path):
        src = tmp_path / "src"
        _make_tree(src, ["runA/f.nc", "runB/f.nc", "tmp/f.nc"])
        groups = create_group(src, _out(tmp_path, "groups"), exclude=["tmp"])
        assert set(groups) == {"runA", "runB"}

    def test_excluded_folder_does_not_count_as_a_branch(self, tmp_path):
        """runA holds out/ and scratch/; with scratch excluded runA has one child, so
        out/ joins group runA instead of becoming its own group."""
        src = tmp_path / "src"
        _make_tree(src, ["runA/out/f.nc", "runA/scratch/f.nc", "runB/f.nc"])
        without = create_group(src, _out(tmp_path, "a"))
        assert "runA_out" in without and "runA_scratch" in without
        groups = create_group(src, _out(tmp_path, "b"), exclude=["scratch"])
        assert set(groups) == {"runA", "runB"}
        assert groups["runA"]["file_pattern"] == ["runA/out/*"]

    def test_excluded_path_only(self, tmp_path):
        """'runA/scratch' leaves runB/scratch alone."""
        src = tmp_path / "src"
        _make_tree(src, ["runA/out/f.nc", "runA/scratch/f.nc", "runB/out/f.nc", "runB/scratch/f.nc"])
        groups = create_group(src, _out(tmp_path, "groups"), exclude=["runA/scratch"])
        assert "runA_scratch" not in groups
        assert "runB_scratch" in groups

    def test_excluded_files_do_not_warn_under_root(self, tmp_path, log):
        src = tmp_path / "src"
        _make_tree(src, ["runA/f.nc", "runB/f.nc", "README.txt"])
        create_group(src, _out(tmp_path, "groups"), exclude=["README*"])
        assert not [c for c in log.call_args_list if c.args[1] == "WARNING"]

    def test_patterns_saved_in_each_group(self, source, tmp_path):
        groups = create_group(source, _out(tmp_path, "groups"), exclude=["*.log", "tmp"])
        for group in groups.values():
            assert group["exclude_pattern"] == ["group_settings.json", "*.log", "tmp"]

    def test_no_exclude_saves_default(self, source, tmp_path):
        groups = create_group(source, _out(tmp_path, "groups"))
        for group in groups.values():
            assert group["exclude_pattern"] == ["group_settings.json"]

    def test_default_exclude_not_duplicated(self, source, tmp_path):
        groups = create_group(source, _out(tmp_path, "groups"), exclude=["group_settings.json"])
        assert groups["runA"]["exclude_pattern"] == ["group_settings.json"]

    def test_group_settings_json_in_source_is_skipped(self, tmp_path):
        """A group_settings.json at the source root is excluded, so it raises no warning
        and is never listed as a group file."""
        src = tmp_path / "src"
        _make_tree(src, ["run/a.nc", "run/group_settings.json"])
        groups = create_group(src, src, one_group=True)
        assert set(groups) == {"run"}
        assert groups["run"]["exclude_pattern"] == ["group_settings.json"]

    def test_existing_excludes_are_kept_and_merged(self, source, tmp_path):
        first = _out(tmp_path, "first")
        create_group(source, first, exclude=["*.log"])
        groups = create_group(source, _out(tmp_path, "second"), existing_dir=first,
                              exclude=["tmp"])
        assert groups["runA"]["exclude_pattern"] == ["group_settings.json", "*.log", "tmp"]

    def test_one_group_skips_excluded_folder(self, tmp_path):
        """With tmp excluded, src has a single folder left to descend into."""
        src = tmp_path / "src"
        _make_tree(src, ["run/a.nc", "tmp/x.nc"])
        groups = create_group(src, _out(tmp_path, "groups"), one_group=True, exclude=["tmp"])
        assert set(groups) == {"run"}
        assert groups["run"]["exclude_pattern"] == ["group_settings.json", "tmp"]


class TestAbsolutePaths:
    @pytest.mark.parametrize("which", ["source", "output", "existing"])
    def test_relative_path_is_rejected(self, source, tmp_path, monkeypatch, which):
        out = _out(tmp_path, "groups")
        monkeypatch.chdir(tmp_path)  # the relative paths would point at real dirs here
        create_group(source, _out(tmp_path, "old"))  # a real old/group_settings.json
        existing_dir = None
        if which == "source":
            args = (Path("src"), out)
            message = "Source must be an absolute path"
        elif which == "output":
            args = (source, Path("groups"))
            message = "Output must be an absolute path"
        else:
            args = (source, out)
            existing_dir = Path("old")
            message = "Existing directory must be an absolute path"
        with pytest.raises(CreateGroupError, match=message):
            create_group(*args, existing_dir=existing_dir)
        assert not _settings(out).exists()

    def test_relative_path_on_command_line_exits_1(self, source, tmp_path, monkeypatch, log):
        _out(tmp_path, "groups")
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit) as exc:
            with patch("sys.argv", ["gdexws", "create-group", "-s", "src", "-o", "groups"]):
                cli.main()
        assert exc.value.code == 1
        assert log.call_args.args[1] == "ERROR"


class TestErrors:
    def test_missing_source(self, tmp_path):
        with pytest.raises(CreateGroupError, match="not a directory"):
            create_group(tmp_path / "nope", _out(tmp_path, "groups"))

    def test_source_is_a_file(self, tmp_path):
        f = tmp_path / "file.nc"
        f.touch()
        with pytest.raises(CreateGroupError, match="not a directory"):
            create_group(f, _out(tmp_path, "groups"))

    def test_missing_output_dir(self, source, tmp_path):
        with pytest.raises(CreateGroupError, match="Output is not a directory"):
            create_group(source, tmp_path / "no_such_dir")

    def test_output_is_a_file(self, source, tmp_path):
        f = tmp_path / "groups.json"
        f.touch()
        with pytest.raises(CreateGroupError, match="Output is not a directory"):
            create_group(source, f)

    def test_unwritable_output(self, source, tmp_path):
        out = _out(tmp_path, "groups")
        _settings(out).mkdir()  # a directory where the file should go cannot be opened for writing
        with pytest.raises(CreateGroupError, match="Could not write"):
            create_group(source, out)


class TestMain:
    def _run(self, *argv):
        with patch("sys.argv", ["gdexws", "create-group", *argv]):
            cli.main()

    def test_success_writes_output(self, source, tmp_path):
        out = _out(tmp_path, "groups")
        self._run("--source", str(source), "--output", str(out), "--include", "diag.*.nc")
        assert _indices(out) == {"runA": 1, "runB": 2}

    @pytest.mark.parametrize("flags", [
        ["--source", "S", "--output", "O", "--existing-dir", "E", "--include", "a", "--include", "b",
         "--exclude", "x", "--exclude", "y", "--one-group"],
        ["-s", "S", "-o", "O", "-e", "E", "--include", "a", "--include", "b",
         "--exclude", "x", "--exclude", "y", "--one-group"],
    ])
    def test_options_reach_create_group(self, flags):
        with patch.object(cg, "create_group") as mock:
            self._run(*flags)
        mock.assert_called_once_with(Path("S"), Path("O"), existing_dir=Path("E"),
                                     include=["a", "b"], exclude=["x", "y"], one_group=True,
                                     debug=False)

    def test_existing_dir_defaults_to_none(self):
        with patch.object(cg, "create_group") as mock:
            self._run("-s", "S", "-o", "O")
        assert mock.call_args.kwargs["existing_dir"] is None
        assert mock.call_args.kwargs["include"] is None
        assert mock.call_args.kwargs["exclude"] is None

    def test_same_existing_and_output_overwrites(self, source, tmp_path):
        out = _out(tmp_path, "groups")
        self._run("-s", str(source), "-o", str(out))
        _make_tree(source, ["runC/f.nc"])
        self._run("-s", str(source), "-o", str(out), "-e", str(out))
        assert _indices(out) == {"runA": 1, "runB": 2, "runC": 3}

    @pytest.mark.parametrize("make_args", [
        lambda src, tmp: ["-s", str(tmp / "nope"), "-o", str(tmp)],
        lambda src, tmp: ["-s", str(src), "-o", str(tmp), "-e", str(tmp / "no_such_dir")],
        lambda src, tmp: ["-s", str(src), "-o", str(tmp / "no_such_dir")],
    ])
    def test_error_exits_1_and_logs(self, source, tmp_path, log, make_args):
        with pytest.raises(SystemExit) as exc:
            self._run(*make_args(source, tmp_path))
        assert exc.value.code == 1
        assert log.call_args.args[1] == "ERROR"

    @pytest.mark.parametrize("argv", [
        ["-o", "O"],                 # --source missing
        ["-s", "S"],                 # --output missing
        ["S", "O"],                  # positional form is rejected
    ])
    def test_bad_arguments_exit_2(self, argv):
        with pytest.raises(SystemExit) as exc:
            self._run(*argv)
        assert exc.value.code == 2
