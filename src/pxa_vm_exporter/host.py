"""Host-level collectors: CPU, memory, disk, network, host info."""

from __future__ import annotations

from .config import Config
from .metrics import MetricSet
from .procfs import Procfs

SECTOR_BYTES = 512  # /proc/diskstats always counts 512-byte sectors


class PartialFailure(Exception):
    """Some series were emitted, but the collector did not fully succeed."""


class HostCollectors:
    def __init__(self, cfg: Config, fs: Procfs) -> None:
        self.cfg = cfg
        self.fs = fs
        self._disks = list(cfg.host.disk_devices)
        self._nics = list(cfg.host.network_interfaces)
        if not self._disks:
            self._disks = fs.auto_block_devices()
        if not self._nics:
            self._nics = fs.auto_net_interfaces()

    @property
    def disks(self) -> list[str]:
        return self._disks

    @property
    def nics(self) -> list[str]:
        return self._nics

    def cpu(self, ms: MetricSet) -> None:
        st = self.fs.read_cpu()
        hz = float(self.fs.clk_tck)
        for mode, ticks in st.ticks.items():
            ms.counter("pxa_host_cpu_seconds_total", "Host CPU time by mode (guest removed from user/nice).",
                       {"mode": mode}, ticks / hz)
        ms.gauge("pxa_host_logical_cpus", "Number of logical CPUs online.", {}, st.logical_cpus)

    def memory(self, ms: MetricSet) -> None:
        mi = self.fs.read_meminfo()
        ms.gauge("pxa_host_memory_total_bytes", "MemTotal.", {}, mi["MemTotal"])
        ms.gauge("pxa_host_memory_available_bytes", "MemAvailable.", {}, mi["MemAvailable"])
        ms.gauge("pxa_host_swap_used_bytes", "SwapTotal - SwapFree.", {},
                 max(0, mi.get("SwapTotal", 0) - mi.get("SwapFree", 0)))

    def disk(self, ms: MetricSet) -> None:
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


def read_os_release(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            k, sep, v = line.strip().partition("=")
            if sep:
                out[k] = v.strip().strip('"').strip("'")
    return out
