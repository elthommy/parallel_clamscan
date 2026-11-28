import io
import json
import queue
import types

import pytest

from parallel_clamscan.aggregator import Aggregator, format_summary, write_json
from parallel_clamscan.models import BatchResult, Detection, ProducerStats, Report, ScanError


def _result(batch_id, scanned, detections=(), errors=()):
    return BatchResult(batch_id, scanned, 100, scanned, list(detections), list(errors), 1.5, 0)


def _run(items, n_workers, progress=None, **kwargs):
    q = queue.Queue()
    for item in items:
        q.put(item)
    report = Report(folders=["/data"], workers=n_workers)
    stats = ProducerStats(files=5, done=True)
    return Aggregator(q, n_workers, report, stats, progress, **kwargs).run()


def test_aggregator_merges_until_all_sentinels():
    det = Detection("/data/x", "Sig")
    items = [
        _result(1, 3, detections=[det]),
        None,
        ScanError("/data/locked", "Permission denied"),
        _result(0, 2),
        None,
    ]
    report = _run(items, n_workers=2)
    assert report.files_scanned == 5
    assert report.bytes_scanned == 200
    assert report.infected == [det]
    assert report.errors == [ScanError("/data/locked", "Permission denied")]
    assert report.exit_code == 1
    assert [b["id"] for b in report.to_dict()["batches"]] == [0, 1]


class _FakeTerminal(io.StringIO):
    def isatty(self):
        return True


def test_aggregator_draws_live_progress_on_terminal():
    out = _FakeTerminal()
    _run([_result(0, 5), None], n_workers=1, progress=out)
    assert "\r\033[K" in out.getvalue()
    assert "scanned 5/5 files" in out.getvalue()


def test_aggregator_writes_plain_progress_lines_when_not_a_terminal():
    out = io.StringIO()
    _run([_result(0, 5), None], n_workers=1, progress=out)
    lines = out.getvalue().splitlines()
    assert "\r" not in out.getvalue() and "\033" not in out.getvalue()
    assert lines[-1].startswith("[pclamscan] scanned 5/5 files")


@pytest.mark.parametrize(
    ("kwargs", "clock", "expected_lines"),
    [
        # Default 60 s: drawn at 100 and 161, skipped at 130 and 162, final line at 163.
        ({}, [100.0, 130.0, 161.0, 162.0, 163.0], 3),
        # 10 s: drawn at 100, 111 and 122, skipped at 105, final line at 123.
        ({"log_interval": 10}, [100.0, 105.0, 111.0, 122.0, 123.0], 4),
    ],
)
def test_aggregator_log_progress_is_throttled(monkeypatch, kwargs, clock, expected_lines):
    ticks = iter(clock)
    fake_time = types.SimpleNamespace(monotonic=lambda: next(ticks))
    monkeypatch.setattr("parallel_clamscan.aggregator.time", fake_time)
    out = io.StringIO()
    items = [_result(0, 1), _result(1, 1), _result(2, 1), None]
    _run(items, n_workers=1, progress=out, **kwargs)
    assert len(out.getvalue().splitlines()) == expected_lines


def test_aggregator_log_interval_zero_disables_log_progress():
    out = io.StringIO()
    _run([_result(0, 5), None], n_workers=1, progress=out, log_interval=0)
    assert out.getvalue() == ""


def test_aggregator_log_interval_zero_keeps_live_progress():
    out = _FakeTerminal()
    _run([_result(0, 5), None], n_workers=1, progress=out, log_interval=0)
    assert "scanned 5/5 files" in out.getvalue()


def test_exit_codes():
    report = Report(folders=[], workers=1)
    assert report.exit_code == 0
    report.add_error(ScanError("/p", "x"))
    assert report.exit_code == 2
    report.infected.append(Detection("/p", "s"))
    assert report.exit_code == 1
    report.interrupted = True
    assert report.exit_code == 130


def test_format_summary_truncates_errors():
    report = Report(folders=["/data"], workers=4)
    for i in range(25):
        report.add_error(ScanError(f"/p{i}", "denied"))
    report.finish()
    summary = format_summary(report)
    assert "Errors: 25" in summary
    assert "/p19: denied" in summary and "/p20: denied" not in summary
    assert "and 5 more" in summary


def test_format_summary_escapes_unprintable_characters():
    report = Report(folders=["/data"], workers=1)
    report.infected.append(Detection("/data/a\x1b[2Jb\udcff", "Sig"))
    report.add_error(ScanError("/data/c d", "denied\nagain"))
    report.finish()
    summary = format_summary(report)
    assert "/data/a\\x1b[2Jb\\xff: Sig" in summary
    assert "/data/c\\u2028d: denied\\nagain" in summary
    summary.encode("ascii")


def test_write_json(tmp_path):
    report = Report(folders=["/data"], workers=2)
    report.add(_result(0, 1, detections=[Detection("/data/\udcff", "Sig")]))
    report.finish()
    path = tmp_path / "r.json"
    write_json(report, str(path))
    data = json.loads(path.read_text())
    assert data["files_scanned"] == 1
    assert data["infected"][0]["signature"] == "Sig"
    assert data["finished"] is not None
