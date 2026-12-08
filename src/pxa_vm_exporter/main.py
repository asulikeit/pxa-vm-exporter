"""Entry point. Order matters: environment and CPU affinity are fixed before any module that
may start threads (or that reads PROMETHEUS_MULTIPROC_DIR at import time) is imported."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading

from .config import ConfigError, load_config, resolve_listen_address

log = logging.getLogger("pxa_vm_exporter")

DEFAULT_CONFIG = os.path.expanduser("~/.config/pxa-vm-exporter/config.yaml")


def apply_affinity(setting: str | int) -> int | None:
    """Pin the whole process to one logical CPU. Must run before any thread is created:
    sched_setaffinity(0) affects the calling thread, and later threads inherit it."""
    if setting == "none":
        return None
    if threading.active_count() > 1:
        raise RuntimeError("CPU affinity must be applied before threads are started")
    allowed = sorted(os.sched_getaffinity(0))
    if setting == "first_allowed":
        cpu = allowed[0]
    elif setting == "last_allowed":
        cpu = allowed[-1]
    else:
        cpu = int(setting)
        if cpu not in allowed:
            raise RuntimeError(f"CPU {cpu} not in allowed set {allowed}")
    os.sched_setaffinity(0, {cpu})
    got = os.sched_getaffinity(0)
    if got != {cpu}:
        raise RuntimeError(f"affinity verification failed: {sorted(got)}")
    return cpu


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pxa-vm-exporter")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--check-config", action="store_true", help="validate config, run one collection, print diagnostics")
    ap.add_argument("--once", action="store_true", help="print one scrape to stdout and exit")
    args = ap.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except (OSError, ConfigError) as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    logging.basicConfig(level=getattr(logging, cfg.exporter.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)

    if os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None) or os.environ.pop("prometheus_multiproc_dir", None):
        log.warning("PROMETHEUS_MULTIPROC_DIR was set for the exporter; ignored (use application_metrics.multiprocess_dir)")

    try:
        cpu = apply_affinity(cfg.exporter.cpu_affinity)
    except (OSError, RuntimeError) as e:
        print(f"cpu affinity error: {e}", file=sys.stderr)
        return 3

    try:
        listen_address = resolve_listen_address(cfg.exporter)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    from .collector import Exporter  # noqa: E402  (after affinity)

    exporter = Exporter(cfg, affinity_cpu=cpu, listen_address=listen_address)

    if args.check_config:
        print(json.dumps(exporter.diagnose(), ensure_ascii=False, indent=2))
        exporter.stop()
        return 0

    if args.once:
        for w in exporter.log_workers.values():  # synchronous single poll, no background threads
            w.tailer.poll()
        sys.stdout.write(exporter.render().decode())
        exporter.stop()
        return 0

    from .server import make_server

    try:
        server = make_server(listen_address, cfg.exporter.listen_port, exporter)
    except OSError as e:
        print(f"cannot listen on {listen_address}:{cfg.exporter.listen_port}: {e}", file=sys.stderr)
        return 4
    exporter.start()

    def _shutdown(signum, _frame):
        log.info("signal %s, shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    log.info("listening on %s:%d", listen_address, cfg.exporter.listen_port)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        exporter.stop()
        server.server_close()
    return 0
