# Changelog

## 0.2.4
- 프로세스 판정: 부모·자식이 서로 다른 프로그램이면(WebToB wsm→htl→hth) 각각 `min_count`에 센다. 같은 이름의 fork 워커는 이전처럼 부모 하나로 센다.

## 0.2.3
- access_log.path에 와일드카드 지원(`access.log_*`). 이름이 가장 큰(최신 날짜) 파일을 읽고, 새 날짜 파일이 생기면 이전 파일을 끝까지 읽은 뒤 넘어간다. 압축 파일은 제외. `--check-config`에 실제 읽는 파일(`access_log_file`) 표시.

## 0.2.2
- 프로세스 판정: argv를 한 줄 제목으로 바꾸는 프로그램(redis-server 등)도 `executable_basename`으로 일치하도록 첫 단어와 comm도 비교.

## 0.2.1
- 호스트: `pxa_host_swap_total_bytes` 추가(swap 사용률 계산용). 대시보드에 swap 사용률 패널과 VM 현황 열 추가.

## 0.2.0
- 호스트: 파일시스템 용량·inode·읽기전용(`pxa_filesystem_*`), load average(`pxa_host_load1/5/15`), 부팅 시각(`pxa_host_boot_time_seconds`). 마운트별 타임아웃, 장치 중복 제거, 로컬 fstype만 자동 선택.
- 디스크·NIC는 scrape마다 재탐색(핫애드 반영).
- 수집기: 앱 메트릭 fetch를 HTTP/1.0 raw socket + 전체 deadline으로 교체, 서비스당 in-flight 1개로 제한, 실제 소요 시간 기록. inventory 상태는 캐시 상태로 계속 보고(`cached`).
- 서버: HTTP/1.1 keep-alive.
- 설정: `listen_interface`, `${VAR}`/`${VAR:-default}` 확장(listen 항목 한정), `host.filesystems`. `--check-config`에 version·listen_address 표시.
- 대시보드: job/env 필터, `$__rate_interval`, 5xx 0% 처리, 숫자 심각도 정렬, 상위 N 변수, 패널 분리, VM 현황에 5xx·p95·디스크·load·가동시간 열, 그룹 요약에 디스크 열, 그룹 상세 전용 대시보드.
- 알림: group 라벨 표기, 파일시스템·inode·읽기전용·재부팅 알림 추가.

## 0.1.0
- 최초 릴리스.
