#!/usr/bin/env python3
"""VM 목록 CSV -> Prometheus Operator ScrapeConfig YAML (단일 리소스, 모든 VM).

CSV 헤더: group,vm,ip[,env][,port]   (env 기본 prd, port 기본 19100)
사용: gen_scrapeconfig.py vms.csv > pxa-vm-scrapeconfig.yaml
"""
import csv
import json
import re
import sys

LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def q(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # JSON 문자열은 유효한 YAML 문자열


def main(path: str) -> int:
    rows, seen_vm, seen_addr, errors = [], set(), set(), []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for n, r in enumerate(csv.DictReader(f), start=2):
            g, vm, ip = (r.get("group") or "").strip(), (r.get("vm") or "").strip(), (r.get("ip") or "").strip()
            env = (r.get("env") or "prd").strip()
            port = (r.get("port") or "19100").strip()
            if not (g and vm and ip):
                errors.append(f"line {n}: group, vm, ip are required")
                continue
            for name, val in (("group", g), ("vm", vm), ("env", env)):
                if not LABEL_RE.match(val):
                    errors.append(f"line {n}: {name}={val!r} has characters outside [A-Za-z0-9_.-]")
            if not port.isdigit():
                errors.append(f"line {n}: port={port!r}")
            if vm in seen_vm:
                errors.append(f"line {n}: duplicate vm {vm!r}")
            addr = f"{ip}:{port}"
            if addr in seen_addr:
                errors.append(f"line {n}: duplicate target {addr}")
            seen_vm.add(vm)
            seen_addr.add(addr)
            rows.append((g, vm, addr, env))
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    rows.sort()
    out = [
        "apiVersion: monitoring.coreos.com/v1alpha1",
        "kind: ScrapeConfig",
        "metadata:",
        "  name: pxa-vm",
        "  namespace: monitoring",
        "  labels:",
        "    release: k8s-monitoring   # Prometheus.spec.scrapeConfigSelector와 일치",
        "spec:",
        "  jobName: pxa-vm",
        "  metricsPath: /metrics",
        "  scheme: HTTP",
        "  scrapeInterval: 15s",
        "  scrapeTimeout: 5s",
        "  staticConfigs:",
    ]
    for g, vm, addr, env in rows:
        out.append(f"    - targets: [{q(addr)}]")
        out.append(f"      labels: {{env: {q(env)}, group: {q(g)}, vm: {q(vm)}}}")
    print("\n".join(out))
    print(f"# {len(rows)} VMs, {len({r[0] for r in rows})} groups", file=sys.stderr)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
