"""Behaviour added or fixed in 0.2.0."""

import http.client
import os
import socket
import threading
import time

import pytest

from conftest import parse_exposition, sample
from pxa_vm_exporter import collector as collector_mod
from pxa_vm_exporter.appmetrics import AppFetchError, fetch
from pxa_vm_exporter.collector import Exporter
from pxa_vm_exporter.config import ConfigError, parse_config, resolve_listen_address
from pxa_vm_exporter.host import HostCollectors, PartialFailure
from pxa_vm_exporter.metrics import MetricSet
from pxa_vm_exporter.server import make_server


def samples_of(ms: MetricSet) -> dict:
    return {(s.name, tuple(sorted(s.labels.items()))): s.value for f in ms.families() for s in f.samples}


def stat(blocks, bfree, bavail, files, ffree, frsize=4096):
    return os.statvfs_result((frsize, frsize, blocks, bfree, bavail, files, ffree, ffree, 0, 255))


# ------------------------------------------------------------ load, boot time


def test_load_and_boot_time(fake, fs):
    hc = HostCollectors(parse_config({}), fs)
    ms = MetricSet()
    hc.load(ms)
    hc.cpu(ms)
    s = samples_of(ms)
    assert (s[("pxa_host_load1", ())], s[("pxa_host_load5", ())], s[("pxa_host_load15", ())]) == (0.5, 1.25, 2.0)
    assert s[("pxa_host_boot_time_seconds", ())] == 1700000000


# ----------------------------------------------------------------- filesystems


def fs_host(fake, fs, cfg_extra=None, stats=None):
    cfg = parse_config({"host": {"filesystems": cfg_extra or {}}})
    fs.statvfs = lambda path: stats[path] if isinstance(stats[path], os.statvfs_result) else (_ for _ in ()).throw(stats[path])
    return HostCollectors(cfg, fs)


def test_filesystem_metrics_discovery_dedupe_and_exclusions(fake, fs):
    fake.add_mount("/dev/mapper/rhel-root", "/", "xfs")
    fake.add_mount("/dev/sda1", "/boot", "xfs", "ro,relatime")
    fake.add_mount("/dev/sdb1", "/data", "ext4")
    fake.add_mount("/dev/sdb1", "/data-bind", "ext4")           # same device: counted once
    fake.add_mount("tmpfs", "/run", "tmpfs")                     # not a local disk fs
    fake.add_mount("10.0.0.9:/export", "/mnt/nfs", "nfs4")      # network fs is not auto-discovered
    fake.add_mount("/dev/sdc1", "/mnt/my disk", "ext4")          # escaped space
    fake.add_mount("/dev/sdd1", "/var/lib/containers/x", "xfs")
    stats = {
        "/": stat(1000, 400, 300, 500, 100), "/boot": stat(100, 50, 50, 10, 9), "/data": stat(2000, 0, 0, 800, 0),
        "/mnt/my disk": stat(0, 0, 0, 0, 0),                     # size 0 pseudo fs: skipped
        "/var/lib/containers/x": stat(10, 1, 1, 1, 1),
    }
    hc = fs_host(fake, fs, {"exclude_mountpoints": ["/var/lib/containers/*"]}, stats)
    ms = MetricSet()
    hc.filesystem(ms)
    s = samples_of(ms)

    def lbl(dev, mp, t):
        return (("device", dev), ("fstype", t), ("mountpoint", mp))

    assert s[("pxa_filesystem_size_bytes", lbl("/dev/mapper/rhel-root", "/", "xfs"))] == 1000 * 4096
    assert s[("pxa_filesystem_avail_bytes", lbl("/dev/mapper/rhel-root", "/", "xfs"))] == 300 * 4096
    assert s[("pxa_filesystem_free_bytes", lbl("/dev/mapper/rhel-root", "/", "xfs"))] == 400 * 4096
    assert s[("pxa_filesystem_files_free", lbl("/dev/mapper/rhel-root", "/", "xfs"))] == 100
    assert s[("pxa_filesystem_readonly", lbl("/dev/sda1", "/boot", "xfs"))] == 1
    assert s[("pxa_filesystem_readonly", lbl("/dev/mapper/rhel-root", "/", "xfs"))] == 0
    assert s[("pxa_filesystem_avail_bytes", lbl("/dev/sdb1", "/data", "ext4"))] == 0  # full
    assert hc.filesystem_mounts == ["/", "/boot", "/data"]


def test_filesystem_permission_error_skips_auto_mount_but_fails_explicit(fake, fs):
    fake.add_mount("/dev/sda1", "/", "xfs")
    fake.add_mount("/dev/sdb1", "/secret", "xfs")
    stats = {"/": stat(100, 50, 50, 10, 5), "/secret": PermissionError(13, "denied")}
    hc = fs_host(fake, fs, None, stats)
    ms = MetricSet()
    hc.filesystem(ms)  # auto mode: silently skipped, not a collector failure
    assert hc.filesystem_mounts == ["/"]
    hc = fs_host(fake, fs, {"mountpoints": ["/", "/secret", "/missing"]}, stats)
    with pytest.raises(PartialFailure) as e:
        hc.filesystem(MetricSet())
    assert "/secret" in str(e.value) and "/missing: not mounted" in str(e.value)


def test_hung_mount_times_out_and_is_not_retried_while_blocked(fake, fs):
    fake.add_mount("/dev/sda1", "/", "xfs")
    fake.add_mount("10.0.0.9:/x", "/mnt/nfs", "nfs4")
    release = threading.Event()
    calls = []

    def fake_statvfs(path):
        calls.append(path)
        if path == "/mnt/nfs":
            release.wait(5)
        return stat(100, 50, 50, 10, 5)

    fs.statvfs = fake_statvfs
    cfg = parse_config({"host": {"filesystems": {"mountpoints": ["/", "/mnt/nfs"], "mount_timeout_seconds": 0.2}}})
    hc = HostCollectors(cfg, fs)
    t0 = time.monotonic()
    with pytest.raises(PartialFailure):
        hc.filesystem(MetricSet())
    assert time.monotonic() - t0 < 1.0
    n = calls.count("/mnt/nfs")
    t0 = time.monotonic()
    with pytest.raises(PartialFailure) as e:
        hc.filesystem(MetricSet())  # still blocked: no new call is made, returns immediately
    assert time.monotonic() - t0 < 0.15 and calls.count("/mnt/nfs") == n and "still blocked" in str(e.value)
    release.set()
    time.sleep(0.2)
    hc.filesystem(MetricSet())  # unblocked: works again
    assert "/mnt/nfs" in hc.filesystem_mounts


def test_filesystem_can_be_disabled(fake, fs):
    fake.add_mount("/dev/sda1", "/", "xfs")
    hc = fs_host(fake, fs, {"enabled": False}, {"/": stat(1, 1, 1, 1, 1)})
    ms = MetricSet()
    hc.filesystem(ms)
    assert samples_of(ms) == {}


# ---------------------------------------------------- hot-added disks and NICs


def test_auto_discovery_follows_hot_added_devices(fake, fs):
    hc = HostCollectors(parse_config({}), fs)
    assert hc.disks == ["sda"] and hc.nics == ["ens192"]
    (fake.sys / "block" / "sdb").mkdir()
    (fake.sys / "class" / "net" / "ens224" / "device").mkdir(parents=True)
    fake.write("diskstats", (fake.proc / "diskstats").read_text() + "   8      16 sdb 5 0 80 1 6 0 96 2 0 7 3 0 0 0 0 0 0\n")
    fake.write("net/dev", (fake.proc / "net/dev").read_text() + "ens224: 1 1 0 0 0 0 0 0 2 2 0 0 0 0 0 0\n")
    ms = MetricSet()
    hc.disk(ms)
    hc.network(ms)
    s = samples_of(ms)
    assert s[("pxa_disk_read_bytes_total", (("device", "sdb"),))] == 80 * 512
    assert ("pxa_network_receive_bytes_total", (("device", "ens224"),)) in s


def test_explicit_device_list_is_not_rediscovered(fake, fs):
    hc = HostCollectors(parse_config({"host": {"disk_devices": ["sda"]}}), fs)
    (fake.sys / "block" / "sdb").mkdir()
    hc.disk(MetricSet())
    assert hc.disks == ["sda"]


# ------------------------------------------------- Exporter-level fixes (collector)


def exporter_cfg(fake, tmp_path, app_port=None, deadline=3.0, app_timeout=1.0):
    osr = tmp_path / "os-release"
    osr.write_text('ID="rhel"\nVERSION_ID="9.6"\n')
    services = []
    if app_port:
        services.append({"name": "jeus-api", "kind": "jeus",
                         "application_metrics": {"url": f"http://127.0.0.1:{app_port}/m", "profile": "java_application",
                                                 "timeout_seconds": app_timeout}})
    return parse_config({"exporter": {"procfs_root": str(fake.proc), "sysfs_root": str(fake.sys),
                                      "os_release_path": str(osr), "collection_deadline_seconds": deadline,
                                      "inventory_refresh_seconds": 600, "cpu_affinity": "none"},
                         "host": {"disk_devices": ["sda"], "network_interfaces": ["ens192"]},
                         "services": services})


def test_inventory_status_is_reported_every_scrape_without_faking_freshness(fake, tmp_path):
    exp = Exporter(exporter_cfg(fake, tmp_path))
    s1 = parse_exposition(exp.render().decode())
    time.sleep(0.05)
    s2 = parse_exposition(exp.render().decode())
    exp.stop()
    for s in (s1, s2):
        assert sample(s, "pxa_collector_success", collector="inventory", service="") == 1
    # the refresh happened during the first scrape; the second scrape must not claim a newer success
    assert (sample(s1, "pxa_collector_last_success_timestamp_seconds", collector="inventory", service="")
            == sample(s2, "pxa_collector_last_success_timestamp_seconds", collector="inventory", service=""))
    assert sample(s2, "pxa_collector_last_success_timestamp_seconds", collector="cpu", service="") > \
        sample(s1, "pxa_collector_last_success_timestamp_seconds", collector="cpu", service="")


def test_failed_inventory_keeps_reporting_failure(fake, tmp_path):
    cfg = exporter_cfg(fake, tmp_path)
    cfg.exporter.os_release_path = str(tmp_path / "missing")
    exp = Exporter(cfg)
    for _ in range(3):
        s = parse_exposition(exp.render().decode())
        assert sample(s, "pxa_collector_success", collector="inventory", service="") == 0
    exp.stop()


def test_new_collectors_reported(fake, tmp_path):
    fake.add_mount("/dev/sda1", "/", "xfs")
    cfg = exporter_cfg(fake, tmp_path)
    exp = Exporter(cfg)
    exp.host.fs.statvfs = lambda p: stat(100, 40, 30, 10, 5)
    s = parse_exposition(exp.render().decode())
    exp.stop()
    for c in ("load", "filesystem"):
        assert sample(s, "pxa_collector_success", collector=c, service="") == 1, c
    assert sample(s, "pxa_filesystem_avail_bytes", device="/dev/sda1", mountpoint="/", fstype="xfs") == 30 * 4096


def test_app_duration_is_the_real_fetch_time(fake, tmp_path):
    release = threading.Event()

    def slow_fetch(cfg):
        time.sleep(0.3)
        return []

    exp = Exporter(exporter_cfg(fake, tmp_path, app_port=1))
    orig = collector_mod.fetch
    collector_mod.fetch = slow_fetch
    try:
        s = parse_exposition(exp.render().decode())
    finally:
        collector_mod.fetch = orig
        exp.stop()
    d = sample(s, "pxa_collector_duration_seconds", collector="application_metrics", service="jeus-api")
    assert sample(s, "pxa_collector_success", collector="application_metrics", service="jeus-api") == 1
    assert 0.28 <= d < 1.0  # previously ~0 because the clock started after the host collectors had finished


def test_blocked_app_fetch_is_not_stacked_and_recovers(fake, tmp_path):
    gate = threading.Event()
    calls = []

    def blocked_fetch(cfg):
        calls.append(time.monotonic())
        gate.wait(5)
        return []

    exp = Exporter(exporter_cfg(fake, tmp_path, app_port=1, deadline=0.3))
    orig = collector_mod.fetch
    collector_mod.fetch = blocked_fetch
    try:
        key = dict(collector="application_metrics", service="jeus-api")
        s1 = parse_exposition(exp.render().decode())
        assert sample(s1, "pxa_collector_success", **key) == 0
        assert sample(s1, "pxa_collector_duration_seconds", **key) >= 0.25  # time actually spent waiting
        t0 = time.monotonic()
        s2 = parse_exposition(exp.render().decode())
        assert time.monotonic() - t0 < 0.25                                # no waiting on a blocked service
        assert sample(s2, "pxa_collector_success", **key) == 0
        assert len(calls) == 1                                              # nothing queued behind the stuck call
        gate.set()
        time.sleep(0.2)
        s3 = parse_exposition(exp.render().decode())
        assert sample(s3, "pxa_collector_success", **key) == 1 and len(calls) == 2
    finally:
        gate.set()
        collector_mod.fetch = orig
        exp.stop()


# --------------------------------------------------- total HTTP deadline for apps


def trickle_server(body_delay=0.2, nbytes=50):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            try:
                c.recv(4096)
                c.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
                for _ in range(nbytes):
                    time.sleep(body_delay)
                    c.sendall(b"# comment\n")
            except OSError:
                pass
            finally:
                c.close()

    threading.Thread(target=serve, daemon=True).start()
    return srv


def test_fetch_total_deadline_cuts_off_trickling_server():
    srv = trickle_server()
    try:
        cfg = parse_config({"services": [{"name": "a", "application_metrics": {
            "profile": "python_application", "url": f"http://127.0.0.1:{srv.getsockname()[1]}/m",
            "timeout_seconds": 0.6}}]}).services[0].application_metrics
        t0 = time.monotonic()
        with pytest.raises(AppFetchError):
            fetch(cfg)
        assert time.monotonic() - t0 < 1.0  # each recv() succeeds (0.2 s) yet the total budget still applies
    finally:
        srv.close()


def _one_shot_server(response: bytes):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)

    def serve():
        c, _ = srv.accept()
        c.recv(4096)
        c.sendall(response)
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    return srv


@pytest.mark.parametrize("response,expect", [
    (b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n# TYPE x gauge\nx 1\n", "truncated"),
    (b"HTTP/1.1 503 Unavailable\r\n\r\nno", "HTTP 503"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n", "chunked"),
    (b"garbage", "malformed"),
])
def test_fetch_rejects_bad_responses(response, expect):
    srv = _one_shot_server(response)
    try:
        cfg = parse_config({"services": [{"name": "a", "application_metrics": {
            "profile": "python_application", "url": f"http://127.0.0.1:{srv.getsockname()[1]}/m",
            "timeout_seconds": 1}}]}).services[0].application_metrics
        with pytest.raises(AppFetchError, match=expect):
            fetch(cfg)
    finally:
        srv.close()


def test_fetch_ok_parses_metrics():
    body = b"# TYPE pxa_http_requests_total counter\npxa_http_requests_total{status_class=\"2xx\"} 7\n"
    srv = _one_shot_server(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    try:
        cfg = parse_config({"services": [{"name": "a", "application_metrics": {
            "profile": "python_application", "url": f"http://127.0.0.1:{srv.getsockname()[1]}/m"}}]}).services[0].application_metrics
        fams = fetch(cfg)
        assert fams[0].name == "pxa_http_requests"
    finally:
        srv.close()


# ------------------------------------------------------- HTTP/1.1 keep-alive


def test_server_speaks_http11_and_keeps_connection_open(fake, tmp_path):
    exp = Exporter(exporter_cfg(fake, tmp_path))
    srv = make_server("127.0.0.1", 0, exp)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        for _ in range(3):
            conn.request("GET", "/metrics")
            r = conn.getresponse()
            assert r.version == 11 and r.status == 200 and b"pxa_host_logical_cpus" in r.read()
        sock_before = conn.sock
        conn.request("GET", "/nope")
        r = conn.getresponse()
        assert r.status == 404
        r.read()
        assert conn.sock is sock_before  # same TCP connection served all four requests
        conn.close()
    finally:
        srv.shutdown()
        exp.stop()


# --------------------------------------------- config: group-shared config files


def test_listen_address_from_env_with_default(monkeypatch):
    monkeypatch.setenv("PXA_LISTEN_IP", "10.20.1.11")
    monkeypatch.delenv("PXA_PORT", raising=False)
    cfg = parse_config({"exporter": {"listen_address": "${PXA_LISTEN_IP}", "listen_port": "${PXA_PORT:-19200}"}})
    assert (cfg.exporter.listen_address, cfg.exporter.listen_port) == ("10.20.1.11", 19200)


def test_listen_env_missing_or_invalid(monkeypatch):
    monkeypatch.delenv("PXA_NOPE", raising=False)
    with pytest.raises(ConfigError, match="PXA_NOPE"):
        parse_config({"exporter": {"listen_address": "${PXA_NOPE}"}})
    monkeypatch.setenv("PXA_BADIP", "not-an-ip")
    with pytest.raises(ConfigError):
        parse_config({"exporter": {"listen_address": "${PXA_BADIP}"}})
    with pytest.raises(ConfigError, match="only one"):
        parse_config({"exporter": {"listen_address": "10.0.0.1", "listen_interface": "lo"}})


def test_listen_interface_resolves_to_its_ipv4():
    cfg = parse_config({"exporter": {"listen_interface": "lo"}})
    assert resolve_listen_address(cfg.exporter) == "127.0.0.1"
    cfg = parse_config({"exporter": {"listen_interface": "nonexistent0"}})
    with pytest.raises(ConfigError, match="nonexistent0"):
        resolve_listen_address(cfg.exporter)


def test_regex_with_dollar_is_not_treated_as_env(monkeypatch):
    cfg = parse_config({"services": [{"name": "w", "kind": "webtob", "access_log": {
        "path": "/x", "route_groups": [{"name": "static", "regex": r"\.(js|css)$"}]}}]})
    assert cfg.services[0].access_log.route_groups[0].regex.pattern == r"\.(js|css)$"


def test_filesystem_config_validation():
    with pytest.raises(ConfigError, match="absolute"):
        parse_config({"host": {"filesystems": {"mountpoints": ["data"]}}})
    with pytest.raises(ConfigError, match="unknown keys"):
        parse_config({"host": {"filesystems": {"bogus": 1}}})


def test_rewritten_proc_title_matches(fake, tmp_path):
    """redis-server rewrites argv to a single title string; match by its first word or comm."""
    from pxa_vm_exporter.config import parse_config
    from pxa_vm_exporter.collector import Exporter
    from conftest import parse_exposition, sample
    fake.add_proc(800, "redis-server", ["/app/redis/bin/redis-server 1.1.3.4:12345"])
    fake.add_proc(801, "redis-server", ["/app/redis/bin/redis-server 1.1.3.4:12346"])
    osr = tmp_path / "os-release"; osr.write_text('ID="rhel"\n')
    cfg = parse_config({"exporter": {"procfs_root": str(fake.proc), "sysfs_root": str(fake.sys),
                                     "os_release_path": str(osr), "cpu_affinity": "none"},
                        "host": {"filesystems": {"enabled": False}},
                        "services": [{"name": "redis", "kind": "generic",
                                      "checks": {"process": {"executable_basename": "redis-server", "min_count": 2}}}]})
    s = parse_exposition(Exporter(cfg).render().decode())
    assert sample(s, "pxa_service_state", service="redis", state="up") == 1


def test_different_programs_in_one_tree_each_count(fake, tmp_path):
    """WebToB: wsm starts htl and hth. All three count toward min_count 3; same-name forks still collapse."""
    from pxa_vm_exporter.config import parse_config
    from pxa_vm_exporter.collector import Exporter
    from conftest import parse_exposition, sample
    fake.add_proc(900, "wsm", ["wsm", "-b"])
    fake.add_proc(901, "htl", ["htl", "-b"], ppid=900)
    fake.add_proc(902, "hth", ["hth", "-b"], ppid=901)
    fake.add_proc(903, "hth", ["hth", "-b"], ppid=902)      # same-name fork: not an extra root
    osr = tmp_path / "os-release"; osr.write_text('ID="rhel"\n')
    def state(n):
        cfg = parse_config({"exporter": {"procfs_root": str(fake.proc), "sysfs_root": str(fake.sys),
                                         "os_release_path": str(osr), "cpu_affinity": "none"},
                            "host": {"filesystems": {"enabled": False}},
                            "services": [{"name": "webtob", "kind": "webtob",
                                          "checks": {"process": {"executable_basename": ["wsm", "htl", "hth"], "min_count": n}}}]})
        s = parse_exposition(Exporter(cfg).render().decode())
        return sample(s, "pxa_service_state", service="webtob", state="up")
    assert state(3) == 1
    assert state(4) == 0
