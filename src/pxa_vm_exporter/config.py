"""Configuration loading and validation."""

from __future__ import annotations

import ipaddress
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_BUCKETS: tuple[float, ...] = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60,
)
SERVICE_KINDS = {"webtob", "jeus", "uvicorn", "generic"}
LOG_FORMATS = {"webtob_5fix4_default", "common", "combined", "custom"}
PROFILES = {"java_application", "python_application"}
DEFAULT_DESCENDANT_EXCLUDES = (
    "multiprocessing.resource_tracker",
    "multiprocessing.semaphore_tracker",
    "multiprocessing.forkserver",
)
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


class ConfigError(ValueError):
    pass


@dataclass
class RouteGroup:
    name: str
    prefix: str | None = None
    regex: re.Pattern[str] | None = None

    def matches(self, path: str) -> bool:
        if self.prefix is not None:
            return path.startswith(self.prefix)
        assert self.regex is not None
        return self.regex.search(path) is not None


@dataclass
class ProcessCheck:
    executable_basename: tuple[str, ...] = ()
    argv_contains_exact: tuple[str, ...] = ()
    user: str | None = None
    uid: int | None = None
    include_descendants: bool = False
    min_count: int = 1
    min_descendants: int | None = None
    descendant_exclude_argv_contains: tuple[str, ...] = DEFAULT_DESCENDANT_EXCLUDES
    pid_file: str | None = None
    pid_file_slack_seconds: float = 2.0


@dataclass
class ListenCheck:
    address: str
    port: int


@dataclass
class AccessLogConfig:
    path: str
    format: str = "webtob_5fix4_default"
    regex: re.Pattern[str] | None = None
    duration_unit: str = "ms"
    poll_seconds: float = 2.0
    start_position: str = "end"
    max_bytes_per_poll: int = 8 * 1024 * 1024
    max_seconds_per_poll: float = 0.5
    route_groups: list[RouteGroup] = field(default_factory=list)
    route_group_default: str = "other"
    buckets: tuple[float, ...] = DEFAULT_BUCKETS


@dataclass
class AppMetricsConfig:
    profile: str
    url: str | None = None
    multiprocess_dir: str | None = None
    timeout_seconds: float = 1.0
    route_groups: list[RouteGroup] = field(default_factory=list)
    route_group_default: str = "other"
    buckets: tuple[float, ...] = DEFAULT_BUCKETS
    layer: str = "app"


@dataclass
class ServiceConfig:
    name: str
    kind: str
    policy: str = "all"
    process: ProcessCheck | None = None
    listen: ListenCheck | None = None
    access_log: AccessLogConfig | None = None
    application_metrics: AppMetricsConfig | None = None
    inventory_file: str | None = None


@dataclass
class ExporterConfig:
    listen_address: str = "127.0.0.1"
    listen_interface: str | None = None  # resolved to the interface's IPv4 address at startup
    listen_port: int = 19100
    cpu_affinity: str | int = "last_allowed"
    collection_deadline_seconds: float = 3.0
    inventory_refresh_seconds: float = 600.0
    procfs_root: str = "/proc"
    sysfs_root: str = "/sys"
    os_release_path: str = "/etc/os-release"
    log_level: str = "INFO"


DEFAULT_FS_TYPES = ("ext2", "ext3", "ext4", "xfs", "btrfs", "vfat", "f2fs")


@dataclass
class FilesystemConfig:
    """Filesystem space/inode collection. With `mountpoints` empty, local mounts of `fstypes` are
    discovered from /proc/self/mounts on every scrape. Network filesystems are not discovered by
    default because statvfs on a stale NFS mount can block."""

    enabled: bool = True
    mountpoints: list[str] = field(default_factory=list)
    fstypes: tuple[str, ...] = DEFAULT_FS_TYPES
    exclude_mountpoints: list[str] = field(default_factory=list)  # fnmatch patterns
    mount_timeout_seconds: float = 1.0


@dataclass
class HostConfig:
    disk_devices: list[str] = field(default_factory=list)
    network_interfaces: list[str] = field(default_factory=list)
    filesystems: FilesystemConfig = field(default_factory=FilesystemConfig)


@dataclass
class Config:
    exporter: ExporterConfig
    host: HostConfig
    services: list[ServiceConfig]


# --------------------------------------------------------------------------- helpers


def _as_tuple_str(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    raise ConfigError(f"{where}: expected string or list of strings")


def _num(value: Any, where: str, *, minimum: float | None = None, integer: bool = False) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: expected number")
    if integer and not isinstance(value, int):
        raise ConfigError(f"{where}: expected integer")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{where}: must be >= {minimum}")
    return value


_ENV_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*))?\}$")


def _expand_env(value: Any, where: str) -> Any:
    """`${NAME}` or `${NAME:-default}` -> environment value. Only used for listen settings, so
    regular expressions elsewhere in the file (which may contain `$`) are never touched."""
    if not isinstance(value, str):
        return value
    m = _ENV_RE.match(value.strip())
    if not m:
        return value
    name, default = m.group(1), m.group(2)
    got = os.environ.get(name)
    if got:
        return got
    if default is None:
        raise ConfigError(f"{where}: environment variable {name} is not set")
    return default


def resolve_listen_address(ex: "ExporterConfig") -> str:
    """Return the IP to bind. With listen_interface, read that interface's IPv4 address."""
    if not ex.listen_interface:
        return ex.listen_address
    import fcntl
    import socket
    import struct

    ifname = ex.listen_interface.encode()[:15]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            packed = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", ifname))  # SIOCGIFADDR
        except OSError as e:
            raise ConfigError(f"exporter.listen_interface: {ex.listen_interface!r} has no IPv4 address ({e})") from e
    return socket.inet_ntoa(packed[20:24])


def _check_keys(d: dict, allowed: set[str], where: str) -> None:
    unknown = set(d) - allowed
    if unknown:
        raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")


def _buckets(base: tuple[float, ...], extra: Any, where: str) -> tuple[float, ...]:
    values = set(base)
    for v in extra or []:
        values.add(float(_num(v, where, minimum=0)))
    out = tuple(sorted(values))
    if any(math.isinf(v) for v in out):
        raise ConfigError(f"{where}: +Inf is implicit")
    return out


def _route_groups(raw: Any, where: str) -> list[RouteGroup]:
    groups: list[RouteGroup] = []
    for i, item in enumerate(raw or []):
        w = f"{where}[{i}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{w}: expected mapping")
        _check_keys(item, {"name", "prefix", "regex"}, w)
        name = item.get("name")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ConfigError(f"{w}.name: invalid")
        if ("prefix" in item) == ("regex" in item):
            raise ConfigError(f"{w}: exactly one of prefix/regex required")
        if "prefix" in item:
            groups.append(RouteGroup(name=name, prefix=str(item["prefix"])))
        else:
            try:
                groups.append(RouteGroup(name=name, regex=re.compile(str(item["regex"]))))
            except re.error as e:
                raise ConfigError(f"{w}.regex: {e}") from e
    return groups


def _parse_listen(raw: dict, where: str) -> ListenCheck:
    _check_keys(raw, {"address", "port"}, where)
    addr = str(raw.get("address", "0.0.0.0"))
    if addr != "*":
        try:
            ipaddress.ip_address(addr)
        except ValueError as e:
            raise ConfigError(f"{where}.address: {e}") from e
    port = _num(raw.get("port"), f"{where}.port", minimum=1, integer=True)
    if port > 65535:
        raise ConfigError(f"{where}.port: out of range")
    return ListenCheck(address=addr, port=port)


def _parse_process(raw: dict, where: str) -> ProcessCheck:
    _check_keys(
        raw,
        {
            "executable_basename", "argv_contains_exact", "user", "include_descendants",
            "min_count", "min_descendants", "descendant_exclude_argv_contains",
            "pid_file", "pid_file_slack_seconds",
        },
        where,
    )
    pc = ProcessCheck(
        executable_basename=_as_tuple_str(raw.get("executable_basename"), f"{where}.executable_basename"),
        argv_contains_exact=_as_tuple_str(raw.get("argv_contains_exact"), f"{where}.argv_contains_exact"),
        include_descendants=bool(raw.get("include_descendants", False)),
        min_count=_num(raw.get("min_count", 1), f"{where}.min_count", minimum=1, integer=True),
        pid_file=raw.get("pid_file"),
        pid_file_slack_seconds=float(_num(raw.get("pid_file_slack_seconds", 2.0), f"{where}.pid_file_slack_seconds", minimum=0)),
    )
    if not pc.executable_basename and not pc.pid_file:
        raise ConfigError(f"{where}: executable_basename or pid_file required")
    if "min_descendants" in raw:
        pc.min_descendants = _num(raw["min_descendants"], f"{where}.min_descendants", minimum=0, integer=True)
        if not pc.include_descendants:
            raise ConfigError(f"{where}: min_descendants requires include_descendants: true")
    if "descendant_exclude_argv_contains" in raw:
        pc.descendant_exclude_argv_contains = _as_tuple_str(
            raw["descendant_exclude_argv_contains"], f"{where}.descendant_exclude_argv_contains"
        )
    user = raw.get("user")
    if user is not None:
        pc.user = str(user)
        if pc.user.isdigit():
            pc.uid = int(pc.user)
        else:
            import pwd

            try:
                pc.uid = pwd.getpwnam(pc.user).pw_uid
            except KeyError as e:
                raise ConfigError(f"{where}.user: unknown user {pc.user!r}") from e
    return pc


def _parse_access_log(raw: dict, where: str) -> AccessLogConfig:
    _check_keys(
        raw,
        {
            "path", "format", "regex", "duration_unit", "poll_seconds", "start_position",
            "max_bytes_per_poll", "max_seconds_per_poll", "route_groups", "route_group_default",
            "extra_buckets",
        },
        where,
    )
    if not isinstance(raw.get("path"), str):
        raise ConfigError(f"{where}.path: required")
    fmt = raw.get("format", "webtob_5fix4_default")
    if fmt not in LOG_FORMATS:
        raise ConfigError(f"{where}.format: one of {sorted(LOG_FORMATS)}")
    cfg = AccessLogConfig(
        path=raw["path"],
        format=fmt,
        poll_seconds=float(_num(raw.get("poll_seconds", 2.0), f"{where}.poll_seconds", minimum=0.1)),
        start_position=str(raw.get("start_position", "end")),
        max_bytes_per_poll=_num(raw.get("max_bytes_per_poll", 8 * 1024 * 1024), f"{where}.max_bytes_per_poll", minimum=4096, integer=True),
        max_seconds_per_poll=float(_num(raw.get("max_seconds_per_poll", 0.5), f"{where}.max_seconds_per_poll", minimum=0.01)),
        route_groups=_route_groups(raw.get("route_groups"), f"{where}.route_groups"),
        route_group_default=str(raw.get("route_group_default", "other")),
        buckets=_buckets(DEFAULT_BUCKETS, raw.get("extra_buckets"), f"{where}.extra_buckets"),
    )
    if cfg.start_position not in ("end", "beginning"):
        raise ConfigError(f"{where}.start_position: end or beginning")
    if fmt == "custom":
        rx = raw.get("regex")
        if not isinstance(rx, str):
            raise ConfigError(f"{where}.regex: required for custom format")
        try:
            cfg.regex = re.compile(rx)
        except re.error as e:
            raise ConfigError(f"{where}.regex: {e}") from e
        groups = set(cfg.regex.groupindex)
        if "status" not in groups or not ({"path", "request"} & groups):
            raise ConfigError(f"{where}.regex: named groups 'status' and 'path' or 'request' required")
        cfg.duration_unit = str(raw.get("duration_unit", "ms"))
        if "duration" in groups and cfg.duration_unit not in ("s", "ms", "us"):
            raise ConfigError(f"{where}.duration_unit: s, ms or us")
    elif "regex" in raw or "duration_unit" in raw:
        raise ConfigError(f"{where}: regex/duration_unit only valid with format: custom")
    return cfg


def _parse_app(raw: dict, where: str) -> AppMetricsConfig:
    _check_keys(
        raw,
        {"url", "multiprocess_dir", "timeout_seconds", "profile", "route_groups",
         "route_group_default", "extra_buckets"},
        where,
    )
    profile = raw.get("profile")
    if profile not in PROFILES:
        raise ConfigError(f"{where}.profile: one of {sorted(PROFILES)}")
    url, mpdir = raw.get("url"), raw.get("multiprocess_dir")
    if (url is None) == (mpdir is None):
        raise ConfigError(f"{where}: exactly one of url/multiprocess_dir required")
    if url is not None and not str(url).startswith(("http://127.", "http://localhost", "http://[::1]")):
        raise ConfigError(f"{where}.url: only loopback http endpoints are allowed")
    return AppMetricsConfig(
        profile=profile,
        url=url,
        multiprocess_dir=mpdir,
        timeout_seconds=float(_num(raw.get("timeout_seconds", 1.0), f"{where}.timeout_seconds", minimum=0.05)),
        route_groups=_route_groups(raw.get("route_groups"), f"{where}.route_groups"),
        route_group_default=str(raw.get("route_group_default", "other")),
        buckets=_buckets(DEFAULT_BUCKETS, raw.get("extra_buckets"), f"{where}.extra_buckets"),
    )


def _parse_service(raw: dict, idx: int) -> ServiceConfig:
    where = f"services[{idx}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: expected mapping")
    _check_keys(raw, {"name", "kind", "checks", "access_log", "application_metrics", "inventory_file"}, where)
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ConfigError(f"{where}.name: invalid")
    kind = raw.get("kind", "generic")
    if kind not in SERVICE_KINDS:
        raise ConfigError(f"{where}.kind: one of {sorted(SERVICE_KINDS)}")
    svc = ServiceConfig(name=name, kind=kind, inventory_file=raw.get("inventory_file"))
    checks = raw.get("checks") or {}
    _check_keys(checks, {"policy", "process", "listen"}, f"{where}.checks")
    svc.policy = checks.get("policy", "all")
    if svc.policy not in ("all", "any"):
        raise ConfigError(f"{where}.checks.policy: all or any")
    if checks.get("process") is not None:
        svc.process = _parse_process(checks["process"], f"{where}.checks.process")
    if checks.get("listen") is not None:
        svc.listen = _parse_listen(checks["listen"], f"{where}.checks.listen")
    if raw.get("access_log") is not None:
        svc.access_log = _parse_access_log(raw["access_log"], f"{where}.access_log")
    if raw.get("application_metrics") is not None:
        svc.application_metrics = _parse_app(raw["application_metrics"], f"{where}.application_metrics")
    return svc


def parse_config(data: dict) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("top level: expected mapping")
    _check_keys(data, {"exporter", "host", "services"}, "top level")
    ex_raw = data.get("exporter") or {}
    _check_keys(
        ex_raw,
        {"listen_address", "listen_interface", "listen_port", "cpu_affinity", "collection_deadline_seconds",
         "inventory_refresh_seconds", "procfs_root", "sysfs_root", "os_release_path", "log_level"},
        "exporter",
    )
    raw_addr = _expand_env(ex_raw.get("listen_address"), "exporter.listen_address")
    raw_if = _expand_env(ex_raw.get("listen_interface"), "exporter.listen_interface")
    raw_port = _expand_env(ex_raw.get("listen_port", 19100), "exporter.listen_port")
    if raw_addr is not None and raw_if is not None:
        raise ConfigError("exporter: set only one of listen_address and listen_interface")
    if isinstance(raw_port, str):
        if not raw_port.isdigit():
            raise ConfigError(f"exporter.listen_port: expected a number, got {raw_port!r}")
        raw_port = int(raw_port)
    ex = ExporterConfig(
        listen_address=str(raw_addr if raw_addr is not None else "127.0.0.1"),
        listen_interface=str(raw_if) if raw_if is not None else None,
        listen_port=_num(raw_port, "exporter.listen_port", minimum=1, integer=True),
        cpu_affinity=ex_raw.get("cpu_affinity", "last_allowed"),
        collection_deadline_seconds=float(_num(ex_raw.get("collection_deadline_seconds", 3.0), "exporter.collection_deadline_seconds", minimum=0.1)),
        inventory_refresh_seconds=float(_num(ex_raw.get("inventory_refresh_seconds", 600), "exporter.inventory_refresh_seconds", minimum=10)),
        procfs_root=str(ex_raw.get("procfs_root", "/proc")),
        sysfs_root=str(ex_raw.get("sysfs_root", "/sys")),
        os_release_path=str(ex_raw.get("os_release_path", "/etc/os-release")),
        log_level=str(ex_raw.get("log_level", "INFO")).upper(),
    )
    ca = ex.cpu_affinity
    if not (ca in ("first_allowed", "last_allowed", "none") or (isinstance(ca, int) and not isinstance(ca, bool) and ca >= 0)):
        raise ConfigError("exporter.cpu_affinity: first_allowed, last_allowed, none or CPU number")
    try:
        ipaddress.ip_address(ex.listen_address)
    except ValueError as e:
        raise ConfigError(f"exporter.listen_address: {e}") from e

    if ex.listen_port > 65535:
        raise ConfigError("exporter.listen_port: out of range")
    host_raw = data.get("host") or {}
    _check_keys(host_raw, {"disk_devices", "network_interfaces", "filesystems"}, "host")
    fs_raw = host_raw.get("filesystems") or {}
    _check_keys(fs_raw, {"enabled", "mountpoints", "fstypes", "exclude_mountpoints", "mount_timeout_seconds"},
                "host.filesystems")
    fsc = FilesystemConfig(
        enabled=bool(fs_raw.get("enabled", True)),
        mountpoints=list(_as_tuple_str(fs_raw.get("mountpoints"), "host.filesystems.mountpoints")),
        exclude_mountpoints=list(_as_tuple_str(fs_raw.get("exclude_mountpoints"), "host.filesystems.exclude_mountpoints")),
        mount_timeout_seconds=float(_num(fs_raw.get("mount_timeout_seconds", 1.0),
                                         "host.filesystems.mount_timeout_seconds", minimum=0.1)),
    )
    if "fstypes" in fs_raw:
        fsc.fstypes = _as_tuple_str(fs_raw["fstypes"], "host.filesystems.fstypes")
    for mp in fsc.mountpoints:
        if not mp.startswith("/"):
            raise ConfigError(f"host.filesystems.mountpoints: {mp!r} must be an absolute path")
    host = HostConfig(
        disk_devices=list(_as_tuple_str(host_raw.get("disk_devices"), "host.disk_devices")),
        network_interfaces=list(_as_tuple_str(host_raw.get("network_interfaces"), "host.network_interfaces")),
        filesystems=fsc,
    )

    services = [_parse_service(s, i) for i, s in enumerate(data.get("services") or [])]
    names = [s.name for s in services]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise ConfigError(f"services: duplicate names {sorted(dup)}")
    # One request-metrics source per service/layer: web layer comes from logs, app layer from app metrics.
    return Config(exporter=ex, host=host, services=services)


def load_config(path: str | Path) -> Config:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return parse_config(data or {})
