#!/usr/bin/env python3
"""pxa-vm 대시보드 JSON 2종과 Grafana sidecar용 ConfigMap을 생성한다.

  pxa-vm-dashboard.json        개요: 전체 요약 + 그룹별 요약 표 + 선택한 그룹의 상세
  pxa-vm-group-dashboard.json  그룹 상세 전용(요약 표 없이 바로 상세). 개요의 표에서 링크로 이동

사용: python3 gen_dashboard.py   (현재 디렉터리에 JSON과 ConfigMap YAML을 쓴다)
"""
import json

DS = {"type": "prometheus", "uid": "${ds}"}
UID_OVERVIEW = "pxa-vm-overview"
UID_GROUP = "pxa-vm-group"

# 모든 쿼리에 붙는 기본 필터: job과 env 변수. 상세 섹션은 group, vm까지 좁힌다.
J = 'job="pxa-vm", env=~"$env"'
SEL = f'{J}, group="$group", vm=~"$vm"'

_id = 0


def nid() -> int:
    global _id
    _id += 1
    return _id


# --------------------------------------------------------------------- 쿼리 조각
def cpu_pct(sel, rng):
    return (f'100 * (1 - sum by (group, vm) (rate(pxa_host_cpu_seconds_total{{mode="idle", {sel}}}[{rng}]))'
            f' / max by (group, vm) (pxa_host_logical_cpus{{{sel}}}))')


def mem_pct(sel):
    return f'100 * (1 - pxa_host_memory_available_bytes{{{sel}}} / pxa_host_memory_total_bytes{{{sel}}})'


def fs_used_pct(sel):
    """df와 같은 정의: used = size - free, 비율 = used / (used + avail)."""
    used = f'(pxa_filesystem_size_bytes{{{sel}}} - pxa_filesystem_free_bytes{{{sel}}})'
    return f'100 * {used} / ({used} + pxa_filesystem_avail_bytes{{{sel}}})'


def inode_used_pct(sel):
    return f'100 * (1 - pxa_filesystem_files_free{{{sel}}} / pxa_filesystem_files{{{sel}}})'


def ratio_5xx(by, sel, rng):
    """5xx 비율. 5xx가 한 번도 없었던 서비스도 0%로 나오도록 분모*0으로 빈 값을 채운다."""
    num = f'sum by ({by}) (rate(pxa_http_requests_total{{status_class="5xx", {sel}}}[{rng}]))'
    den = f'sum by ({by}) (rate(pxa_http_requests_total{{{sel}}}[{rng}]))'
    return f'100 * ({num} or {den} * 0) / {den}'


def p95(by, sel, rng, metric="pxa_http_request_duration_seconds"):
    return (f'histogram_quantile(0.95, sum by ({by}, le) '
            f'(rate({metric}_bucket{{{sel}}}[{rng}])))')


# ------------------------------------------------------------------- 패널 부품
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


def stat(title, expr, x, y, w=3, h=4, bad=False, desc=""):
    th = steps(("green", None), ("red", 1)) if bad else steps(("blue", None))
    return {
        "id": nid(), "type": "stat", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": [target(expr, instant=True)],
        "fieldConfig": {"defaults": {"unit": "short", "thresholds": th, "noValue": "0",
                                     "color": {"mode": "thresholds"}}, "overrides": []},
        "options": {"colorMode": "background" if bad else "value", "graphMode": "none",
                    "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "textMode": "value"},
    }


def ts(title, targets, x, y, w=12, h=8, unit="short", desc="", minv=None, maxv=None):
    d = {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": 8, "showPoints": "never", "spanNulls": False}}
    if minv is not None:
        d["min"] = minv
    if maxv is not None:
        d["max"] = maxv
    return {
        "id": nid(), "type": "timeseries", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": targets,
        "fieldConfig": {"defaults": d, "overrides": []},
        # 범례는 오른쪽 표(최댓값 큰 순)로 둔다. 20개 시리즈여도 그래프 높이를 잡아먹지 않는다.
        "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": ["max"],
                               "sortBy": "Max", "sortDesc": True},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
    }


def ov(name, **props):
    p = []
    for key, pid in (("displayName", "displayName"), ("unit", "unit"), ("thresholds", "thresholds"),
                     ("links", "links"), ("mappings", "mappings"), ("width", "custom.width"),
                     ("noValue", "noValue"), ("decimals", "decimals")):
        if key in props:
            p.append({"id": pid, "value": props[key]})
    if props.get("color_bg"):
        p.append({"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}})
        p.append({"id": "color", "value": {"mode": "thresholds"}})
    return {"matcher": {"id": "byName", "options": name}, "properties": p}


def table(title, targets, x, y, w, h, transformations, overrides, sort=None, desc=""):
    return {
        "id": nid(), "type": "table", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": targets, "transformations": transformations,
        "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"},
                                                "filterable": True}}, "overrides": overrides},
        "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}, "sortBy": sort or []},
    }


BAD = steps(("green", None), ("red", 1))
CPU_TH = steps(("green", None), ("orange", 70), ("red", 90))
MEM_TH = steps(("green", None), ("orange", 80), ("red", 90))
DISK_TH = steps(("green", None), ("orange", 80), ("red", 90))
ERR_TH = steps(("green", None), ("orange", 1), ("red", 5))
LAT_TH = steps(("green", None), ("orange", 1), ("red", 5))


def top(expr):
    """상위 N개 시리즈만. N은 대시보드 변수 topn (VM 수가 많은 그룹에서 선이 너무 많아지는 것을 막는다)."""
    return f"topk($topn, {expr})"


# ---------------------------------------------------------------- 섹션: 전체/그룹
def overview_panels(y):
    panels = [row("전체 요약", y)]
    y += 1
    tiles = [
        ("전체 VM", f"count(up{{{J}}})", False, "수집 대상으로 등록된 VM(exporter) 수"),
        ("exporter 접근 불가", f"count(up{{{J}}} == 0) or vector(0)", True, "Prometheus가 /metrics에 접근하지 못한 VM 수"),
        ("서비스 Down", f'sum(pxa_service_state{{{J}, state="down"}}) or vector(0)', True, "중단이 확정된 서비스 수"),
        ("서비스 Unknown", f'sum(pxa_service_state{{{J}, state="unknown"}}) or vector(0)', True,
         "권한·판독 오류로 상태를 판정할 수 없는 서비스 수"),
        ("수집기 실패", f"sum(1 - pxa_collector_success{{{J}}}) or vector(0)", True, "실패한 수집기(수집기×서비스) 수"),
        ("CPU 90%↑ VM", f"count(({cpu_pct(J, '5m')}) > 90) or vector(0)", True, "최근 5분 평균 CPU 사용률 90% 초과 VM 수"),
        ("디스크 90%↑ VM", f"count((max by (group, vm) ({fs_used_pct(J)})) > 90) or vector(0)", True,
         "사용률 90%를 넘는 파일시스템이 있는 VM 수"),
        ("24h 내 재부팅 VM", f"count((time() - pxa_host_boot_time_seconds{{{J}}}) < 86400) or vector(0)", True,
         "최근 24시간 안에 부팅한 VM 수"),
    ]
    for i, (t, e, bad, d) in enumerate(tiles):
        panels.append(stat(t, e, i * 3, y, bad=bad, desc=d))
    y += 4

    panels.append(row("그룹별 요약 (그룹 이름을 클릭하면 상세로 이동)", y))
    y += 1
    inst = dict(fmt="table", instant=True)
    g_targets = [
        target(f"count by (group) (up{{{J}}})", "A", **inst),
        target(f"sum by (group) (1 - up{{{J}}})", "B", **inst),
        target(f'sum by (group) (pxa_service_state{{{J}, state="down"}})', "C", **inst),
        target(f'sum by (group) (pxa_service_state{{{J}, state="unknown"}})', "D", **inst),
        target(f"sum by (group) (1 - pxa_collector_success{{{J}}})", "E", **inst),
        target(f"avg by (group) ({cpu_pct(J, '5m')})", "F", **inst),
        target(f"max by (group) ({cpu_pct(J, '5m')})", "G", **inst),
        target(f"max by (group) ({mem_pct(J)})", "H", **inst),
        target(f"max by (group) ({fs_used_pct(J)})", "I", **inst),
    ]
    g_tf = [
        {"id": "joinByField", "options": {"byField": "group", "mode": "outer"}},
        {"id": "calculateField", "options": {"mode": "reduceRow", "alias": "이상 합계", "reduce": {"reducer": "sum"},
                                              "replaceFields": False,
                                              "include": ["Value #B", "Value #C", "Value #D", "Value #E"]}},
        {"id": "filterFieldsByName", "options": {"include": {"pattern": "^(group|Value #.*|이상 합계)$"}}},
        {"id": "organize", "options": {"indexByName": {
            "group": 0, "이상 합계": 1, "Value #A": 2, "Value #B": 3, "Value #C": 4, "Value #D": 5, "Value #E": 6,
            "Value #F": 7, "Value #G": 8, "Value #H": 9, "Value #I": 10}}},
    ]
    links = [
        {"title": "이 대시보드에서 상세 보기",
         "url": f"/d/{UID_OVERVIEW}?var-group=${{__value.raw}}&var-ds=${{ds}}&var-env=${{env}}&${{__url_time_range}}"},
        {"title": "그룹 상세 전용 대시보드",
         "url": f"/d/{UID_GROUP}?var-group=${{__value.raw}}&var-ds=${{ds}}&var-env=${{env}}&${{__url_time_range}}"},
    ]
    g_ov = [
        ov("group", displayName="그룹", links=links, width=170),
        ov("이상 합계", thresholds=BAD, color_bg=True, noValue="0", width=90, decimals=0),
        ov("Value #A", displayName="VM 수", width=70, decimals=0),
        ov("Value #B", displayName="exporter 접근불가", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #C", displayName="서비스 Down", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #D", displayName="서비스 Unknown", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #E", displayName="수집기 실패", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #F", displayName="CPU 평균 %", unit="percent", thresholds=CPU_TH, color_bg=True, decimals=1),
        ov("Value #G", displayName="CPU 최대 %", unit="percent", thresholds=CPU_TH, color_bg=True, decimals=1),
        ov("Value #H", displayName="메모리 최대 %", unit="percent", thresholds=MEM_TH, color_bg=True, decimals=1),
        ov("Value #I", displayName="디스크 최대 %", unit="percent", thresholds=DISK_TH, color_bg=True, decimals=1),
    ]
    panels.append(table(
        "그룹별 상태 (이상이 있는 그룹이 위로)", g_targets, 0, y, 24, 14, g_tf, g_ov,
        sort=[{"displayName": "이상 합계", "desc": True}, {"displayName": "그룹", "desc": False}],
        desc="CPU·메모리는 최근 5분 평균, 디스크는 그룹 안 모든 VM·마운트 중 최댓값. "
             "서비스·수집기 칸이 0이어도 exporter 접근불가가 있으면 그 VM의 지표는 비어 있는 것이다."))
    y += 14
    return panels, y


# ---------------------------------------------------------------- 섹션: 그룹 상세
def detail_panels(y, title='그룹 상세: $group'):
    panels = [row(title, y)]
    y += 1
    inst = dict(fmt="table", instant=True)

    # --- VM 현황 (이상한 VM이 위로)
    v_targets = [
        target(f"max by (vm) (up{{{SEL}}})", "A", **inst),
        target(f'sum by (vm) (pxa_service_state{{state="down", {SEL}}})', "B", **inst),
        target(f'sum by (vm) (pxa_service_state{{state="unknown", {SEL}}})', "C", **inst),
        target(f"max by (vm) ({cpu_pct(SEL, '5m')})", "D", **inst),
        target(f"max by (vm) ({mem_pct(SEL)})", "E", **inst),
        target(f"max by (vm) ({fs_used_pct(SEL)})", "F", **inst),
        target(f"max by (vm) ({ratio_5xx('vm, service, layer', SEL, '5m')})", "G", **inst),
        target(f"max by (vm) ({p95('vm, service, layer', SEL, '5m')})", "H", **inst),
        target(f"max by (vm) (pxa_host_load1{{{SEL}}} / pxa_host_logical_cpus{{{SEL}}})", "I", **inst),
        target(f"max by (vm) (time() - pxa_host_boot_time_seconds{{{SEL}}})", "J", **inst),
    ]
    v_tf = [
        {"id": "joinByField", "options": {"byField": "vm", "mode": "outer"}},
        {"id": "filterFieldsByName", "options": {"include": {"pattern": "^(vm|Value #.*)$"}}},
        {"id": "organize", "options": {"indexByName": {
            "vm": 0, "Value #A": 1, "Value #B": 2, "Value #C": 3, "Value #D": 4, "Value #E": 5, "Value #F": 6,
            "Value #G": 7, "Value #H": 8, "Value #I": 9, "Value #J": 10}}},
    ]
    up_map = [{"type": "value", "options": {"0": {"text": "접근불가", "color": "red"},
                                            "1": {"text": "정상", "color": "green"}}}]
    v_ov = [
        ov("vm", displayName="VM", width=150),
        ov("Value #A", displayName="exporter", mappings=up_map, color_bg=True, thresholds=steps(("red", None), ("green", 1))),
        ov("Value #B", displayName="서비스 Down", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #C", displayName="서비스 Unknown", thresholds=BAD, color_bg=True, noValue="0", decimals=0),
        ov("Value #D", displayName="CPU %", unit="percent", thresholds=CPU_TH, color_bg=True, decimals=1),
        ov("Value #E", displayName="메모리 %", unit="percent", thresholds=MEM_TH, color_bg=True, decimals=1),
        ov("Value #F", displayName="디스크 최대 %", unit="percent", thresholds=DISK_TH, color_bg=True, decimals=1),
        ov("Value #G", displayName="5xx % (최대)", unit="percent", thresholds=ERR_TH, color_bg=True, decimals=2),
        ov("Value #H", displayName="p95 (최대)", unit="s", thresholds=LAT_TH, color_bg=True, decimals=2),
        ov("Value #I", displayName="Load/CPU", thresholds=steps(("green", None), ("orange", 1), ("red", 2)),
           color_bg=True, decimals=2),
        ov("Value #J", displayName="가동 시간", unit="s", decimals=0),
    ]
    panels.append(table(
        "VM 현황", v_targets, 0, y, 24, 10, v_tf, v_ov, sort=[{"displayName": "VM", "desc": False}],
        desc="5xx %와 p95는 VM 안의 서비스·계층 중 가장 나쁜 값. 그룹 합계에 묻히는 VM 하나의 이상을 드러내기 위한 열. "
             "열 머리를 눌러 정렬한다."))
    y += 10

    # --- 서비스 상태(숫자 심각도로 정렬) + 파일시스템 사용률
    sev = (f'(2 * max by (vm, service) (pxa_service_state{{state="down", {SEL}}})) '
           f'+ max by (vm, service) (pxa_service_state{{state="unknown", {SEL}}})')
    s_targets = [target(sev, "A", **inst)]
    s_tf = [
        {"id": "filterFieldsByName", "options": {"include": {"pattern": "^(vm|service|Value)$"}}},
        {"id": "organize", "options": {"indexByName": {"vm": 0, "service": 1, "Value": 2}}},
    ]
    st_map = [{"type": "value", "options": {"0": {"text": "정상", "color": "green"},
                                            "1": {"text": "판정불가", "color": "orange"},
                                            "2": {"text": "중단", "color": "red"}}}]
    s_ov = [ov("vm", displayName="VM", width=150), ov("service", displayName="서비스"),
            ov("Value", displayName="상태", mappings=st_map, color_bg=True, thresholds=steps(("green", None)))]
    panels.append(table("서비스 상태 (중단·판정불가가 위로)", s_targets, 0, y, 12, 9, s_tf, s_ov,
                        sort=[{"displayName": "상태", "desc": True}, {"displayName": "VM", "desc": False}]))
    panels.append(ts("파일시스템 사용률 (VM·마운트별)", [target(top(fs_used_pct(SEL)), legend="{{vm}} {{mountpoint}}")],
                     12, y, unit="percent", minv=0, maxv=100, h=9,
                     desc="df와 같은 정의(used / (used + avail)). 상위 N개만 표시"))
    y += 9

    # --- 자원
    def pair(l_title, l_targets, r_title, r_targets, unit_l, unit_r, y, **kw):
        return [ts(l_title, l_targets, 0, y, unit=unit_l, **kw.get("l", {})),
                ts(r_title, r_targets, 12, y, unit=unit_r, **kw.get("r", {}))]

    panels += pair("CPU 사용률 (VM별)", [target(top(cpu_pct(SEL, "$__rate_interval")), legend="{{vm}}")],
                   "메모리 사용률 (VM별)", [target(top(mem_pct(SEL)), legend="{{vm}}")], "percent", "percent", y,
                   l=dict(minv=0, maxv=100, desc="idle 기준. iowait·steal은 사용 중으로 계산"),
                   r=dict(minv=0, maxv=100, desc="100 × (1 − MemAvailable / MemTotal)"))
    y += 8
    panels += pair("디스크 읽기 (VM별)", [target(top(f"sum by (vm) (rate(pxa_disk_read_bytes_total{{{SEL}}}[$__rate_interval]))"), legend="{{vm}}")],
                   "디스크 쓰기 (VM별)", [target(top(f"sum by (vm) (rate(pxa_disk_written_bytes_total{{{SEL}}}[$__rate_interval]))"), legend="{{vm}}")],
                   "Bps", "Bps", y)
    y += 8
    panels += pair("네트워크 수신 (VM별)", [target(top(f"sum by (vm) (rate(pxa_network_receive_bytes_total{{{SEL}}}[$__rate_interval]))"), legend="{{vm}}")],
                   "네트워크 송신 (VM별)", [target(top(f"sum by (vm) (rate(pxa_network_transmit_bytes_total{{{SEL}}}[$__rate_interval]))"), legend="{{vm}}")],
                   "Bps", "Bps", y)
    y += 8
    panels += pair("inode 사용률 (VM·마운트별)", [target(top(inode_used_pct(SEL)), legend="{{vm}} {{mountpoint}}")],
                   "Load average / CPU 수 (VM별)",
                   [target(top(f"pxa_host_load1{{{SEL}}} / pxa_host_logical_cpus{{{SEL}}}"), legend="{{vm}}")],
                   "percent", "short", y, l=dict(minv=0, maxv=100, desc="파일이 많아 inode가 먼저 차는 경우를 잡는다"),
                   r=dict(desc="1이면 CPU 수만큼의 작업이 실행 대기 중"))
    y += 8

    # --- 서비스
    panels += pair("서비스 프로세스 메모리(RSS)",
                   [target(top(f"pxa_service_process_resident_memory_bytes{{{SEL}}}"), legend="{{vm}} / {{service}}")],
                   "서비스 프로세스 CPU (코어 수)",
                   [target(top(f"rate(pxa_service_process_cpu_seconds_total{{{SEL}}}[$__rate_interval])"), legend="{{vm}} / {{service}}")],
                   "bytes", "short", y, l=dict(desc="공유 페이지가 중복 합산될 수 있음"))
    y += 8
    panels += pair("요청량 (서비스·계층별)",
                   [target(f"sum by (service, layer) (rate(pxa_http_requests_total{{{SEL}}}[$__rate_interval]))", legend="{{service}} ({{layer}})")],
                   "5xx 비율 (서비스·계층별)",
                   [target(ratio_5xx("service, layer", SEL, "$__rate_interval"), legend="{{service}} ({{layer}})")],
                   "reqps", "percent", y,
                   l=dict(desc="web은 WebToB 로그, app은 애플리케이션 계측. 같은 요청이 양쪽에 기록되므로 계층끼리 더하지 않는다"),
                   r=dict(minv=0, desc="5xx가 없으면 0%. 그룹 전체 합계라 VM 하나의 이상은 아래 VM별 패널에서 본다"))
    y += 8
    panels += pair("요청 처리시간 p95 (서비스·계층별)",
                   [target(p95("service, layer", SEL, "$__rate_interval"), legend="{{service}} ({{layer}})")],
                   "외부 호출 지연 p95 (DB·REST)",
                   [target(p95("service, kind, target, operation", SEL, "$__rate_interval", "pxa_dependency_duration_seconds"),
                           legend="{{service}} {{kind}}/{{target}}/{{operation}}")],
                   "s", "s", y, l=dict(desc="서로 다른 계층의 p95를 빼서 프록시 지연으로 해석하지 않는다"))
    y += 8
    panels += pair("VM별 5xx 비율 (상위 N)",
                   [target(top(ratio_5xx("vm, service, layer", SEL, "$__rate_interval")), legend="{{vm}} {{service}} ({{layer}})")],
                   "VM별 요청 처리시간 p95 (상위 N)",
                   [target(top(p95("vm, service, layer", SEL, "$__rate_interval")), legend="{{vm}} {{service}} ({{layer}})")],
                   "percent", "s", y, l=dict(minv=0, desc="그룹 합계에 묻히는 VM 하나의 이상을 찾는다"))
    y += 8

    # --- exporter
    panels.append(ts("WebToB 로그 적체", [target(top(f"pxa_log_lag_bytes{{{SEL}}}"), legend="{{vm}} / {{service}}")],
                     0, y, w=8, unit="bytes", desc="계속 증가하면 exporter가 로그 유입을 따라가지 못하는 것"))
    panels.append(ts("exporter CPU (코어 수)", [target(top(f"rate(process_cpu_seconds_total{{{SEL}}}[$__rate_interval])"), legend="{{vm}}")],
                     8, y, w=8, unit="short", minv=0, desc="exporter는 1코어 이내로 동작해야 한다"))
    panels.append(ts("exporter scrape 시간", [target(top(f"scrape_duration_seconds{{{SEL}}}"), legend="{{vm}}")],
                     16, y, w=8, unit="s", minv=0, desc="5초 timeout 이내여야 한다"))
    y += 8
    return panels, y


# ----------------------------------------------------------------- 변수와 조립
def variables(with_group_label=True):
    q = lambda name, label, expr, **kw: {  # noqa: E731
        "name": name, "label": label, "type": "query", "datasource": DS, "refresh": 2, "sort": 1,
        "query": {"query": expr, "refId": name}, "definition": expr, "hide": 0, "current": {}, **kw}
    return [
        {"name": "ds", "label": "데이터소스", "type": "datasource", "query": "prometheus", "current": {},
         "hide": 0, "refresh": 1, "regex": "", "multi": False, "includeAll": False},
        q("env", "환경", 'label_values(up{job="pxa-vm"}, env)', multi=True, includeAll=True, allValue=".*",
          current={"selected": True, "text": "All", "value": "$__all"}),
        q("group", "그룹", 'label_values(up{job="pxa-vm", env=~"$env"}, group)', multi=False, includeAll=False),
        q("vm", "VM", 'label_values(up{job="pxa-vm", env=~"$env", group="$group"}, vm)', multi=True, includeAll=True,
          allValue=".*", current={"selected": True, "text": "All", "value": "$__all"}),
        {"name": "topn", "label": "그래프 상위 N", "type": "custom", "query": "5,10,20,50", "hide": 0,
         "current": {"selected": True, "text": "10", "value": "10"},
         "options": [{"selected": v == "10", "text": v, "value": v} for v in ("5", "10", "20", "50")]},
    ]


def dashboard(uid, title, panels, links):
    return {"uid": uid, "title": title, "tags": ["pxa", "vm"], "timezone": "browser", "schemaVersion": 39,
            "version": 1, "editable": True, "graphTooltip": 1, "refresh": "30s", "time": {"from": "now-1h", "to": "now"},
            "templating": {"list": variables()}, "annotations": {"list": []}, "links": links, "panels": panels}


def build_overview():
    p1, y = overview_panels(0)
    p2, _ = detail_panels(y)
    links = [{"title": "그룹 상세 전용", "type": "link", "url": f"/d/{UID_GROUP}", "keepTime": True, "includeVars": True,
              "asDropdown": False, "targetBlank": False, "icon": "external link", "tags": [], "tooltip": ""}]
    return dashboard(UID_OVERVIEW, "PXA VM 모니터링", p1 + p2, links)


def build_group():
    p, _ = detail_panels(0)
    links = [{"title": "개요로", "type": "link", "url": f"/d/{UID_OVERVIEW}", "keepTime": True, "includeVars": True,
              "asDropdown": False, "targetBlank": False, "icon": "dashboard", "tags": [], "tooltip": ""}]
    return dashboard(UID_GROUP, "PXA VM 그룹 상세", p, links)


def configmap(dashes: dict) -> str:
    out = ("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: pxa-vm-dashboard\n  namespace: monitoring\n"
           "  labels:\n    grafana_dashboard: \"1\"   # Grafana sidecar의 label 설정과 일치해야 함\n"
           "  annotations:\n    grafana_folder: \"PXA\"\ndata:\n")
    for fname, d in dashes.items():
        body = json.dumps(d, ensure_ascii=False, indent=2)
        out += f"  {fname}: |\n" + "\n".join("    " + l for l in body.splitlines()) + "\n"
    return out


if __name__ == "__main__":
    ov_d, grp_d = build_overview(), build_group()
    for fname, d in (("pxa-vm-dashboard.json", ov_d), ("pxa-vm-group-dashboard.json", grp_d)):
        with open(fname, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    with open("pxa-vm-dashboard-configmap.yaml", "w", encoding="utf-8") as f:
        f.write(configmap({"pxa-vm-overview.json": ov_d, "pxa-vm-group.json": grp_d}))
    print(len(ov_d["panels"]), "panels (overview),", len(grp_d["panels"]), "panels (group)")
