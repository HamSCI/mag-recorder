"""A stuck or mis-scaled sensor is recorded, and flagged.

K3LR 2026-10-07: the USB adapter came back as a new device, mag-usb kept the
dead one, and the recorder wrote one reading for 18 h 45 min as if fresh.
2026-10-09: the sensor came back without its settings and read 1/120 of the
field.  The unit stayed active and the file grew, so nothing showed it.
"""
import json
import logging
from datetime import datetime, timezone

import pytest

from mag_recorder.contract import build_validate
from mag_recorder.core.supervisor import SupervisorConfig, SuspectFlag, run_supervisor

K3LR = {"x": -22756.869, "y": -14842.23, "z": 53402.365}


def _s(k=0.0, rt=21.5, **xyz):
    s = {"ts": "x", "rt": rt, **K3LR, **xyz}
    s["x"] += k
    return s


def test_moving_readings_carry_no_flag():
    f = SuspectFlag()
    assert [f.check(_s(k / 1000)) for k in range(50)] == [None] * 50


def test_a_third_identical_reading_is_stuck():
    """SIGMA never repeated a reading in 259,198 samples (2026-12-13..15)."""
    f = SuspectFlag()
    assert [f.check(_s()) for _ in range(4)] == [None, None, "stuck", "stuck"]
    assert f.check(_s(0.004)) is None


def test_a_repeat_with_no_temperature_is_stuck_at_once():
    f = SuspectFlag()
    assert f.check(_s()) is None
    assert f.check(_s(rt=0.0)) == "stuck"


def test_a_true_zero_temperature_alone_is_not_suspect():
    f = SuspectFlag()
    assert [f.check(_s(k / 1000, rt=0.0)) for k in range(5)] == [None] * 5


@pytest.mark.parametrize("scale, flag", [
    (1 / 120, "scale"), (1, None), (22000 / 59910, None), (67000 / 59910, None),
    (2, "scale")])
def test_a_field_earth_cannot_have_is_mis_scaled(scale, flag):
    s = _s()
    for axis in "xyz":
        s[axis] *= scale
    assert SuspectFlag().check(s) == flag


def test_one_log_line_when_it_starts_and_one_when_it_ends(caplog):
    f = SuspectFlag()
    with caplog.at_level(logging.INFO):
        for _ in range(100):
            f.check(_s())
        f.check(_s(0.004))
    assert [r.levelname for r in caplog.records] == ["WARNING", "INFO"]
    assert "98" in caplog.records[1].getMessage()


def test_every_sample_reaches_the_spool_with_its_flag(tmp_path):
    run_supervisor(SupervisorConfig(
        spool_dir=tmp_path, source=iter([_s(), _s(), _s(), _s(0.004)])))
    (day,) = tmp_path.glob("samples-*.jsonl")
    flags = [json.loads(line).get("flag") for line in day.read_text().splitlines()]
    assert flags == [None, None, "stuck", None]


def _validate(tmp_path, *samples):
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    (tmp_path / f"samples-{day}.jsonl").write_text(
        "".join(json.dumps(s) + "\n" for s in samples))
    issues = build_validate({"paths": {"spool_dir": str(tmp_path)}})["issues"]
    return [i for i in issues if "suspect" in i["message"]]


def test_validate_reports_a_sensor_that_is_suspect_now(tmp_path):
    (issue,) = _validate(tmp_path, _s(), {**_s(), "flag": "stuck"})
    assert issue["severity"] == "fail" and "stuck" in issue["message"]


def test_validate_is_quiet_once_readings_recover(tmp_path):
    assert _validate(tmp_path, {**_s(), "flag": "stuck"}, _s(0.004)) == []
