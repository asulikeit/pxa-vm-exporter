"""Service liveness checks and per-service process resource metrics."""

from __future__ import annotations

import ipaddress
import os
import time
from dataclasses import dataclass, field

from .config import ListenCheck, ProcessCheck, ServiceConfig
from .metrics import MetricSet
from .procfs import ListenSocket, ListenTable, ProcessTable, ProcInfo, ProcVisibility, Procfs

Tri = bool | None  # True: satisfied, False: definitively failed, None: cannot determine

_W4 = ipaddress.IPv4Address("0.0.0.0")
_W6 = ipaddress.IPv6Address("::")


# ------------------------------------------------------------------ listen check


def socket_satisfies(cfg_addr: str, sock: ListenSocket) -> bool:
    if cfg_addr == "*":
        return True
    want = ipaddress.ip_address(cfg_addr)
    have = sock.ip
    mapped = have.ipv4_mapped if isinstance(have, ipaddress.IPv6Address) else None
    if want == _W4:
        return have == _W4 or have == _W6  # dual-stack '::' also accepts IPv4 (bindv6only=0)
    if want == _W6:
        return have == _W6
    if want.version == 4:
        return have == want or mapped == want or have in (_W4, _W6)
    return have == want or have == _W6


def evaluate_listen(lc: ListenCheck, table: ListenTable) -> Tri:
    found = any(s.port == lc.port and socket_satisfies(lc.address, s) for s in table.sockets)
    if found:
        return True
    return False if table.ok else None


# ----------------------------------------------------------------- process check


@dataclass
class ProcessMatch:
    result: Tri
    roots: list[ProcInfo] = field(default_factory=list)
    members: list[ProcInfo] = field(default_factory=list)  # roots + descendants (resource accounting)
    reason: str = ""


def _argv_ok(pc: ProcessCheck, p: ProcInfo) -> bool | None:
    if not pc.argv_contains_exact:
        return True
    if p.argv is None:
        return None
    return all(a in p.argv for a in pc.argv_contains_exact)


def _name_matches(names: tuple[str, ...], p: ProcInfo) -> bool:
    """argv[0] basename or comm. Programs such as redis-server rewrite their argv into one
    space-separated title ("/app/redis/bin/redis-server 1.1.3.4:12345"), so the part before the
    first space is also tried."""
    exe = p.exe_name
    cands = {exe, exe.split(" ", 1)[0], p.comm}
    return any(c in names for c in cands if c)


def _identity_ok(pc: ProcessCheck, p: ProcInfo) -> bool | None:
    if p.state in ("Z", "X") or p.is_kernel_thread:
        return False
    if pc.uid is not None and p.uid is not None and p.uid != pc.uid:
        return False
    if pc.executable_basename and not _name_matches(pc.executable_basename, p):
        return False
    return _argv_ok(pc, p)


def _visibility_uncertain(pc: ProcessCheck, table: ProcessTable, vis: ProcVisibility) -> str | None:
    if not table.ok:
        return f"process scan failed: {table.error}"
    if table.unreadable:
        return f"{len(table.unreadable)} PIDs unreadable (hidepid=noaccess or permissions)"
    if vis.restricted and vis.hidepid != "noaccess":
        if pc.uid is None or pc.uid != vis.euid:
            return f"/proc mounted with hidepid={vis.hidepid}; other accounts' PIDs are invisible"
    return None


def _pid_file_match(pc: ProcessCheck, table: ProcessTable, fs: Procfs, vis: ProcVisibility) -> ProcessMatch:
    assert pc.pid_file
    try:
        st = os.stat(pc.pid_file)
        with open(pc.pid_file, encoding="ascii") as f:
            pid = int(f.read().strip().split()[0])
    except FileNotFoundError:
        return ProcessMatch(False, reason="pid file absent")
    except PermissionError as e:
        return ProcessMatch(None, reason=f"pid file unreadable: {e}")
    except (ValueError, IndexError):
        return ProcessMatch(False, reason="pid file malformed")
    p = table.procs.get(pid)
    if p is None:
        if pid in table.unreadable:
            return ProcessMatch(None, reason="pid unreadable")
        why = _visibility_uncertain(pc, table, vis)
        return ProcessMatch(None if why else False, reason=why or f"pid {pid} not running")
    ok = _identity_ok(pc, p)
    if ok is None:
        return ProcessMatch(None, reason="cmdline unreadable")
    if not ok:
        return ProcessMatch(False, reason=f"pid {pid} identity mismatch (reused PID?)")
    if table.uptime_ticks is not None:
        age = (table.uptime_ticks - p.start_ticks) / fs.clk_tck
        started_at = time.time() - age
        if started_at > st.st_mtime + pc.pid_file_slack_seconds:
            return ProcessMatch(False, reason=f"pid {pid} started after pid file was written (reused PID)")
    return ProcessMatch(True, roots=[p])


def match_process(pc: ProcessCheck, table: ProcessTable, fs: Procfs, vis: ProcVisibility) -> ProcessMatch:
    if pc.pid_file:
        m = _pid_file_match(pc, table, fs, vis)
    else:
        matched: dict[int, ProcInfo] = {}
        argv_unknown = False
        self_pid = os.getpid()
        for p in table.procs.values():
            if p.pid == self_pid:
                continue  # never count the exporter itself
            ok = _identity_ok(pc, p)
            if ok:
                matched[p.pid] = p
            elif ok is None:
                argv_unknown = True
        # roots: matches with no matching ancestor of the same program (fork-based workers share
        # argv with their parent). A matched ancestor running a different program (WebToB wsm
        # starting htl/hth) does not absorb the child: each program is counted on its own.
        roots = []
        for p in matched.values():
            anc, depth = p.ppid, 0
            while anc and depth < 64:
                if anc in matched and matched[anc].exe_name == p.exe_name:
                    break
                parent = table.procs.get(anc)
                anc = parent.ppid if parent else 0
                depth += 1
            else:
                roots.append(p)
        roots.sort(key=lambda p: p.pid)
        if len(roots) >= pc.min_count:
            m = ProcessMatch(True, roots=roots)
        else:
            why = _visibility_uncertain(pc, table, vis)
            if why is None and argv_unknown:
                why = "cmdline unreadable for candidate processes"
            m = ProcessMatch(None if why else False, roots=roots,
                             reason=why or f"{len(roots)} matching processes < min_count {pc.min_count}")
    members: dict[int, ProcInfo] = {p.pid: p for p in m.roots}
    if pc.include_descendants:
        for r in m.roots:
            for d in table.descendants(r.pid):
                dp = table.procs.get(d)
                if dp and dp.state not in ("Z", "X"):
                    members.setdefault(d, dp)
    m.members = sorted(members.values(), key=lambda p: p.pid)
    if m.result is True and pc.min_descendants is not None:
        root_ids = {r.pid for r in m.roots}
        workers = [
            p for p in m.members
            if p.pid not in root_ids
            and not (p.argv and any(x in " ".join(p.argv) for x in pc.descendant_exclude_argv_contains))
        ]
        if len(workers) < pc.min_descendants:
            m.result = False
            m.reason = f"{len(workers)} workers < min_descendants {pc.min_descendants}"
    return m


# ------------------------------------------------------------------ CPU counter


@dataclass
class CpuAccumulator:
    """Synthetic per-service CPU counter built from (PID, start time) deltas."""

    prev: dict[tuple[int, int], int] = field(default_factory=dict)
    total_ticks: int = 0
    last_uptime_ticks: int | None = None

    def update(self, procs: list[ProcInfo], uptime_ticks: int | None) -> None:
        cur: dict[tuple[int, int], int] = {}
        for p in procs:
            key = (p.pid, p.start_ticks)
            cur[key] = p.cpu_ticks
            if key in self.prev:
                self.total_ticks += max(0, p.cpu_ticks - self.prev[key])
            elif self.last_uptime_ticks is not None and p.start_ticks > self.last_uptime_ticks:
                self.total_ticks += p.cpu_ticks  # born since the last scan: count it fully
            # else: present when the exporter started; establish a baseline only
        self.prev = cur
        if uptime_ticks is not None:
            self.last_uptime_ticks = uptime_ticks


# ------------------------------------------------------------------ evaluation


def combine(policy: str, results: list[Tri]) -> Tri:
    if not results:
        return None
    if policy == "any":
        if any(r is True for r in results):
            return True
        return False if all(r is False for r in results) else None
    if any(r is False for r in results):
        return False
    return True if all(r is True for r in results) else None


@dataclass
class ServiceEvaluation:
    up: Tri
    checks: dict[str, Tri]
    reasons: dict[str, str]


class ServiceChecker:
    def __init__(self, svc: ServiceConfig, fs: Procfs) -> None:
        self.svc = svc
        self.fs = fs
        self.cpu = CpuAccumulator()

    def evaluate(self, ms: MetricSet, procs: ProcessTable, listeners: ListenTable, vis: ProcVisibility) -> ServiceEvaluation:
        svc, name = self.svc, self.svc.name
        checks: dict[str, Tri] = {}
        reasons: dict[str, str] = {}

        if svc.process is not None:
            m = match_process(svc.process, procs, self.fs, vis)
            checks["process"] = m.result
            if m.reason:
                reasons["process"] = m.reason
            if procs.ok:
                self.cpu.update(m.members, procs.uptime_ticks)
                ms.counter("pxa_service_process_cpu_seconds_total",
                           "CPU time of service processes accumulated from per-PID deltas.",
                           {"service": name}, self.cpu.total_ticks / float(self.fs.clk_tck))
            if m.result is not None:
                ms.gauge("pxa_service_process_up", "Process check satisfied.", {"service": name}, 1 if m.result else 0)
                ms.gauge("pxa_service_process_count", "Service processes (roots and tracked descendants).",
                         {"service": name}, len(m.members))
                ms.gauge("pxa_service_process_resident_memory_bytes",
                         "Sum of RSS of service processes (shared pages may be counted more than once).",
                         {"service": name}, sum(p.rss_pages for p in m.members) * self.fs.page_size)

        if svc.listen is not None:
            r = evaluate_listen(svc.listen, listeners)
            checks["listen"] = r
            if r is None:
                reasons["listen"] = listeners.error or "tcp table unreadable"
            else:
                ms.gauge("pxa_service_port_listening", "TCP LISTEN socket present for the configured address.",
                         {"service": name, "port": str(svc.listen.port)}, 1 if r else 0)

        for check, r in checks.items():
            ms.gauge("pxa_service_observation_success", "1 if the check could be evaluated.",
                     {"service": name, "check": check}, 0 if r is None else 1)

        up = combine(svc.policy, list(checks.values()))
        if checks:
            if up is not None:
                ms.gauge("pxa_service_up", "Service liveness (omitted when undeterminable).", {"service": name}, 1 if up else 0)
            state = "unknown" if up is None else ("up" if up else "down")
            for s in ("up", "down", "unknown"):
                ms.gauge("pxa_service_state", "Service state; exactly one state is 1.",
                         {"service": name, "state": s}, 1 if s == state else 0)
        return ServiceEvaluation(up=up, checks=checks, reasons=reasons)
