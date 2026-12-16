"""Tests for request models (app.schemas.models)."""
import pytest
from pydantic import ValidationError

from app.schemas.models import DEFAULT_CHAIN_WALLTIME, TransformRequest

BASE = {"ChainTasks": [{"Files": [], "Commands": [{"command": "create_exchange_dir"}]}]}


class TestChainWallTime:
    def test_default_is_48_hours(self):
        assert DEFAULT_CHAIN_WALLTIME == "48:00:00"

    def test_missing_uses_default(self):
        assert TransformRequest(**BASE).chain_walltime == DEFAULT_CHAIN_WALLTIME

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_empty_uses_default(self, value):
        assert TransformRequest(**BASE, ChainWallTime=value).chain_walltime == DEFAULT_CHAIN_WALLTIME

    @pytest.mark.parametrize("value", ["00:05:00", "01:30:00", "48:00:00", "120:00:00"])
    def test_valid_values_are_kept(self, value):
        assert TransformRequest(**BASE, ChainWallTime=value).chain_walltime == value

    def test_surrounding_whitespace_is_stripped(self):
        assert TransformRequest(**BASE, ChainWallTime=" 02:00:00 ").chain_walltime == "02:00:00"

    @pytest.mark.parametrize("value", [
        "1:00", "48", "48h", "01:60:00", "01:00:60", "1000:00:00", "00:00:00",
        "01:00:00\n#PBS -q other", "01:00:00; rm -rf /", 5, 48.0, ["01:00:00"],
    ])
    def test_invalid_values_are_rejected(self, value):
        with pytest.raises(ValidationError, match="ChainWallTime"):
            TransformRequest(**BASE, ChainWallTime=value)

    def test_dump_and_reload_keeps_value(self):
        # the router dumps by alias and the Celery task rebuilds the model from that dict
        request = TransformRequest(**BASE, ChainWallTime="")
        assert TransformRequest(**request.model_dump(by_alias=True)).chain_walltime == DEFAULT_CHAIN_WALLTIME
