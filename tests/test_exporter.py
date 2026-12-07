import http.server
import json
import subprocess
import sys
import threading
import time
import urllib.request

import pytest

from conftest import parse_exposition, sample
from pxa_vm_exporter.collector import Exporter
from pxa_vm_exporter.config import ConfigError, parse_config
from pxa_vm_exporter.server import make_server

APP_BODY = (
    "# TYPE pxa_http_requests_total counter\n"
    'pxa_http_requests_total{status_class="2xx"} 42\n'
)


class _App:
    def __init__(self, delay=0.0, status=200):
        outer = self
        self.delay, self.status = delay, status

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(outer.delay)
                body = APP_BODY.encode()
                self.send_response(outer.status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def app():
    a = _App()
    yield a
    a.close()


def make_cfg(fake, tmp_path, app_port, deadline=3.0, app_timeout=1.0):
    log = tmp_path / "access.log"
    log.write_text("")
    inv = tmp_path / "deploy-info.json"
    inv.write_text(json.dumps({"runtime_version": "21.0.5", "app_version": "2.3.1"}))
    osr = tmp_path / "os-release"
    osr.write_text('ID="rhel"\nVERSION_ID="9.6"\n')
    return parse_config({
        "exporter": {"procfs_root": str(fake.proc), "sysfs_root": str(fake.sys), "os_release_path": str(osr),
                     "collection_deadline_seconds": deadline, "cpu_affinity": "none"},
        "host": {"disk_devices": ["sda"], "network_interfaces": ["ens192"]},
        "services": [
            {"name": "web-front", "kind": "webtob", "checks": {"listen": {"address": "0.0.0.0", "port": 8443}},
             "access_log": {"path": str(log), "poll_seconds": 0.2}},
            {"name": "jeus-api", "kind": "jeus",
             "checks": {"process": {"executable_basename": "java", "argv_contains_exact": "-Dservice.name=jeus-api"},
                        "listen": {"address": "0.0.0.0", "port": 8080}},
             "application_metrics": {"url": f"http://127.0.0.1:{app_port}/metrics", "profile": "java_application",
                                     "timeout_seconds": app_timeout},
             "inventory_file": str(inv)},
        ],
    })


def test_full_scrape(fake, tmp_path, app):
    fake.listen("0.0.0.0", 8443)
    fake.listen("::", 8080)
    fake.add_proc(700, "java", ["/usr/bin/java", "-Dservice.name=jeus-api"], utime=100, rss=1000)
    exp = Exporter(make_cfg(fake, tmp_path, app.port))
    exp.start()
    try:
        stats = exp.log_workers["web-front"].tailer.stats
        for _ in range(100):  # lines present before the first open are skipped (start_position: end)
            if stats.last_poll_monotonic is not None:
                break
            time.sleep(0.01)
        with open(tmp_path / "access.log", "a") as f:
            f.write('1.1.1.1 [x] "GET /a HTTP/1.1" 200 5 250\n')
        exp.log_workers["web-front"].tailer.poll()
        s = parse_exposition(exp.render().decode())
    finally:
        exp.stop()
    assert sample(s, "pxa_service_up", service="web-front") == 1
    assert sample(s, "pxa_service_up", service="jeus-api") == 1
    assert sample(s, "pxa_service_state", service="jeus-api", state="up") == 1
    assert sample(s, "pxa_http_requests_total", service="jeus-api", layer="app", status_class="2xx") == 42
    assert sample(s, "pxa_http_request_duration_seconds_sum", service="web-front", layer="web", route_group="other") == 0.25
    assert sample(s, "pxa_service_info", service="jeus-api", kind="jeus", runtime_version="21.0.5", app_version="2.3.1") == 1
    assert sample(s, "pxa_host_info", os_id="rhel", os_version="9.6", kernel="5.14.0-570.el9.x86_64") == 1
    for c, svc in [("cpu", ""), ("process_table", ""), ("tcp_table", ""), ("application_metrics", "jeus-api"),
                   ("access_log", "web-front"), ("service_checks", "jeus-api"), ("inventory", "")]:
        assert sample(s, "pxa_collector_success", collector=c, service=svc) == 1, c
    assert sample(s, "pxa_service_feature_enabled", service="web-front", feature="access_log_duration") == 1
    assert sample(s, "process_cpu_seconds_total") is not None
    assert sample(s, "pxa_service_process_resident_memory_bytes", service="jeus-api") == 1000 * exp.fs.page_size


def test_process_stops_then_down(fake, tmp_path, app):
    fake.listen("::", 8080)
    fake.add_proc(700, "java", ["/usr/bin/java", "-Dservice.name=jeus-api"])
    exp = Exporter(make_cfg(fake, tmp_path, app.port))
    try:
        assert sample(parse_exposition(exp.render().decode()), "pxa_service_up", service="jeus-api") == 1
        fake.remove_proc(700)
        fake.clear_listen()
        s = parse_exposition(exp.render().decode())
    finally:
        exp.stop()
    assert sample(s, "pxa_service_up", service="jeus-api") == 0
    assert sample(s, "pxa_service_state", service="jeus-api", state="down") == 1
    assert sample(s, "pxa_service_up", service="web-front") == 0


def test_slow_app_respects_deadline_and_drops_stale_values(fake, tmp_path):
    slow = _App(delay=2.0)
    try:
        exp = Exporter(make_cfg(fake, tmp_path, slow.port, deadline=0.5, app_timeout=1.5))
        t0 = time.monotonic()
        s = parse_exposition(exp.render().decode())
        elapsed = time.monotonic() - t0
        exp.stop()
    finally:
        slow.close()
    assert elapsed < 1.0
    assert sample(s, "pxa_collector_success", collector="application_metrics", service="jeus-api") == 0
    assert sample(s, "pxa_http_requests_total", service="jeus-api", layer="app", status_class="2xx") is None
    assert sample(s, "pxa_collector_success", collector="cpu", service="") == 1


def test_app_down_does_not_break_scrape(fake, tmp_path):
    exp = Exporter(make_cfg(fake, tmp_path, 1))  # nothing listens on port 1
    s = parse_exposition(exp.render().decode())
    exp.stop()
    assert sample(s, "pxa_collector_success", collector="application_metrics", service="jeus-api") == 0
    assert sample(s, "pxa_host_logical_cpus") == 2


def test_single_flight_shares_collection(fake, tmp_path, app):
    exp = Exporter(make_cfg(fake, tmp_path, app.port))
    calls = []
    orig = exp.collect

    def slow_collect():
        calls.append(1)
        time.sleep(0.3)
        return orig()

    exp.collect = slow_collect
    bodies = []
    threads = [threading.Thread(target=lambda: bodies.append(exp.render())) for _ in range(5)]
    for t in threads:
        t.start()
        time.sleep(0.01)
    for t in threads:
        t.join()
    exp.stop()
    assert len(calls) == 1 and len(bodies) == 5 and len(set(bodies)) == 1


def test_http_server(fake, tmp_path, app):
    exp = Exporter(make_cfg(fake, tmp_path, app.port))
    srv = make_server("127.0.0.1", 0, exp)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/metrics", timeout=5) as r:
            assert r.status == 200
            assert r.headers["Content-Type"].startswith("text/plain")
            assert b"pxa_host_logical_cpus" in r.read()
        with opener.open(f"http://127.0.0.1:{port}/-/healthy", timeout=5) as r:
            assert r.read() == b"OK\n"
    finally:
        srv.shutdown()
        exp.stop()


@pytest.mark.parametrize("bad", [
    {"services": [{"name": "a", "kind": "nope"}]},
    {"services": [{"name": "a", "checks": {"process": {}}}]},
    {"services": [{"name": "a", "checks": {"listen": {"address": "x", "port": 1}}}]},
    {"services": [{"name": "a"}, {"name": "a"}]},
    {"services": [{"name": "a", "application_metrics": {"profile": "python_application", "url": "http://10.0.0.1/m"}}]},
    {"services": [{"name": "a", "checks": {"process": {"executable_basename": "x", "min_descendants": 2}}}]},
    {"exporter": {"cpu_affinity": "middle"}},
    {"exporter": {"bogus": 1}},
])
def test_config_validation(bad):
    with pytest.raises(ConfigError):
        parse_config(bad)


def test_affinity_pins_one_cpu():
    code = ("import os; from pxa_vm_exporter.main import apply_affinity; "
            "cpu = apply_affinity('last_allowed'); print(cpu, sorted(os.sched_getaffinity(0)))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         env={"PYTHONPATH": "src"}).stdout.split(maxsplit=1)
    assert out[1].strip() == f"[{out[0]}]"


def test_example_config_is_valid(monkeypatch):
    import pwd

    from pxa_vm_exporter.config import load_config

    monkeypatch.setattr(pwd, "getpwnam", lambda name: type("P", (), {"pw_uid": 1001})())
    cfg = load_config("deploy/config.example.yaml")
    assert [s.name for s in cfg.services] == ["web-front", "jeus-api", "agent-gateway"]
