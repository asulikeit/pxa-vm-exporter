import ipaddress
import os
import time

import pytest

from pxa_vm_exporter.config import parse_config
from pxa_vm_exporter.host import HostCollectors, PartialFailure
from pxa_vm_exporter.metrics import MetricSet
from pxa_vm_exporter.procfs import ListenSocket, ListenTable, ProcessTable
from pxa_vm_exporter.services import (
    CpuAccumulator, ServiceChecker, combine, match_process, socket_satisfies,
)


def svc_cfg(**checks):
    return parse_config({"services": [{"name": "s", "kind": "generic", "checks": checks}]}).services[0]


def samples_of(ms: MetricSet) -> dict:
    out = {}
    for fam in ms.families():
        for s in fam.samples:
            out[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return out


# ------------------------------------------------------------------ procfs


def test_cpu_guest_removed_and_seconds(fake, fs):
    st = fs.read_cpu()
    assert st.ticks["user"] == 900 and st.ticks["nice"] == 160
    assert st.logical_cpus == 2 and st.btime == 1700000000
    ms = MetricSet()
    cfg = parse_config({})
    HostCollectors(cfg, fs).cpu(ms)
    s = samples_of(ms)
    hz = os.sysconf("SC_CLK_TCK")
    assert s[("pxa_host_cpu_seconds_total", (("mode", "user"),))] == pytest.approx(900 / hz)
    assert s[("pxa_host_cpu_seconds_total", (("mode", "guest"),))] == pytest.approx(100 / hz)


def test_memory_disk_network(fake, fs):
    cfg = parse_config({"host": {"disk_devices": ["sda"], "network_interfaces": ["ens192"]}})
    hc = HostCollectors(cfg, fs)
    ms = MetricSet()
    hc.memory(ms); hc.disk(ms); hc.network(ms)
    s = samples_of(ms)
    assert s[("pxa_host_swap_used_bytes", ())] == 500000 * 1024
    assert s[("pxa_host_swap_total_bytes", ())] > 0
    assert s[("pxa_disk_read_bytes_total", (("device", "sda"),))] == 2000 * 512
    assert s[("pxa_disk_io_time_seconds_total", (("device", "sda"),))] == 1.5
    assert s[("pxa_network_drops_total", (("device", "ens192"), ("direction", "transmit")))] == 4


def test_missing_device_is_partial_failure(fake, fs):
    hc = HostCollectors(parse_config({"host": {"disk_devices": ["sda", "sdz"]}}), fs)
    ms = MetricSet()
    with pytest.raises(PartialFailure):
        hc.disk(ms)
    assert ("pxa_disk_read_bytes_total", (("device", "sda"),)) in samples_of(ms)


def test_auto_devices_skip_dm_and_lo(fake, fs):
    hc = HostCollectors(parse_config({}), fs)
    assert hc.disks == ["sda"] and hc.nics == ["ens192"]


def test_tcp_tables(fake, fs):
    fake.listen("0.0.0.0", 8443)
    fake.listen("127.0.0.1", 18081)
    fake.listen("::", 8080)
    fake.listen("10.0.0.5", 9000, state="01")  # ESTABLISHED, ignored
    t = fs.read_listeners()
    assert ListenSocket(ipaddress.ip_address("0.0.0.0"), 8443) in t.sockets
    assert ListenSocket(ipaddress.ip_address("127.0.0.1"), 18081) in t.sockets
    assert ListenSocket(ipaddress.ip_address("::"), 8080) in t.sockets
    assert len(t.sockets) == 3


def test_comm_with_parens_and_spaces(fake, fs):
    fake.add_proc(10, "we(ird) name", ["/usr/bin/x"], utime=7, stime=3, start=55, rss=4)
    p = fs.scan_processes().procs[10]
    assert p.comm == "we(ird) name" and p.cpu_ticks == 10 and p.start_ticks == 55 and p.rss_pages == 4


def test_hidepid_parse(fake, fs):
    fake.set_hidepid("invisible")
    v = fs.visibility()
    assert v.hidepid == "invisible"
    fake.set_hidepid("2")
    assert fs.visibility().hidepid == "invisible"


# ---------------------------------------------------------------- listen rules


@pytest.mark.parametrize("cfg,sock,ok", [
    ("0.0.0.0", "0.0.0.0", True),
    ("0.0.0.0", "::", True),
    ("0.0.0.0", "127.0.0.1", False),
    ("::", "0.0.0.0", False),
    ("::", "::", True),
    ("10.1.1.1", "10.1.1.1", True),
    ("10.1.1.1", "::ffff:10.1.1.1", True),
    ("10.1.1.1", "0.0.0.0", True),
    ("10.1.1.1", "::", True),
    ("10.1.1.1", "10.1.1.2", False),
    ("fe80::1", "::", True),
    ("*", "127.0.0.1", True),
])
def test_socket_satisfies(cfg, sock, ok):
    assert socket_satisfies(cfg, ListenSocket(ipaddress.ip_address(sock), 1)) is ok


# --------------------------------------------------------------- process check


def test_process_match_and_zombie_and_kernel_thread(fake, fs):
    pc = svc_cfg(process={"executable_basename": "java", "argv_contains_exact": "-Dservice.name=jeus-api"}).process
    fake.add_proc(100, "java", ["/usr/lib/jvm/java-21/bin/java", "-Dservice.name=jeus-api-2"])  # not exact
    fake.add_proc(101, "java", ["/usr/lib/jvm/java-21/bin/java", "-Dservice.name=jeus-api"], state="Z")
    fake.add_proc(102, "java", [])  # kernel-thread-like (empty cmdline, not zombie)
    vis = fs.visibility()
    assert match_process(pc, fs.scan_processes(), fs, vis).result is False
    fake.add_proc(103, "java", ["/usr/lib/jvm/java-21/bin/java", "-Xmx2g", "-Dservice.name=jeus-api"])
    m = match_process(pc, fs.scan_processes(), fs, vis)
    assert m.result is True and [p.pid for p in m.roots] == [103]


def test_exe_name_uses_argv0_not_comm(fake, fs):
    pc = svc_cfg(process={"executable_basename": "python3.13"}).process
    # comm truncated / renamed by setproctitle, argv[0] is the interpreter path
    fake.add_proc(200, "uvicorn-main", ["/app/venv/bin/python3.13", "-m", "uvicorn", "gateway.main:app"])
    assert match_process(pc, fs.scan_processes(), fs, fs.visibility()).result is True


def test_uvicorn_descendants_and_min_descendants(fake, fs):
    pc = svc_cfg(process={
        "executable_basename": "python3.13", "argv_contains_exact": "gateway.main:app",
        "include_descendants": True, "min_descendants": 2,
    }).process
    py = "/app/venv/bin/python3.13"
    fake.add_proc(300, "python3.13", [py, "-m", "uvicorn", "gateway.main:app", "--workers", "2"], rss=100)
    fake.add_proc(301, "python3.13", [py, "-c", "from multiprocessing.resource_tracker import main;main(5)"], ppid=300, rss=5)
    fake.add_proc(302, "python3.13", [py, "-c", "from multiprocessing.spawn import spawn_main; spawn_main()"], ppid=300, rss=50)
    m = match_process(pc, fs.scan_processes(), fs, fs.visibility())
    assert m.result is False and "workers" in m.reason  # only one real worker
    fake.add_proc(303, "python3.13", [py, "-c", "from multiprocessing.spawn import spawn_main; spawn_main()"], ppid=300, rss=50)
    m = match_process(pc, fs.scan_processes(), fs, fs.visibility())
    assert m.result is True and len(m.members) == 4 and len(m.roots) == 1


def test_forked_children_sharing_argv_count_as_one_root(fake, fs):
    pc = svc_cfg(process={"executable_basename": "gunicorn", "min_count": 2}).process
    fake.add_proc(400, "gunicorn", ["/usr/bin/gunicorn", "app"])
    fake.add_proc(401, "gunicorn", ["/usr/bin/gunicorn", "app"], ppid=400)
    m = match_process(pc, fs.scan_processes(), fs, fs.visibility())
    assert len(m.roots) == 1 and m.result is False


def test_hidepid_invisible_gives_unknown_unless_same_user(fake, fs):
    fake.set_hidepid("invisible")
    vis = fs.visibility()
    if vis.privileged:  # running as root in CI
        vis = type(vis)(hidepid=vis.hidepid, subset_pid=False, gid=None, euid=12345, privileged=False)
    pc = svc_cfg(process={"executable_basename": "java"}).process
    assert match_process(pc, fs.scan_processes(), fs, vis).result is None
    pc.uid = vis.euid  # same account: invisibility does not apply
    assert match_process(pc, fs.scan_processes(), fs, vis).result is False


def test_unreadable_pids_give_unknown(fake, fs):
    pc = svc_cfg(process={"executable_basename": "java"}).process
    table = fs.scan_processes()
    table.unreadable.add(999)
    assert match_process(pc, table, fs, fs.visibility()).result is None


def test_pid_file_reuse_detection(fake, fs, tmp_path):
    pidfile = tmp_path / "app.pid"
    pidfile.write_text("500\n")
    hz = fs.clk_tck
    fake.set_uptime(1000)
    pc = svc_cfg(process={"executable_basename": "java", "pid_file": str(pidfile)}).process
    # started 100 s ago, pid file written just now -> genuine
    fake.add_proc(500, "java", ["java", "-jar", "a.jar"], start=int(900 * hz))
    assert match_process(pc, fs.scan_processes(), fs, fs.visibility()).result is True
    # pid file written 50 s ago, but the process started 10 s ago -> reused PID
    old = time.time() - 50
    os.utime(pidfile, (old, old))
    fake.add_proc(500, "java", ["java", "-jar", "a.jar"], start=int(990 * hz))
    m = match_process(pc, fs.scan_processes(), fs, fs.visibility())
    assert m.result is False and "reused" in m.reason
    pidfile.unlink()
    assert match_process(pc, fs.scan_processes(), fs, fs.visibility()).result is False


# ------------------------------------------------------------------ policies


@pytest.mark.parametrize("policy,results,expected", [
    ("all", [True, True], True), ("all", [True, False], False), ("all", [None, False], False),
    ("all", [True, None], None), ("any", [False, True], True), ("any", [False, None], None),
    ("any", [False, False], False), ("all", [], None),
])
def test_combine(policy, results, expected):
    assert combine(policy, results) is expected


def test_service_metrics_unknown_omits_up_but_sets_state(fake, fs):
    svc = svc_cfg(process={"executable_basename": "java"}, listen={"address": "0.0.0.0", "port": 8080})
    fake.listen("::", 8080)
    checker = ServiceChecker(svc, fs)
    table = fs.scan_processes()
    table.unreadable.add(1234)
    ms = MetricSet()
    checker.evaluate(ms, table, fs.read_listeners(), fs.visibility())
    s = samples_of(ms)
    assert ("pxa_service_up", (("service", "s"),)) not in s
    assert s[("pxa_service_state", (("service", "s"), ("state", "unknown")))] == 1
    assert s[("pxa_service_state", (("service", "s"), ("state", "down")))] == 0
    assert s[("pxa_service_observation_success", (("check", "process"), ("service", "s")))] == 0
    assert s[("pxa_service_port_listening", (("port", "8080"), ("service", "s")))] == 1


def test_port_down_is_definitive_even_if_process_unknown(fake, fs):
    svc = svc_cfg(process={"executable_basename": "java"}, listen={"address": "0.0.0.0", "port": 8080})
    table = fs.scan_processes()
    table.unreadable.add(1)
    ev = ServiceChecker(svc, fs).evaluate(MetricSet(), table, fs.read_listeners(), fs.visibility())
    assert ev.up is False


def test_tcp_read_failure_unknown():
    from pxa_vm_exporter.services import evaluate_listen
    from pxa_vm_exporter.config import ListenCheck

    assert evaluate_listen(ListenCheck("0.0.0.0", 80), ListenTable(ok=False, error="x")) is None


# --------------------------------------------------------------- CPU counter


def _p(pid, start, ticks):
    from pxa_vm_exporter.procfs import ProcInfo

    return ProcInfo(pid=pid, comm="x", state="S", ppid=1, cpu_ticks=ticks, start_ticks=start, rss_pages=0, argv=("x",), uid=0)


def test_cpu_accumulator():
    acc = CpuAccumulator()
    acc.update([_p(1, 100, 500), _p(2, 100, 300)], uptime_ticks=1000)
    assert acc.total_ticks == 0  # baseline at exporter start
    acc.update([_p(1, 100, 550), _p(2, 100, 310)], uptime_ticks=2500)
    assert acc.total_ticks == 60
    # worker 2 exited; new worker 3 born after last scan; PID 1 reused by a new process
    acc.update([_p(1, 2600, 20), _p(3, 2700, 40)], uptime_ticks=4000)
    assert acc.total_ticks == 60 + 20 + 40
    # counter never decreases even when processes vanish
    acc.update([], uptime_ticks=5000)
    assert acc.total_ticks == 120
