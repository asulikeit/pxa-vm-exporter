import os
import subprocess
import sys
import textwrap

from prometheus_client.parser import text_string_to_metric_families

from pxa_vm_exporter.appmetrics import AppTransformer, apply_ops, fetch, multiproc_file_count
from pxa_vm_exporter.config import parse_config
from pxa_vm_exporter.metrics import MetricSet


def app_cfg(**kw):
    raw = {"profile": "java_application", "url": "http://127.0.0.1:1/x", **kw}
    return parse_config({"services": [{"name": "svc", "kind": "jeus", "application_metrics": raw}]}).services[0].application_metrics


def run(cfg, text):
    ops = AppTransformer("svc", cfg).transform(list(text_string_to_metric_families(text)))
    ms = MetricSet()
    apply_ops(ms, ops)
    out = {}
    for fam in ms.families():
        for s in fam.samples:
            out[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return out


def L(**kw):
    return tuple(sorted(kw.items()))


SLO = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0]


def micrometer_hist(series):
    """series: list of (uri, status, method, counts-per-bound list cumulative, sum)"""
    lines = ["# HELP http_server_requests_seconds", "# TYPE http_server_requests_seconds histogram"]
    for uri, status, method, cum, total, bounds in series:
        lbl = f'error="none",exception="none",method="{method}",outcome="SUCCESS",status="{status}",uri="{uri}"'
        for b, c in zip(bounds, cum):
            lines.append(f'http_server_requests_seconds_bucket{{{lbl},le="{b}"}} {c}')
        lines.append(f'http_server_requests_seconds_bucket{{{lbl},le="+Inf"}} {cum[-1]}')
        lines.append(f"http_server_requests_seconds_count{{{lbl}}} {cum[-1]}")
        lines.append(f"http_server_requests_seconds_sum{{{lbl}}} {total}")
    lines += ["# TYPE http_server_requests_seconds_max gauge",
              'http_server_requests_seconds_max{method="GET",uri="/x",status="200",error="none",exception="none",outcome="SUCCESS"} 0.3',
              "# TYPE process_cpu_seconds_total counter", "process_cpu_seconds_total 12.0",
              "# TYPE jvm_memory_used_bytes gauge", 'jvm_memory_used_bytes{area="heap"} 1e8']
    return "\n".join(lines) + "\n"


def test_micrometer_slo_histogram_mapping():
    bounds = [f"{b:.9f}" for b in SLO]  # Micrometer-style formatting -> normalised
    cum_a = [0, 1, 2, 3, 4, 5, 5, 5, 5, 5, 5, 5, 5]
    cum_b = [0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2]
    text = micrometer_hist([
        ("/orders/{id}", "200", "GET", cum_a, 0.4, bounds),
        ("/orders/{id}", "500", "POST", cum_b, 1.1, bounds),
        ("/health", "200", "GET", cum_a, 0.4, bounds),
    ])
    s = run(app_cfg(route_groups=[{"name": "orders", "prefix": "/orders"}]), text)
    base = dict(layer="app", route_group="orders", service="svc")
    assert s[("pxa_http_request_duration_seconds_bucket", L(**base, le="0.05"))] == 3 + 1
    assert s[("pxa_http_request_duration_seconds_bucket", L(**base, le="1.0"))] == 5 + 2
    assert s[("pxa_http_request_duration_seconds_count", L(**base))] == 7
    assert s[("pxa_http_request_duration_seconds_sum", L(**base))] == 1.5
    assert s[("pxa_http_requests_total", L(layer="app", service="svc", status_class="2xx"))] == 10
    assert s[("pxa_http_requests_total", L(layer="app", service="svc", status_class="5xx"))] == 2
    assert ("pxa_http_request_duration_seconds_count", L(layer="app", route_group="other", service="svc")) in s
    assert s[("pxa_application_bucket_mismatch", L(metric="pxa_http_request_duration_seconds", service="svc"))] == 0
    assert not any(k[0].startswith(("process_", "jvm_")) for k in s)


def test_micrometer_superset_bounds_are_coarsened_and_mismatch_reported():
    bounds = [0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 10.0, 30.0]  # missing 0.025, 0.25, 2.5, 60
    cum = list(range(1, 11))
    s = run(app_cfg(), micrometer_hist([("/x", "200", "GET", cum, 1.0, bounds)]))
    les = sorted(float(dict(k[1])["le"]) for k in s if k[0] == "pxa_http_request_duration_seconds_bucket")
    assert les == [0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 10.0, 30.0, float("inf")]
    assert s[("pxa_application_bucket_mismatch", L(metric="pxa_http_request_duration_seconds", service="svc"))] == 4


def test_micrometer_without_buckets_still_counts():
    text = textwrap.dedent("""\
        # TYPE http_server_requests_seconds summary
        http_server_requests_seconds_count{method="GET",status="404",uri="/x"} 7
        http_server_requests_seconds_sum{method="GET",status="404",uri="/x"} 0.7
        """)
    s = run(app_cfg(), text)
    assert s[("pxa_http_requests_total", L(layer="app", service="svc", status_class="4xx"))] == 7
    assert s[("pxa_application_bucket_mismatch", L(metric="pxa_http_request_duration_seconds", service="svc"))] == 13
    assert not any(k[0].startswith("pxa_http_request_duration") for k in s)


def test_contract_passthrough_relabels_and_drops():
    text = textwrap.dedent("""\
        # TYPE pxa_http_requests_total counter
        pxa_http_requests_total{service="wrong",layer="web",status_class="2xx",instance="x",pod="p1"} 5
        pxa_http_requests_total{service="wrong",layer="web",status_class="2xx",instance="x",pod="p2"} 6
        # TYPE pxa_dependency_calls_total counter
        pxa_dependency_calls_total{kind="db",target="tibero-main",outcome="timeout"} 2
        # TYPE pxa_dependency_duration_seconds histogram
        pxa_dependency_duration_seconds_bucket{kind="db",target="tibero-main",operation="execute",le="0.1"} 1
        pxa_dependency_duration_seconds_bucket{kind="db",target="tibero-main",operation="execute",le="+Inf"} 2
        pxa_dependency_duration_seconds_count{kind="db",target="tibero-main",operation="execute"} 2
        pxa_dependency_duration_seconds_sum{kind="db",target="tibero-main",operation="execute"} 3.5
        # TYPE http_server_requests_seconds summary
        http_server_requests_seconds_count{status="200",uri="/x"} 999
        # TYPE process_cpu_seconds_total counter
        process_cpu_seconds_total 1
        """)
    s = run(app_cfg(profile="python_application"), text)
    assert s[("pxa_http_requests_total", L(layer="app", service="svc", status_class="2xx"))] == 11
    assert s[("pxa_dependency_calls_total", L(kind="db", outcome="timeout", service="svc", target="tibero-main"))] == 2
    assert s[("pxa_dependency_duration_seconds_bucket", L(kind="db", le="0.1", operation="execute", service="svc", target="tibero-main"))] == 1
    assert not any(k[0].startswith(("process_",)) for k in s)


def test_java_profile_prefers_direct_contract_metrics():
    text = textwrap.dedent("""\
        # TYPE pxa_http_requests_total counter
        pxa_http_requests_total{status_class="2xx"} 5
        # TYPE http_server_requests_seconds summary
        http_server_requests_seconds_count{status="200",uri="/x"} 999
        """)
    s = run(app_cfg(), text)
    assert s[("pxa_http_requests_total", L(layer="app", service="svc", status_class="2xx"))] == 5


WORKER = textwrap.dedent("""\
    import sys
    from prometheus_client import Counter, Histogram
    c = Counter("pxa_http_requests_total", "x", ["service", "layer", "status_class"])
    h = Histogram("pxa_http_request_duration_seconds", "x", ["service", "layer", "route_group"],
                  buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300])
    n = int(sys.argv[1])
    for i in range(n):
        c.labels("agent-gateway", "app", "2xx").inc()
        h.labels("agent-gateway", "app", "chat").observe(0.2)
    """)


def test_multiprocess_dir_aggregates_workers_and_survives_restarts(tmp_path):
    mp = tmp_path / "mp"
    mp.mkdir()
    script = tmp_path / "worker.py"
    script.write_text(WORKER)
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(mp)}
    for n in (10, 20, 30, 40):  # 4 workers, distinct PIDs
        subprocess.run([sys.executable, str(script), str(n)], env=env, check=True)
    cfg = parse_config({"services": [{"name": "agent-gateway", "kind": "uvicorn", "application_metrics": {
        "profile": "python_application", "multiprocess_dir": str(mp), "extra_buckets": [120, 300]}}]}).services[0].application_metrics
    tr = AppTransformer("agent-gateway", cfg)

    def total():
        ms = MetricSet()
        apply_ops(ms, tr.transform(fetch(cfg)))
        return {(s.name, tuple(sorted(s.labels.items()))): s.value for f in ms.families() for s in f.samples}

    s = total()
    key = ("pxa_http_requests_total", L(layer="app", service="agent-gateway", status_class="2xx"))
    assert s[key] == 100
    assert s[("pxa_http_request_duration_seconds_bucket", L(layer="app", le="300.0", route_group="chat", service="agent-gateway"))] == 100
    assert s[("pxa_application_bucket_mismatch", L(metric="pxa_http_request_duration_seconds", service="agent-gateway"))] == 0
    files_before = multiproc_file_count(str(mp))
    subprocess.run([sys.executable, str(script), "5"], env=env, check=True)  # replacement worker
    s2 = total()
    assert s2[key] == 105  # no regression, no double counting
    assert multiproc_file_count(str(mp)) > files_before
