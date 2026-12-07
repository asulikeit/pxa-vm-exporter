# VM 애플리케이션 모니터링 exporter 설계서 (v2)

> v2 변경 요약: 다른 계정 프로세스의 실행 파일 판별 기준(argv[0]·comm), LISTEN 주소 동등성 규칙, JEUS WAR 배포의 지표 경로와 Micrometer 버킷 설정, Uvicorn 지표 제공 주체, inflight 기본 비활성, Unknown 경보와 상태 지표, systemd user unit·linger, WebToB 라우트 매핑과 로그 시작 위치, 진단 지표, 방화벽 범위, CPU 선택 기본값을 반영했다.

## 1. 배포 구조

RHEL 9.6~9.8 VM마다 일반 계정으로 Python 3.13 기반 `pxa-vm-exporter` 한 개를 실행한다. 같은 VM에 WebToB, JEUS(Java 21), Uvicorn(Python 3.13)이 함께 있으면 하나의 설정에 모두 등록한다. Kubernetes의 Prometheus는 VM별 관리 IP의 `/metrics`를 15초마다 읽는다. 시계열 이력은 Prometheus에 저장한다.

exporter는 실행 계정의 systemd user unit(`~/.config/systemd/user/pxa-vm-exporter.service`, `Restart=always`)으로 기동한다. 로그아웃·재부팅 후에도 유지되도록 관리자가 한 번 `loginctl enable-linger <계정>`을 적용한다. linger가 없으면 해당 계정의 마지막 세션 종료 시 exporter도 종료된다.

| 위치 | 구성 요소 | 책임 |
|---|---|---|
| VM | Python exporter | VM 자원과 서비스 생존 상태 수집, WebToB 로그 집계, 로컬 앱 지표 변환 |
| WebToB | 액세스 로그 | 웹 계층에서 완료한 요청 수, HTTP 상태, 처리 시간 제공 |
| JEUS·Uvicorn 앱 | 앱 내부 계측 | 요청과 외부 호출의 경과 시간을 측정해 누적 counter와 histogram 제공 |
| Kubernetes | Prometheus·Grafana | VM별 저장, 기간별 변화율·분위수 계산, 대시보드와 경보 |

프로세스명 또는 포트만 지정하면 생존 상태와 관측 가능한 자원을 확인할 수 있다. DB·REST 지연을 수집하려면 호출 주체인 앱에 계측을 적용한다. 앱의 로컬 지표는 exporter가 읽고, VM 외부에는 exporter 포트 한 개를 제공한다. 요청 처리 경로에는 exporter와의 네트워크 통신을 추가하지 않는다.

## 2. 지표와 수집 주기

기본 scrape 주기는 15초, timeout은 5초다. OS 누적 카운터는 scrape 시점에 한 번 읽고 Prometheus에서 변화율을 계산한다. 게이지는 현재값, 이름이 `_total`로 끝나는 지표는 누적값이다.

| 대상 | Metric | 수집원·주기 |
|---|---|---|
| CPU | `pxa_host_cpu_seconds_total{mode}`, `pxa_host_logical_cpus` | /proc/stat, 15초. CLK_TCK로 초 변환. user·nice에서 guest·guest_nice를 빼고 별도 mode로 표시해 중복 합산 방지. iowait·steal 별도 표시 |
| 메모리 | `pxa_host_memory_total_bytes`, `pxa_host_memory_available_bytes`, `pxa_host_swap_used_bytes` | /proc/meminfo, 15초. 사용률은 100 × (1 − MemAvailable / MemTotal) |
| 디스크 | `pxa_disk_read_bytes_total`, `pxa_disk_written_bytes_total`, `pxa_disk_reads_completed_total`, `pxa_disk_writes_completed_total`, `pxa_disk_io_time_seconds_total` | /proc/diskstats, 15초. 설정한 device만 수집(미지정 시 /sys/block의 물리 디스크, dm·loop·ram·zram·sr 제외). busy 비율은 virtio·NVMe 등 다중 큐 장치에서 포화를 과대 표시하므로 지연·큐 지표와 함께 해석 |
| 네트워크 | `pxa_network_receive_bytes_total`, `pxa_network_transmit_bytes_total`, `pxa_network_drops_total{direction}` | /proc/net/dev, 15초. 설정한 운영 NIC만 수집(미지정 시 물리 NIC와 bond, master가 있는 slave 제외) |
| 프로세스 | `pxa_service_process_up`, `pxa_service_process_count`, `pxa_service_process_resident_memory_bytes`, `pxa_service_process_cpu_seconds_total` | /proc/PID/stat·cmdline, 15초. 서비스별 집계. RSS 합계에는 공유 페이지 중복 가능 |
| 포트 | `pxa_service_port_listening{service,port}` | /proc/net/tcp 및 tcp6, 15초. TCP LISTEN 소켓과 주소 동등성 규칙(아래) 적용 |
| 상태 | `pxa_service_up{service}`, `pxa_service_state{service,state}`, `pxa_service_observation_success{service,check}` | 15초. service_up은 확정 시에만 노출. service_state는 up·down·unknown 중 현재 상태만 1인 항상 존재하는 시계열 |
| 배포 정보 | `pxa_host_info{os_id,os_version,kernel}`, `pxa_service_info{service,kind,runtime_version,app_version}` | 기동 시 및 10분마다. OS 파일과 배포 메타데이터 사용. info 게이지 값은 1 |
| 로그 수집 | `pxa_log_lag_bytes{service}`, `pxa_log_lines_total{service}`, `pxa_log_parse_errors_total{service}`, `pxa_log_rotations_total{service}` | 로그 폴링마다 갱신, scrape 시 노출 |
| 앱 지표 진단 | `pxa_application_bucket_mismatch{service,metric}`, `pxa_application_multiproc_files{service}` | 표준 버킷 중 원본에 없는 경계 수, multiprocess 디렉터리의 db 파일 수 |
| 수집기 | `pxa_collector_success{collector}`, `pxa_collector_duration_seconds{collector}`, `pxa_collector_last_success_timestamp_seconds{collector}` | 매 scrape. 서비스별 수집기에는 service 라벨 추가 |
| exporter 자원 | `process_cpu_seconds_total`, `process_resident_memory_bytes` | 매 scrape. exporter 자체 CPU와 메모리 |
| 기능 가용성 | `pxa_service_feature_enabled{service,feature}` | 설정에서 활성화된 기능을 1로 표시. 활성화된 소스의 런타임 실패는 수집기 지표로 표시 |

### 생존 상태 판정

| 설정 | 판정 |
|---|---|
| 프로세스만 지정 | 서비스 식별 조건에 일치하는 비좀비 프로세스 수가 min_count 이상이면 1 |
| 포트만 지정 | 지정 주소·포트의 LISTEN 소켓이 있으면 1. 프로세스 소유자나 HTTP 응답 성공까지 보장하지 않음 |
| 두 조건 모두 지정 | 기본 정책 all. 하나라도 확정 실패하면 0, 모두 충족하면 1. 정책 any는 하나라도 충족하면 1, 모두 확정 실패하면 0 |
| 접근 제한·판독 오류 | 해당 검사 observation_success=0. 전체 상태를 확정할 수 없으면 service_up 샘플 생략, service_state{state="unknown"}=1 |

**실행 파일 판별.** `/proc/PID/exe`의 readlink는 ptrace 접근 검사를 받으므로 다른 계정 프로세스에서는 권한 오류가 난다. 따라서 `executable_basename`은 `/proc/PID/cmdline`의 argv[0] basename으로 비교하고, cmdline이 비어 있으면 `/proc/PID/stat`의 comm(최대 15자)으로 비교한다. cmdline이 빈 커널 스레드는 제외한다. `/proc/PID/exe`는 사용하지 않는다.

**가시성.** 기동 시 /proc 마운트의 hidepid·subset 옵션과 실행 계정을 확인해 로그로 남긴다. hidepid가 invisible(2)·ptraceable(4)이고 서비스의 `process.user`가 실행 계정과 다르거나 미지정이면, 일치 프로세스 수 부족은 Down이 아니라 Unknown으로 판정한다. noaccess(1)에서는 읽을 수 없는 PID가 있을 때 Unknown으로 판정한다. 이런 VM은 포트 검사 위주로 설정한다. 프로세스의 세부 자원 수집 실패는 독립적으로 처리한다.

**LISTEN 주소 동등성.** 설정 주소와 소켓 주소는 다음 규칙으로 비교한다.

| 설정 address | 충족하는 LISTEN 소켓 |
|---|---|
| `0.0.0.0` | tcp `0.0.0.0`, tcp6 `::`(Java 등 dual-stack 바인드) |
| `::` | tcp6 `::` |
| 특정 IPv4 `a.b.c.d` | tcp `a.b.c.d`, tcp6 `::ffff:a.b.c.d`, 와일드카드 `0.0.0.0`·`::` |
| 특정 IPv6 | 해당 tcp6 주소, 와일드카드 `::` |
| `*` | 해당 포트의 모든 주소 |

`::` 소켓이 IPV6_V6ONLY로 열렸는지는 /proc에서 구별되지 않는다. 시스템 기본값 `net.ipv6.bindv6only=0`을 전제로 한다.

**서비스 식별.** JEUS는 java 실행 파일과 JVM 인자의 완전 일치 조합으로 식별한다. Uvicorn은 부모 프로세스의 argv와 자식 관계로 식별한다. worker 개수를 따로 검증할 경우(`min_descendants`) supervisor와 보조 프로세스(`multiprocessing.resource_tracker` 등)를 제외한다. PID 파일을 사용하는 배포는 실행 파일과 프로세스 시작 시각이 PID 파일 수정 시각 이전인지 확인해 PID 재사용을 걸러낸다. 서비스 CPU는 (PID, 시작 시각)별 이전 샘플 대비 증가량을 누적한다. 직전 scan 이후 시작한 프로세스는 전체 사용량을 더하고, exporter 기동 시 이미 있던 프로세스는 기준점만 잡는다. 종료한 worker의 사용량은 기존 누계에 남고, 샘플 사이에 생성·종료한 프로세스는 누락될 수 있다.

## 3. 요청 및 외부 호출 계측

| 구분 | 측정 구간 | 구현 기준 |
|---|---|---|
| WebToB | WebToB가 로그에 남긴 요청 처리 시간 | 실제 설치 버전과 로그 포맷 확인. 5 Fix#4 DEFAULT(`%h %t "%r" %s %b %D`)의 %D는 밀리초이므로 1000으로 나누어 초로 변환. 공식 문서에 기본 포맷이 CLF로도 표기되어 있으므로 실제 로그로 확인. %D가 없는 COMMON·COMBINED에서는 요청 수만 수집하고 histogram은 비활성 |
| JEUS | 요청 진입부터 완료까지 | Spring 앱은 기존 Micrometer 계측 재사용. 일반 Servlet 앱은 Filter와 비동기 완료 리스너를 사용해 완료·오류·타임아웃을 한 번만 기록 |
| FastAPI | ASGI 요청 진입부터 마지막 응답 본문 send 완료까지 | 단조 시계로 측정. 스트리밍, 예외, 연결 중단 처리. HTTP 상태와 종료 결과를 혼동하지 않도록 응답 전 중단은 aborted로 분류 |
| Tibero | JDBC·pyodbc 공통 접근 계층에서 execute 호출부터 반환·실패까지 | 필요 시 pool_wait, fetch, commit 별도 측정. 실행 시간이 전체 트랜잭션 시간으로 집계되지 않게 operation 구분 |
| 외부 REST | 공통 HTTP client의 호출 시작부터 응답 본문 소비 완료까지 | timeout·연결 실패 포함. 재시도는 시도별 기록. 요청 전체 시간은 서버 요청 지표에서 확인 |

### 애플리케이션 지표 계약

| Metric | 타입 | 용도 |
|---|---|---|
| `pxa_http_request_duration_seconds{service,layer,route_group}` | Histogram | layer는 web 또는 app. 요청 수, 평균, p95 계산 |
| `pxa_http_requests_total{service,layer,status_class}` | Counter | 상태 그룹별 요청량, 4xx·5xx 비율 |
| `pxa_dependency_duration_seconds{service,kind,target,operation}` | Histogram | kind는 db 또는 rest. 등록된 대상과 연산별 호출 지연 |
| `pxa_dependency_calls_total{service,kind,target,outcome}` | Counter | 성공, 오류, 타임아웃 횟수 |
| `pxa_http_inflight_requests{service}` | Gauge, 선택 | 처리 중 요청 수. 기본 비활성(아래 Uvicorn 참조) |

기본 histogram 버킷은 초 단위로 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60을 사용한다. 긴 Agent 호출에는 120, 300을 추가한다. 같은 집계 대상은 버킷 경계를 통일한다. exporter는 원본 `le`를 수치로 정규화하고, 원본 경계가 표준 경계의 상위 집합이면 표준 경계만 남겨 손실 없이 줄인다. 원본에 없는 표준 경계 수는 `pxa_application_bucket_mismatch`로 표시한다. 라우트는 템플릿 또는 사전 등록 그룹만 사용하고 미분류 값은 other로 묶는다. 원본 URL, SQL, 사용자 ID, PID는 라벨에서 제외한다.

WebToB 유입량은 web, 앱 처리량은 app 계층에서 조회한다. 같은 요청이 양쪽에 기록되므로 계층 간 요청 수를 더하지 않는다. 서로 다른 지연 분포의 p95를 빼서 프록시 지연으로 해석하지 않는다.

**JEUS의 Spring 앱.** JEUS에 WAR로 배포한 Spring Boot에서는 `management.server.port`로 별도 관리 포트를 열 수 없다(내장 서버 전용). 지표 경로는 JEUS 리스너의 컨텍스트 경로(`http://127.0.0.1:<JEUS 포트>/<ctx>/actuator/prometheus`)를 사용하고, 외부 노출은 WebToB 라우팅 또는 Spring Security에서 차단한다. Micrometer는 기본값에서 `http.server.requests`의 count·sum·max만 노출하므로 다음처럼 SLO 경계를 표준 버킷으로 지정한다. `percentiles-histogram`을 켜면 Micrometer 고유 경계가 생성되어 표준 경계와 맞지 않는다.

```properties
management.metrics.distribution.slo.http.server.requests=5ms,10ms,25ms,50ms,100ms,250ms,500ms,1s,2.5s,5s,10s,30s,60s
```

`java_application` profile은 `http_server_requests_seconds`를 `pxa_http_request_duration_seconds{layer="app"}`와 `pxa_http_requests_total`로 변환한다. uri는 설정한 route_groups로, status는 status_class로 매핑하고 나머지 라벨은 합산한다. 앱이 계약 지표(`pxa_*`)를 직접 노출하면 그대로 전달한다.

**Uvicorn 다중 worker**는 prometheus_client multiprocess 모드로 집계한다. 부모 프로세스 기동 전에 서비스 인스턴스별 로컬 디렉터리를 PROMETHEUS_MULTIPROC_DIR로 지정한다. 전체 인스턴스가 중지된 후 새로 기동할 때만 디렉터리를 비운다. worker 개별 재시작 때 누적 파일을 일괄 삭제하지 않는다. Uvicorn 부모 프로세스에는 사용자 코드 훅이 없고 worker들이 같은 포트를 따로 열 수 없으므로, 다음 중 하나로 지표를 제공한다.

1. **multiprocess 디렉터리 직접 읽기(권장)** — exporter가 `application_metrics.multiprocess_dir`을 MultiProcessCollector로 읽는다. 실행 계정이 디렉터리를 읽을 수 있어야 하며(그룹 권한 또는 ACL), 앱과 exporter의 prometheus_client 버전을 같은 계열로 맞춘다. 앱 쪽에 HTTP endpoint가 필요 없다.
2. **앱 포트의 `/metrics` 라우트** — 어느 worker가 응답해도 MultiProcessCollector가 전체 worker를 집계한다. 127.0.0.1에서만 허용한다.

livesum 계열 gauge는 `mark_process_dead` 호출이 있어야 종료한 worker 값이 빠지는데, Uvicorn에는 gunicorn의 child_exit 같은 훅이 없다. 따라서 `pxa_http_inflight_requests`는 기본 비활성으로 둔다. worker 교체마다 db 파일이 늘어 집계 비용이 커지므로 `pxa_application_multiproc_files`를 경보 대상으로 둔다. OS 수집용 exporter 레지스트리는 별도로 관리한다.

## 4. config.yaml 예시

아래 주소와 경로는 배포 예시다(VMware VM 기준: 디스크 sda·sdb, NIC ens192). 각 VM에 존재하는 서비스만 등록하고, 실제 실행 인자·바인드 주소·로그 샘플을 확인해 적용한다.

```yaml
exporter:
  listen_address: "10.20.1.11"
  listen_port: 19100
  cpu_affinity: last_allowed      # first_allowed | last_allowed | <CPU 번호> | none
  collection_deadline_seconds: 3
  inventory_refresh_seconds: 600

host:
  disk_devices: ["sda", "sdb"]
  network_interfaces: ["ens192"]

services:
  - name: web-front
    kind: webtob
    checks:
      listen: {address: "0.0.0.0", port: 8443}
    access_log:
      path: /app/webtob/log/access.log
      format: webtob_5fix4_default
      poll_seconds: 2
      start_position: end
      max_bytes_per_poll: 8388608
      max_seconds_per_poll: 0.5
      route_groups:
        - {name: api, prefix: /api/}
        - {name: static, regex: '\.(js|css|png|svg|woff2?)$'}
      route_group_default: other

  - name: jeus-api
    kind: jeus
    checks:
      policy: all
      process:
        executable_basename: java
        argv_contains_exact: "-Dservice.name=jeus-api"
        user: jeus
        min_count: 1
      listen: {address: "0.0.0.0", port: 8080}
    application_metrics:
      url: http://127.0.0.1:8080/api/actuator/prometheus
      timeout_seconds: 1
      profile: java_application
      route_groups:
        - {name: orders, prefix: /orders}
    inventory_file: /app/jeus-api/deploy-info.json

  - name: agent-gateway
    kind: uvicorn
    checks:
      process:
        executable_basename: python3.13
        argv_contains_exact: "gateway.main:app"
        include_descendants: true
        min_count: 1
        min_descendants: 4
    application_metrics:
      multiprocess_dir: /app/agent-gateway/run/prom-multiproc
      profile: python_application
      extra_buckets: [120, 300]
    inventory_file: /app/agent-gateway/deploy-info.json
```

인자 조건을 생략하면 실행 파일명만으로 검사한다. 프로세스와 포트 조건의 동시 충족은 동일 서비스의 두 신호를 확인하는 방식이며 해당 PID의 포트 소유권을 증명하지 않는다. profile은 원본 metric 허용 목록, 라벨 매핑, 단위 변환을 정의한다. 앱의 `process_*`, `python_*`, `jvm_*` 등 허용 목록 밖 지표는 버린다(exporter 자체 `process_*`와 충돌 방지). 원본의 `service` 라벨은 설정의 서비스명으로 덮어쓰고 `instance`·`job` 라벨은 제거한다. 원본 누적값은 읽은 값 그대로 노출한다. 매 scrape마다 기존 누계에 다시 더하지 않는다. 동일한 service·layer 조합의 요청 지표에는 한 개 소스만 허용한다.

inventory_file은 `{"runtime_version": "...", "app_version": "..."}` 형식의 JSON이다.

## 5. 1코어 제한과 오류 처리

1. exporter는 단일 프로세스로 실행한다. 시작 직후 스레드 생성 전에 os.sched_getaffinity(0)에서 허용 CPU 한 개를 골라 os.sched_setaffinity(0, {cpu})를 적용한다. 기본값은 인터럽트가 몰리기 쉬운 CPU 0을 피하도록 `last_allowed`다. 여기서 1코어는 논리 CPU 한 개다. 바인딩 결과를 확인한 뒤 수집을 시작하고, 실패하면 기동을 중단한다. 앱 내부 계측 비용은 앱 프로세스에서 발생한다.
2. scrape당 PID 목록과 TCP 테이블을 한 번만 읽어 모든 검사에서 공유한다. 서비스마다 ps, ss, lsof를 실행하지 않는다. Prometheus HA 복제본이 동시에 요청하면 진행 중인 수집 결과를 공유한다.
3. WebToB 로그는 2초마다 추가된 부분만 읽는다. exporter 기동 시에는 파일 끝부터 읽는다(`start_position: end`). 회당 바이트·시간 예산을 두고 초과분은 다음 회차에 처리한다. inode와 offset을 사용해 rename 회전을 추적하고, 회전 시 이전 파일의 남은 부분을 마저 읽는다. 파일 축소 시 offset을 재설정한다. copytruncate 경합에서는 일부 유실될 수 있다. pxa_log_lag_bytes와 pxa_log_parse_errors_total로 적체·파싱 실패를 표시한다.
4. 앱 소스 timeout은 1초, 전체 수집 예산은 3초로 시작한다. 앱 소스는 병렬로 읽고 예산을 넘긴 결과는 버린다. 한 소스가 실패해도 성공한 지표와 수집 상태를 HTTP 200으로 반환한다. 실패한 소스의 과거 값을 최신 샘플로 반환하지 않는다.
5. 일반 계정이 읽을 수 있는 소스만 활성화한다. WebToB 로그·multiprocess 디렉터리가 다른 계정 소유이면 그룹 권한 또는 ACL로 읽기 권한을 부여한다. WebToB·JEUS 관리 명령, JVM attach, 패킷 캡처, 타 계정 PID의 소켓 소유권 추적은 기본 수집 대상에서 제외한다. 배포 메타데이터 버전은 설치 패키지의 선언값으로 표시한다.

## 6. Prometheus 연동과 대시보드

각 VM 관리 IP를 독립 target으로 등록한다. Prometheus Pod에서 관리 IP의 19100/TCP에 접근할 수 있어야 한다. exporter에는 인증이 없으므로 VM 방화벽에서 Prometheus 출발지만 허용한다. 출발지는 CNI 구성에 따라 노드 IP(SNAT) 또는 Pod CIDR이므로 실제 패킷으로 확인한다. 다음은 Prometheus 원본 설정 형식이며 kube-prometheus-stack의 추가 scrape 설정에는 사용하는 설정 키 아래에 job 목록을 넣는다.

```yaml
scrape_configs:
  - job_name: pxa-vm
    scrape_interval: 15s
    scrape_timeout: 5s
    static_configs:
      - targets: ["10.20.1.11:19100"]
        labels: {env: prd, vm: web-01}
      - targets: ["10.20.1.12:19100"]
        labels: {env: prd, vm: ap-01}
```

| 운영 질문 | PromQL 예시 |
|---|---|
| 어느 VM의 exporter에 접근할 수 없는가? | `up{job="pxa-vm"} == 0` |
| 중단이 확인된 서비스는 무엇인가? | `pxa_service_state{state="down"} == 1` |
| 상태를 판정할 수 없는 서비스는 무엇인가? | `pxa_service_state{state="unknown"} == 1` |
| 권한이나 소스 오류로 판정이 어려운 검사는 무엇인가? | `pxa_service_observation_success == 0` |
| 요청 처리 p95는 어디서 증가했는가? | `histogram_quantile(0.95, sum by (vm, service, layer, le) (rate(pxa_http_request_duration_seconds_bucket[5m])))` |
| 어떤 외부 호출이 지연되는가? | `histogram_quantile(0.95, sum by (vm, service, kind, target, operation, le) (rate(pxa_dependency_duration_seconds_bucket[5m])))` |
| 로그 수집이 밀리는가? | `pxa_log_lag_bytes > 50e6` |
| exporter가 최근 사용한 평균 CPU 코어 수는 얼마인가? | `rate(process_cpu_seconds_total{job="pxa-vm"}[2m])` |

Down과 Unknown은 각각 `for: 1m` 이상의 경보로 둔다. `pxa_service_up == 0`만 경보로 쓰면 Down 상태에서 판독 오류가 나 샘플이 사라질 때 경보가 해소되므로, 상태 경보는 항상 존재하는 `pxa_service_state`를 기준으로 한다.

## 7. 개발 인수 기준

- **상태 판정** — 프로세스 단독, 포트 단독, 조합 설정을 각각 시험한다. 정상 중단·좀비·포트 미개방·다른 계정의 PID 비가시성에서 Down과 Unknown을 구별한다. tcp6 `::` 바인드가 `0.0.0.0` 설정을 충족하는지 확인한다.
- **요청 계측** — 알려진 요청 수와 상태를 발생시켜 WebToB 로그 건수, 앱 counter 및 histogram count 증가분을 계층별로 대조한다. %D가 250인 샘플의 처리 시간이 0.25초인지 확인한다.
- **다중 worker** — Uvicorn worker 4개 및 최대 구성 32개에서 요청 합계를 확인한다. worker 교체 후 중복 집계, 카운터 역행, multiproc 파일 수 증가를 확인한다.
- **의존성 지연** — Tibero와 REST 중 하나씩 대기시간을 늘려 해당 target의 지표에 반영되는지 확인한다. 타임아웃과 재시도 횟수도 대조한다.
- **운영 부하** — 운영 피크 수준의 로그 유입, 로그 회전, 느린 앱 endpoint, 동시 scrape를 재현한다. 논리 CPU 1개 안에서 5초 scrape timeout을 지키고 피크 이후 로그 적체가 해소되는지 확인한다.
- **적용 전 확정값** — 실제 WebToB 포맷·단위, JEUS JVM 인자, Uvicorn 부모·자식 식별 조건, NIC·디스크 목록, 앱 지표 경로와 권한, /proc hidepid 설정, Prometheus 출발지 IP를 VM별로 확인한다. 수집 주기와 예산은 부하 시험 결과로 확정한다.

## 참고 문서

- [Linux 커널의 /proc 파일시스템](https://docs.kernel.org/filesystems/proc.html)
- [proc_pid_exe(5) — readlink 권한](https://man7.org/linux/man-pages/man5/proc_pid_exe.5.html)
- [Linux CPU affinity](https://man7.org/linux/man-pages/man2/sched_setaffinity.2.html)
- [WebToB 5 Fix#4 액세스 로그 형식](https://docs.tmaxsoft.com/en/webtob/5_fix4/administrator-guide/chapter-expand-configuration.html)
- [Prometheus Python client 다중 프로세스 모드](https://prometheus.github.io/client_python/multiprocess/)
- [Prometheus exporter 작성 지침](https://prometheus.io/docs/instrumenting/writing_exporters/)
- [Prometheus scrape 설정](https://prometheus.io/docs/prometheus/latest/configuration/configuration/)
