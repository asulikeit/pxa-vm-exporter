"""Host-level collectors: CPU, load, memory, disk, filesystem, network, host info."""

from __future__ import annotations

import concurrent.futures as cf
import fnmatch
import logging
import os

from .config import Config
from .metrics import MetricSet
from .procfs import MountInfo, Procfs

log = logging.getLogger(__name__)

SECTOR_BYTES = 512  # /proc/diskstats always counts 512-byte sectors


class PartialFailure(Exception):
    """Some series were emitted, but the collector did not fully succeed."""


class HostCollectors:
    def __init__(self, cfg: Config, fs: Procfs) -> None:
        self.cfg = cfg
        self.fs = fs
        self._auto_disks = not cfg.host.disk_devices
        self._auto_nics = not cfg.host.network_interfaces
        self._disks = list(cfg.host.disk_devices) or fs.auto_block_devices()
        self._nics = list(cfg.host.network_interfaces) or fs.auto_net_interfaces()
        self._stat_pool: cf.ThreadPoolExecutor | None = None
        self._stat_inflight: dict[str, cf.Future] = {}
        self._fs_skipped_logged: set[str] = set()
        self._fs_mounts: list[str] = []

    @property
    def disks(self) -> list[str]:
        return self._disks

    @property
    def nics(self) -> list[str]:
        return self._nics

    @property
    def filesystem_mounts(self) -> list[str]:
        return self._fs_mounts

    # ------------------------------------------------------------------ cpu / load

    def cpu(self, ms: MetricSet) -> None:
        st = self.fs.read_cpu()
        hz = float(self.fs.clk_tck)
        for mode, ticks in st.ticks.items():
            ms.counter("pxa_host_cpu_seconds_total", "Host CPU time by mode (guest removed from user/nice).",
                       {"mode": mode}, ticks / hz)
        ms.gauge("pxa_host_logical_cpus", "Number of logical CPUs online.", {}, st.logical_cpus)
        if st.btime is not None:
            ms.gauge("pxa_host_boot_time_seconds", "Boot time as unix timestamp (btime). A change means the VM rebooted.",
                     {}, st.btime)

    def load(self, ms: MetricSet) -> None:
        l1, l5, l15 = self.fs.read_loadavg()
        ms.gauge("pxa_host_load1", "1-minute load average.", {}, l1)
        ms.gauge("pxa_host_load5", "5-minute load average.", {}, l5)
        ms.gauge("pxa_host_load15", "15-minute load average.", {}, l15)

    def memory(self, ms: MetricSet) -> None:
        mi = self.fs.read_meminfo()
        ms.gauge("pxa_host_memory_total_bytes", "MemTotal.", {}, mi["MemTotal"])
        ms.gauge("pxa_host_memory_available_bytes", "MemAvailable.", {}, mi["MemAvailable"])
        ms.gauge("pxa_host_swap_total_bytes", "SwapTotal (0 if no swap is configured).", {}, mi.get("SwapTotal", 0))
        ms.gauge("pxa_host_swap_used_bytes", "SwapTotal - SwapFree.", {},
                 max(0, mi.get("SwapTotal", 0) - mi.get("SwapFree", 0)))

    # ------------------------------------------------------------------ disk / network

    def _rediscover(self, kind: str, current: list[str], found: list[str]) -> list[str]:
        if set(found) != set(current):
            log.info("auto-discovered %s changed: %s -> %s", kind, current, found)
        return found

    def disk(self, ms: MetricSet) -> None:
        if self._auto_disks:  # hot-added disks appear without a restart
            self._disks = self._rediscover("disks", self._disks, self.fs.auto_block_devices())
        stats = self.fs.read_diskstats()
        missing = []
        for dev in self._disks:
            s = stats.get(dev)
            if s is None:
                missing.append(dev)
                continue
            lbl = {"device": dev}
            ms.counter("pxa_disk_read_bytes_total", "Bytes read.", lbl, s.sectors_read * SECTOR_BYTES)
            ms.counter("pxa_disk_written_bytes_total", "Bytes written.", lbl, s.sectors_written * SECTOR_BYTES)
            ms.counter("pxa_disk_reads_completed_total", "Reads completed.", lbl, s.reads_completed)
            ms.counter("pxa_disk_writes_completed_total", "Writes completed.", lbl, s.writes_completed)
            ms.counter("pxa_disk_io_time_seconds_total",
                       "Time the device had I/O in flight. Overstates saturation on multi-queue devices.",
                       lbl, s.io_ms / 1000.0)
        if missing:
            raise PartialFailure(f"disk devices not found: {missing}")

    def network(self, ms: MetricSet) -> None:
        if self._auto_nics:
            self._nics = self._rediscover("network interfaces", self._nics, self.fs.auto_net_interfaces())
        stats = self.fs.read_netdev()
        missing = []
        for nic in self._nics:
            s = stats.get(nic)
            if s is None:
                missing.append(nic)
                continue
            ms.counter("pxa_network_receive_bytes_total", "Bytes received.", {"device": nic}, s.rx_bytes)
            ms.counter("pxa_network_transmit_bytes_total", "Bytes transmitted.", {"device": nic}, s.tx_bytes)
            ms.counter("pxa_network_drops_total", "Dropped packets.", {"device": nic, "direction": "receive"}, s.rx_drop)
            ms.counter("pxa_network_drops_total", "Dropped packets.", {"device": nic, "direction": "transmit"}, s.tx_drop)
        if missing:
            raise PartialFailure(f"network interfaces not found: {missing}")

    # ------------------------------------------------------------------ filesystems

    def _select_mounts(self) -> tuple[list[MountInfo], list[str]]:
        """Returns (mounts to stat, explicitly requested mountpoints that are not mounted)."""
        fcfg = self.cfg.host.filesystems
        mounts = self.fs.read_mounts()
        if fcfg.mountpoints:
            by_mp = {m.mountpoint: m for m in mounts}  # later entry wins when something is mounted over it
            chosen = [by_mp[mp] for mp in fcfg.mountpoints if mp in by_mp]
            return chosen, [mp for mp in fcfg.mountpoints if mp not in by_mp]
        chosen, seen_dev = [], set()
        for m in mounts:
            if m.fstype not in fcfg.fstypes:
                continue
            if any(fnmatch.fnmatch(m.mountpoint, pat) for pat in fcfg.exclude_mountpoints):
                continue
            if m.device in seen_dev:  # bind mounts and btrfs subvolumes show the same space
                continue
            seen_dev.add(m.device)
            chosen.append(m)
        return chosen, []

    def _statvfs(self, mountpoint: str) -> os.statvfs_result:
        """statvfs with a timeout so a hung mount cannot stall the whole (single-threaded) scrape.
        A mount whose previous call is still blocked is skipped until that call returns."""
        timeout = self.cfg.host.filesystems.mount_timeout_seconds
        prev = self._stat_inflight.get(mountpoint)
        if prev is not None:
            if not prev.done():
                raise TimeoutError("previous statvfs call is still blocked")
            del self._stat_inflight[mountpoint]
        if self._stat_pool is None:
            self._stat_pool = cf.ThreadPoolExecutor(max_workers=8, thread_name_prefix="statvfs")
        fut = self._stat_pool.submit(self.fs.statvfs, mountpoint)
        try:
            return fut.result(timeout=timeout)
        except cf.TimeoutError:
            self._stat_inflight[mountpoint] = fut
            raise TimeoutError(f"statvfs timed out after {timeout}s") from None

    def filesystem(self, ms: MetricSet) -> None:
        fcfg = self.cfg.host.filesystems
        if not fcfg.enabled:
            return
        explicit = bool(fcfg.mountpoints)
        mounts, unmounted = self._select_mounts()
        problems = [f"{mp}: not mounted" for mp in unmounted]
        used = []
        for m in mounts:
            try:
                st = self._statvfs(m.mountpoint)
            except (PermissionError, FileNotFoundError) as e:
                if explicit:
                    problems.append(f"{m.mountpoint}: {e}")
                elif m.mountpoint not in self._fs_skipped_logged:
                    self._fs_skipped_logged.add(m.mountpoint)
                    log.info("filesystem %s skipped: %s", m.mountpoint, e)
                continue
            except (TimeoutError, OSError) as e:
                problems.append(f"{m.mountpoint}: {e}")
                continue
            size = st.f_blocks * st.f_frsize
            if size == 0:
                continue
            lbl = {"device": m.device, "mountpoint": m.mountpoint, "fstype": m.fstype}
            used.append(m.mountpoint)
            ms.gauge("pxa_filesystem_size_bytes", "Filesystem size.", lbl, size)
            ms.gauge("pxa_filesystem_free_bytes", "Free space including blocks reserved for root.", lbl,
                     st.f_bfree * st.f_frsize)
            ms.gauge("pxa_filesystem_avail_bytes", "Space available to unprivileged users.", lbl,
                     st.f_bavail * st.f_frsize)
            ms.gauge("pxa_filesystem_files", "Total inodes.", lbl, st.f_files)
            ms.gauge("pxa_filesystem_files_free", "Free inodes.", lbl, st.f_ffree)
            ms.gauge("pxa_filesystem_readonly", "1 if mounted read-only (a filesystem remounted ro after errors shows up here).",
                     lbl, 1 if m.readonly else 0)
        self._fs_mounts = used
        if problems:
            raise PartialFailure("; ".join(problems))


def read_os_release(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            k, sep, v = line.strip().partition("=")
            if sep:
                out[k] = v.strip().strip('"').strip("'")
    return out
