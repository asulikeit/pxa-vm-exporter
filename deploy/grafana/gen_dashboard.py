#!/usr/bin/env python3
"""pxa-vm 대시보드 JSON과 Grafana sidecar용 ConfigMap을 생성한다."""
import json

DS = {"type": "prometheus", "uid": "${ds}"}
UID = "pxa-vm-overview"
JOB = 'job="pxa-vm"'
SEL = f'{JOB}, group="$group", vm=~"$vm"'  # 상세 섹션 공통 필터

_id = 0


def nid() -> int:
    global _id
    _id += 1
    return _id


def target(expr, ref="A", legend=None, fmt=None, instant=False):
    t = {"datasource": DS, "expr": expr, "refId": ref}
    if legend is not None:
        t["legendFormat"] = legend
    if fmt:
        t["format"] = fmt
    if instant:
        t["instant"] = True
        t["range"] = False
    return t


def row(title, y):
    return {"id": nid(), "type": "row", "title": title, "collapsed": False,
            "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []}


def steps(*pairs):
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in pairs]}


def stat(title, expr, x, y, w=4, h=4, bad=False, unit="short", desc=""):
    th = steps(("green", None), ("red", 1)) if bad else steps(("blue", None))
    return {
        "id": nid(), "type": "stat", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": [target(expr, instant=True)],
        "fieldConfig": {"defaults": {"unit": unit, "thresholds": th, "noValue": "0",
                                     "color": {"mode": "thresholds"}}, "overrides": []},
        "options": {"colorMode": "background" if bad else "value", "graphMode": "none",
                    "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "textMode": "value"},
    }


def ts(title, targets, x, y, w=12, h=8, unit="short", desc="", minv=None, maxv=None, stack=False):
    d = {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": 8, "showPoints": "never",
                                  "spanNulls": False}}
    if minv is not None:
        d["min"] = minv
    if maxv is not None:
        d["max"] = maxv
    if stack:
        d["custom"]["stacking"] = {"mode": "normal"}
    return {
        "id": nid(), "type": "timeseries", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": targets,
        "fieldConfig": {"defaults": d, "overrides": []},
        "options": {"legend": {"displayMode": "table", "placement": "bottom", "calcs": ["lastNotNull", "max"]},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
    }


def ov(name, **props):
    """byName override. props: displayName, unit, thresholds, color_bg, links, mappings, width, noValue"""
    p = []
    if "displayName" in props:
        p.append({"id": "displayName", "value": props["displayName"]})
    if "unit" in props:
        p.append({"id": "unit", "value": props["unit"]})
    if "thresholds" in props:
        p.append({"id": "thresholds", "value": props["thresholds"]})
    if props.get("color_bg"):
        p.append({"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}})
        p.append({"id": "color", "value": {"mode": "thresholds"}})
    if "links" in props:
        p.append({"id": "links", "value": props["links"]})
    if "mappings" in props:
        p.append({"id": "mappings", "value": props["mappings"]})
    if "width" in props:
        p.append({"id": "custom.width", "value": props["width"]})
    if "noValue" in props:
        p.append({"id": "noValue", "value": props["noValue"]})
    if "decimals" in props:
        p.append({"id": "decimals", "value": props["decimals"]})
    return {"matcher": {"id": "byName", "options": name}, "properties": p}


def table(title, targets, x, y, w, h, transformations, overrides, sort=None, desc=""):
    return {
        "id": nid(), "type": "table", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": targets,
        "transformations": transformations,
        "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"},
                                                "filterable": True}}, "overrides": overrides},
        "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False},
                    "sortBy": sort or []},
    }


BAD = steps(("green", None), ("red", 1))
CPU_TH = steps(("green", None), ("orange", 70), ("red", 90))
MEM_TH = steps(("green", None), ("orange", 80), ("red", 90))

# ----------------------------------------------------------------- 쿼리 조각
CPU_PCT_VM = ('100 * (1 - sum by (group, vm) (rate(pxa_host_cpu_seconds_total{mode="idle", %s}[5m]))'
              ' / max by (group, vm) (pxa_host_logical_cpus{%s}))')
MEM_PCT = '100 * (1 - pxa_host_memory_available_bytes{%s} / pxa_host_memory_total_bytes{%s})'


def build():
    panels = []
    y = 0

    # ---------------------------------------------------------------- 1. 전체
    panels.append(row("전체 요약", y)); y += 1
    panels += [
        stat("전체 VM", f"count(up{{{JOB}}})", 0, y, desc="수집 대상으로 등록된 VM(exporter) 수"),
        stat("exporter 접근 불가", f"count(up{{{JOB}}} == 0) or vector(0)", 4, y, bad=True,
             desc="Prometheus가 /metrics에 접근하지 못한 VM 수"),
        stat("서비스 Down", 'sum(pxa_service_state{state="down"}) or vector(0)', 8, y, bad=True,
             desc="중단이 확정된 서비스 수"),
        stat("서비스 Unknown", 'sum(pxa_service_state{state="unknown"}) or vector(0)', 12, y, bad=True,
             desc="권한·판독 오류로 상태를 판정할 수 없는 서비스 수"),
        stat("수집기 실패", "sum(1 - pxa_collector_success) or vector(0)", 16, y, bad=True,
             desc="실패한 수집기(수집기×서비스) 수"),
        stat("CPU 90%↑ VM", f"count(({CPU_PCT_VM % (JOB, JOB)}) > 90) or vector(0)", 20, y, bad=True,
             desc="최근 5분 평균 CPU 사용률이 90%를 넘는 VM 수"),
    ]
    y += 4

    # ------------------------------------------------------------ 2. 그룹 요약
    panels.append(row("그룹별 요약 (그룹 이름을 클릭하면 아래 상세가 해당 그룹으로 바뀝니다)", y)); y += 1
    g_targets = [
        target(f"count by (group) (up{{{JOB}}})", "A", fmt="table", instant=True),
        target(f"sum by (group) (1 - up{{{JOB}}})", "B", fmt="table", instant=True),
        target('sum by (group) (pxa_service_state{state="down"})', "C", fmt="table", instant=True),
        target('sum by (group) (pxa_service_state{state="unknown"})', "D", fmt="table", instant=True),
        target("sum by (group) (1 - pxa_collector_success)", "E", fmt="table", instant=True),
        target(f"avg by (group) ({CPU_PCT_VM % (JOB, JOB)})", "F", fmt="table", instant=True),
        target(f"max by (group) ({CPU_PCT_VM % (JOB, JOB)})", "G", fmt="table", instant=True),
        target(f"max by (group) ({MEM_PCT % (JOB, JOB)})", "H", fmt="table", instant=True),
    ]
    g_tf = [
        {"id": "joinByField", "options": {"byField": "group", "mode": "outer"}},
        {"id": "calculateField", "options": {"mode": "reduceRow", "alias": "이상 합계",
                                              "reduce": {"reducer": "sum"},
                                              "replaceFields": False,
                                              "include": ["Value #B", "Value #C", "Value #D", "Value #E"]}},
        {"id": "filterFieldsByName", "options": {"include": {"pattern": "^(group|Value #.*|이상 합계)$"}}},
        {"id": "organize", "options": {"indexByName": {
            "group": 0, "이상 합계": 1, "Value #A": 2, "Value #B": 3, "Value #C": 4, "Value #D": 5,
            "Value #E": 6, "Value #F": 7, "Value #G": 8, "Value #H": 9}}},
    ]
    link = [{"title": "그룹 상세 보기",
             "url": f"/d/{UID}?var-group=${{__value.raw}}&var-ds=${{ds}}&${{__url_time_range}}"}]
    g_ov = [
        ov("group", displayName="그룹", links=link, width=170),
        ov("이상 합계", displayName="이상 합계", thresholds=BAD, color_bg=True, noValue="0", width=90,
           decimals=0),
        ov("Value #A", displayName="VM 수", width=70, decimals=0),
        ov("Value #B", displayName="exporter 접근불가", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #C", displayName="서비스 Down", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #D", displayName="서비스 Unknown", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #E", displayName="수집기 실패", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #F", displayName="CPU 평균 %", unit="percent", thresholds=CPU_TH, color_bg=True, decimals=1),
        ov("Value #G", displayName="CPU 최대 %", unit="percent", thresholds=CPU_TH, color_bg=True, decimals=1),
        ov("Value #H", displayName="메모리 최대 %", unit="percent", thresholds=MEM_TH, color_bg=True, decimals=1),
    ]
    panels.append(table(
        "그룹별 상태 (이상이 있는 그룹이 위로)", g_targets, 0, y, 24, 14, g_tf, g_ov,
        sort=[{"displayName": "이상 합계", "desc": True}, {"displayName": "그룹", "desc": False}],
        desc="CPU·메모리는 최근 5분 평균 기준. 서비스·수집기 칸이 0인데 exporter 접근불가가 있으면 "
             "해당 VM의 서비스 지표는 비어 있는 것이므로 접근불가를 먼저 확인."))
    y += 14

    # ------------------------------------------------------------ 3. 그룹 상세
    panels.append(row("그룹 상세: $group", y)); y += 1

    v_targets = [
        target(f"max by (vm) (up{{{SEL}}})", "A", fmt="table", instant=True),
        target(f"max by (vm) ({CPU_PCT_VM % (SEL, SEL)})", "B", fmt="table", instant=True),
        target(f"max by (vm) ({MEM_PCT % (SEL, SEL)})", "C", fmt="table", instant=True),
        target(f'sum by (vm) (pxa_service_state{{state="down", {SEL}}})', "D", fmt="table", instant=True),
        target(f'sum by (vm) (pxa_service_state{{state="unknown", {SEL}}})', "E", fmt="table", instant=True),
        target(f"max by (vm) (pxa_host_swap_used_bytes{{{SEL}}})", "F", fmt="table", instant=True),
    ]
    v_tf = [
        {"id": "joinByField", "options": {"byField": "vm", "mode": "outer"}},
        {"id": "filterFieldsByName", "options": {"include": {"pattern": "^(vm|Value #.*)$"}}},
        {"id": "organize", "options": {"indexByName": {"vm": 0, "Value #A": 1, "Value #D": 2, "Value #E": 3,
                                                       "Value #B": 4, "Value #C": 5, "Value #F": 6}}},
    ]
    up_map = [{"type": "value", "options": {"0": {"text": "접근불가", "color": "red"},
                                            "1": {"text": "정상", "color": "green"}}}]
    v_ov = [
        ov("vm", displayName="VM", width=160),
        ov("Value #A", displayName="exporter", mappings=up_map, color_bg=True,
           thresholds=steps(("red", None), ("green", 1))),
        ov("Value #D", displayName="서비스 Down", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #E", displayName="서비스 Unknown", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #B", displayName="CPU %", unit="percent", thresholds=CPU_TH, color_bg=True, decimals=1),
        ov("Value #C", displayName="메모리 %", unit="percent", thresholds=MEM_TH, color_bg=True, decimals=1),
        ov("Value #F", displayName="Swap 사용", unit="bytes", decimals=0),
    ]
    panels.append(table("VM 현황", v_targets, 0, y, 12, 9, v_tf, v_ov,
                        sort=[{"displayName": "VM", "desc": False}]))

    s_targets = [target(f'pxa_service_state{{{SEL}}} == 1', "A", fmt="table", instant=True)]
    s_tf = [
        {"id": "filterFieldsByName", "options": {"include": {"pattern": "^(vm|service|state)$"}}},
        {"id": "organize", "options": {"indexByName": {"vm": 0, "service": 1, "state": 2}}},
    ]
    st_map = [{"type": "value", "options": {"up": {"text": "정상", "color": "green"},
                                            "down": {"text": "중단", "color": "red"},
                                            "unknown": {"text": "판정불가", "color": "orange"}}}]
    s_ov = [ov("vm", displayName="VM", width=160), ov("service", displayName="서비스"),
            ov("state", displayName="상태", mappings=st_map, color_bg=True,
               thresholds=steps(("green", None)))]
    panels.append(table("서비스 상태", s_targets, 12, y, 12, 9, s_tf, s_ov,
                        sort=[{"displayName": "상태", "desc": False}]))
    y += 9

    panels.append(ts("CPU 사용률 (VM별)", [target(f"{CPU_PCT_VM % (SEL, SEL)}", legend="{{vm}}")],
                     0, y, unit="percent", minv=0, maxv=100,
                     desc="idle 기준. iowait·steal은 사용률에 포함됨"))
    panels.append(ts("메모리 사용률 (VM별)", [target(MEM_PCT % (SEL, SEL), legend="{{vm}}")],
                     12, y, unit="percent", minv=0, maxv=100, desc="100 × (1 − MemAvailable / MemTotal)"))
    y += 8

    panels.append(ts("디스크 처리량 (VM별, 읽기+쓰기)", [
        target(f"sum by (vm) (rate(pxa_disk_read_bytes_total{{{SEL}}}[$__rate_interval]))", "A", "{{vm}} 읽기"),
        target(f"sum by (vm) (rate(pxa_disk_written_bytes_total{{{SEL}}}[$__rate_interval]))", "B", "{{vm}} 쓰기"),
    ], 0, y, unit="Bps"))
    panels.append(ts("네트워크 (VM별)", [
        target(f"sum by (vm) (rate(pxa_network_receive_bytes_total{{{SEL}}}[$__rate_interval]))", "A", "{{vm}} 수신"),
        target(f"sum by (vm) (rate(pxa_network_transmit_bytes_total{{{SEL}}}[$__rate_interval]))", "B", "{{vm}} 송신"),
    ], 12, y, unit="Bps"))
    y += 8

    panels.append(ts("서비스 프로세스 메모리(RSS)", [
        target(f"pxa_service_process_resident_memory_bytes{{{SEL}}}", legend="{{vm}} / {{service}}")],
        0, y, unit="bytes", desc="공유 페이지가 중복 합산될 수 있음"))
    panels.append(ts("서비스 프로세스 CPU (코어 수)", [
        target(f"rate(pxa_service_process_cpu_seconds_total{{{SEL}}}[$__rate_interval])",
               legend="{{vm}} / {{service}}")], 12, y, unit="short"))
    y += 8

    panels.append(ts("요청량 (서비스·계층별)", [target(
        f"sum by (service, layer) (rate(pxa_http_requests_total{{{SEL}}}[$__rate_interval]))",
        legend="{{service}} ({{layer}})")], 0, y, unit="reqps",
        desc="web은 WebToB 로그, app은 애플리케이션 계측. 같은 요청이 양쪽에 기록되므로 계층끼리 더하지 않음"))
    panels.append(ts("5xx 비율 (서비스·계층별)", [target(
        f'100 * sum by (service, layer) (rate(pxa_http_requests_total{{status_class="5xx", {SEL}}}[$__rate_interval]))'
        f" / sum by (service, layer) (rate(pxa_http_requests_total{{{SEL}}}[$__rate_interval]))",
        legend="{{service}} ({{layer}})")], 12, y, unit="percent", minv=0))
    y += 8

    panels.append(ts("요청 처리시간 p95 (서비스·계층별)", [target(
        "histogram_quantile(0.95, sum by (service, layer, le) "
        f"(rate(pxa_http_request_duration_seconds_bucket{{{SEL}}}[$__rate_interval])))",
        legend="{{service}} ({{layer}})")], 0, y, unit="s",
        desc="서로 다른 계층의 p95를 빼서 프록시 지연으로 해석하지 않음"))
    panels.append(ts("외부 호출 지연 p95 (DB·REST)", [target(
        "histogram_quantile(0.95, sum by (service, kind, target, operation, le) "
        f"(rate(pxa_dependency_duration_seconds_bucket{{{SEL}}}[$__rate_interval])))",
        legend="{{service}} {{kind}}/{{target}}/{{operation}}")], 12, y, unit="s"))
    y += 8

    panels.append(ts("WebToB 로그 적체 (bytes)", [target(f"pxa_log_lag_bytes{{{SEL}}}", legend="{{vm}} / {{service}}")],
                     0, y, unit="bytes", desc="계속 증가하면 exporter가 로그 유입을 따라가지 못하는 것"))
    panels.append(ts("exporter 자원 (CPU 코어 수, scrape 시간)", [
        target(f"rate(process_cpu_seconds_total{{{SEL}}}[$__rate_interval])", "A", "{{vm}} CPU(코어)"),
        target(f"scrape_duration_seconds{{{SEL}}}", "B", "{{vm}} scrape(초)"),
    ], 12, y, unit="short", desc="exporter는 1코어 이내로 동작해야 함. scrape 시간은 5초 timeout 이내여야 함"))
    y += 8

    templating = {"list": [
        {"name": "ds", "label": "데이터소스", "type": "datasource", "query": "prometheus",
         "current": {}, "hide": 0, "refresh": 1, "regex": "", "multi": False, "includeAll": False},
        {"name": "group", "label": "그룹", "type": "query", "datasource": DS, "refresh": 2, "sort": 1,
         "query": {"query": f"label_values(up{{{JOB}}}, group)", "refId": "group"},
         "definition": f"label_values(up{{{JOB}}}, group)",
         "multi": False, "includeAll": False, "current": {}, "hide": 0},
        {"name": "vm", "label": "VM", "type": "query", "datasource": DS, "refresh": 2, "sort": 1,
         "query": {"query": f'label_values(up{{{JOB}, group="$group"}}, vm)', "refId": "vm"},
         "definition": f'label_values(up{{{JOB}, group="$group"}}, vm)',
         "multi": True, "includeAll": True, "allValue": ".*",
         "current": {"selected": True, "text": "All", "value": "$__all"}, "hide": 0},
    ]}
    return {
        "uid": UID, "title": "PXA VM 모니터링", "tags": ["pxa", "vm"], "timezone": "browser",
        "schemaVersion": 39, "version": 1, "editable": True, "graphTooltip": 1,
        "refresh": "30s", "time": {"from": "now-1h", "to": "now"},
        "templating": templating, "annotations": {"list": []}, "links": [], "panels": panels,
    }


def configmap(dash: dict) -> str:
    body = json.dumps(dash, ensure_ascii=False, indent=2)
    ind = "\n".join("    " + l for l in body.splitlines())
    return (
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: pxa-vm-dashboard\n  namespace: monitoring\n"
        "  labels:\n    grafana_dashboard: \"1\"   # Grafana sidecar의 label 설정과 일치해야 함\n"
        "  annotations:\n    grafana_folder: \"PXA\"\n"
        "data:\n  pxa-vm-overview.json: |\n" + ind + "\n")


if __name__ == "__main__":
    d = build()
    with open("pxa-vm-dashboard.json", "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    with open("pxa-vm-dashboard-configmap.yaml", "w", encoding="utf-8") as f:
        f.write(configmap(d))
    print(len(d["panels"]), "panels")
