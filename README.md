# pxa-vm-exporter

RHEL 9 VM에서 일반 계정으로 실행하는 Prometheus exporter입니다. VM 자원, 서비스 생존 상태, WebToB 액세스 로그, JEUS·Uvicorn 앱 지표를 하나의 `/metrics`로 제공합니다. 동작 기준은 `exporter-design-v2.md`입니다.

## 구성

| 모듈 | 역할 |
|---|---|
| `config.py` | YAML 로드와 검증(알 수 없는 키, 주소, 정규식, 프로필) |
| `procfs.py` | /proc·/sys 판독(CPU, 메모리, 디스크, NIC, PID, TCP LISTEN, hidepid) |
| `host.py` | 호스트 지표와 OS 정보 |
| `services.py` | 프로세스·포트 검사, 주소 동등성, all/any 정책, Unknown 판정, (PID, 시작 시각) CPU 누계 |
| `weblog.py` | WebToB 로그 tail(회전·truncate·예산), 라우트 그룹, histogram 집계 |
| `appmetrics.py` | 앱 지표 HTTP 또는 multiprocess 디렉터리 판독, 프로필 변환, 버킷 정규화 |
| `collector.py` | scrape 오케스트레이션, 데드라인, single-flight, 수집기 상태 지표 |
| `server.py`, `main.py` | HTTP 서버, CPU affinity, CLI |

## 설치 (일반 계정)

```bash
python3.13 -m venv ~/pxa-vm-exporter/venv
~/pxa-vm-exporter/venv/bin/pip install ./pxa-vm-exporter        # 인터넷이 없으면 wheel을 미리 받아 --no-index --find-links 사용
mkdir -p ~/.config/pxa-vm-exporter ~/.config/systemd/user
cp deploy/config.example.yaml ~/.config/pxa-vm-exporter/config.yaml   # VM에 맞게 수정
cp deploy/pxa-vm-exporter.service ~/.config/systemd/user/
```

의존성은 `prometheus_client`, `PyYAML` 두 개입니다. Uvicorn 앱의 multiprocess 디렉터리를 읽는다면 앱과 같은 계열의 `prometheus_client` 버전을 사용합니다.

## 적용 전 확인

```bash
~/pxa-vm-exporter/venv/bin/pxa-vm-exporter --config ~/.config/pxa-vm-exporter/config.yaml --check-config
~/pxa-vm-exporter/venv/bin/pxa-vm-exporter --config ~/.config/pxa-vm-exporter/config.yaml --once | less
```

`--check-config`는 실행 계정, CPU 바인딩, /proc hidepid, 자동 선택된 디스크·NIC, 서비스별 판정(up/down/unknown)과 사유, 로그 읽기 권한, 앱 지표 접근 결과를 JSON으로 출력합니다. Unknown이 나오면 사유를 확인하고 `process.user` 지정 또는 포트 검사로 바꿉니다.

## 기동

```bash
systemctl --user daemon-reload
systemctl --user enable --now pxa-vm-exporter
sudo loginctl enable-linger <계정>        # 관리자 1회. 없으면 로그아웃 시 종료됨
journalctl --user -u pxa-vm-exporter -f
```

방화벽은 19100/TCP에 Prometheus 출발지(노드 IP 또는 Pod CIDR)만 허용합니다. exporter에는 인증이 없습니다.

## 앱 쪽 준비

- **JEUS + Spring Boot(WAR)**: 별도 관리 포트를 쓸 수 없으므로 `url`에 JEUS 리스너의 컨텍스트 경로를 지정합니다. 표준 버킷은 다음으로 맞춥니다.
  ```properties
  management.endpoints.web.exposure.include=prometheus
  management.metrics.distribution.slo.http.server.requests=5ms,10ms,25ms,50ms,100ms,250ms,500ms,1s,2.5s,5s,10s,30s,60s
  ```
  `pxa_application_bucket_mismatch`가 0이 아니면 버킷 설정이 표준과 다릅니다.
- **Uvicorn**: 기동 전에 `PROMETHEUS_MULTIPROC_DIR`을 서비스 전용 디렉터리로 지정하고, exporter 계정에 읽기 권한(그룹 또는 ACL)을 줍니다. 전체 인스턴스 중지 후 재기동할 때만 디렉터리를 비웁니다.
- 앱이 계약 지표(`pxa_http_*`, `pxa_dependency_*`)를 직접 노출하면 그대로 전달합니다. `service` 라벨은 설정의 서비스명으로 덮어쓰고 `layer`는 `app`으로 고정합니다.

## 0.2.0 변경 요약

자세한 내용은 `CHANGELOG.md`. 주요 사용법:

- 파일시스템/inode/load/부팅 시각이 기본 수집됩니다. `host.filesystems`로 대상·fstype·제외 경로·마운트 타임아웃을 조정합니다.
- 그룹 전체가 같은 설정을 쓰려면 `exporter.listen_interface: ens192` 또는 `listen_address: "${PXA_LISTEN:-0.0.0.0}"`를 사용합니다(`${VAR}` 확장은 listen 항목에만 적용).
- Uvicorn 다중 워커 앱은 `multiprocess_dir` 대신, 앱이 loopback(127.0.0.1)에서만 `/metrics`를 노출하고 `application_metrics.url`로 읽는 방식을 권장합니다.
- 방화벽은 Pod CIDR이 아니라 Prometheus가 나가는 **노드의 egress IP**를 허용해야 합니다.
- 대시보드: `deploy/grafana/pxa-vm-dashboard.json`(`pxa-vm-overview`)을 Grafana에서 import합니다. 전체·그룹별 요약과 선택한 그룹의 상세를 한 화면에서 봅니다.

## 테스트

```bash
pip install -e '.[test]'
python3 -m pytest -q
```

가짜 /proc 트리로 상태 판정(프로세스·포트·조합, 좀비, hidepid, 판독 불가), 주소 동등성, PID 파일 재사용, CPU 누계, 로그 회전·truncate·부분 라인·예산, Micrometer 변환과 버킷 축소, multiprocess worker 교체, 데드라인 초과, single-flight, HTTP 서버, 설정 검증을 확인합니다.

## 동작상 유의점

- `executable_basename`은 argv[0] basename(없으면 comm)과 비교합니다. `/proc/PID/exe`는 다른 계정 프로세스에서 권한 오류가 나므로 쓰지 않습니다.
- `pxa_service_up`은 판정할 수 없으면 생략됩니다. 경보는 항상 존재하는 `pxa_service_state{state="down"|"unknown"}`를 기준으로 합니다.
- 프로세스 CPU 누계와 로그 기반 카운터는 exporter 재기동 시 0부터 다시 시작합니다(Prometheus `rate()`가 리셋을 처리).
- 로그는 기동 시 파일 끝부터 읽습니다. copytruncate 회전에서는 일부 줄이 유실될 수 있습니다.
