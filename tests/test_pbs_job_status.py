"""Tests for the PBS WebAPI helper (app.utils.pbs_job_status). No network: the GraphQL call is mocked."""
from unittest.mock import patch

import pytest

from app.utils import pbs_job_status
from app.utils.pbs_job_status import (
    REQUEST_TIMEOUT, JobNotFound, WebAPIError, classify, get_job_info, get_job_state, gql, read_token)


def _node(state, start=0, end=0, exit_status=0, comment="", hold=None):
    return {"jobId": "1.casper-pbs", "comment": comment, "holdType": hold,
            "startTime": start, "endTime": end, "status": {"state": state, "exitStatus": exit_status}}


class TestClassify:
    def test_queued(self):
        assert classify(_node(1))["letter"] == "Q"

    def test_held(self):
        assert classify(_node(1, hold="u"))["letter"] == "H"

    def test_running(self):
        info = classify(_node(7, start=1700000000000000))
        assert info["letter"] == "R"
        assert info["finished"] is False
        assert info["exit_status"] is None  # the 0 PBS reports while running is a placeholder

    @pytest.mark.parametrize("code,summary", [
        (0, "Finished OK"),
        (1, "Finished with error (exit 1: job script exited with status 1)"),
        (271, "Finished with error (exit 271: killed by signal 15 SIGTERM, usually a walltime limit or qdel)"),
        (265, "Finished with error (exit 265: killed by signal 9 SIGKILL, usually a memory limit or a forced kill)"),
        (256 + 99, "Finished with error (exit 355: killed by signal 99)"),
        (-3, "Finished with error (exit -3: PBS could not run the job (PBS code -3))"),
        (None, "Finished with error (exit status unknown)"),
    ])
    def test_finished_reports_exit_status_and_reason(self, code, summary):
        info = classify(_node(10, start=1, end=2, exit_status=code, comment="Job run at ... and finished"))
        assert info == {"letter": "F", "summary": summary, "finished": True, "exit_status": code,
                        "failed": code != 0}

    @pytest.mark.parametrize("node", [_node(1), _node(1, hold="u"), _node(7, start=1)])
    def test_unfinished_job_is_never_failed(self, node):
        info = classify(node)
        assert info["failed"] is False
        assert info["finished"] is False

    def test_running_state_with_end_signal_is_unknown(self):
        assert classify(_node(7, start=1, end=2))["letter"] == "UNKNOWN"


class TestGetJobInfo:
    def _gql(self, node):
        edges = [{"node": node}] if node else []
        return patch.object(pbs_job_status, "gql", return_value={"data": {"jobs": {"edges": edges}}})

    def test_returns_classification_and_adds_server_suffix(self):
        with self._gql(_node(10, end=2, exit_status=271)) as gql:
            info = get_job_info("7209930", token="t")

        assert info["letter"] == "F"
        assert info["exit_status"] == 271
        query = gql.call_args.args[2]
        assert '"7209930.casper-pbs"' in query

    def test_get_job_state_is_the_letter(self):
        with self._gql(_node(7, start=1)):
            assert get_job_state("7209930.casper-pbs", token="t") == "R"

    def test_unknown_job_raises_job_not_found(self):
        with self._gql(None), pytest.raises(JobNotFound):
            get_job_info("7209930.casper-pbs", token="t")

    def test_graphql_error_raises_pbs_error(self):
        with patch.object(pbs_job_status, "gql", return_value={"errors": [{"message": "bad"}]}), \
             pytest.raises(WebAPIError):
            get_job_info("7209930.casper-pbs", token="t")

    def test_token_comes_from_env(self, monkeypatch):
        monkeypatch.setenv("WEBAPI_TOKEN", " secret \n")
        with self._gql(_node(1)) as gql:
            get_job_info("1.casper-pbs")
        assert gql.call_args.args[1] == "secret"

    def test_library_ignores_a_token_file_next_to_the_script(self, monkeypatch, tmp_path):
        # a stray casper.token must never be picked up by the worker
        (tmp_path / "casper.token").write_text("from-file")
        monkeypatch.setattr(pbs_job_status, "SCRIPT_DIR", str(tmp_path))
        monkeypatch.setenv("WEBAPI_TOKEN", "from-env")
        assert read_token() == "from-env"

    def test_missing_token_raises_web_api_error(self, monkeypatch, tmp_path):
        (tmp_path / "casper.token").write_text("from-file")
        monkeypatch.setattr(pbs_job_status, "SCRIPT_DIR", str(tmp_path))
        monkeypatch.delenv("WEBAPI_TOKEN", raising=False)
        with pytest.raises(WebAPIError):
            get_job_info("1.casper-pbs")

    def test_explicit_token_file_is_read(self, tmp_path):
        token_file = tmp_path / "my.token"
        token_file.write_text(" abc \n")
        assert read_token(str(token_file)) == "abc"
        with pytest.raises(WebAPIError):
            read_token(str(tmp_path / "missing.token"))

    def test_unsafe_job_id_is_rejected(self):
        with pytest.raises(ValueError):
            get_job_info('1"} evil', token="t")


class TestGql:
    @pytest.mark.parametrize("url", ["http://casper-pbs.hpc.ucar.edu:8080/graphql",
                                     "file:///etc/passwd", "ftp://host/x", "casper-pbs/graphql"])
    def test_only_https_urls_are_accepted(self, url):
        with patch.object(pbs_job_status.urllib.request, "urlopen") as urlopen, \
             pytest.raises(WebAPIError, match="https"):
            gql(url, "t", "{ jobs }")
        urlopen.assert_not_called()  # the token is never sent

    def test_short_timeout_is_used_for_the_request(self):
        response = patch.object(pbs_job_status.urllib.request, "urlopen")
        with response as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b"{}"
            gql("https://casper-pbs.hpc.ucar.edu:8080/graphql", "t", "{ jobs }")
        assert urlopen.call_args.kwargs["timeout"] == REQUEST_TIMEOUT
        assert REQUEST_TIMEOUT <= 10
