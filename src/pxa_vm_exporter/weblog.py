"""WebToB access log tailing and aggregation."""

from __future__ import annotations

import bisect
import glob
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field

from .config import AccessLogConfig, RouteGroup
from .metrics import MetricSet

log = logging.getLogger(__name__)

_Q = r'"(?P<request>(?:[^"\\]|\\.)*)"'
FORMAT_REGEX = {
    # WebToB 5 Fix#4 DEFAULT: %h %t "%r" %s %b %D   (%D in milliseconds)
    "webtob_5fix4_default": re.compile(
        r'^(?P<host>\S+) \[(?P<time>[^\]]*)\] ' + _Q + r' (?P<status>\d{3}) (?P<bytes>\S+) (?P<duration>\d+(?:\.\d+)?)\s*$'
    ),
    # COMMON: %h %l %u %t "%r" %s %b
    "common": re.compile(r'^\S+ \S+ \S+ \[[^\]]*\] ' + _Q + r' (?P<status>\d{3}) \S+\s*$'),
    # COMBINED: COMMON + "%{Referer}i" "%{User-Agent}i"
    "combined": re.compile(
        r'^\S+ \S+ \S+ \[[^\]]*\] ' + _Q + r' (?P<status>\d{3}) \S+ "(?:[^"\\]|\\.)*" "(?:[^"\\]|\\.)*"\s*$'
    ),
}
UNIT_DIVISOR = {"s": 1.0, "ms": 1000.0, "us": 1_000_000.0}
MAX_LINE = 64 * 1024
READ_CHUNK = 256 * 1024


def request_path(request: str) -> str:
    parts = request.split(" ")
    target = parts[1] if len(parts) >= 2 else parts[0]
    for sep in ("?", "#"):
        i = target.find(sep)
        if i >= 0:
            target = target[:i]
    if target.startswith(("http://", "https://")):  # absolute-form request target
        slash = target.find("/", target.find("//") + 2)
        target = target[slash:] if slash >= 0 else "/"
    return target


class RouteMapper:
    def __init__(self, groups: list[RouteGroup], default: str) -> None:
        self.groups = groups
        self.default = default
        self._cache: dict[str, str] = {}

    def __call__(self, path: str) -> str:
        g = self._cache.get(path)
        if g is not None:
            return g
        g = self.default
        for rg in self.groups:
            if rg.matches(path):
                g = rg.name
                break
        if len(self._cache) > 20000:
            self._cache.clear()
        self._cache[path] = g
        return g


class LineParser:
    def __init__(self, cfg: AccessLogConfig) -> None:
        self.regex = cfg.regex if cfg.format == "custom" else FORMAT_REGEX[cfg.format]
        self.has_duration = "duration" in self.regex.groupindex
        self.has_path = "path" in self.regex.groupindex
        unit = "ms" if cfg.format == "webtob_5fix4_default" else cfg.duration_unit
        self.divisor = UNIT_DIVISOR[unit]

    def parse(self, line: str) -> tuple[str, str, float | None] | None:
        m = self.regex.match(line)
        if m is None:
            return None
        path = m.group("path") if self.has_path else request_path(m.group("request"))
        status = m.group("status")
        if len(status) != 3 or not status.isdigit():
            return None
        dur = None
        if self.has_duration:
            try:
                dur = float(m.group("duration")) / self.divisor
            except (TypeError, ValueError):
                return None
        return path, f"{status[0]}xx", dur


COMPRESSED_SUFFIXES = (".gz", ".bz2", ".xz", ".zst", ".zip", ".Z")


def resolve_log_path(pattern: str) -> str:
    """A path with * ? [ is a pattern for date-named logs (access.log_20261217): the match with the
    greatest name is the current file. Compressed archives are ignored. Returns the pattern itself
    when nothing matches, so the caller reports it as missing."""
    if not glob.has_magic(pattern):
        return pattern
    names = [n for n in glob.glob(pattern) if not n.endswith(COMPRESSED_SUFFIXES) and os.path.isfile(n)]
    return max(names) if names else pattern


@dataclass
class _Hist:
    counts: list[int]
    total: float = 0.0


@dataclass
class LogStats:
    buckets: tuple[float, ...]
    hist: dict[str, _Hist] = field(default_factory=dict)
    requests: dict[str, int] = field(default_factory=dict)
    lines: int = 0
    parse_errors: int = 0
    rotations: int = 0
    lag_bytes: int = 0
    last_poll_ok: bool = False
    last_poll_monotonic: float | None = None
    last_error: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def observe(self, route: str, status_class: str, dur: float | None) -> None:
        # caller holds lock
        self.requests[status_class] = self.requests.get(status_class, 0) + 1
        if dur is None:
            return
        h = self.hist.get(route)
        if h is None:
            h = self.hist[route] = _Hist(counts=[0] * (len(self.buckets) + 1))
        h.counts[bisect.bisect_left(self.buckets, dur)] += 1
        h.total += dur


class LogTailer:
    def __init__(self, cfg: AccessLogConfig, stats: LogStats | None = None) -> None:
        self.cfg = cfg
        self.parser = LineParser(cfg)
        self.route = RouteMapper(cfg.route_groups, cfg.route_group_default)
        self.stats = stats or LogStats(buckets=cfg.buckets)
        self._fh = None
        self._ident: tuple[int, int] | None = None
        self._offset = 0
        self._buf = b""
        self._first_open_done = False
        self._poll_lock = threading.Lock()  # poll() must never run concurrently on one handle

    # -- file handling -----------------------------------------------------

    def _open(self) -> bool:
        try:
            fh = open(resolve_log_path(self.cfg.path), "rb")
        except FileNotFoundError:
            self._first_open_done = True  # a file created later is read from its beginning
            return False
        st = os.fstat(fh.fileno())
        if not self._first_open_done and self.cfg.start_position == "end":
            fh.seek(st.st_size)
            self._offset = st.st_size
        else:
            self._offset = 0
        self._first_open_done = True
        self._fh, self._ident, self._buf = fh, (st.st_dev, st.st_ino), b""
        return True

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def _consume(self, data: bytes, final: bool = False) -> None:
        data = self._buf + data
        lines = data.split(b"\n")
        self._buf = b"" if final else lines.pop()
        if len(self._buf) > MAX_LINE:
            self._buf = b""
            with self.stats.lock:
                self.stats.parse_errors += 1
        parsed = []
        errors = 0
        for raw in lines:
            if not raw.strip():
                continue
            r = self.parser.parse(raw.decode("utf-8", "replace").rstrip("\r"))
            if r is None:
                errors += 1
            else:
                parsed.append((self.route(r[0]), r[1], r[2]))
        with self.stats.lock:
            self.stats.lines += len(parsed) + errors
            self.stats.parse_errors += errors
            for route, sc, dur in parsed:
                self.stats.observe(route, sc, dur)

    def poll(self) -> None:
        with self._poll_lock:
            self._poll()

    def _poll(self) -> None:
        cfg = self.cfg
        deadline = time.monotonic() + cfg.max_seconds_per_poll
        budget = cfg.max_bytes_per_poll
        try:
            if self._fh is None and not self._open():
                raise FileNotFoundError(cfg.path)
            while True:
                # read the current handle to EOF within budget
                while budget > 0 and time.monotonic() < deadline:
                    chunk = self._fh.read(min(READ_CHUNK, budget))
                    if not chunk:
                        break
                    self._offset += len(chunk)
                    budget -= len(chunk)
                    self._consume(chunk)
                else:
                    break  # budget or time exhausted: continue next poll
                # at EOF: detect rotation / truncation
                try:
                    st = os.stat(resolve_log_path(cfg.path))
                except FileNotFoundError:
                    break  # renamed away, new file not created yet; keep old handle
                if (st.st_dev, st.st_ino) != self._ident:
                    if self._buf:
                        self._consume(b"", final=True)
                    self.close()
                    with self.stats.lock:
                        self.stats.rotations += 1
                    if not self._open():
                        raise FileNotFoundError(cfg.path)
                    continue
                if st.st_size < self._offset:  # truncated (copytruncate)
                    self._fh.seek(0)
                    self._offset, self._buf = 0, b""
                    with self.stats.lock:
                        self.stats.rotations += 1
                    continue
                break
            lag = max(0, os.fstat(self._fh.fileno()).st_size - self._offset)
            try:
                st = os.stat(resolve_log_path(cfg.path))
                if (st.st_dev, st.st_ino) != self._ident:
                    lag += st.st_size
            except FileNotFoundError:
                pass
            with self.stats.lock:
                self.stats.lag_bytes = lag
                self.stats.last_poll_ok = True
                self.stats.last_error = None
                self.stats.last_poll_monotonic = time.monotonic()
        except OSError as e:
            with self.stats.lock:
                self.stats.last_poll_ok = False
                self.stats.last_error = str(e)
                self.stats.last_poll_monotonic = time.monotonic()


class LogWorker(threading.Thread):
    def __init__(self, service: str, cfg: AccessLogConfig) -> None:
        super().__init__(name=f"log-{service}", daemon=True)
        self.service = service
        self.cfg = cfg
        self.tailer = LogTailer(cfg)
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self.tailer.poll()
            except Exception:  # never let the worker die
                log.exception("log poll failed for %s", self.service)
            self._stop.wait(max(0.0, self.cfg.poll_seconds - (time.monotonic() - started)))
        self.tailer.close()

    def stop(self) -> None:
        self._stop.set()

    def healthy(self) -> tuple[bool, str | None]:
        s = self.tailer.stats
        with s.lock:
            if s.last_poll_monotonic is None:
                return False, "no poll yet"
            fresh = time.monotonic() - s.last_poll_monotonic < max(10.0, 5 * self.cfg.poll_seconds)
            return (s.last_poll_ok and fresh), (s.last_error or (None if fresh else "log worker stalled"))

    def emit(self, ms: MetricSet) -> None:
        s = self.tailer.stats
        svc = self.service
        with s.lock:
            hist = {k: (list(v.counts), v.total) for k, v in s.hist.items()}
            reqs = dict(s.requests)
            lines, errs, rot, lag = s.lines, s.parse_errors, s.rotations, s.lag_bytes
        for route, (counts, total) in sorted(hist.items()):
            cum, acc = [], 0
            for le, c in zip(list(s.buckets) + [float("inf")], counts):
                acc += c
                cum.append((le, acc))
            ms.histogram("pxa_http_request_duration_seconds", "Request duration.",
                         {"service": svc, "layer": "web", "route_group": route}, cum, total)
        for sc, n in sorted(reqs.items()):
            ms.counter("pxa_http_requests_total", "Requests by status class.",
                       {"service": svc, "layer": "web", "status_class": sc}, n)
        ms.gauge("pxa_log_lag_bytes", "Unread bytes in the access log.", {"service": svc}, lag)
        ms.counter("pxa_log_lines_total", "Access log lines read.", {"service": svc}, lines)
        ms.counter("pxa_log_parse_errors_total", "Access log lines that failed to parse.", {"service": svc}, errs)
        ms.counter("pxa_log_rotations_total", "Detected rotations or truncations.", {"service": svc}, rot)
