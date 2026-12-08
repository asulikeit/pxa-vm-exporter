"""Local application metrics: fetch (HTTP or prometheus_client multiprocess dir), filter by
profile, relabel to the metrics contract and normalise histogram buckets."""

from __future__ import annotations

import glob
import logging
import os
import socket
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterable

from prometheus_client.parser import text_string_to_metric_families

from .config import AppMetricsConfig
from .weblog import RouteMapper

log = logging.getLogger(__name__)

MAX_BODY = 16 * 1024 * 1024
INF = float("inf")

# family name (as parsed; counters without _total) -> (type, output name, label names)
CONTRACT: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "pxa_http_request_duration_seconds": ("histogram", "pxa_http_request_duration_seconds", ("service", "layer", "route_group")),
    "pxa_http_requests": ("counter", "pxa_http_requests_total", ("service", "layer", "status_class")),
    "pxa_dependency_duration_seconds": ("histogram", "pxa_dependency_duration_seconds", ("service", "kind", "target", "operation")),
    "pxa_dependency_calls": ("counter", "pxa_dependency_calls_total", ("service", "kind", "target", "outcome")),
    "pxa_http_inflight_requests": ("gauge", "pxa_http_inflight_requests", ("service",)),
}
DOCS = {
    "pxa_http_request_duration_seconds": "Request duration.",
    "pxa_http_requests_total": "Requests by status class.",
    "pxa_dependency_duration_seconds": "Dependency call duration.",
    "pxa_dependency_calls_total": "Dependency calls by outcome.",
    "pxa_http_inflight_requests": "In-flight requests.",
}
MICROMETER_HTTP = "http_server_requests_seconds"

Op = tuple  # ("gauge"|"counter"|"histogram", name, doc, labels, value | (buckets, sum))


class AppFetchError(Exception):
    pass


@dataclass
class _HistAcc:
    buckets: list[dict[float, float]] = field(default_factory=list)  # one per source series
    total: float = 0.0


def status_class(code: str) -> str:
    return f"{code[0]}xx" if len(code) == 3 and code.isdigit() else "unknown"


def _fetch_url(cfg: AppMetricsConfig) -> list[Any]:
    """GET the local metrics endpoint with one deadline for the whole exchange.

    A plain HTTP/1.0 request over a raw socket: the server cannot answer with chunked encoding and
    closes the connection when done, so the body is "read until EOF". `timeout_seconds` is the total
    budget (not a per-recv() timeout), so a server that trickles bytes cannot hold the collector
    thread past the deadline."""
    u = urllib.parse.urlsplit(cfg.url)
    host, port = u.hostname, u.port or 80
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    deadline = time.monotonic() + cfg.timeout_seconds

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AppFetchError(f"timed out after {cfg.timeout_seconds}s")
        return left

    request = (f"GET {path} HTTP/1.0\r\nHost: {u.netloc}\r\n"
               "Accept: text/plain;version=0.0.4\r\nUser-Agent: pxa-vm-exporter\r\n\r\n").encode("ascii", "replace")
    buf = bytearray()
    try:
        with socket.create_connection((host, port), timeout=remaining()) as sock:
            sock.settimeout(remaining())
            sock.sendall(request)
            while True:
                sock.settimeout(remaining())
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_BODY + 65536:
                    raise AppFetchError("response too large")
    except OSError as e:  # includes socket.timeout
        raise AppFetchError(str(e) or e.__class__.__name__) from e

    head, sep, body = bytes(buf).partition(b"\r\n\r\n")
    if not sep:
        raise AppFetchError("malformed HTTP response")
    lines = head.split(b"\r\n")
    try:
        status = int(lines[0].split(None, 2)[1])
    except (IndexError, ValueError):
        raise AppFetchError("malformed HTTP status line") from None
    if status != 200:
        raise AppFetchError(f"HTTP {status}")
    for line in lines[1:]:
        k, _, v = line.partition(b":")
        k = k.strip().lower()
        if k == b"transfer-encoding" and b"chunked" in v.lower():
            raise AppFetchError("chunked response to an HTTP/1.0 request is not supported")
        if k == b"content-length":
            try:
                if len(body) < int(v.strip()):
                    raise AppFetchError("truncated response")
            except ValueError:
                raise AppFetchError("bad Content-Length") from None
    if len(body) > MAX_BODY:
        raise AppFetchError("response too large")
    try:
        return list(text_string_to_metric_families(body.decode("utf-8", "replace")))
    except Exception as e:  # parser raises ValueError and friends
        raise AppFetchError(f"parse error: {e}") from e


def multiproc_file_count(path: str) -> int:
    return len(glob.glob(os.path.join(path, "*.db")))


def _fetch_multiproc(cfg: AppMetricsConfig) -> list[Any]:
    from prometheus_client import CollectorRegistry
    from prometheus_client.multiprocess import MultiProcessCollector

    if not os.path.isdir(cfg.multiprocess_dir):
        raise AppFetchError(f"multiprocess dir missing: {cfg.multiprocess_dir}")
    registry = CollectorRegistry()
    try:
        MultiProcessCollector(registry, path=cfg.multiprocess_dir)
        return list(registry.collect())
    except Exception as e:
        raise AppFetchError(f"multiprocess read failed: {e}") from e


def fetch(cfg: AppMetricsConfig) -> list[Any]:
    return _fetch_url(cfg) if cfg.url else _fetch_multiproc(cfg)


class AppTransformer:
    def __init__(self, service: str, cfg: AppMetricsConfig) -> None:
        self.service = service
        self.cfg = cfg
        self.std = sorted(set(cfg.buckets))
        self.route = RouteMapper(cfg.route_groups, cfg.route_group_default)
        self._warned: set[str] = set()

    def _warn_once(self, key: str, msg: str, *args) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log.warning(msg, *args)

    # -- histogram helpers ---------------------------------------------------

    def _finish_hist(self, name: str, accs: dict[tuple, _HistAcc], label_names: tuple[str, ...], ops: list[Op]) -> int:
        """Coarsen to standard buckets; returns number of standard bounds missing from source."""
        worst_missing = 0
        for key, acc in sorted(accs.items()):
            if not acc.buckets or any(INF not in b for b in acc.buckets):
                continue
            common = set.intersection(*(set(b) for b in acc.buckets))
            keep = [le for le in self.std if le in common] + [INF]
            worst_missing = max(worst_missing, len(self.std) - (len(keep) - 1))
            buckets = [(le, sum(b[le] for b in acc.buckets)) for le in keep]
            ops.append(("histogram", name, DOCS.get(name, ""), dict(zip(label_names, key)), (buckets, acc.total)))
        return worst_missing

    @staticmethod
    def _series_key(labels: dict[str, str], drop: Iterable[str] = ("le",)) -> tuple:
        return tuple(sorted((k, v) for k, v in labels.items() if k not in drop))

    def _collect_hist(self, fam, relabel) -> dict[tuple, _HistAcc]:
        """Group source samples per source series, then relabel into target keys."""
        per_series: dict[tuple, dict[str, Any]] = {}
        for s in fam.samples:
            sk = self._series_key(s.labels)
            ent = per_series.setdefault(sk, {"labels": {k: v for k, v in s.labels.items() if k != "le"}, "b": {}, "sum": 0.0})
            if s.name.endswith("_bucket"):
                try:
                    ent["b"][float(s.labels["le"])] = s.value
                except (KeyError, ValueError):
                    continue
            elif s.name.endswith("_sum"):
                ent["sum"] = s.value
        out: dict[tuple, _HistAcc] = {}
        for ent in per_series.values():
            if not ent["b"]:
                continue
            key = relabel(ent["labels"])
            acc = out.setdefault(key, _HistAcc())
            acc.buckets.append(ent["b"])
            acc.total += ent["sum"]
        return out

    # -- transforms ----------------------------------------------------------

    def _contract_labels(self, label_names: tuple[str, ...], src: dict[str, str], is_http: bool) -> tuple:
        vals = []
        for ln in label_names:
            if ln == "service":
                vals.append(self.service)
            elif ln == "layer" and is_http:
                vals.append(self.cfg.layer)  # one source per service/layer: app sources are always layer=app
            else:
                vals.append(src.get(ln) or "unknown")
        return tuple(vals)

    def transform(self, families: list[Any]) -> list[Op]:
        ops: list[Op] = []
        by_name = {f.name: f for f in families}
        app_emits_http = "pxa_http_request_duration_seconds" in by_name or "pxa_http_requests" in by_name

        for fname, (ftype, out_name, lnames) in CONTRACT.items():
            fam = by_name.get(fname)
            if fam is None:
                continue
            is_http = fname.startswith("pxa_http_")
            relabel = lambda labels, ln=lnames, h=is_http: self._contract_labels(ln, labels, h)  # noqa: E731
            if ftype == "histogram":
                if fam.type != "histogram":
                    self._warn_once(fname, "%s: %s is %s, expected histogram", self.service, fname, fam.type)
                    continue
                missing = self._finish_hist(out_name, self._collect_hist(fam, relabel), lnames, ops)
                ops.append(("gauge", "pxa_application_bucket_mismatch",
                            "Standard histogram bounds missing from the source.",
                            {"service": self.service, "metric": out_name}, missing))
            else:
                suffix = "_total" if ftype == "counter" else ""
                sums: dict[tuple, float] = {}
                for s in fam.samples:
                    if s.name != fname + suffix:
                        continue
                    k = relabel(s.labels)
                    sums[k] = sums.get(k, 0.0) + s.value
                for k, v in sorted(sums.items()):
                    ops.append((ftype, out_name, DOCS[out_name], dict(zip(lnames, k)), v))

        if self.cfg.profile == "java_application" and MICROMETER_HTTP in by_name:
            if app_emits_http:
                self._warn_once("dup", "%s: app emits pxa_http_* directly; ignoring %s", self.service, MICROMETER_HTTP)
            else:
                ops.extend(self._micrometer_http(by_name[MICROMETER_HTTP]))
        return ops

    def _micrometer_http(self, fam) -> list[Op]:
        ops: list[Op] = []
        lnames = ("service", "layer", "route_group")
        relabel = lambda lb: (self.service, self.cfg.layer, self.route(lb.get("uri", "")))  # noqa: E731
        if fam.type == "histogram":
            accs = self._collect_hist(fam, relabel)
            missing = self._finish_hist("pxa_http_request_duration_seconds", accs, lnames, ops)
        else:
            missing = len(self.std)
            self._warn_once("nobuckets", "%s: %s has no buckets; set management.metrics.distribution.slo."
                            "http.server.requests to the standard bounds", self.service, MICROMETER_HTTP)
        ops.append(("gauge", "pxa_application_bucket_mismatch", "Standard histogram bounds missing from the source.",
                    {"service": self.service, "metric": "pxa_http_request_duration_seconds"}, missing))
        counts: dict[str, float] = {}
        for s in fam.samples:
            if s.name == MICROMETER_HTTP + "_count":
                sc = status_class(s.labels.get("status", ""))
                counts[sc] = counts.get(sc, 0.0) + s.value
        for sc, v in sorted(counts.items()):
            ops.append(("counter", "pxa_http_requests_total", DOCS["pxa_http_requests_total"],
                        {"service": self.service, "layer": self.cfg.layer, "status_class": sc}, v))
        return ops


def apply_ops(ms, ops: list[Op]) -> None:
    for kind, name, doc, labels, payload in ops:
        if kind == "histogram":
            buckets, total = payload
            ms.histogram(name, doc, labels, buckets, total)
        elif kind == "counter":
            ms.counter(name, doc, labels, payload)
        else:
            ms.gauge(name, doc, labels, payload)
