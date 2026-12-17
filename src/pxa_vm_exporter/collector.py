"""Scrape orchestration: runs every collector once per scrape, shares in-flight results
between concurrent scrapes and renders the exposition format."""

from __future__ import annotations

import concurrent.futures as cf
import json
import logging
import os
import pwd
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from prometheus_client import CollectorRegistry, ProcessCollector, generate_latest

from . import __version__
from .appmetrics import AppTransformer, apply_ops, fetch, multiproc_file_count
from .config import Config, ServiceConfig
from .host import HostCollectors, PartialFailure, read_os_release
from .metrics import MetricSet, StaticCollector
from .procfs import ListenTable, ProcessTable, Procfs
from .services import ServiceChecker, ServiceEvaluation
from .weblog import LogWorker

log = logging.getLogger(__name__)

# (collector, service, ok, duration_seconds, cached). `cached` entries re-report an earlier run
# (inventory refreshes only every inventory_refresh_seconds) and must not refresh last-success.
Result = tuple[str, str, bool, float, bool]


@dataclass
class _AppResult:
    ops: list | None
    nfiles: int | None
    error: str | None
    elapsed: float


class Exporter:
    def __init__(self, cfg: Config, affinity_cpu: int | None = None, listen_address: str | None = None) -> None:
        self.cfg = cfg
        self.affinity_cpu = affinity_cpu
        self.listen_address = listen_address
        self.fs = Procfs(cfg.exporter.procfs_root, cfg.exporter.sysfs_root)
        self.host = HostCollectors(cfg, self.fs)
        self.vis = self.fs.visibility()
        self.checkers = {
            s.name: ServiceChecker(s, self.fs) for s in cfg.services if s.process is not None or s.listen is not None
        }
        self.log_workers = {s.name: LogWorker(s.name, s.access_log) for s in cfg.services if s.access_log is not None}
        self._app_services = {s.name: s for s in cfg.services if s.application_metrics is not None}
        self.app = {name: AppTransformer(name, s.application_metrics) for name, s in self._app_services.items()}
        # At most one in-flight fetch per service (see collect), so one worker per service is always enough.
        self.pool = cf.ThreadPoolExecutor(max_workers=max(1, len(self.app)), thread_name_prefix="app")
        self._app_inflight: dict[str, cf.Future] = {}
        self._last_success: dict[tuple[str, str], float] = {}
        self._inventory_due = 0.0
        self._inventory_status: tuple[bool, float] | None = None
        self._host_info: dict[str, str] | None = None
        self._service_info: dict[str, dict[str, str]] = {}
        self._self_collector = ProcessCollector(registry=None)
        # single-flight state
        self._sf = threading.Condition()
        self._sf_running = False
        self._sf_gen = 0
        self._sf_result: bytes | None = None
        self.last_evaluations: dict[str, ServiceEvaluation] = {}

    # ----------------------------------------------------------- lifecycle

    def start(self) -> None:
        for w in self.log_workers.values():
            w.start()
        self.log_startup_diagnostics()

    def stop(self) -> None:
        for w in self.log_workers.values():
            w.stop()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def log_startup_diagnostics(self) -> None:
        try:
            user = pwd.getpwuid(self.vis.euid).pw_name
        except KeyError:
            user = str(self.vis.euid)
        log.info("pxa-vm-exporter %s user=%s cpu=%s hidepid=%s subset_pid=%s disks=%s nics=%s",
                 __version__, user, self.affinity_cpu, self.vis.hidepid, self.vis.subset_pid,
                 self.host.disks, self.host.nics)
        for s in self.cfg.services:
            if s.process is None:
                continue
            if self.vis.restricted and (s.process.uid is None or s.process.uid != self.vis.euid):
                log.warning("service %s: /proc hidepid=%s and process.user is %s; a missing process will be "
                            "reported as unknown, not down. Prefer a listen check on this VM.",
                            s.name, self.vis.hidepid, s.process.user or "unset")

    # ------------------------------------------------------------ helpers

    def _run(self, results: list[Result], collector: str, service: str, fn: Callable[[], Any]) -> Any:
        t0 = time.perf_counter()
        ok, out = True, None
        try:
            out = fn()
        except PartialFailure as e:
            ok = False
            log.debug("collector %s/%s partial: %s", collector, service, e)
        except Exception as e:  # one collector must never break the scrape
            ok = False
            log.warning("collector %s/%s failed: %s", collector, service, e)
        results.append((collector, service, ok, time.perf_counter() - t0, False))
        return out

    def _app_task(self, name: str) -> _AppResult:
        """Runs in a worker thread and never raises; elapsed is the real fetch+transform time."""
        t0 = time.monotonic()
        cfg = self._app_services[name].application_metrics
        try:
            fams = fetch(cfg)
            ops = self.app[name].transform(fams)
            nfiles = multiproc_file_count(cfg.multiprocess_dir) if cfg.multiprocess_dir else None
            return _AppResult(ops, nfiles, None, time.monotonic() - t0)
        except Exception as e:
            return _AppResult(None, None, str(e) or e.__class__.__name__, time.monotonic() - t0)

    def _refresh_inventory(self) -> None:
        osr = read_os_release(self.cfg.exporter.os_release_path)
        self._host_info = {
            "os_id": osr.get("ID", ""),
            "os_version": osr.get("VERSION_ID", ""),
            "kernel": self.fs.read_kernel_release(),
        }
        self.vis = self.fs.visibility()
        errors = []
        for s in self.cfg.services:
            info = {"runtime_version": "", "app_version": ""}
            if s.inventory_file:
                try:
                    with open(s.inventory_file, encoding="utf-8") as f:
                        data = json.load(f)
                    for k in info:
                        v = data.get(k, "")
                        info[k] = str(v)[:128] if v is not None else ""
                except (OSError, ValueError, AttributeError) as e:
                    errors.append(f"{s.name}: {e}")
            self._service_info[s.name] = info
        if errors:
            raise PartialFailure("; ".join(errors))

    # ------------------------------------------------------------- collect

    def _start_app_fetches(self, results: list[Result]) -> dict[str, tuple[cf.Future, float]]:
        started: dict[str, tuple[cf.Future, float]] = {}
        for name in self.app:
            prev = self._app_inflight.get(name)
            if prev is not None and not prev.done():
                # A previous fetch is still running (a multiprocess read cannot be interrupted).
                # Do not queue another one behind it; report the failure and wait for it to finish.
                log.warning("application_metrics/%s: previous fetch still running, skipping this scrape", name)
                results.append(("application_metrics", name, False, 0.0, False))
                continue
            fut = self.pool.submit(self._app_task, name)
            self._app_inflight[name] = fut
            started[name] = (fut, time.monotonic())
        return started

    def collect(self) -> MetricSet:
        ms = MetricSet()
        results: list[Result] = []
        start = time.monotonic()
        deadline = start + self.cfg.exporter.collection_deadline_seconds

        fetches = self._start_app_fetches(results)

        self._run(results, "cpu", "", lambda: self.host.cpu(ms))
        self._run(results, "load", "", lambda: self.host.load(ms))
        self._run(results, "memory", "", lambda: self.host.memory(ms))
        self._run(results, "disk", "", lambda: self.host.disk(ms))
        self._run(results, "filesystem", "", lambda: self.host.filesystem(ms))
        self._run(results, "network", "", lambda: self.host.network(ms))

        if time.monotonic() >= self._inventory_due:
            self._inventory_due = time.monotonic() + self.cfg.exporter.inventory_refresh_seconds
            fresh: list[Result] = []
            self._run(fresh, "inventory", "", self._refresh_inventory)
            self._inventory_status = (fresh[0][2], fresh[0][3])
            results.append(fresh[0])
        elif self._inventory_status is not None:
            # Re-report the last refresh every scrape so the series never goes stale between refreshes.
            results.append(("inventory", "", self._inventory_status[0], self._inventory_status[1], True))
        if self._host_info is not None:
            ms.gauge("pxa_host_info", "Host OS information.", self._host_info, 1)
        for s in self.cfg.services:
            info = self._service_info.get(s.name)
            if info is not None:
                ms.gauge("pxa_service_info", "Service deployment information.",
                         {"service": s.name, "kind": s.kind, **info}, 1)

        need_procs = any(s.process is not None for s in self.cfg.services)
        need_tcp = any(s.listen is not None for s in self.cfg.services)
        procs, listeners = ProcessTable(), ListenTable()
        if need_procs:
            procs = self._run(results, "process_table", "", self.fs.scan_processes) or ProcessTable(ok=False, error="scan failed")
            if not procs.ok:
                results[-1] = (*results[-1][:2], False, results[-1][3], False)
        if need_tcp:
            listeners = self._run(results, "tcp_table", "", self.fs.read_listeners) or ListenTable(ok=False, error="read failed")
            if not listeners.ok:
                results[-1] = (*results[-1][:2], False, results[-1][3], False)

        for name, checker in self.checkers.items():
            t0 = time.perf_counter()
            ev = checker.evaluate(ms, procs, listeners, self.vis)
            self.last_evaluations[name] = ev
            results.append(("service_checks", name, all(r is not None for r in ev.checks.values()),
                            time.perf_counter() - t0, False))

        for name, w in self.log_workers.items():
            t0 = time.perf_counter()
            w.emit(ms)
            ok, _ = w.healthy()
            results.append(("access_log", name, ok, time.perf_counter() - t0, False))

        for name, (fut, submitted) in fetches.items():
            ok, dur = False, 0.0
            try:
                res: _AppResult = fut.result(timeout=max(0.0, deadline - time.monotonic()))
                dur = res.elapsed
                if res.error is None:
                    apply_ops(ms, res.ops)
                    if res.nfiles is not None:
                        ms.gauge("pxa_application_multiproc_files", "prometheus_client multiprocess db files.",
                                 {"service": name}, res.nfiles)
                    ok = True
                else:
                    log.warning("application_metrics/%s failed: %s", name, res.error)
            except cf.TimeoutError:
                # The thread keeps running; _start_app_fetches will not stack another fetch behind it.
                dur = time.monotonic() - submitted
                log.warning("application_metrics/%s: exceeded collection deadline", name)
            results.append(("application_metrics", name, ok, dur, False))

        for s in self.cfg.services:
            feats = {
                "process_check": s.process is not None,
                "listen_check": s.listen is not None,
                "access_log": s.access_log is not None,
                "access_log_duration": s.access_log is not None and s.access_log.format not in ("common", "combined")
                and not (s.access_log.format == "custom" and "duration" not in s.access_log.regex.groupindex),
                "application_metrics": s.application_metrics is not None,
                "inventory": s.inventory_file is not None,
            }
            for feat, on in feats.items():
                if on:
                    ms.gauge("pxa_service_feature_enabled", "Configured features.", {"service": s.name, "feature": feat}, 1)

        now = time.time()
        for collector, service, ok, dur, cached in results:
            lbl = {"collector": collector, "service": service}
            if ok and not cached:
                self._last_success[(collector, service)] = now
            ms.gauge("pxa_collector_success", "1 if the collector succeeded in this scrape.", lbl, 1 if ok else 0)
            ms.gauge("pxa_collector_duration_seconds", "Collector duration.", lbl, dur)
            ts = self._last_success.get((collector, service))
            if ts is not None:
                ms.gauge("pxa_collector_last_success_timestamp_seconds", "Last successful run.", lbl, ts)
        ms.gauge("pxa_exporter_info", "Exporter build and CPU binding.",
                 {"version": __version__, "cpu": "" if self.affinity_cpu is None else str(self.affinity_cpu)}, 1)
        ms.gauge("pxa_exporter_scrape_duration_seconds", "Total collection time of this scrape.", {},
                 time.monotonic() - start)
        return ms

    def render_now(self) -> bytes:
        families = self.collect().families()
        families.extend(self._self_collector.collect())
        reg = CollectorRegistry(auto_describe=False)
        reg.register(StaticCollector(families))
        return generate_latest(reg)

    def render(self) -> bytes:
        """Single-flight: concurrent callers (e.g. Prometheus HA replicas) share one collection."""
        with self._sf:
            if self._sf_running:
                gen = self._sf_gen
                while self._sf_running and self._sf_gen == gen:
                    self._sf.wait()
                if self._sf_result is None:
                    raise RuntimeError("shared collection failed")
                return self._sf_result
            self._sf_running = True
        body: bytes | None = None
        try:
            body = self.render_now()
            return body
        finally:
            with self._sf:
                self._sf_result = body
                self._sf_gen += 1
                self._sf_running = False
                self._sf.notify_all()

    # ---------------------------------------------------------- diagnostics

    def diagnose(self) -> dict[str, Any]:
        self.collect()
        out: dict[str, Any] = {
            "version": __version__,
            "user": self.vis.euid,
            "listen_address": self.listen_address,
            "cpu_affinity": self.affinity_cpu,
            "proc_hidepid": self.vis.hidepid,
            "proc_subset_pid": self.vis.subset_pid,
            "disks": self.host.disks,
            "network_interfaces": self.host.nics,
            "filesystems": self.host.filesystem_mounts,
            "services": {},
        }
        for s in self.cfg.services:
            d: dict[str, Any] = {}
            ev = self.last_evaluations.get(s.name)
            if ev is not None:
                d["state"] = "unknown" if ev.up is None else ("up" if ev.up else "down")
                d["checks"] = {k: ("unknown" if v is None else ("ok" if v else "fail")) for k, v in ev.checks.items()}
                if ev.reasons:
                    d["reasons"] = ev.reasons
            if s.access_log is not None:
                from .weblog import resolve_log_path
                cur = resolve_log_path(s.access_log.path)
                d["access_log_file"] = cur
                d["access_log_readable"] = os.access(cur, os.R_OK)
            if s.application_metrics is not None:
                try:
                    fams = fetch(s.application_metrics)
                    d["application_metrics"] = f"ok ({len(fams)} families)"
                except Exception as e:
                    d["application_metrics"] = f"error: {e}"
            out["services"][s.name] = d
        return out
