"""Low-level readers for /proc and /sys. All paths are relative to configurable roots so
that tests can run against a synthetic tree."""

from __future__ import annotations

import errno
import ipaddress
import os
import re
from dataclasses import dataclass, field

TCP_LISTEN = "0A"
CPU_FIELDS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal", "guest", "guest_nice")


@dataclass(slots=True)
class CpuStat:
    ticks: dict[str, int]
    logical_cpus: int
    btime: int | None


@dataclass(slots=True)
class DiskStat:
    name: str
    reads_completed: int
    sectors_read: int
    writes_completed: int
    sectors_written: int
    io_ms: int


@dataclass(slots=True)
class NetDevStat:
    name: str
    rx_bytes: int
    rx_drop: int
    tx_bytes: int
    tx_drop: int


@dataclass(frozen=True, slots=True)
class MountInfo:
    device: str
    mountpoint: str
    fstype: str
    options: tuple[str, ...]

    @property
    def readonly(self) -> bool:
        return "ro" in self.options


_MOUNT_ESC = re.compile(r"\\([0-7]{3})")


def _unescape_mount(value: str) -> str:
    """/proc/self/mounts escapes space, tab, newline and backslash as octal (\\040 ...)."""
    return _MOUNT_ESC.sub(lambda m: chr(int(m.group(1), 8)), value)


@dataclass(slots=True)
class ProcInfo:
    pid: int
    comm: str
    state: str
    ppid: int
    cpu_ticks: int
    start_ticks: int
    rss_pages: int
    argv: tuple[str, ...] | None  # None: unreadable; () : empty (kernel thread / zombie)
    uid: int | None

    @property
    def exe_name(self) -> str:
        """argv[0] basename, falling back to comm. /proc/PID/exe is deliberately not used:
        readlink on it needs ptrace access and fails for other accounts' processes."""
        if self.argv:
            return os.path.basename(self.argv[0])
        return self.comm

    @property
    def is_kernel_thread(self) -> bool:
        return self.argv == () and self.state != "Z"


@dataclass
class ProcessTable:
    procs: dict[int, ProcInfo] = field(default_factory=dict)
    unreadable: set[int] = field(default_factory=set)  # permission denied on stat
    children: dict[int, list[int]] = field(default_factory=dict)
    uptime_ticks: int | None = None
    ok: bool = True
    error: str | None = None

    def descendants(self, pid: int) -> list[int]:
        out: list[int] = []
        stack = list(self.children.get(pid, ()))
        seen: set[int] = set()
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            out.append(p)
            stack.extend(self.children.get(p, ()))
        return out


@dataclass(frozen=True, slots=True)
class ListenSocket:
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address
    port: int


@dataclass
class ListenTable:
    sockets: set[ListenSocket] = field(default_factory=set)
    ok: bool = True
    error: str | None = None


@dataclass(frozen=True)
class ProcVisibility:
    hidepid: str  # "off", "noaccess", "invisible", "ptraceable", "unknown"
    subset_pid: bool
    gid: int | None
    euid: int
    privileged: bool

    @property
    def restricted(self) -> bool:
        return not self.privileged and self.hidepid not in ("off",)


_HIDEPID_NAMES = {"0": "off", "1": "noaccess", "2": "invisible", "4": "ptraceable",
                  "off": "off", "noaccess": "noaccess", "invisible": "invisible", "ptraceable": "ptraceable"}


def _decode_ipv4(hexaddr: str) -> ipaddress.IPv4Address:
    return ipaddress.IPv4Address(bytes.fromhex(hexaddr)[::-1])


def _decode_ipv6(hexaddr: str) -> ipaddress.IPv6Address:
    raw = bytes.fromhex(hexaddr)
    return ipaddress.IPv6Address(b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4)))


class Procfs:
    def __init__(self, root: str = "/proc", sysfs: str = "/sys") -> None:
        self.root = root.rstrip("/") or "/"
        self.sysfs = sysfs.rstrip("/") or "/"
        self.clk_tck = os.sysconf("SC_CLK_TCK")
        self.page_size = os.sysconf("SC_PAGE_SIZE")
        self.statvfs = os.statvfs  # replaceable in tests

    def _p(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)

    def _read(self, *parts: str) -> str:
        with open(self._p(*parts), encoding="ascii", errors="replace") as f:
            return f.read()

    # ------------------------------------------------------------------ host

    def read_cpu(self) -> CpuStat:
        ticks: dict[str, int] | None = None
        cpus = 0
        btime = None
        for line in self._read("stat").splitlines():
            if line.startswith("cpu "):
                vals = [int(v) for v in line.split()[1:]]
                vals += [0] * (len(CPU_FIELDS) - len(vals))
                ticks = dict(zip(CPU_FIELDS, vals))
                # user/nice already include guest/guest_nice: remove to avoid double counting.
                ticks["user"] = max(0, ticks["user"] - ticks["guest"])
                ticks["nice"] = max(0, ticks["nice"] - ticks["guest_nice"])
            elif line.startswith("cpu") and line[3:4].isdigit():
                cpus += 1
            elif line.startswith("btime "):
                btime = int(line.split()[1])
        if ticks is None:
            raise ValueError("no aggregate cpu line in stat")
        return CpuStat(ticks=ticks, logical_cpus=cpus, btime=btime)

    def read_uptime_ticks(self) -> int:
        return int(float(self._read("uptime").split()[0]) * self.clk_tck)

    def read_meminfo(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for line in self._read("meminfo").splitlines():
            key, _, rest = line.partition(":")
            parts = rest.split()
            if not parts:
                continue
            val = int(parts[0])
            if len(parts) > 1 and parts[1] == "kB":
                val *= 1024
            out[key] = val
        return out

    def read_diskstats(self) -> dict[str, DiskStat]:
        out: dict[str, DiskStat] = {}
        for line in self._read("diskstats").splitlines():
            f = line.split()
            if len(f) < 14:
                continue
            out[f[2]] = DiskStat(
                name=f[2],
                reads_completed=int(f[3]),
                sectors_read=int(f[5]),
                writes_completed=int(f[7]),
                sectors_written=int(f[9]),
                io_ms=int(f[12]),
            )
        return out

    def read_netdev(self) -> dict[str, NetDevStat]:
        out: dict[str, NetDevStat] = {}
        for line in self._read("net", "dev").splitlines()[2:]:
            name, _, rest = line.partition(":")
            f = rest.split()
            if len(f) < 16:
                continue
            out[name.strip()] = NetDevStat(
                name=name.strip(), rx_bytes=int(f[0]), rx_drop=int(f[3]), tx_bytes=int(f[8]), tx_drop=int(f[11])
            )
        return out

    def auto_block_devices(self) -> list[str]:
        base = os.path.join(self.sysfs, "block")
        skip = ("loop", "ram", "dm-", "zram", "sr", "md", "nbd", "fd")
        try:
            names = sorted(os.listdir(base))
        except OSError:
            return []
        return [n for n in names if not n.startswith(skip)]

    def auto_net_interfaces(self) -> list[str]:
        base = os.path.join(self.sysfs, "class", "net")
        try:
            names = sorted(os.listdir(base))
        except OSError:
            return []
        out = []
        for n in names:
            d = os.path.join(base, n)
            if n == "lo" or os.path.exists(os.path.join(d, "master")):
                continue  # loopback, or bond/bridge slave counted via its master
            if os.path.exists(os.path.join(d, "device")) or os.path.isdir(os.path.join(d, "bonding")):
                out.append(n)
        return out

    def read_kernel_release(self) -> str:
        return self._read("sys", "kernel", "osrelease").strip()

    # ------------------------------------------------------------- processes

    def visibility(self) -> ProcVisibility:
        hidepid, subset, gid = "off", False, None
        try:
            text = self._read("self", "mountinfo")
        except OSError:
            hidepid = "unknown"
            text = ""
        for line in text.splitlines():
            pre, sep, post = line.partition(" - ")
            if not sep:
                continue
            fields = pre.split()
            post_f = post.split()
            if len(fields) < 5 or len(post_f) < 3 or post_f[0] != "proc" or fields[4] != "/proc":
                continue
            for opt in post_f[2].split(","):
                k, _, v = opt.partition("=")
                if k == "hidepid":
                    hidepid = _HIDEPID_NAMES.get(v, "unknown")
                elif k == "subset" and v == "pid":
                    subset = True
                elif k == "gid" and v.isdigit():
                    gid = int(v)
        euid = os.geteuid()
        privileged = euid == 0 or (gid is not None and gid in os.getgroups())
        return ProcVisibility(hidepid=hidepid, subset_pid=subset, gid=gid, euid=euid, privileged=privileged)

    def read_proc(self, pid: int) -> ProcInfo:
        """Raises PermissionError / FileNotFoundError / ProcessLookupError."""
        d = self._p(str(pid))
        with open(os.path.join(d, "stat"), "rb") as f:
            raw = f.read().decode("utf-8", "replace")
        lpar, rpar = raw.find("("), raw.rfind(")")
        comm = raw[lpar + 1:rpar]
        rest = raw[rpar + 2:].split()
        argv: tuple[str, ...] | None
        try:
            with open(os.path.join(d, "cmdline"), "rb") as f:
                cmd = f.read()
            parts = cmd.split(b"\0")
            if parts and parts[-1] == b"":
                parts.pop()
            argv = tuple(p.decode("utf-8", "replace") for p in parts)
        except PermissionError:
            argv = None
        try:
            uid: int | None = os.stat(d).st_uid
        except OSError:
            uid = None
        return ProcInfo(
            pid=pid,
            comm=comm,
            state=rest[0],
            ppid=int(rest[1]),
            cpu_ticks=int(rest[11]) + int(rest[12]),
            start_ticks=int(rest[19]),
            rss_pages=int(rest[21]),
            argv=argv,
            uid=uid,
        )

    def scan_processes(self) -> ProcessTable:
        table = ProcessTable()
        try:
            table.uptime_ticks = self.read_uptime_ticks()
            names = os.listdir(self.root)
        except OSError as e:
            table.ok, table.error = False, str(e)
            return table
        for name in names:
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                info = self.read_proc(pid)
            except PermissionError:
                table.unreadable.add(pid)
                continue
            except (FileNotFoundError, ProcessLookupError):
                continue  # exited during scan
            except OSError as e:
                if e.errno in (errno.ESRCH, errno.ENOENT):
                    continue
                table.unreadable.add(pid)
                continue
            except (ValueError, IndexError):
                continue  # torn read of a dying process
            table.procs[pid] = info
            table.children.setdefault(info.ppid, []).append(pid)
        return table

    # ------------------------------------------------------- load, mounts

    def read_loadavg(self) -> tuple[float, float, float]:
        f = self._read("loadavg").split()
        return float(f[0]), float(f[1]), float(f[2])

    def read_mounts(self) -> list[MountInfo]:
        out: list[MountInfo] = []
        for line in self._read("self", "mounts").splitlines():
            f = line.split()
            if len(f) < 4:
                continue
            out.append(MountInfo(device=_unescape_mount(f[0]), mountpoint=_unescape_mount(f[1]),
                                 fstype=f[2], options=tuple(f[3].split(","))))
        return out

    # ------------------------------------------------------------------- tcp

    def read_listeners(self) -> ListenTable:
        table = ListenTable()
        for fname, decode in (("tcp", _decode_ipv4), ("tcp6", _decode_ipv6)):
            try:
                text = self._read("net", fname)
            except FileNotFoundError:
                continue  # e.g. IPv6 disabled
            except OSError as e:
                table.ok, table.error = False, f"{fname}: {e}"
                continue
            for line in text.splitlines()[1:]:
                f = line.split()
                if len(f) < 4 or f[3] != TCP_LISTEN:
                    continue
                addr, _, port = f[1].partition(":")
                try:
                    table.sockets.add(ListenSocket(decode(addr), int(port, 16)))
                except ValueError:
                    continue
        return table
