from unittest.mock import patch

import pytest

from gdexws.composers import transform as tr


def _run(payload, return_codes=None):
    """Run transform() on payload with commands mocked; return the commands it ran."""
    ran = []

    def fake_execute(cmd):
        ran.append(cmd)
        if return_codes is None:
            return 0
        return return_codes[len(ran) - 1]

    with patch.object(tr, "load_payload", return_value=payload), \
         patch.object(tr, "execute_command", side_effect=fake_execute):
        tr.transform("payload.json")
    return ran


class TestChainTasks:
    def test_runs_tasks_in_order(self):
        payload = {"ChainTasks": [
            {"Files": ["a.nc", "b.nc"], "Commands": [{"command": "add_global_meta", "x": "1"}]},
            {"Files": [], "Commands": [{"command": "create_exchange_dir", "dirname": "d1"}]},
        ]}
        ran = _run(payload)
        assert ran == [
            ["gdexws", "add-global-meta", "--file", "a.nc", "--x", "1"],
            ["gdexws", "add-global-meta", "--file", "b.nc", "--x", "1"],
            ["gdexws", "create-exchange-dir", "--dirname", "d1"],
        ]

    def test_each_command_finishes_all_files_before_next_command(self):
        payload = {"ChainTasks": [
            {"Files": ["a.nc", "b.nc"], "Commands": [{"command": "first"}, {"command": "second"}]},
        ]}
        ran = _run(payload)
        assert ran == [
            ["gdexws", "first", "--file", "a.nc"],
            ["gdexws", "first", "--file", "b.nc"],
            ["gdexws", "second", "--file", "a.nc"],
            ["gdexws", "second", "--file", "b.nc"],
        ]

    def test_failure_stops_later_tasks(self):
        payload = {"ChainTasks": [
            {"Files": [], "Commands": [{"command": "first"}]},
            {"Files": [], "Commands": [{"command": "second"}]},
        ]}
        ran = []

        def fake_execute(cmd):
            ran.append(cmd)
            return 1

        with patch.object(tr, "load_payload", return_value=payload), \
             patch.object(tr, "execute_command", side_effect=fake_execute), \
             pytest.raises(SystemExit) as exc:
            tr.transform("payload.json")
        assert exc.value.code == 1
        assert ran == [["gdexws", "first"]]

    def test_task_without_commands_fails_before_anything_runs(self):
        payload = {"ChainTasks": [
            {"Files": [], "Commands": [{"command": "first"}]},
            {"Files": ["a.nc"], "Commands": []},
        ]}
        with patch.object(tr, "load_payload", return_value=payload), \
             patch.object(tr, "execute_command") as execute, \
             pytest.raises(SystemExit):
            tr.transform("payload.json")
        execute.assert_not_called()

    def test_empty_chain_fails(self):
        with patch.object(tr, "load_payload", return_value={"ChainTasks": []}), \
             pytest.raises(SystemExit):
            tr.transform("payload.json")


class TestLegacyPayload:
    def test_top_level_files_and_commands_run_as_one_task(self):
        payload = {"Files": ["a.nc"], "Commands": [{"command": "add_global_meta"}]}
        ran = _run(payload)
        assert ran == [["gdexws", "add-global-meta", "--file", "a.nc"]]

    def test_legacy_without_commands_fails(self):
        with patch.object(tr, "load_payload", return_value={"Files": ["a.nc"]}), \
             pytest.raises(SystemExit):
            tr.transform("payload.json")
