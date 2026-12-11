"""Grafana 대시보드 JSON 4개를 만든다. 손으로 JSON 을 고치지 말고 이 파일을 고친 뒤 다시 실행한다.

    python build_dashboards.py          (이 폴더에서. 표준 라이브러리만 쓴다)

만드는 것(폴더 'Parking Guardian' 하나, 태그 parking-guardian 하나):
  overview.json               01 Overview                   서비스가 정상인가를 10초 안에 판단
  inference-autoscaling.json  02 Inference & Autoscaling    추론 성능, 큐, KEDA·Karpenter 확장, Cold Start, Worker 자원
  infrastructure.json         03 Infrastructure             Kubernetes·노드·API Server·Argo CD·ESO·모니터링 자체 상태
  logs.json                   04 Logs                       로그 검색, job 추적, 쿠버네티스 이벤트
kustomization.yaml 의 configMapGenerator 가 이 JSON 들을 ConfigMap 으로 만들고 Grafana sidecar 가 불러온다.

설계 원칙(2026-12-11 재구성, 이전 11개 → 4개):
  - 같은 목적의 지표(p50/p95/p99, 목표·현재·Ready, 큐 상태)는 한 그래프의 여러 범례로 합친다.
  - 요약은 01, 원인 분석은 02~04. 상세 진단 Row 는 접어 둔다(접힌 Row 의 쿼리는 열기 전에는 실행되지 않는다).
  - "값 0"과 "No data"를 구분한다: 카운터가 아직 만들어지지 않았을 수 있는 지표는 OZ() 로 "수집 대상이 up 일 때만 0" 을 그린다. 대상이 내려가 있으면 No data 로 남는다.
  - Worker 는 평소 0 개다(KEDA scale-to-zero). 목표 0 + 큐 0 은 "유휴(정상)", 목표 0 + 큐 > 0 은 "확장 대기" 로 구분한다.
  - 수집하지 않는 지표는 빈 패널로 만들지 않는다. 필요한 곳에 설명 한 줄만 둔다(CPU 스로틀링, 노드 생성 시간 단독, 모델 다운로드 단독, AWS 실제 vCPU 쿼터 등).
  - Prometheus 메트릭 수집·Recording Rule·Alert Rule 은 건드리지 않는다. 이 파일은 화면만 만든다.

색 규칙(같은 대상은 모든 대시보드에서 같은 색):
  일반 API = 파랑, 추론 = 주황, p50/p95/p99 처럼 크기 순서가 있는 것은 한 색의 밝기 단계, 오류·한계선 = 상태색 빨강.
  Pod 이름처럼 매번 달라지는 시리즈는 이름 기준 고정 팔레트(palette-classic-by-name).
한 패널에 축은 하나. 단위가 다른 두 지표는 패널을 나눈다(이중 축 금지).
"""
import json
import pathlib

BLUE, BLUE_LIGHT, BLUE_DARK = "#2a78d6", "#86b6ef", "#104281"      # 일반 API, p50/p95/p99 밝기 단계
ORANGE, ORANGE_LIGHT, ORANGE_DARK = "#eb6834", "#f6b396", "#a8431c"  # 추론
AQUA, YELLOW, GREEN, VIOLET, RED_SERIES = "#1baf7a", "#eda100", "#008300", "#6250d6", "#e34948"
GREY = "#8b8f98"
CRITICAL, GOOD = "#d03b3b", "#0ca30c"  # 상태색. 오류·한계선 전용

TAG = "parking-guardian"
NS = 'namespace="parking-guardian"'
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}

# HTTP 라우트 그룹. 라벨 이름은 route(앱 app/metrics.py). endpoint 는 Prometheus Operator 가 덮어쓰는 타깃 라벨이라 쓰지 않는다.
PHOTO = 'route="/api/v1/device/detection-jobs"'
HEARTBEAT = 'route="/api/v1/device/heartbeat"'
ADMIN = 'route!~"/api/v1/device/.*|.*/healthz|.*/readyz|unmatched"'
NOPROBE = 'route!~".*/(healthz|readyz)"'

BACKEND_JOB = "parking-guardian/backend"
KSM_JOB = "kube-state-metrics"


def OZ(expr, job):
    """No data 와 0 을 구분한다. expr 에 시리즈가 없을 때(카운터가 아직 만들어지지 않음 등), 수집 대상 job 이 up 이면 0, 아니면 No data 로 둔다."""
    return f'({expr}) or on() (0 * max(up{{job="{job}"}}))'


def hq(qt, metric, sel="", win="5m", by=""):
    """histogram_quantile. rate 창 5분 기본(요청이 드문 구간에서 NaN 이 덜 생긴다)."""
    s = "{" + sel + "}" if sel else ""
    return f"histogram_quantile({qt}, sum by (le{by}) (rate({metric}_bucket{s}[{win}])))"


def cnt(sel, win):
    return f"sum(rate(http_request_duration_seconds_count{{{sel}}}[{win}]))"


# ---------------------------------------------------------------------------
# 패널 헬퍼
# ---------------------------------------------------------------------------
_targets = []  # q() 가 호출될 때마다 쌓이고 panel() 이 비운다


def q(expr, legend, color=None, **extra):
    """Prometheus 쿼리 하나. color 를 주면 그 시리즈의 색을 고정한다(override 로 들어간다)."""
    _targets.append((legend, color, extra))
    return {"expr": expr, "legendFormat": legend, "refId": chr(64 + len(_targets))}


def panel(title, targets, x, y, w, h, unit="short", kind="timeseries", desc="", thresholds=None,
          stack=False, min_zero=True, legend_calcs=("mean", "max", "lastNotNull"), decimals=None, color_by_name=False):
    overrides = []
    for legend, color, extra in _targets:
        if color:
            overrides.append({"matcher": {"id": "byName", "options": legend},
                              "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]})
        for pid, val in extra.items():
            overrides.append({"matcher": {"id": "byName", "options": legend}, "properties": [{"id": pid, "value": val}]})
    _targets.clear()

    defaults = {
        "unit": unit,
        "color": {"mode": "palette-classic-by-name" if color_by_name else "fixed", "fixedColor": BLUE},
        "custom": {
            "lineWidth": 2, "fillOpacity": 0, "pointSize": 4, "showPoints": "never", "spanNulls": True,
            "stacking": {"mode": "normal" if stack else "none"},
            "thresholdsStyle": {"mode": "off"},
        },
    }
    if min_zero:
        defaults["min"] = 0
    if decimals is not None:
        defaults["decimals"] = decimals
    if thresholds:
        defaults["thresholds"] = {"mode": "absolute", "steps": [{"color": "transparent", "value": None}] +
                                 [{"color": CRITICAL, "value": v} for v in thresholds]}
        defaults["custom"]["thresholdsStyle"] = {"mode": "dashed"}
    if stack:
        defaults["custom"]["fillOpacity"] = 35

    p = {
        "type": kind, "title": title, "description": desc,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": targets,
        "fieldConfig": {"defaults": defaults, "overrides": overrides},
        "options": {
            "legend": {"displayMode": "table", "placement": "bottom", "calcs": list(legend_calcs)},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }
    return p


def text(md, w=24, h=3):
    return {"type": "text", "title": "", "gridPos": {"x": 0, "y": 0, "w": w, "h": h},
            "options": {"mode": "markdown", "content": md}}


def ts(title, targets, w=8, h=8, **kw):
    """Prometheus 시계열 패널."""
    p = panel(title, targets, 0, 0, w, h, **kw)
    p["datasource"] = PROM
    return p


def stat(title, targets, w=6, h=4, unit="short", steps=None, mappings=None, decimals=None, desc="", mode="none",
         text_mode="auto", graph="none"):
    """stat 패널. steps=[(색, 시작값 또는 None), ...] 이면 값에 따라 색이 바뀐다. No data 는 문구로 보인다(0 과 구분)."""
    p = panel(title, targets, 0, 0, w, h, unit=unit, kind="stat", desc=desc, decimals=decimals)
    p["datasource"] = PROM
    d = p["fieldConfig"]["defaults"]
    d.pop("custom", None)
    if steps:
        d["color"] = {"mode": "thresholds"}
        d["thresholds"] = {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in steps]}
    if mappings:
        d["mappings"] = mappings
    d["noValue"] = "No data"
    p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "graphMode": graph, "colorMode": mode, "textMode": text_mode, "justifyMode": "center"}
    return p


def loki_ts(title, targets, w=12, h=8, **kw):
    """Loki(LogQL) 시계열 패널. panel() 로 같은 모양을 만들고 데이터소스만 Loki 로 바꾼다."""
    p = panel(title, targets, 0, 0, w, h, **kw)
    p["datasource"] = LOKI
    for tg in p["targets"]:
        tg["datasource"] = LOKI
        tg["queryType"] = "range"
    return p


def logs(title, expr, w=24, h=10, desc="", ascending=False):
    """Loki 로그 줄 목록 패널. 줄을 열면 structured metadata(job_id 등)가 필드로 보인다."""
    return {"type": "logs", "title": title, "description": desc, "gridPos": {"x": 0, "y": 0, "w": w, "h": h},
            "datasource": LOKI,
            "targets": [{"expr": expr, "refId": "A", "queryType": "range", "datasource": LOKI, "maxLines": 500}],
            "options": {"showTime": True, "showLabels": False, "showCommonLabels": False, "wrapLogMessage": True,
                        "prettifyLogMessage": False, "enableLogDetails": True, "dedupStrategy": "none",
                        "sortOrder": "Ascending" if ascending else "Descending"}}


def textbox(name, label, default=".+"):
    # 기본 .+ 는 "그 필드가 있는 모든 줄". 값을 넣으면 그 값만(정규식)
    return {"type": "textbox", "name": name, "label": label, "query": default, "current": {"text": default, "value": default},
            "options": [{"selected": True, "text": default, "value": default}], "hide": 0}


def label_var(name, label):
    """Loki 라벨 값 목록 변수(전체 선택 가능). 인덱스 라벨 4개(namespace·app·container·level)만 쓴다."""
    return {"type": "query", "name": name, "label": label, "datasource": LOKI, "refresh": 2, "sort": 1,
            "query": {"label": name, "type": 1, "refId": "LokiVariableQueryEditor-VariableQuery"}, "definition": "",
            "includeAll": True, "allValue": ".+", "multi": True,
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "regex": "", "hide": 0}


# ---------------------------------------------------------------------------
# 배치: 패널을 왼쪽부터 채우고 24칸이 넘으면 줄을 바꾼다. Row 는 접거나 펼 수 있다.
# ---------------------------------------------------------------------------
def _place(items, y, out):
    x = row_h = 0
    for p in items:
        g = p["gridPos"]
        if x + g["w"] > 24:
            y += row_h
            x = row_h = 0
        g["x"], g["y"] = x, y
        x += g["w"]
        row_h = max(row_h, g["h"])
        out.append(p)
    return y + row_h


def assemble(sections):
    """sections = [(Row 제목 또는 None, 접힘 여부, [패널...]), ...] → 패널 목록(Row 포함). id 는 마지막에 번호를 매긴다."""
    out, y = [], 0
    for title, collapsed, items in sections:
        if title is None:
            y = _place(items, y, out)
            continue
        row = {"type": "row", "title": title, "collapsed": collapsed, "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}
        y += 1
        if collapsed:
            _place(items, y, row["panels"])
            out.append(row)
        else:
            out.append(row)
            y = _place(items, y, out)
    n = 0
    for p in out:
        n += 1
        p["id"] = n
        for c in p.get("panels", []):
            n += 1
            c["id"] = n
    return out


def dashboard(uid, title, description, sections, templating=None):
    return {
        "uid": uid, "title": title, "description": description, "tags": [TAG], "timezone": "Asia/Seoul", "editable": True,
        "graphTooltip": 1,  # 패널 사이 커서 공유: 같은 시각을 모든 패널에서 본다
        "refresh": "30s", "time": {"from": "now-1h", "to": "now"},
        "schemaVersion": 39, "version": 1, "panels": assemble(sections), "templating": {"list": templating or []},
        "annotations": {"list": []},
        # 같은 태그(parking-guardian)의 대시보드를 위쪽에 나열한다. 시간 범위를 유지한 채 이동한다
        "links": [{"type": "dashboards", "title": "Parking Guardian", "tags": [TAG], "asDropdown": False,
                   "includeVars": False, "keepTime": True, "icon": "external link"}],
    }


GOOD_BAD = [("green", None), ("red", 1)]            # 0 이면 정상, 1 이상이면 문제
STATE_MAP = [{"type": "value", "options": {
    "0": {"text": "이상", "color": "red", "index": 0},
    "1": {"text": "정상", "color": "green", "index": 1},
    "2": {"text": "유휴(정상)", "color": "blue", "index": 2},
    "3": {"text": "확장 대기", "color": "yellow", "index": 3}}}]


# ---------------------------------------------------------------------------
# 01 Overview
# ---------------------------------------------------------------------------
def deploy_ok(name):
    """Deployment 가 목표 개수만큼 available 이면 1, 아니면 0."""
    s = f'{NS},deployment="{name}"'
    return (f"kube_deployment_status_replicas_available{{{s}}} >= bool on(namespace,deployment) "
            f"kube_deployment_spec_replicas{{{s}}}")


def worker_state():
    """Worker: 목표 0 + 큐 비었음 = 2(유휴, 정상) / 목표 0 + 큐 대기 = 3(확장 대기) / 그 외 1(정상)·0(이상)."""
    s = f'{NS},deployment="inference-worker"'
    visible = 'max(pg_queue_messages{queue="main",state="visible"})'
    idle = f"((kube_deployment_spec_replicas{{{s}}} == 0) * 0 + 2) and on() ({visible} == 0)"
    wait = f"((kube_deployment_spec_replicas{{{s}}} == 0) * 0 + 3) and on() ({visible} > 0)"
    return f"{idle} or {wait} or ({deploy_ok('inference-worker')})"


def overview():
    five = f'{NS}, status=~"5..", {NOPROBE}'
    four = f'{NS}, status=~"4..", {NOPROBE}'
    allr = f"{NS}, {NOPROBE}"
    ratio5 = f"{OZ(cnt(five, '5m'), BACKEND_JOB)} / {cnt(allr, '5m')}"
    ratio4 = f"{OZ(cnt(four, '5m'), BACKEND_JOB)} / {cnt(allr, '5m')}"

    api = [
        stat("API 요청/s", [q(OZ(cnt(allr, "2m"), BACKEND_JOB), "요청/s")], unit="reqps", decimals=2, graph="area",
             desc="Backend 가 처리한 전체 HTTP 요청(헬스체크 제외). 값 0 은 요청이 없는 것, No data 는 Backend 지표를 못 읽는 것이다."),
        stat("사진 접수 응답 p95", [q(hq(0.95, "http_request_duration_seconds", f"{NS},{PHOTO}", "5m"), "p95")], unit="s", decimals=2, graph="area",
             desc="장비가 사진을 올리고 202 를 받기까지(S3 저장 + DB 기록 + SQS 발행 시도). AI 판정 시간은 포함하지 않는다. 요청이 없으면 No data."),
        stat("HTTP 성공률", [q(f"1 - ({ratio5})", "성공률")], unit="percentunit", decimals=2,
             steps=[("red", None), ("green", 0.99)], mode="background",
             desc="1 - 5xx 비율(5분, 헬스체크 제외). 4xx 는 클라이언트 요청 문제라 성공으로 센다. 99% 이상이 정상."),
        stat("5xx 오류율", [q(ratio5, "5xx")], unit="percentunit", decimals=2, steps=[("green", None), ("red", 0.01)], mode="background",
             desc="서버 오류 비율(5분). 0.01(1%) 이상이면 빨강."),
    ]
    flow = [
        stat("컴포넌트 상태", [q(deploy_ok("backend"), "Backend"), q(deploy_ok("frontend"), "Frontend"), q(deploy_ok("relay"), "Relay"),
                           q(worker_state(), "Inference Worker")],
             w=9, mappings=STATE_MAP, mode="background", text_mode="value_and_name",
             desc="Deployment 가 목표 개수만큼 Ready 면 정상. Inference Worker 는 평소 0개(KEDA scale-to-zero)라서 목표 0 + 큐 비었음은 '유휴(정상)', 목표 0 인데 큐에 작업이 있으면 '확장 대기'. 지표가 없으면 No data."),
        stat("SQS 메인 큐", [q('max(pg_queue_messages{queue="main",state="visible"})', "대기"),
                            q('max(pg_queue_messages{queue="main",state="not_visible"})', "처리 중"),
                            q('max(pg_queue_messages{queue="main",state="delayed"})', "지연")],
             w=7, text_mode="value_and_name", desc="Relay 가 SQS API 로 조회한 값. 값이 오래됐는지는 02 의 '큐 지표 갱신 상태'에서 본다."),
        stat("DLQ 메시지", [q('sum(max by (state)(pg_queue_messages{queue="dlq"}))', "DLQ")], w=4, steps=[("green", None), ("red", 1)], mode="background",
             desc="0 이어야 한다. 1 이상이면 처리에 영구 실패한 작업이 있다(02 에서 DB 의 dead_lettered 와 비교)."),
        stat("가장 오래된 미완료 작업", [q("max(pg_oldest_open_job_age_seconds)", "나이")], w=4, unit="s", decimals=0,
             steps=[("green", None), ("yellow", 30)], mode="background",
             desc="DB 기준 아직 판정이 끝나지 않은 작업 중 가장 오래된 것의 나이. 30초 이상이면 노랑(기존 알림 규칙 PGPipelineOldestJobAge 와 같은 기준)."),
    ]
    charts = [
        ts("API 요청량 (경로 그룹별)", [
            q(OZ(cnt(f"{NS},{PHOTO}", "2m"), BACKEND_JOB), "사진 접수", ORANGE),
            q(OZ(cnt(f"{NS},{HEARTBEAT}", "2m"), BACKEND_JOB), "Heartbeat", AQUA),
            q(OZ(cnt(f"{NS},{ADMIN}", "2m"), BACKEND_JOB), "관리자 API", BLUE),
        ], w=12, unit="reqps", decimals=2,
            desc="장비가 보내는 사진 접수·Heartbeat 와 관리자 화면이 부르는 API 를 나눠서 본다."),
        ts("API 응답 시간 p95 (경로 그룹별)", [
            q(hq(0.95, "http_request_duration_seconds", f"{NS},{PHOTO}", "2m"), "사진 접수 p95", ORANGE),
            q(hq(0.95, "http_request_duration_seconds", f"{NS},{HEARTBEAT}", "2m"), "Heartbeat p95", AQUA),
            q(hq(0.95, "http_request_duration_seconds", f"{NS},{ADMIN}", "2m"), "관리자 API p95", BLUE),
        ], w=12, unit="s", decimals=3,
            desc="p95 = 요청 100개 중 95개가 이 시간 안에 끝난다. 요청이 없는 구간은 값이 비는 것이 정상이다(0 이 아니다)."),
        ts("HTTP 오류율 (5xx / 4xx)", [q(ratio5, "5xx", CRITICAL), q(ratio4, "4xx", YELLOW)], w=12, unit="percentunit", decimals=2,
           desc="5xx 는 서버 문제, 4xx 는 요청 문제(인증 만료·잘못된 입력 등). 라우트별 내역은 아래 '오류 상세'."),
        ts("작업 상태 (DB)", [q("max by (status)(pg_jobs)", "{{status}}")], w=12, stack=True, color_by_name=True, legend_calcs=("max", "lastNotNull"),
           desc="pending_publish → queued → processing → done 으로 흐른다. pending_publish 가 쌓이면 SQS 발행이 막힌 것, dead_lettered 가 있으면 영구 실패."),
    ]
    detail = [
        ts("5xx / 4xx (경로별, req/s)", [
            q(f'sum by (route) (rate(http_request_duration_seconds_count{{{NS}, status=~"5..", {NOPROBE}}}[2m]))', "5xx {{route}}", CRITICAL),
            q(f'sum by (route) (rate(http_request_duration_seconds_count{{{NS}, status=~"4..", {NOPROBE}}}[2m]))', "4xx {{route}}", YELLOW),
        ], w=12, unit="reqps", decimals=3, legend_calcs=("max", "lastNotNull"),
            desc="오류가 어느 경로에서 나는지. 시리즈가 없으면 그 코드가 한 번도 나오지 않은 것이다."),
        ts("처리 중인 요청 수 (Backend 전체)", [q(f"sum(http_requests_in_flight{{{NS}}})", "in flight")], w=12, decimals=0,
           desc="동시에 처리 중인 요청. 계속 높으면 Backend 가 포화 상태다."),
    ]
    return dashboard("pg-overview", "01 Overview",
                     "서비스가 정상인지 한눈에 본다. 원인 분석은 02 Inference & Autoscaling, 03 Infrastructure, 04 Logs.",
                     [(None, False, api), (None, False, flow), (None, False, charts), ("오류 상세", True, detail)])


# ---------------------------------------------------------------------------
# 02 Inference & Autoscaling
# ---------------------------------------------------------------------------
WORKER = f'{NS},deployment="inference-worker"'
HPA = f'{NS},horizontalpodautoscaler="keda-hpa-inference-worker"'
INF_JOB = 'job="parking-guardian/inference-worker"'


def inference():
    queue = [
        ts("SQS 메인 큐: 대기 / 처리 중 / 지연", [
            q('max(pg_queue_messages{queue="main",state="visible"})', "대기", BLUE),
            q('max(pg_queue_messages{queue="main",state="not_visible"})', "처리 중", ORANGE),
            q('max(pg_queue_messages{queue="main",state="delayed"})', "지연", GREY),
        ], decimals=0, stack=True, legend_calcs=("max", "lastNotNull"),
            desc="Relay 가 SQS API 로 조회한 값. 대기 = 아직 받아가지 않은 메시지(KEDA 가 보는 값), 처리 중 = Worker 가 받아 가시성 제한 안에 있는 메시지, 지연 = 지연 발행분."),
        ts("DLQ: SQS 메시지 vs DB dead_lettered", [
            q('sum(max by (state)(pg_queue_messages{queue="dlq"}))', "SQS DLQ 메시지 (대기+처리 중+지연)", CRITICAL),
            q('max(pg_jobs{status="dead_lettered"})', "DB dead_lettered 작업 (지속)", VIOLET),
        ], decimals=0, legend_calcs=("max", "lastNotNull"),
            desc="두 값이 다르면 DLQ 메시지를 지웠거나 DB 와 큐가 어긋난 것이다. DB 값은 메시지를 지워도 남는 '지속 신호'."),
        ts("작업 처리량 (결과별, 건/s)", [q("sum by (outcome)(rate(pg_worker_messages_total[2m]))", "{{outcome}}")], color_by_name=True, unit="reqps",
           decimals=3, legend_calcs=("mean", "max"),
           desc="done·stale = 판정이 저장된 정상 처리(stale 은 오래된 이벤트라 상태는 안 바꾼 정상 처리). retry·effects_retry·rejected·lost_claim 이 늘면 처리 문제."),
        ts("작업 대기 시간", [
            q(hq(0.5, "pg_queue_wait_seconds"), "큐 대기 p50", BLUE_LIGHT),
            q(hq(0.95, "pg_queue_wait_seconds"), "큐 대기 p95", BLUE),
            q("max(pg_oldest_open_job_age_seconds)", "가장 오래된 미완료 작업", CRITICAL),
        ], w=12, unit="s", decimals=2,
            desc="큐 대기 = SQS 발행 → Worker 수신(첫 전달만). 가장 오래된 미완료 작업은 DB 기준 현재 나이라 Worker 가 0개일 때 Cold Start 동안 오른다."),
        ts("큐 지표 갱신 상태 (마지막 갱신 이후 경과 초)", [
            q("time() - max(pg_relay_last_pass_timestamp_seconds)", "Relay 마지막 회차 이후", AQUA),
            q("time() - max(pg_queue_depth_last_success_timestamp_seconds)", "큐 깊이 조회 마지막 성공 이후", BLUE),
        ], w=12, unit="s", decimals=0, legend_calcs=("max", "lastNotNull"),
            desc="큐 값(위 그래프)이 얼마나 오래된 값인지. 값이 커지면(수십 초 이상) Relay 나 SQS 조회가 멈춘 것이라 큐 그래프를 믿으면 안 된다."),
    ]
    perf = [
        ts("추론 시간 (Worker 처리: claim → 완료) p50/p95/p99", [
            q(hq(0.5, "pg_worker_process_seconds", 'outcome="done"'), "p50", ORANGE_LIGHT),
            q(hq(0.95, "pg_worker_process_seconds", 'outcome="done"'), "p95", ORANGE),
            q(hq(0.99, "pg_worker_process_seconds", 'outcome="done"'), "p99", ORANGE_DARK),
        ], unit="s", decimals=2,
            desc="Worker 가 작업을 받아 판정 저장까지 걸린 시간. 히스토그램 추정값이라 버킷 경계 사이는 보간된다. Worker 가 0개인 구간은 No data."),
        ts("작업 완료 시간 (접수 → 판정 저장) p50/p95/p99", [
            q(hq(0.5, "pg_job_e2e_seconds"), "p50", ORANGE_LIGHT),
            q(hq(0.95, "pg_job_e2e_seconds"), "p95", ORANGE),
            q(hq(0.99, "pg_job_e2e_seconds"), "p99", ORANGE_DARK),
        ], unit="s", decimals=2,
            desc="서버 기준 접수부터 판정 저장까지(큐 대기 + Cold Start + 추론). 장비 응답 시간과 다르다. 추정값."),
        stat("10초 이내 완료 비율", [q('sum(rate(pg_job_e2e_seconds_bucket{le="10.0"}[5m])) / sum(rate(pg_job_e2e_seconds_count[5m]))', "10초 이내")],
             unit="percentunit", decimals=1, graph="area", w=8, h=8,
             desc="완료된 작업 중 10초 안에 끝난 비율(5분, 실측 버킷). Cold Start 가 있으면 낮아진다. 완료 작업이 없으면 No data."),
        ts("추론 단계별 시간 p50/p95", [
            q(hq(0.5, "pg_inference_stage_seconds", f'{INF_JOB},stage="decode"'), "디코드 p50", AQUA),
            q(hq(0.95, "pg_inference_stage_seconds", f'{INF_JOB},stage="decode"'), "디코드 p95", AQUA),
            q(hq(0.5, "pg_inference_stage_seconds", f'{INF_JOB},stage="window"'), "앞유리 탐지 p50", ORANGE_LIGHT),
            q(hq(0.95, "pg_inference_stage_seconds", f'{INF_JOB},stage="window"'), "앞유리 탐지 p95", ORANGE),
            q(hq(0.5, "pg_inference_stage_seconds", f'{INF_JOB},stage="sticker"'), "스티커 탐지 p50", VIOLET),
            q(hq(0.95, "pg_inference_stage_seconds", f'{INF_JOB},stage="sticker"'), "스티커 탐지 p95", VIOLET),
        ], w=12, unit="s", decimals=3, legend_calcs=("mean", "max"),
            desc="R6 에서 PyTorch 와 ONNX 를 비교할 때 가장 먼저 보는 그래프. 같은 단계끼리 p50(중앙값)과 p95 를 같은 색으로 묶었다."),
        ts("추론 결과 (verdict / outcome, 건/s)", [q(f"sum by (verdict, outcome) (rate(pg_inference_requests_total{{{INF_JOB}}}[5m]))", "{{verdict}} / {{outcome}}")],
           w=12, unit="reqps", decimals=3, color_by_name=True, legend_calcs=("mean", "max"),
           desc="판정 분포와 추론 성공·실패(outcome)."),
    ]
    scale = [
        ts("KEDA 가 읽은 큐 값", [q("max by (scaledObject)(keda_scaler_metrics_value)", "{{scaledObject}}", BLUE)], decimals=0, thresholds=[5],
           legend_calcs=("max", "lastNotNull"),
           desc="KEDA 가 SQS 에서 읽은 대기 메시지 수. 점선 5 = ScaledObject queueLength(Worker 1개당 목표 대기 수). 이 값 / 5 올림이 목표 Worker 수."),
        ts("Worker 수: 목표 / HPA 요구 / Ready / Pending", [
            q(f"max(kube_deployment_spec_replicas{{{WORKER}}})", "Deployment 목표", BLUE),
            q(f"max(kube_horizontalpodautoscaler_status_desired_replicas{{{HPA}}})", "HPA 요구", AQUA),
            q(f"max(kube_deployment_status_replicas_ready{{{WORKER}}})", "Ready", GREEN),
            q(OZ(f'sum(kube_pod_status_phase{{{NS},phase="Pending",pod=~"inference-worker-.*"}})', KSM_JOB), "Pending", YELLOW),
            q(f"max(kube_horizontalpodautoscaler_spec_max_replicas{{{HPA}}})", "최대(maxReplicaCount)", GREY),
        ], decimals=0, legend_calcs=("max", "lastNotNull"),
            desc="0 → 1 → 3 확장과 3 → 0 축소를 한 그래프로. 목표 0 + Ready 0 은 정상 유휴(scale-to-zero)다. 목표 > Ready 가 길게 이어지면 Pod 가 못 뜨는 것(Pending/Cold Start 확인)."),
        ts("Inference 노드 수", [q(OZ('sum(pg:node_count:count_by_pool_zone{pool="inference"})', KSM_JOB), "Inference 노드", ORANGE)], decimals=0,
           legend_calcs=("max", "lastNotNull"), desc="Karpenter 가 만든 Inference NodePool 노드 수. Worker 가 0개로 줄면 몇 분 뒤 0 으로 돌아간다(통합 지연)."),
        ts("NodeClaim 생성·종료 (5분 증가분)", [
            q("sum by (nodepool) (increase(karpenter_nodeclaims_created_total[5m]))", "생성 {{nodepool}}", AQUA),
            q("sum by (nodepool) (increase(karpenter_nodeclaims_terminated_total[5m]))", "종료 {{nodepool}}", GREY),
        ], decimals=0, legend_calcs=("max", "lastNotNull"), desc="Karpenter 가 노드를 만들고 지운 횟수. 확장·축소 과정의 타이밍을 위 그래프와 맞춰 본다."),
        ts("NodePool 한도 사용률 (vCPU)", [q('karpenter_nodepools_usage{resource_type="cpu"} / karpenter_nodepools_limit{resource_type="cpu"}', "{{nodepool}}")],
           unit="percentunit", decimals=0, color_by_name=True, thresholds=[1], legend_calcs=("max", "lastNotNull"),
           desc="NodePool 에 둔 vCPU 한도 대비 사용. 100% 면 더는 노드를 못 만든다. 계정 vCPU 쿼터(16)는 03 의 'vCPU 클러스터 추정'과 함께 본다."),
    ]
    cold = [
        ts("Worker Pod 시작 구간 (최근 Pod 기준 초)", [
            q("max(pg:worker_pod_pending_seconds)", "Pod 생성 → 노드 배치 (노드 대기 포함)", YELLOW),
            q("max(pg:worker_pod_init_seconds)", "배치 → init 완료 (이미지 pull + 모델 받기)", ORANGE_LIGHT),
            q("max(pg:worker_pod_ready_seconds)", "init → Ready (모델 로딩·워밍업)", ORANGE),
            q("max(pg:worker_pod_total_seconds)", "합계", ORANGE_DARK),
        ], w=12, unit="s", decimals=1, legend_calcs=("max", "lastNotNull"),
            desc="Cold Start 를 구간별로 쪼갠 것(Recording Rule worker_pod_* 계열). 값은 가장 최근 시작한 Pod 의 것이고 Worker 가 없으면 비어 있다."),
        ts("모델 로딩 / 첫 추론 시간", [
            q('max by (pod) (pg_model_load_seconds{' + INF_JOB + '})', "로딩 {{pod}}", ORANGE),
            q('max by (pod) (pg_model_first_inference_seconds{' + INF_JOB + '})', "첫 추론 {{pod}}", ORANGE_LIGHT),
        ], w=12, unit="s", decimals=2, legend_calcs=("lastNotNull",),
            desc="Worker 안에서 모델을 메모리에 올리는 시간과 첫 추론(워밍업) 시간. PyTorch 와 ONNX 비교의 기동 비용 항목."),
        ts("Karpenter Pod 시작 시간 (생성 → Ready)", [
            q('max(karpenter_pods_startup_duration_seconds{quantile="0.5"})', "p50", BLUE_LIGHT),
            q('max(karpenter_pods_startup_duration_seconds{quantile="0.99"})', "p99", BLUE_DARK),
        ], unit="s", decimals=1, legend_calcs=("max", "lastNotNull"),
            desc="Karpenter 가 센 모든 Pod 의 시작 시간(요약값 summary). Worker 만의 값은 위의 'Worker Pod 시작 구간'을 본다."),
        ts("이미지 Pull 시간 p95 (노드 단위)", [q(hq(0.95, "kubelet_image_pull_duration_seconds", "", "10m"), "p95", AQUA)],
           unit="s", decimals=1, legend_calcs=("max", "lastNotNull"),
           desc="kubelet 이 이미지를 받은 시간(모든 노드·모든 이미지). Pod 단위가 아니라서 Worker 이미지만의 값은 아니다. 받은 적이 없으면 비어 있다."),
        text("**미수집(의도적으로 패널 없음)**: 노드 생성 시간(EC2 요청→등록) 단독, 모델 다운로드 시간 단독(init 구간에 합산), CPU 스로틀링(Worker 는 CPU limit 없음).",
             w=8, h=8),
    ]
    res = [
        ts("Worker CPU: 사용 vs Request (코어)", [
            q(f'sum by (pod)(rate(container_cpu_usage_seconds_total{{{NS},container="inference-worker"}}[2m]))', "사용 {{pod}}", ORANGE),
            q(f'sum by (pod)(kube_pod_container_resource_requests{{{NS},container="inference-worker",resource="cpu"}})', "Request {{pod}}", GREY),
        ], decimals=2,
            desc="Request 는 스케줄러가 노드에 자리를 잡는 기준이고 Limit 이 아니다. CPU limit 이 없어 Request 를 넘겨 써도 스로틀링되지 않는다(노드에 여유가 있을 때)."),
        ts("Worker 메모리: working set vs Request / Limit", [
            q(f'sum by (pod)(container_memory_working_set_bytes{{{NS},container="inference-worker"}})', "사용 {{pod}}", ORANGE),
            q(f'sum by (pod)(kube_pod_container_resource_requests{{{NS},container="inference-worker",resource="memory"}})', "Request {{pod}}", GREY),
            q(f'sum by (pod)(kube_pod_container_resource_limits{{{NS},container="inference-worker",resource="memory"}})', "Limit {{pod}}", CRITICAL),
        ], unit="bytes", decimals=1, legend_calcs=("max", "lastNotNull"),
            desc="working set 이 Limit 에 닿으면 OOMKilled. Request 아래면 노드 자원이 남는 것."),
        ts("Worker 사용률: CPU / Request, 메모리 / Limit", [
            q('pg:container_cpu_request_utilization:rate5m{container="inference-worker"}', "CPU/Request {{pod}}", ORANGE),
            q('pg:container_memory_working_set_over_limit:ratio{container="inference-worker"}', "메모리/Limit {{pod}}", CRITICAL),
        ], unit="percentunit", decimals=0,
            desc="CPU 는 Request 대비(100% 넘을 수 있음, 스로틀링 아님), 메모리는 Limit 대비(100% 가 OOM 경계). Recording Rule 값."),
    ]
    diag = [
        ts("KEDA 스케일러 오류 (5분 증가분)", [q("sum by (scaledObject) (increase(keda_scaler_detail_errors_total[5m]))", "{{scaledObject}}", CRITICAL)],
           decimals=0, legend_calcs=("max", "lastNotNull"), desc="KEDA 가 SQS 를 읽지 못한 횟수. 시리즈가 없으면 오류가 없었던 것(오류가 처음 나기 전에는 카운터가 만들어지지 않는다)."),
        ts("KEDA 읽기 지연", [q("max by (scaledObject)(keda_scaler_metrics_latency_seconds)", "{{scaledObject}}", BLUE)], unit="s", decimals=3,
           legend_calcs=("max", "lastNotNull"), desc="KEDA 가 큐 값을 읽는 데 걸린 시간."),
        ts("Karpenter 노드 중단·AWS 오류 (15분 증가분)", [
            q("sum by (reason) (increase(karpenter_nodeclaims_disrupted_total[15m]))", "중단 {{reason}}", YELLOW),
            q("sum by (error, method) (increase(karpenter_cloudprovider_errors_total[15m]))", "AWS 오류 {{method}}/{{error}}", CRITICAL),
        ], decimals=0, legend_calcs=("max", "lastNotNull"), desc="노드 생성 실패(AWS 오류: 쿼터·용량 부족 등)와 통합·만료로 인한 노드 중단."),
        ts("배치되지 못한 Pod / 스케줄러 큐", [
            q("max(karpenter_scheduler_unschedulable_pods_count)", "Karpenter 가 보는 unschedulable Pod", CRITICAL),
            q("max(karpenter_scheduler_queue_depth)", "스케줄링 큐 깊이", YELLOW),
            q(OZ(f'sum(kube_pod_status_phase{{{NS},phase="Pending"}})', KSM_JOB), "앱 Pending Pod", ORANGE),
        ], decimals=0, legend_calcs=("max", "lastNotNull"), desc="확장이 필요한데 노드가 안 생기면 여기가 먼저 오른다. 스케줄링 실패 사유는 04 Logs 의 쿠버네티스 이벤트에서 본다."),
        ts("Relay 발행·SQS API 오류 (건/s)", [
            q("sum by (outcome) (rate(pg_relay_publish_total[2m]))", "발행 {{outcome}}", AQUA),
            q("sum by (operation) (rate(pg_sqs_api_errors_total[5m]))", "SQS API 오류 {{operation}}", CRITICAL),
        ], unit="reqps", decimals=3, legend_calcs=("mean", "max"), desc="Relay 가 SQS 로 보낸 결과와 SQS API 오류. 접수 직후 발행이 실패한 작업을 Relay 가 대신 보낸다."),
        ts("Relay 발행 지연 p95/p99 (접수 → 발행)", [
            q(hq(0.95, "pg_relay_publish_delay_seconds", "", "2m"), "p95", BLUE),
            q(hq(0.99, "pg_relay_publish_delay_seconds", "", "2m"), "p99", BLUE_DARK),
        ], unit="s", decimals=2, legend_calcs=("max", "lastNotNull"), desc="접수된 작업이 SQS 에 올라가기까지. 직접 발행이 성공하면 거의 0, 실패 후 Relay 가 보낼 때만 커진다."),
        ts("시간 측정 건너뜀 (최근 1시간)", [q("sum by (metric, reason) (increase(pg_worker_timing_skipped_total[1h]))", "{{metric}} / {{reason}}")],
           decimals=0, color_by_name=True, legend_calcs=("max", "lastNotNull"), desc="Worker 가 시간 계산에 필요한 값이 없어 히스토그램에 기록하지 않은 횟수(데이터 품질 확인용)."),
    ]
    return dashboard("pg-inference-autoscaling", "02 Inference & Autoscaling",
                     "AI 추론 성능, 비동기 큐, KEDA·Karpenter 자동 확장, Cold Start, Worker 자원. R6 성능 비교와 R7 부하·장애 분석에 쓴다.",
                     [("Queue & Jobs", False, queue), ("Inference Performance", False, perf), ("Autoscaling", False, scale),
                      ("Cold Start", False, cold), ("Worker Resources", False, res), ("Scaling Diagnostics", True, diag)])


# ---------------------------------------------------------------------------
# 03 Infrastructure
# ---------------------------------------------------------------------------
def infrastructure():
    work = [
        ts("Deployment 부족 Pod (목표 - Available)", [q(f"sum by (deployment) (kube_deployment_spec_replicas{{{NS}}} - on(namespace,deployment) kube_deployment_status_replicas_available{{{NS}}})", "{{deployment}}")],
           color_by_name=True, decimals=0, legend_calcs=("max", "lastNotNull"),
           desc="0 이면 목표만큼 떠 있다. Worker 는 확장 중에만 일시적으로 양수가 된다. 길게 양수면 Pod 가 못 뜨는 것."),
        ts("Pod 이상 상태 (클러스터 전체)", [
            q(OZ('sum(kube_pod_status_phase{phase="Pending"})', KSM_JOB), "Pending", YELLOW),
            q(OZ('count((kube_pod_status_ready{condition="false"} == 1) and on(namespace,pod) (kube_pod_status_phase{phase="Running"} == 1))', KSM_JOB), "Running 인데 NotReady", ORANGE),
            q(OZ('sum(kube_pod_container_status_waiting_reason{reason="CrashLoopBackOff"})', KSM_JOB), "CrashLoopBackOff", CRITICAL),
            q(OZ('count((kube_pod_container_status_last_terminated_reason{reason="OOMKilled"} == 1) and on(namespace,pod,container) (increase(kube_pod_container_status_restarts_total[1h]) > 0))', KSM_JOB), "OOMKilled (최근 1시간 재시작)", VIOLET),
        ], decimals=0, legend_calcs=("max", "lastNotNull"), desc="모두 0 이 정상. 완료된 Job Pod(Completed)는 NotReady 로 세지 않는다."),
        ts("컨테이너 재시작 (최근 1시간 증가분)", [q("sum by (namespace, pod, container) (increase(kube_pod_container_status_restarts_total[1h])) > 0", "{{namespace}}/{{pod}}/{{container}}")],
           decimals=0, color_by_name=True, legend_calcs=("max", "lastNotNull"), desc="최근 1시간에 재시작한 컨테이너만 보인다. 시리즈가 없으면 재시작이 없는 것이다."),
        ts("backend HPA 복제 수", [
            q('kube_horizontalpodautoscaler_status_current_replicas{horizontalpodautoscaler="backend"}', "현재", BLUE),
            q('kube_horizontalpodautoscaler_status_desired_replicas{horizontalpodautoscaler="backend"}', "목표", AQUA),
            q('kube_horizontalpodautoscaler_spec_max_replicas{horizontalpodautoscaler="backend"}', "최대", GREY),
        ], decimals=0, legend_calcs=("max", "lastNotNull"), desc="Backend 는 CPU 기준 HPA 로 확장한다(Worker 는 KEDA 라 02 에서 본다)."),
        ts("앱 사용률: CPU / Request, 메모리 / Limit (Worker 제외)", [
            q('pg:container_cpu_request_utilization:rate5m{container=~"backend|relay|frontend"}', "CPU/Request {{pod}}/{{container}}", BLUE),
            q('pg:container_memory_working_set_over_limit:ratio{container=~"backend|relay|frontend"}', "메모리/Limit {{pod}}/{{container}}", CRITICAL),
        ], w=16, unit="percentunit", decimals=0,
            desc="CPU 는 Request 대비(스로틀링 아님), 메모리는 Limit 대비(100% 가 OOM 경계). Worker 는 02 Worker Resources. 파드별 상세 CPU·메모리는 기본 대시보드 'Kubernetes / Compute Resources / Pod'."),
    ]
    node = [
        ts("노드 수 (풀 / AZ)", [q("pg:node_count:count_by_pool_zone", "{{pool}} / {{zone}}")], decimals=0, stack=True, color_by_name=True, legend_calcs=("max", "lastNotNull"),
           desc="system(관리형 노드), general, inference(Karpenter) 풀의 노드 수와 AZ 분포."),
        ts("풀별 요청 대비 용량 (Pod Request / allocatable)", [
            q("pg:pod_cpu_requests_cores:sum_by_pool / pg:node_cpu_allocatable_cores:sum_by_pool", "CPU {{pool}}", BLUE),
            q("pg:pod_memory_requests_bytes:sum_by_pool / pg:node_memory_allocatable_bytes:sum_by_pool", "메모리 {{pool}}", VIOLET),
        ], unit="percentunit", decimals=0, thresholds=[0.9], legend_calcs=("max", "lastNotNull"),
            desc="Pod Request 합 / 노드 allocatable. 높으면 더 이상 Pod 를 못 놓는다(스케줄링 여유). 실제 사용률이 아니다."),
        ts("노드 CPU·메모리 실사용률", [
            q('1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[2m]))', "CPU {{instance}}", BLUE),
            q("1 - (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)", "메모리 {{instance}}", VIOLET),
        ], unit="percentunit", decimals=0, desc="node-exporter 기준 실제 사용률(Request 와 다름)."),
        ts("노드 CPU steal (버스트 제한 신호)", [q('avg by (instance) (rate(node_cpu_seconds_total{mode="steal"}[2m]))', "{{instance}}", YELLOW)],
           unit="percentunit", decimals=2, legend_calcs=("mean", "max"), desc="m7i-flex 같은 버스트형 인스턴스에서 CPU 가 제한되면 오른다. 성능 측정(R6)에서 결과가 흔들리는 원인 확인용."),
        ts("노드 루트 디스크 사용률", [q('1 - (node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay"} / node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay"})', "{{instance}}")],
           unit="percentunit", decimals=0, thresholds=[0.8], legend_calcs=("max", "lastNotNull"), desc="이미지·로그가 쌓이는 루트 볼륨. 80% 를 넘으면 kubelet 이 이미지를 지우기 시작한다."),
        ts("vCPU 클러스터 추정 (점선 = 계정 쿼터 16)", [q("pg:cluster_vcpu_estimate:sum", "클러스터 추정 vCPU", BLUE)], decimals=0, thresholds=[16],
           legend_calcs=("max", "lastNotNull"),
           desc="등록된 노드의 vCPU 합(추정). AWS 가 센 실제 리전 쿼터 사용량(AWS/Usage)은 수집하지 않는다: 기동·종료 중 인스턴스와 EKS 밖 인스턴스를 모른다."),
        ts("AZ별 Pod 분포 (앱별)", [q("pg:pods_running:count_by_app_zone", "{{app}} / {{zone}}")], w=24, h=7, decimals=0, stack=True, color_by_name=True,
           legend_calcs=("max", "lastNotNull"), desc="앱별 Pod 가 AZ 에 어떻게 퍼져 있는지. 여러 AZ 에 퍼져도 전체 시스템의 고가용성을 보장하지는 않는다(DB·NAT 등은 별도)."),
    ]
    api = [
        ts("API Server 요청률 (코드별)", [q("sum by (code) (rate(apiserver_request_total[5m]))", "{{code}}")], w=6, unit="reqps", decimals=2, color_by_name=True, legend_calcs=("mean", "max")),
        ts("API Server 실패율 (5xx)", [q('sum(rate(apiserver_request_total{code=~"5.."}[5m])) / sum(rate(apiserver_request_total[5m]))', "5xx 비율", CRITICAL)],
           w=6, unit="percentunit", decimals=3, legend_calcs=("max", "lastNotNull")),
        ts("API Server 처리 시간 p99 (SLI vs 전체)", [
            q('histogram_quantile(0.99, sum by (le) (rate(apiserver_request_sli_duration_seconds_bucket{verb!~"WATCH|CONNECT"}[5m])))', "SLI p99 (웹훅·대기 제외)", BLUE),
            q('histogram_quantile(0.99, sum by (le) (rate(apiserver_request_duration_seconds_bucket{verb!~"WATCH|CONNECT"}[5m])))', "전체 p99 (웹훅·대기 포함)", ORANGE),
        ], w=6, unit="s", decimals=3, legend_calcs=("mean", "max"), desc="SLI 는 요청 자체의 처리 시간, 전체는 어드미션 웹훅 등 대기까지 포함. 둘의 차이가 크면 웹훅이 느린 것."),
        ts("etcd 요청 지연 p99", [q("histogram_quantile(0.99, sum by (le, operation) (rate(etcd_request_duration_seconds_bucket[5m])))", "{{operation}}")],
           w=6, unit="s", decimals=3, color_by_name=True, legend_calcs=("mean", "max"), desc="API Server 지연의 원인이 저장소(etcd)인지 구분한다."),
    ]
    argo_job = "argocd-application-controller"
    argo = [
        stat("배포·Secret 상태 (0 = 정상)", [
            q(OZ('count(argocd_app_info{job=~"argocd-.*",sync_status!="Synced"})', argo_job), "OutOfSync 앱"),
            q(OZ('count(argocd_app_info{job=~"argocd-.*",health_status!="Healthy"})', argo_job), "Healthy 아닌 앱"),
            q('1 - min(argocd_cluster_connection_status{job=~"argocd-.*"})', "Argo→클러스터 끊김"),
            q(OZ('sum(externalsecret_status_condition{condition="Ready",status="False"})', "external-secrets"), "Ready 아닌 ExternalSecret"),
            q('1 - min(clustersecretstore_status_condition{condition="Ready",status="True"})', "SecretStore Not Ready"),
        ], w=12, h=5, steps=GOOD_BAD, mode="background", text_mode="value_and_name",
            desc="모두 0 이어야 한다. OutOfSync/Healthy 아님 = Git 과 클러스터가 다르거나 앱이 비정상, 끊김 = Argo 가 클러스터에 못 붙음, ExternalSecret/SecretStore = AWS Secrets Manager 동기화 문제."),
        ts("Argo CD 동기화 결과 (10분 증가분)", [q('sum by (phase)(increase(argocd_app_sync_total{job=~"argocd-.*"}[10m]))', "{{phase}}")],
           w=12, h=5, decimals=0, color_by_name=True, legend_calcs=("max", "lastNotNull"), desc="Succeeded 외 Failed·Error 가 보이면 배포 실패."),
        ts("External Secrets 오류 (10분 증가분)", [
            q(OZ('sum(increase(controller_runtime_reconcile_errors_total{job="external-secrets"}[10m]))', "external-secrets"), "조정 오류", CRITICAL),
            q(OZ('sum(increase(externalsecret_provider_api_calls_count{status!="success"}[10m]))', "external-secrets"), "Secrets Manager 호출 실패", YELLOW),
        ], w=12, h=5, decimals=0, legend_calcs=("max", "lastNotNull"), desc="0 이 정상. 수집 대상(external-secrets)이 내려가 있으면 0 이 아니라 No data."),
        ts("Argo CD 앱 조정 시간 p95 / p99", [
            q('histogram_quantile(0.95, sum by (le)(rate(argocd_app_reconcile_bucket{job=~"argocd-.*"}[5m])))', "p95", BLUE),
            q('histogram_quantile(0.99, sum by (le)(rate(argocd_app_reconcile_bucket{job=~"argocd-.*"}[5m])))', "p99", BLUE_DARK),
        ], w=12, h=5, unit="s", decimals=2, legend_calcs=("mean", "max"), desc="Git 과 클러스터를 맞추는 한 번의 조정 시간. 길어지면 배포 반영이 늦어진다."),
    ]
    mon = [
        ts("수집 대상 상태 (DOWN / UP)", [
            q("count(up == 0) or on() (0 * max(up))", "DOWN 대상", CRITICAL),
            q("count(up == 1)", "UP 대상", GOOD),
            q("count by (job) (up == 0)", "DOWN {{job}}", YELLOW),
        ], decimals=0, legend_calcs=("max", "lastNotNull"), desc="Prometheus 가 지표를 못 읽는 대상. Worker 는 0개일 때 대상이 없는 것이라 DOWN 이 아니다."),
        ts("Prometheus 활성 시계열 / 수집 샘플", [q("max(prometheus_tsdb_head_series)", "활성 시계열", BLUE),
                                              q("rate(prometheus_tsdb_head_samples_appended_total[5m])", "샘플/초", AQUA)],
           decimals=0, legend_calcs=("max", "lastNotNull"),
           desc="활성 시계열은 메모리 사용과 비례. 갑자기 늘면 새 지표나 라벨 폭발을 의심."),
        ts("저장 볼륨 사용률 (PVC)", [q('kubelet_volume_stats_used_bytes{namespace="monitoring"} / kubelet_volume_stats_capacity_bytes{namespace="monitoring"}', "{{persistentvolumeclaim}}")],
           unit="percentunit", decimals=1, thresholds=[0.8], color_by_name=True, legend_calcs=("max", "lastNotNull"), desc="Prometheus·Loki 볼륨. Loki WAL 이 90% 를 넘으면 새 쓰기를 거부한다."),
        ts("모니터링 컴포넌트 메모리 / Limit", [q('container_memory_working_set_bytes{namespace="monitoring",container=~"prometheus|grafana|loki|alloy"} / on(namespace,pod,container) kube_pod_container_resource_limits{resource="memory",namespace="monitoring"}', "{{container}} {{pod}}")],
           unit="percentunit", decimals=0, thresholds=[0.8], color_by_name=True, legend_calcs=("max", "lastNotNull"), desc="Prometheus·Grafana·Loki·Alloy 의 메모리 working set / Limit. 100% 에 가까우면 OOMKilled 위험."),
        ts("Prometheus 규칙·저장소 오류 (1시간 증가분)", [
            q("sum(increase(prometheus_rule_evaluation_failures_total[1h]))", "규칙 평가 실패", CRITICAL),
            q("sum(increase(prometheus_tsdb_compactions_failed_total[1h]))", "압축 실패", ORANGE),
            q("sum(increase(prometheus_tsdb_wal_corruptions_total[1h]))", "WAL 손상", VIOLET),
            q("sum(increase(prometheus_target_scrapes_exceeded_sample_limit_total[1h]))", "샘플 한도 초과", YELLOW),
            q("1 - prometheus_config_last_reload_successful", "설정 재적재 실패(1)", GREY),
        ], decimals=0, legend_calcs=("max", "lastNotNull"), desc="모두 0 이어야 한다. Recording Rule 평가 실패는 대시보드의 pg:* 패널이 비는 원인."),
        ts("로그 수집 (Alloy, 줄/s)", [
            q("sum(rate(loki_write_sent_entries_total[5m]))", "전송", GOOD),
            q("sum(rate(loki_write_dropped_entries_total[5m]))", "버려짐", CRITICAL),
            q("sum(rate(loki_write_batch_retries_total[5m]))", "재시도 배치", YELLOW),
        ], decimals=2, legend_calcs=("mean", "max"), desc="버려짐이 0 보다 크면 로그가 유실되고 있다(재시도는 무제한이라 평소 0). Loki 장애 중에는 재시도가 오른다."),
        ts("Loki 오류 (10분 증가분)", [
            q(OZ('sum(increase(loki_ingester_chunks_flush_failures_total[10m]))', "monitoring/loki"), "청크 flush 실패", CRITICAL),
            q(OZ('sum(increase(loki_request_duration_seconds_count{status_code=~"5.."}[10m]))', "monitoring/loki"), "5xx 응답", YELLOW),
        ], decimals=0, legend_calcs=("max", "lastNotNull"), desc="S3 쓰기 실패(flush)나 서버 오류. 0 이 정상, Loki 가 내려가 있으면 No data. 로그량·보존은 04 Logs 에서."),
    ]
    return dashboard("pg-infrastructure", "03 Infrastructure",
                     "Kubernetes 워크로드, 노드 용량, API Server, 배포(Argo CD)·Secret(ESO), 관측 시스템(Prometheus·Grafana·Loki·Alloy) 자체의 상태. kube-prometheus-stack 기본 대시보드(Compute Resources 등)와 겹치는 상세는 뺐다.",
                     [("Kubernetes Workloads", False, work), ("Node & Capacity", False, node), ("API Server", True, api),
                      ("Argo CD & External Secrets", True, argo), ("Monitoring Health", False, mon)])


# ---------------------------------------------------------------------------
# 04 Logs
# ---------------------------------------------------------------------------
def logs_dashboard():
    sel = '{namespace=~"$namespace", app=~"$app", container=~"$container", level=~"$level"}'
    overview_p = [
        loki_ts("로그 발생량 (level별, 줄/s)", [
            q('sum(rate({namespace=~".+", level="error"}[$__interval]))', "error", RED_SERIES),
            q('sum(rate({namespace=~".+", level="warn"}[$__interval]))', "warn", YELLOW),
            q('sum(rate({namespace=~".+", level="info"}[$__interval]))', "info", AQUA),
            q('sum(rate({namespace=~".+", level=~"debug|unknown"}[$__interval]))', "debug·unknown", GREY),
        ], w=12, decimals=2, legend_calcs=("mean", "max"),
            desc="level 은 debug|info|warn|error|unknown 5종(인덱스 라벨). 급증하는 level 이 있으면 아래 로그에서 level 로 걸러 원인을 본다."),
        loki_ts("warn·error 로그 (앱·플랫폼별, 5분 증가)", [q('sum by (namespace, app)(count_over_time({level=~"warn|error"}[5m]))', "{{namespace}}/{{app}}")],
                w=12, decimals=0, stack=True, color_by_name=True, legend_calcs=("max", "lastNotNull"),
                desc="어느 컴포넌트가 경고·오류를 내는지(앱뿐 아니라 Argo·ESO·Karpenter 등 플랫폼도 포함). 로그 보존은 Dev 일반 7일·warn/error 14일."),
    ]
    app = [
        logs("로그 (위 변수로 필터, 최신순)", sel + ' |~ "(?i)$search"', h=14,
             desc="namespace·app·container·level 변수와 검색어(대소문자 무시)로 거른다. 검색어는 줄 전체에서 찾는다. 줄을 펼치면 job_id 등 structured metadata 가 보인다."),
    ]
    track = [
        logs("job_id 로 추적 (시간순)", '{namespace="parking-guardian"} | job_id=~"$job_id"', w=24, h=9, ascending=True,
             desc="한 작업의 흐름: 접수 → 발행(job_published) → 점유(job_claimed) → 판정(job_done|job_stale). 위 job_id 변수에 값을 넣는다(기본 .+ = job_id 가 있는 모든 줄)."),
        logs("event_id · session_id 로 추적 (시간순)", '{namespace="parking-guardian"} | event_id=~"$event_id" | session_id=~"$session_id"', w=12, h=9, ascending=True,
             desc="같은 사진 이벤트의 재전송·중복 접수, 한 주차 세션의 이벤트 순서(seq)와 stale 판정 이유."),
        logs("request_id 로 HTTP 요청 검색", '{namespace="parking-guardian"} | request_id=~"$request_id"', w=12, h=9, ascending=True,
             desc="Backend 의 접근 로그·오류 로그를 요청 하나 단위로 묶는다. request_id 는 응답 헤더 X-Request-ID 와 같다."),
    ]
    events = [
        logs("쿠버네티스 경고 이벤트", '{app="kubernetes-events", level="warn"}', w=12, h=9,
             desc="FailedScheduling, FailedMount, Unhealthy 등. 클러스터에는 1시간만 남지만 여기에는 보존 기간 동안 남는다."),
        logs("스케줄링 실패 · 재시작 · 종료 이벤트", '{app="kubernetes-events"} |~ "FailedScheduling|BackOff|Killing|OOM|Evicted|NodeNotReady|FailedCreate"', w=12, h=9,
             desc="Pod 가 노드에 못 놓인 이유, 컨테이너가 죽고 다시 시작된 과정, 노드 문제."),
    ]
    tmpl = [label_var("namespace", "namespace"), label_var("app", "app"), label_var("container", "container"), label_var("level", "level"),
            textbox("search", "검색어", ""), textbox("job_id", "job_id"), textbox("event_id", "event_id"),
            textbox("session_id", "session_id"), textbox("request_id", "request_id")]
    return dashboard("pg-logs", "04 Logs",
                     "로그 검색과 작업 추적. 라벨(인덱스)은 namespace·app·container·level 4개이고 job_id 등 ID 는 structured metadata 라 `| job_id=\"...\"` 로 거른다. 분산 추적(tracing) 시스템은 아니다.",
                     [("Log Overview", False, overview_p), ("Application Logs", False, app), ("Job Tracking", False, track),
                      ("Kubernetes Events", False, events)], templating=tmpl)


BUILDERS = (("overview", overview), ("inference-autoscaling", inference), ("infrastructure", infrastructure), ("logs", logs_dashboard))


def data_panels(d):
    out = []
    for p in d["panels"]:
        for c in (p.get("panels") or []) if p["type"] == "row" else [p]:
            if c["type"] != "text":
                out.append(c)
    return out


if __name__ == "__main__":
    here = pathlib.Path(__file__).parent
    for name, build in BUILDERS:
        d = build()
        out = here / f"{name}.json"
        out.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        rows = sum(1 for p in d["panels"] if p["type"] == "row")
        print(f"wrote {out.name}: 데이터 패널 {len(data_panels(d))}개, Row {rows}개")
