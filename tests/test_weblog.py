import os

from pxa_vm_exporter.config import parse_config
from pxa_vm_exporter.metrics import MetricSet
from pxa_vm_exporter.weblog import LineParser, LogTailer, LogWorker, request_path


def log_cfg(path, **kw):
    raw = {"path": str(path), **kw}
    return parse_config({"services": [{"name": "web", "kind": "webtob", "access_log": raw}]}).services[0].access_log


def line(path="/api/orders?id=3", status=200, dur=250):
    return f'10.0.0.1 [26/Nov/2026:15:00:00 +0900] "GET {path} HTTP/1.1" {status} 1234 {dur}\n'


def test_default_format_ms_to_seconds(tmp_path):
    p = LineParser(log_cfg(tmp_path / "a.log"))
    assert p.parse(line().rstrip()) == ("/api/orders", "2xx", 0.25)
    assert p.parse('1.2.3.4 [x] "GET / HTTP/1.1" 503 - 7') == ("/", "5xx", 0.007)
    assert p.parse("garbage") is None


def test_request_path_variants():
    assert request_path("GET /a/b?x=1#f HTTP/1.1") == "/a/b"
    assert request_path("GET http://h:80/z?q HTTP/1.1") == "/z"
    assert request_path("-") == "-"


def test_quoted_request_with_escaped_quote(tmp_path):
    p = LineParser(log_cfg(tmp_path / "a.log"))
    assert p.parse('1.2.3.4 [x] "GET /a\\"b HTTP/1.1" 404 10 3')[1] == "4xx"


def emit(tailer, svc="web"):
    w = LogWorker.__new__(LogWorker)
    w.service, w.tailer = svc, tailer
    ms = MetricSet()
    LogWorker.emit(w, ms)
    out = {}
    for fam in ms.families():
        for s in fam.samples:
            out[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return out


def test_tail_from_end_routes_and_bucket_inclusive(tmp_path):
    f = tmp_path / "access.log"
    f.write_text(line() * 5)  # pre-existing lines are skipped with start_position=end
    t = LogTailer(log_cfg(f, route_groups=[{"name": "api", "prefix": "/api/"},
                                           {"name": "static", "regex": r"\.css$"}]))
    t.poll()
    with open(f, "a") as fh:
        fh.write(line(dur=250) + line("/x/site.css", 304, 4) + line("/other", 500, 70000))
    t.poll()
    s = emit(t)
    lbl = (("layer", "web"), ("route_group", "api"), ("service", "web"))
    assert s[("pxa_http_request_duration_seconds_bucket", tuple(sorted(lbl + (("le", "0.25"),))))] == 1  # le inclusive
    assert s[("pxa_http_request_duration_seconds_bucket", tuple(sorted(lbl + (("le", "0.1"),))))] == 0
    assert s[("pxa_http_request_duration_seconds_count", lbl)] == 1
    other = (("layer", "web"), ("route_group", "other"), ("service", "web"))
    assert s[("pxa_http_request_duration_seconds_bucket", tuple(sorted(other + (("le", "60.0"),))))] == 0
    assert s[("pxa_http_request_duration_seconds_bucket", tuple(sorted(other + (("le", "+Inf"),))))] == 1
    assert s[("pxa_http_requests_total", (("layer", "web"), ("service", "web"), ("status_class", "3xx")))] == 1
    assert s[("pxa_http_requests_total", (("layer", "web"), ("service", "web"), ("status_class", "5xx")))] == 1
    assert s[("pxa_log_lines_total", (("service", "web"),))] == 3


def test_partial_line_buffered(tmp_path):
    f = tmp_path / "access.log"
    f.write_text("")
    t = LogTailer(log_cfg(f))
    t.poll()
    full = line()
    with open(f, "a") as fh:
        fh.write(full[:20])
    t.poll()
    assert emit(t)[("pxa_log_lines_total", (("service", "web"),))] == 0
    with open(f, "a") as fh:
        fh.write(full[20:])
    t.poll()
    s = emit(t)
    assert s[("pxa_log_lines_total", (("service", "web"),))] == 1
    assert s[("pxa_log_parse_errors_total", (("service", "web"),))] == 0


def test_rename_rotation_drains_old_file(tmp_path):
    f = tmp_path / "access.log"
    f.write_text("")
    t = LogTailer(log_cfg(f))
    t.poll()
    with open(f, "a") as fh:
        fh.write(line() * 2)
    t.poll()
    # writer still appends to the renamed file before reopening
    old = tmp_path / "access.log.1"
    os.rename(f, old)
    with open(old, "a") as fh:
        fh.write(line() * 3)
    f.write_text(line() * 4)
    t.poll()
    s = emit(t)
    assert s[("pxa_log_lines_total", (("service", "web"),))] == 9
    assert s[("pxa_log_rotations_total", (("service", "web"),))] == 1
    assert s[("pxa_log_lag_bytes", (("service", "web"),))] == 0


def test_copytruncate(tmp_path):
    f = tmp_path / "access.log"
    f.write_text("")
    t = LogTailer(log_cfg(f))
    t.poll()
    with open(f, "a") as fh:
        fh.write(line() * 3)
    t.poll()
    with open(f, "r+") as fh:
        fh.truncate(0)
    with open(f, "a") as fh:
        fh.write(line())
    t.poll()
    s = emit(t)
    assert s[("pxa_log_lines_total", (("service", "web"),))] == 4
    assert s[("pxa_log_rotations_total", (("service", "web"),))] == 1


def test_byte_budget_and_lag(tmp_path):
    f = tmp_path / "access.log"
    f.write_text("")
    t = LogTailer(log_cfg(f, max_bytes_per_poll=4096))
    t.poll()
    n = 1000
    with open(f, "a") as fh:
        fh.write(line() * n)
    t.poll()
    s = emit(t)
    assert s[("pxa_log_lag_bytes", (("service", "web"),))] > 0
    for _ in range(100):
        t.poll()
    s = emit(t)
    assert s[("pxa_log_lines_total", (("service", "web"),))] == n
    assert s[("pxa_log_lag_bytes", (("service", "web"),))] == 0


def test_parse_errors_and_common_format_without_duration(tmp_path):
    f = tmp_path / "access.log"
    f.write_text("")
    t = LogTailer(log_cfg(f, format="common"))
    t.poll()
    with open(f, "a") as fh:
        fh.write('1.2.3.4 - - [26/Nov/2026:15:00:00 +0900] "GET / HTTP/1.1" 200 12\n')
        fh.write("not a log line\n")
    t.poll()
    s = emit(t)
    assert s[("pxa_http_requests_total", (("layer", "web"), ("service", "web"), ("status_class", "2xx")))] == 1
    assert s[("pxa_log_parse_errors_total", (("service", "web"),))] == 1
    assert not any(k[0].startswith("pxa_http_request_duration") for k in s)


def test_missing_file_then_created_reads_from_start(tmp_path):
    f = tmp_path / "access.log"
    t = LogTailer(log_cfg(f))
    t.poll()
    assert t.stats.last_poll_ok is False
    f.write_text(line() * 2)
    t.poll()
    assert t.stats.last_poll_ok is True
    assert emit(t)[("pxa_log_lines_total", (("service", "web"),))] == 2


def test_custom_format_microseconds(tmp_path):
    cfg = log_cfg(tmp_path / "a.log", format="custom",
                  regex=r'^(?P<path>\S+) (?P<status>\d{3}) (?P<duration>\d+)$', duration_unit="us")
    assert LineParser(cfg).parse("/a 201 1500") == ("/a", "2xx", 0.0015)


def test_concurrent_polls_do_not_double_count(tmp_path):
    import threading

    f = tmp_path / "access.log"
    f.write_text("")
    t = LogTailer(log_cfg(f, max_bytes_per_poll=8192))
    t.poll()
    with open(f, "a") as fh:
        fh.write(line() * 3000)
    threads = [threading.Thread(target=lambda: [t.poll() for _ in range(50)]) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    for _ in range(50):
        t.poll()
    assert emit(t)[("pxa_log_lines_total", (("service", "web"),))] == 3000


def test_date_named_logs_follow_newest(tmp_path):
    """access.log_YYYYMMDD: the newest name is tailed; the day switch drains the old file first."""
    d1, d2 = tmp_path / "access.log_20261216", tmp_path / "access.log_20261217"
    d1.write_text(line() * 5)                       # before start: skipped (start_position end)
    (tmp_path / "access.log_20261215.gz").write_text("x")
    t = LogTailer(log_cfg(tmp_path / "access.log_*"))
    t.poll()
    with open(d1, "a") as fh:
        fh.write(line() * 2)
    t.poll()
    with open(d1, "a") as fh:
        fh.write(line() * 1)                        # last lines of the old day
    d2.write_text(line() * 3)                       # new day's file
    t.poll()
    s = emit(t)
    assert s[("pxa_log_lines_total", (("service", "web"),))] == 6
    assert s[("pxa_log_rotations_total", (("service", "web"),))] == 1
    assert s[("pxa_log_lag_bytes", (("service", "web"),))] == 0
    with open(d2, "a") as fh:
        fh.write(line() * 2)
    t.poll()
    assert emit(t)[("pxa_log_lines_total", (("service", "web"),))] == 8
