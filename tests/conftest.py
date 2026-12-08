"""Synthetic /proc and /sys trees for tests."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path

import pytest


def _hex4(ip: str) -> str:
    return ipaddress.IPv4Address(ip).packed[::-1].hex().upper()


def _hex6(ip: str) -> str:
    raw = ipaddress.IPv6Address(ip).packed
    return "".join(raw[i:i + 4][::-1].hex().upper() for i in range(0, 16, 4))


class FakeSystem:
    def __init__(self, base: Path) -> None:
        self.proc = base / "proc"
        self.sys = base / "sys"
        self.proc.mkdir()
        self.sys.mkdir()
        self.tcp: list[str] = []
        self.tcp6: list[str] = []
        self.write("uptime", "1000.00 1900.00\n")
        self.write("stat", "\n".join([
            "cpu  1000 200 300 5000 50 10 20 5 100 40",
            "cpu0 500 100 150 2500 25 5 10 2 50 20",
            "cpu1 500 100 150 2500 25 5 10 3 50 20",
            "btime 1700000000",
        ]) + "\n")
        self.write("meminfo", "MemTotal:       8000000 kB\nMemFree:  1000 kB\nMemAvailable:   6000000 kB\n"
                              "SwapTotal:      2000000 kB\nSwapFree:       1500000 kB\n")
        self.write("diskstats",
                   "   8       0 sda 100 0 2000 50 200 0 4000 80 0 1500 130 0 0 0 0 0 0\n"
                   "   8       1 sda1 90 0 1800 40 190 0 3800 70 0 1400 110 0 0 0 0 0 0\n"
                   " 253       0 dm-0 90 0 1800 40 190 0 3800 70 0 1400 110 0 0 0 0 0 0\n")
        self.write("net/dev",
                   "Inter-|   Receive                                                |  Transmit\n"
                   " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
                   "    lo: 100 1 0 0 0 0 0 0 100 1 0 0 0 0 0 0\n"
                   "ens192: 5000 50 0 3 0 0 0 0 7000 60 0 4 0 0 0 0\n")
        self.write("loadavg", "0.50 1.25 2.00 1/300 12345\n")
        self.mounts: list[str] = []
        self.flush_mounts()
        self.write("self/mountinfo", "22 1 0:21 / /proc rw,nosuid,nodev,noexec,relatime shared:12 - proc proc rw\n")
        self.write("sys/kernel/osrelease", "5.14.0-570.el9.x86_64\n")
        for d in ("sda",):
            (self.sys / "block" / d).mkdir(parents=True)
        (self.sys / "block" / "dm-0").mkdir(parents=True)
        (self.sys / "class" / "net" / "ens192" / "device").mkdir(parents=True)
        (self.sys / "class" / "net" / "lo").mkdir(parents=True)
        self.flush_tcp()

    def add_mount(self, device: str, mountpoint: str, fstype: str = "xfs", options: str = "rw,relatime") -> None:
        esc = mountpoint.replace("\\", "\\134").replace(" ", "\\040")
        self.mounts.append(f"{device} {esc} {fstype} {options} 0 0")
        self.flush_mounts()

    def flush_mounts(self) -> None:
        self.write("self/mounts", "".join(l + "\n" for l in self.mounts))

    def write(self, rel: str, text: str) -> None:
        p = self.proc / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def set_hidepid(self, value: str) -> None:
        self.write("self/mountinfo",
                   f"22 1 0:21 / /proc rw,nosuid,nodev,noexec,relatime shared:12 - proc proc rw,hidepid={value}\n")

    def set_uptime(self, seconds: float) -> None:
        self.write("uptime", f"{seconds:.2f} 0.00\n")

    def add_proc(self, pid: int, comm: str, argv: list[str] | None, *, state: str = "S", ppid: int = 1,
                 utime: int = 0, stime: int = 0, start: int = 100, rss: int = 10) -> None:
        rest = ["0"] * 44
        rest[0], rest[1] = state, str(ppid)
        rest[11], rest[12], rest[19], rest[21] = str(utime), str(stime), str(start), str(rss)
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(rest) + "\n")
        (d / "cmdline").write_bytes(b"" if not argv else b"\0".join(a.encode() for a in argv) + b"\0")

    def remove_proc(self, pid: int) -> None:
        d = self.proc / str(pid)
        for f in d.iterdir():
            f.unlink()
        d.rmdir()

    def listen(self, ip: str, port: int, state: str = "0A") -> None:
        if ":" in ip:
            self.tcp6.append(f"   0: {_hex6(ip)}:{port:04X} 00000000000000000000000000000000:0000 {state} 0 0 0 0 0 0 0 0")
        else:
            self.tcp.append(f"   0: {_hex4(ip)}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000 0 0 0")
        self.flush_tcp()

    def clear_listen(self) -> None:
        self.tcp, self.tcp6 = [], []
        self.flush_tcp()

    def flush_tcp(self) -> None:
        self.write("net/tcp", "  sl  local_address rem_address   st\n" + "".join(l + "\n" for l in self.tcp))
        self.write("net/tcp6", "  sl  local_address remote_address st\n" + "".join(l + "\n" for l in self.tcp6))


@pytest.fixture
def fake(tmp_path: Path) -> FakeSystem:
    return FakeSystem(tmp_path)


@pytest.fixture
def fs(fake: FakeSystem):
    from pxa_vm_exporter.procfs import Procfs

    return Procfs(str(fake.proc), str(fake.sys))


def parse_exposition(text: str) -> dict[tuple[str, tuple], float]:
    from prometheus_client.parser import text_string_to_metric_families

    out = {}
    for fam in text_string_to_metric_families(text):
        for s in fam.samples:
            out[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return out


def sample(samples: dict, name: str, **labels) -> float | None:
    return samples.get((name, tuple(sorted(labels.items()))))


os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
