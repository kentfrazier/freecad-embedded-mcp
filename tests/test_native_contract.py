"""The committed records must cover both supported FreeCAD families."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _native_contract import CONTRACT, CONTRACT_26_3, REQUIRED


@pytest.fixture(params=[(CONTRACT, (1, 1, 3)), (CONTRACT_26_3, (26, 3, 0))], ids=["1.1", "26.3"])
def native_record(request):
    return request.param


def test_record_schema_and_freecad_version(native_record):
    record, minimum = native_record
    assert record["schema"] == 1
    version = tuple(int(part) for part in record["freecad"].split("."))
    assert len(version) == 3 and version[:2] == minimum[:2] and version >= minimum


def test_every_required_probe_is_present(native_record):
    record, _minimum = native_record
    missing = [name for name in REQUIRED if name not in record["probes"]]
    assert not missing, f"missing probes: {missing}"


def test_no_probe_records_a_failed_run(native_record):
    record, _minimum = native_record
    failed = {
        name: payload.get("outcome") if isinstance(payload, dict) else payload
        for name, payload in record["probes"].items()
        # ``rejected`` records an expected native refusal.
        if not isinstance(payload, dict) or payload.get("outcome") not in ("ok", "rejected")
    }
    assert not failed, f"probes without a passing outcome: {failed}"
