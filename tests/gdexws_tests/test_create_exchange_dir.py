import os
import pwd
import stat
from unittest.mock import patch

import pytest

from gdexws import cli
from gdexws.tools import create_exchange_dir as ced
from gdexws.tools.create_exchange_dir import ExchangeDirError, create_exchange_dir

USER = "alice"


@pytest.fixture
def exchange(tmp_path):
    """Return a temporary directory standing in for the exchange root."""
    root = tmp_path / "exchange"
    root.mkdir()
    return str(root)


@pytest.fixture(autouse=True)
def fake_user():
    """Make every test see USER as an existing, non-root account."""
    entry = pwd.struct_passwd(("alice", "x", 1001, 1001, "", "/home/alice", "/bin/bash"))
    with patch.object(ced.pwd, "getpwnam", side_effect=lambda n: entry if n == USER else (_ for _ in ()).throw(KeyError(n))):
        yield


def _acl_ok(args):
    """Fake _run_acl_tool: setfacl succeeds, getfacl echoes the expected entries."""
    if args[0] == "getfacl":
        return (f"user:{USER}:rwx\t#effective:rwx\ngroup::rwx\n"
                f"default:user:{USER}:rwx\ndefault:group::rwx\n")
    return ""


class TestValidateDirname:
    @pytest.mark.parametrize("name", [
        "", ".", "..", "../x", "a/b", "/abs", ".hidden", "-rf", "a b", "a\x00b",
        "a;b", "$(x)", "x" * 256, "a\\b", "~", "a\n",
    ])
    def test_rejects_bad_names(self, name):
        with pytest.raises(ExchangeDirError):
            ced.validate_dirname(name)

    @pytest.mark.parametrize("name", ["data", "proj-1", "run_2.5", "A1"])
    def test_accepts_good_names(self, name):
        assert ced.validate_dirname(name) == name


class TestValidateUsername:
    @pytest.mark.parametrize("name", ["", "Alice", "a b", "a/b", "-x", "x" * 33, "a;b"])
    def test_rejects_malformed(self, name):
        with pytest.raises(ExchangeDirError):
            ced.validate_username(name)

    def test_unknown_user(self):
        with pytest.raises(ExchangeDirError, match="does not exist"):
            ced.validate_username("nobodyhere")

    def test_root_rejected(self):
        root = pwd.struct_passwd(("root", "x", 0, 0, "", "/root", "/bin/sh"))
        with patch.object(ced.pwd, "getpwnam", return_value=root):
            with pytest.raises(ExchangeDirError, match="uid 0"):
                ced.validate_username("root")

    def test_valid_user(self):
        assert ced.validate_username(USER) == USER


class TestCreate:
    def test_creates_dir_and_calls_setfacl(self, exchange):
        with patch.object(ced, "_run_acl_tool", side_effect=_acl_ok) as run:
            path = create_exchange_dir(USER, "proj", exchange_dir=exchange)
        assert path == os.path.join(os.path.realpath(exchange), "proj")
        assert os.path.isdir(path)
        setfacl = run.call_args_list[0].args[0]
        assert setfacl[:2] == ["setfacl", "-P"]
        assert f"u:{USER}:rwx,d:u:{USER}:rwx,g::rwx,d:g::rwx" in setfacl
        assert setfacl[-2:] == ["--", path]
        # Exact mode despite the umask: group rwx + setgid, others r-x.
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o2775

    def test_acl_verification_requires_group_entry(self, exchange):
        """getfacl showing only the user entries (group still r-x) must fail and roll back."""
        def user_only(args):
            if args[0] == "getfacl":
                return f"user:{USER}:rwx\ngroup::r-x\ndefault:user:{USER}:rwx\ndefault:group::r-x\n"
            return ""
        with patch.object(ced, "_run_acl_tool", side_effect=user_only):
            with pytest.raises(ExchangeDirError, match="verification failed"):
                create_exchange_dir(USER, "proj", exchange_dir=exchange)
        assert os.listdir(exchange) == []

    def test_existing_dir_warns_and_is_untouched(self, exchange):
        path = os.path.join(exchange, "proj")
        os.mkdir(path, 0o755)
        with patch.object(ced, "_run_acl_tool") as run, \
                patch.object(ced, "service_log") as log:
            result = create_exchange_dir(USER, "proj", exchange_dir=exchange)
        assert result == os.path.join(os.path.realpath(exchange), "proj")
        run.assert_not_called()
        assert log.call_args.args[1] == "WARNING"
        assert f"ACL added for user '{USER}' not performed" in log.call_args.args[2]
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o755

    def test_existing_symlink_to_dir_fails_and_is_untouched(self, exchange, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        os.symlink(outside, os.path.join(exchange, "link"))
        with patch.object(ced, "_run_acl_tool") as run:
            with pytest.raises(ExchangeDirError, match="not a directory"):
                create_exchange_dir(USER, "link", exchange_dir=exchange)
        run.assert_not_called()
        assert os.path.islink(os.path.join(exchange, "link"))

    def test_existing_file_fails_and_is_untouched(self, exchange):
        path = os.path.join(exchange, "proj")
        with open(path, "w") as f:
            f.write("data")
        with patch.object(ced, "_run_acl_tool") as run:
            with pytest.raises(ExchangeDirError, match="not a directory"):
                create_exchange_dir(USER, "proj", exchange_dir=exchange)
        run.assert_not_called()
        assert os.path.isfile(path)

    def test_dir_created_after_check_warns(self, exchange):
        """Another process makes the dir between the lexists check and mkdir."""
        os.mkdir(os.path.join(exchange, "proj"))
        with patch.object(ced.os.path, "lexists", return_value=False), \
                patch.object(ced, "_run_acl_tool") as run, \
                patch.object(ced, "service_log") as log:
            create_exchange_dir(USER, "proj", exchange_dir=exchange)
        run.assert_not_called()
        assert log.call_args.args[1] == "WARNING"
        assert f"ACL added for user '{USER}' not performed" in log.call_args.args[2]

    def test_file_created_after_check_fails(self, exchange):
        """Another process makes a file (not a dir) between the lexists check and mkdir."""
        open(os.path.join(exchange, "proj"), "w").close()
        with patch.object(ced.os.path, "lexists", return_value=False), \
                patch.object(ced, "_run_acl_tool") as run:
            with pytest.raises(ExchangeDirError, match="not a directory"):
                create_exchange_dir(USER, "proj", exchange_dir=exchange)
        run.assert_not_called()

    @pytest.mark.parametrize("name", ["..", "../escape", "/etc", "a/b"])
    def test_traversal_creates_nothing(self, exchange, tmp_path, name):
        with patch.object(ced, "_run_acl_tool") as run:
            with pytest.raises(ExchangeDirError):
                create_exchange_dir(USER, name, exchange_dir=exchange)
        run.assert_not_called()
        assert os.listdir(exchange) == []
        assert not (tmp_path / "escape").exists()

    def test_unknown_user_creates_nothing(self, exchange):
        with pytest.raises(ExchangeDirError):
            create_exchange_dir("ghost", "proj", exchange_dir=exchange)
        assert os.listdir(exchange) == []

    def test_missing_exchange_dir(self, tmp_path):
        with pytest.raises(ExchangeDirError, match="does not exist"):
            create_exchange_dir(USER, "proj", exchange_dir=str(tmp_path / "nope"))

    def test_acl_failure_rolls_back_directory(self, exchange):
        with patch.object(ced, "_run_acl_tool", side_effect=ExchangeDirError("setfacl failed")):
            with pytest.raises(ExchangeDirError, match="setfacl failed"):
                create_exchange_dir(USER, "proj", exchange_dir=exchange)
        assert os.listdir(exchange) == []

    def test_acl_verification_failure_rolls_back(self, exchange):
        with patch.object(ced, "_run_acl_tool", return_value=""):
            with pytest.raises(ExchangeDirError, match="verification failed"):
                create_exchange_dir(USER, "proj", exchange_dir=exchange)
        assert os.listdir(exchange) == []


class TestMain:
    def test_error_exits_nonzero(self, exchange):
        with patch("sys.argv", ["gdexws", "create-exchange-dir", "--username", USER, "--dirname", ".."]):
            with pytest.raises(SystemExit) as exc:
                cli.main()
        assert exc.value.code == 1

    @pytest.mark.parametrize("argv", [
        ["--username", USER, "--dirname", "proj"],
        ["-u", USER, "-n", "proj"],
    ])
    def test_named_options_reach_create(self, argv):
        with patch("sys.argv", ["gdexws", "create-exchange-dir", *argv]), \
                patch.object(ced, "create_exchange_dir") as create:
            cli.main()
        create.assert_called_once_with(USER, "proj", debug=False)

    @pytest.mark.parametrize("argv", [
        [USER, "proj"],                 # old positional form is rejected
        ["--username", USER],           # --dirname missing
        ["--dirname", "proj"],          # --username missing
    ])
    def test_bad_arguments_exit_2(self, argv):
        with patch("sys.argv", ["gdexws", "create-exchange-dir", *argv]):
            with pytest.raises(SystemExit) as exc:
                cli.main()
        assert exc.value.code == 2
