#!/usr/bin/env python3
"""dev, prod 매니페스트를 렌더링(kubectl kustomize)하고 설계대로인지 검사한다. 클러스터·AWS 에는 아무것도 하지 않는다.

    python scripts/check-render.py                 # dev, prod 모두 + 저장소 비밀 스캔
    python scripts/check-render.py --env dev
    python scripts/check-render.py --print         # 렌더링 결과 YAML 도 출력(비밀은 없지만 계정 ID 가 있으니 공유 주의)

Windows 콘솔(cp949)에서는 PYTHONUTF8=1 을 준다. 종료 코드 1 이면 실패가 있다.

prod 는 인프라를 아직 만들지 않아 overlays/prod/env/config.env 가 없다. 그때는 config.env.example(가짜 값)을 임시 복사본에만 써서
렌더링을 검증한다. 저장소 파일은 바꾸지 않는다. 가짜 값으로 만든 결과이므로 "구조" 검증이고 실제 값 검증이 아니다.

검사 내용:
  1. 렌더링 성공, 자리표시자(대문자 SNAKE_CASE)가 남지 않음, 이미지가 ECR 주소이고 placeholder 태그가 아님
  2. Phase 1 잔재 없음: inference 리소스, INFERENCE_URL, backend-config 의 INFERENCE_BACKEND(앱이 모르는 값이라 시작 실패)
  3. ConfigMap / Secret / ServiceAccount 참조 무결성, kind: Secret 이 렌더링 결과에 없음(비밀은 ESO 가 만든다)
  4. sync-wave: 마이그레이션 → backend → HPA → inference-worker·relay → KEDA
  5. 환경별 설계값: replicas, HPA 범위, PDB, AZ 분산, SEED_DEMO_DATA, Worker KEDA 범위
  6. Probe, 종료 순서, nginx(Vite 경로 /assets/), Ingress 값
  7. Argo CD 앱: 경로 존재, 환경 일치, inference-worker replicas 를 Argo 가 되돌리지 않음, KEDA 와 HPA 충돌 없음
  8. 저장소 전체 비밀 스캔(공개 저장소이므로): 키, 토큰, 비밀번호, Webhook URL
  9. 노드 분리(R2): 모든 Pod 가 NodePool 라벨 pg/pool 로 가는 nodeAffinity + 같은 값의 toleration 을 가짐(inference-worker 는 inference, 나머지는 general),
     Karpenter 설정(EC2NodeClass 이름·탐색 태그 pg-<환경>, NodePool 2개의 taint·라벨·인스턴스 유형·On-Demand), 한도 >= KEDA max + 롤링 surge, Worker 롤링 surge 1
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "apps" / "parking-guardian"
ENVS = ("dev", "prod")
WAVE_KEY = "argocd.argoproj.io/sync-wave"

# 렌더링 결과에 남으면 안 되는 자리표시자(config.env 키 이름). 값 자리에 이 문자열이 그대로 있으면 replacements 가 빠진 것이다.
PLACEHOLDERS = [
    "ALB_NAME", "ALB_LOGS_BUCKET", "ALB_SECURITY_GROUP_ID", "ACM_CERTIFICATE_ARN", "APP_HOST", "SECRET_NAME_APP",
    "SECRET_NAME_SEED", "RDS_SECRET_ARN", "SQS_QUEUE_URL", "ECR_BACKEND", "ECR_FRONTEND", "ECR_INFERENCE_WORKER",
]

failures: list[str] = []


def check(ok: bool, message: str) -> None:
    print(("  ok    " if ok else "  FAIL  ") + message)
    if not ok:
        failures.append(message)


# --- 순수 함수 (테스트 대상) -------------------------------------------------------------------------------------------

def index(objs: list[dict]) -> dict[tuple[str, str], dict]:
    return {(o["kind"], o["metadata"]["name"]): o for o in objs}


def health_probe_problems(container: dict, ready_max: int, live_max: int) -> list[str]:
    """Worker·Relay 의 파일 신호 Probe 가 설계(R-017)와 같은지: startup 은 ready 파일, readiness 는 ready 파일 AND alive 신선도,
    liveness 는 alive 신선도만. readiness 임계(초) < liveness 임계 여야 "먼저 NotReady → 계속되면 재시작" 순서가 된다."""
    problems = []
    env = {e["name"]: e.get("value") for e in container.get("env", [])}
    directory = env.get("HEALTH_FILE_DIR")
    if not directory:
        return ["HEALTH_FILE_DIR 환경변수가 없다(앱이 파일을 쓰지 않아 Pod 가 Ready 가 되지 못한다)"]

    def cmd(name: str) -> str:
        probe = container.get(name)
        if not probe or "exec" not in probe:
            problems.append(f"{name} 가 exec Probe 가 아니다")
            return ""
        return " ".join(probe["exec"]["command"])

    startup, ready, live = cmd("startupProbe"), cmd("readinessProbe"), cmd("livenessProbe")
    if startup and "ready" not in startup:
        problems.append("startupProbe 가 ready 파일을 보지 않는다")
    if ready and not ("/ready" in ready and "/alive" in ready):
        problems.append("readinessProbe 가 ready 파일과 alive(heartbeat) 를 모두 보지 않는다")
    if live and "/alive" not in live:
        problems.append("livenessProbe 가 alive(heartbeat) 를 보지 않는다")
    if directory not in (startup + ready + live) and not all(x.count("/tmp/pg-health") for x in (startup, ready, live) if x):
        problems.append(f"Probe 의 경로가 HEALTH_FILE_DIR({directory}) 와 다르다")
    import re as _re
    r, l = _re.search(r"-lt (\d+)", ready), _re.search(r"-lt (\d+)", live)
    if r and l:
        rs, ls = int(r.group(1)), int(l.group(1))
        if not (rs <= ready_max and ls <= live_max and rs < ls):
            problems.append(f"신선도 임계가 설계와 다르다(readiness {rs}s, liveness {ls}s; 상한 {ready_max}/{live_max}, readiness<liveness)")
    else:
        problems.append("readiness·liveness 에 신선도 임계(-lt N)가 없다")
    return problems


def containers_of(workload: dict) -> list[dict]:
    spec = workload["spec"]["template"]["spec"]
    return spec.get("initContainers", []) + spec["containers"]


def config_maps(objs: list[dict]) -> dict[str, dict]:
    return {o["metadata"]["name"]: o.get("data", {}) for o in objs if o["kind"] == "ConfigMap"}


def secrets_provided(objs: list[dict]) -> dict[str, set[str]]:
    """ExternalSecret 이 만들 Secret 의 {이름: 키 집합}."""
    return {o["spec"]["target"]["name"]: {d["secretKey"] for d in o["spec"]["data"]}
            for o in objs if o["kind"] == "ExternalSecret"}


def base_name(rendered_name: str) -> str:
    """kustomize 가 붙인 해시 접미사를 뗀다: backend-config-6hdkc4c648 → backend-config."""
    return re.sub(r"-[a-z0-9]{10}$", "", rendered_name)


def reference_problems(objs: list[dict]) -> list[str]:
    """Deployment·Job 이 가리키는 ConfigMap / Secret / ServiceAccount 가 렌더링 결과에 있고 키가 있는지."""
    cms, secrets = config_maps(objs), secrets_provided(objs)
    accounts = {o["metadata"]["name"] for o in objs if o["kind"] == "ServiceAccount"}
    problems = []
    for o in objs:
        if o["kind"] not in ("Deployment", "Job"):
            continue
        who = f"{o['kind']} {o['metadata']['name']}"
        spec = o["spec"]["template"]["spec"]
        account = spec.get("serviceAccountName")
        if account and account not in accounts:
            problems.append(f"{who}: ServiceAccount {account} 가 렌더링 결과에 없다")
        for vol in spec.get("volumes", []):
            if "configMap" in vol and vol["configMap"]["name"] not in cms:
                problems.append(f"{who}: 볼륨 {vol['name']} 의 ConfigMap {vol['configMap']['name']} 가 없다")
        for c in containers_of(o):
            for source in c.get("envFrom", []):
                if "configMapRef" in source and source["configMapRef"]["name"] not in cms:
                    problems.append(f"{who}/{c['name']}: ConfigMap {source['configMapRef']['name']} 가 없다")
                if "secretRef" in source and source["secretRef"]["name"] not in secrets:
                    problems.append(f"{who}/{c['name']}: Secret {source['secretRef']['name']} 를 만드는 ExternalSecret 이 없다")
            for item in c.get("env", []):
                ref = item.get("valueFrom", {})
                if "configMapKeyRef" in ref:
                    r = ref["configMapKeyRef"]
                    if r["key"] not in cms.get(r["name"], {}):
                        problems.append(f"{who}/{c['name']}: ConfigMap {r['name']} 에 키 {r['key']} 가 없다")
                if "secretKeyRef" in ref:
                    r = ref["secretKeyRef"]
                    if r["key"] not in secrets.get(r["name"], set()):
                        problems.append(f"{who}/{c['name']}: Secret {r['name']} 에 키 {r['key']} 가 없다")
    return problems


def wave(obj: dict) -> int:
    return int(obj["metadata"].get("annotations", {}).get(WAVE_KEY, "0"))


def hpa_wave_problems(objs: list[dict]) -> list[str]:
    """HPA 는 대상 Deployment 보다 늦은 sync-wave 여야 한다.

    wave 표시가 없으면 0 이다. Argo CD 는 wave 0 이 Healthy 가 되기를 기다리는데, 대상 Deployment(wave 2)가 아직 없는 HPA 는
    Degraded(FailedGetScale)라서 다음 wave 로 넘어가지 못한다 — 첫 배포가 멈춘다.
    """
    idx = index(objs)
    problems = []
    for h in (o for o in objs if o["kind"] == "HorizontalPodAutoscaler"):
        name, target = h["metadata"]["name"], h["spec"]["scaleTargetRef"]["name"]
        dep = idx.get(("Deployment", target))
        if dep is None:
            problems.append(f"HPA {name}: 대상 Deployment {target} 가 렌더링 결과에 없다")
        elif wave(h) <= wave(dep):
            problems.append(f"HPA {name}: sync-wave {wave(h)} 는 대상 Deployment {target}(wave {wave(dep)}) 보다 뒤여야 한다")
    return problems


def leftover_placeholders(text: str) -> list[str]:
    """렌더링 결과에서 값으로 남은 자리표시자. ConfigMap 의 '키 이름'(ALB_NAME: pg-dev)은 허용하고 값 자리만 본다."""
    found = []
    for token in PLACEHOLDERS:
        # ": TOKEN" 뒤에 줄 끝 또는 쉼표/따옴표가 오거나, "=TOKEN" 형태(어노테이션 문자열 안)
        if re.search(rf"(:\s+|=|\")\"?{token}\"?\s*(,|$)", text, re.M):
            found.append(token)
    return found


# 저장소 비밀 스캔(공개 저장소). 패턴이 값을 가리키는 것이지 키 이름만 있는 것은 아니다.
SECRET_PATTERNS = [
    ("AWS 액세스 키", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("개인 키", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}")),
    ("Slack Webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]+")),
    ("GitHub 토큰", re.compile(r"\b(ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}")),
    ("비밀번호/토큰 값 할당", re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\b\s*[:=]\s*[\"']?(?![\"']?(\s|$|#|<|\$|\{|null|true|false|none))[A-Za-z0-9+/_\-]{12,}")),
]
# 설명 문장·이름 규칙 때문에 패턴에 걸리지만 값이 아닌 줄을 거른다
SECRET_ALLOW = [
    re.compile(r"secretKey:"), re.compile(r"secretRef:"), re.compile(r"secretStoreRef:"), re.compile(r"secretKeyRef:"),
    re.compile(r"SECRET_NAME_|SECRET_KEY|JWT_SECRET|SEED_[A-Z_]*SECRET|RDS_SECRET_ARN"),
    re.compile(r"remoteRef"), re.compile(r"aws secretsmanager"),
]
SCAN_SKIP_DIRS = {".git", "docs", "__pycache__", "node_modules"}
SCAN_SKIP_SUFFIX = {".json", ".png", ".jpg", ".pyc"}  # 대시보드 JSON 은 쿼리 문자열이라 오탐이 많다. 아래에서 따로 본다


def secret_findings(text: str, filename: str = "") -> list[str]:
    out = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#") and "비밀번호" not in stripped and not any(p.search(line) for _, p in SECRET_PATTERNS[:4]):
            continue  # 주석 줄은 값 할당 패턴만 건너뛴다(키·웹훅은 주석에 있어도 잡는다)
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                if label == "비밀번호/토큰 값 할당" and any(a.search(line) for a in SECRET_ALLOW):
                    continue
                out.append(f"{filename}:{lineno}: {label}")
    return out


def tracked_and_new_files() -> list[Path]:
    """Git 이 무시하지 않는 파일 전체(추적 중 + 새 파일). 커밋될 후보다."""
    result = subprocess.run(["git", "-C", str(REPO), "ls-files", "-co", "--exclude-standard"],
                            capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        sys.exit(f"git ls-files 실패: {result.stderr}")
    return [REPO / p for p in result.stdout.splitlines() if p]


CONFIG_REPO_URL = "https://github.com/Containerxox/Parking-guardian-config.git"
INCIDENTOPS_REPO_URL = "https://github.com/Containerxox/IncidentOps.git"
INCIDENTOPS_ENVS = {"dev"}  # IncidentOps(R-024 이관)를 배포하는 환경


IO_IMAGE_RE = re.compile(r"^incidentops/(?P<name>collector|listener)=(?P<repo>[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com)/incidentops/(?P=name)@sha256:(?P<digest>[0-9a-f]{64})$")
IO_DEPLOYMENTS = {"collector": "evidence-collector", "listener": "approval-listener"}
SLACK_CHANNEL_RE = re.compile(r"^[CG][A-Z0-9]{8,12}$")


def incidentops_collector_problems(env: str, app: dict) -> list[str]:
    """PR-3a·T7: Collector(필수)와 승인 수신기(선택)의 이미지(ECR 주소@sha256 digest)와 Slack 채널 패치. 자리표시자가 남으면 실패."""
    problems = []
    kz = app["spec"]["source"].get("kustomize")
    if not kz:
        return problems  # PR-3a 이전(Collector 미배포) 상태도 허용한다
    images = kz.get("images", [])
    found = [IO_IMAGE_RE.match(i) for i in images]
    names = sorted(m.group("name") for m in found if m)
    if not all(found) or names not in (["collector"], ["collector", "listener"]):
        problems.append(f"incidentops 앱 kustomize.images 는 'incidentops/collector=<ECR>/incidentops/collector@sha256:<64자>' 와 선택적으로 같은 형식의 listener 여야 한다: {images}")
    else:
        env_file = REPO / "apps/parking-guardian/overlays" / env / "env/config.env"
        if env_file.is_file():
            backend = dict(l.split("=", 1) for l in env_file.read_text(encoding="utf-8").splitlines() if "=" in l and not l.startswith("#")).get("ECR_BACKEND", "")
            if any(m.group("repo") != backend.split("/", 1)[0] for m in found):
                problems.append("incidentops 앱 이미지의 레지스트리가 config.env 의 ECR_BACKEND 레지스트리와 다르다(다른 계정·리전)")
    want = sorted(IO_DEPLOYMENTS[n] for n in (names or ["collector"]))
    got, channels = [], set()
    for p in kz.get("patches", []):
        target = p.get("target", {})
        ops = yaml.safe_load(p.get("patch", "")) or []
        vals = [o.get("value") for o in ops if o.get("op") == "replace" and o.get("path") == "/spec/template/spec/containers/0/env/0/value"]
        guard = any(o.get("op") == "test" and o.get("value") == "IO_SLACK_CHANNEL" for o in ops)
        if target.get("kind") == "Deployment" and len(vals) == 1 and guard and SLACK_CHANNEL_RE.match(str(vals[0])):
            got.append(target.get("name"))
            channels.add(vals[0])
        else:
            got.append("?")
    if sorted(got, key=str) != want or len(channels) != 1:
        problems.append(f"incidentops 앱 patches 는 이미지를 넣은 Deployment({', '.join(want)})마다 같은 IO_SLACK_CHANNEL(test + replace, 채널 ID 형식 C/G…) 하나여야 한다")
    if "alertmanager" in json.dumps(kz).lower():
        problems.append("incidentops 앱 kustomize 에 Alertmanager 관련 값이 있다(PR-3b 보류)")
    return problems


BLACKBOX_CHART_VERSION = "12.1.1"  # prometheus-blackbox-exporter (blackbox_exporter v0.30.0)


def blackbox_exporter_problems(app: dict | None) -> list[str]:
    """Blackbox Exporter(IncidentOps http-probe 용, dev 전용): 차트 버전 고정, monitoring 네임스페이스, 외부 노출 없음, 모듈 http_2xx 하나."""
    if app is None:
        return []  # 목록 비교에서 따로 실패한다
    problems = []
    src = app["spec"]["sources"][0]
    if src.get("chart") != "prometheus-blackbox-exporter" or src.get("targetRevision") != BLACKBOX_CHART_VERSION:
        problems.append(f"blackbox-exporter 차트가 prometheus-blackbox-exporter {BLACKBOX_CHART_VERSION} 로 고정돼 있지 않다: {src.get('chart')} {src.get('targetRevision')}")
    if app["spec"]["destination"].get("namespace") != "monitoring":
        problems.append("blackbox-exporter 앱의 대상 네임스페이스가 monitoring 이 아니다")
    files = src.get("helm", {}).get("valueFiles", [])
    if files != ["$values/platform/blackbox-exporter/values.yaml"]:
        problems.append(f"blackbox-exporter 앱의 valueFiles 가 platform/blackbox-exporter/values.yaml 하나가 아니다: {files}")
    vf = REPO / "platform" / "blackbox-exporter" / "values.yaml"
    if not vf.is_file():
        return problems
    v = yaml.safe_load(vf.read_text(encoding="utf-8")) or {}
    if v.get("service", {}).get("type", "ClusterIP") != "ClusterIP":
        problems.append("blackbox-exporter Service 가 ClusterIP 가 아니다(외부 노출 금지)")
    for key in ("ingress", "route"):
        if (v.get(key) or {}).get("enabled") or (v.get(key) or {}).get("main", {}).get("enabled"):
            problems.append(f"blackbox-exporter 의 {key} 를 켰다(외부 노출 금지)")
    if v.get("hostNetwork"):
        problems.append("blackbox-exporter 가 hostNetwork 를 쓴다")
    modules = (v.get("config") or {}).get("modules") or {}
    if set(modules) != {"http_2xx"}:
        problems.append(f"blackbox-exporter 모듈이 http_2xx 하나가 아니다: {sorted(modules)}")
    elif modules["http_2xx"].get("prober") != "http" or modules["http_2xx"].get("http", {}).get("follow_redirects") is not False:
        problems.append("blackbox-exporter http_2xx 모듈이 http prober·follow_redirects false 가 아니다")
    return problems


def argocd_problems(env: str) -> list[str]:
    """argocd/envs/<env>/ 의 Application 이 가리키는 경로가 실제로 있고 환경이 맞는지, inference-worker 의 replicas 를 Argo 가 되돌리지 않는지."""
    problems = []
    root = REPO / "argocd" / "envs" / env
    root_app = yaml.safe_load((root / "root.yaml").read_text(encoding="utf-8"))
    if root_app["spec"]["source"]["path"] != f"argocd/envs/{env}/apps":
        problems.append(f"root.yaml 의 path 가 argocd/envs/{env}/apps 가 아니다")
    apps = {}
    for f in sorted((root / "apps").glob("*.yaml")):
        app = yaml.safe_load(f.read_text(encoding="utf-8"))
        apps[app["metadata"]["name"]] = app
        sources = app["spec"].get("sources") or [app["spec"]["source"]]
        for s in sources:
            path = s.get("path")
            # 다른 저장소(IncidentOps)의 경로는 이 저장소에서 확인할 수 없다
            if path and s.get("repoURL") == CONFIG_REPO_URL and not (REPO / path).is_dir():
                problems.append(f"{f.name}: path {path} 가 저장소에 없다")
            for vf in s.get("helm", {}).get("valueFiles", []):
                if vf.startswith("$values/") and not (REPO / vf.removeprefix("$values/")).is_file():
                    problems.append(f"{f.name}: valueFile {vf} 가 저장소에 없다")
    expected = {"platform", "keda", "karpenter", "karpenter-config", "monitoring", "monitoring-config", "parking-guardian", "loki", "alloy", "alloy-events"}
    if env in INCIDENTOPS_ENVS:
        expected |= {"incidentops", "blackbox-exporter"}
        problems += blackbox_exporter_problems(apps.get("blackbox-exporter"))
        if env == "dev":
            expected |= {"io-lab"}  # IncidentOps 설정 복원 시험용 앱(Dev 만)
        io = apps.get("incidentops")
        if io and (io["spec"]["source"].get("repoURL") != INCIDENTOPS_REPO_URL or io["spec"]["source"].get("path") != "k8s"):
            problems.append("incidentops 앱이 IncidentOps 저장소의 k8s/ 를 가리키지 않는다")
        if io:
            problems += incidentops_collector_problems(env, io)
    if set(apps) != expected:
        problems.append(f"Application 목록이 {sorted(expected)} 와 다르다: {sorted(apps)}")
    pg = apps.get("parking-guardian")
    if pg:
        if pg["spec"]["source"]["path"] != f"apps/parking-guardian/overlays/{env}":
            problems.append(f"parking-guardian 앱이 overlays/{env} 를 가리키지 않는다")
        ignored = [(d.get("kind"), d.get("name"), tuple(d.get("jsonPointers", []))) for d in pg["spec"].get("ignoreDifferences", [])]
        if ("Deployment", "inference-worker", ("/spec/replicas",)) not in ignored:
            problems.append("inference-worker Deployment 의 /spec/replicas 를 ignoreDifferences 로 무시하지 않는다(Argo 가 KEDA 가 정한 개수를 0 으로 되돌린다)")
        if "RespectIgnoreDifferences=true" not in pg["spec"]["syncPolicy"].get("syncOptions", []):
            problems.append("syncOptions 에 RespectIgnoreDifferences=true 가 없다(ignoreDifferences 가 sync 에는 적용되지 않는다)")
    kc = apps.get("karpenter-config")
    if kc and kc["spec"]["source"]["path"] != f"platform/karpenter-config/overlays/{env}":
        problems.append(f"karpenter-config 앱이 overlays/{env} 를 가리키지 않는다")
    kp = apps.get("karpenter")
    if kp:
        src = kp["spec"]["sources"][0]
        params = {p["name"]: p["value"] for p in src.get("helm", {}).get("parameters", [])}
        if params.get("settings.clusterName") != f"pg-{env}":
            problems.append(f"karpenter 앱의 settings.clusterName 이 pg-{env} 가 아니다: {params.get('settings.clusterName')}")
        if src.get("targetRevision") != KARPENTER_CHART_VERSION:
            problems.append(f"karpenter 차트 버전이 {KARPENTER_CHART_VERSION} 로 고정돼 있지 않다: {src.get('targetRevision')}")
        if src.get("repoURL", "").startswith("oci://"):
            problems.append("karpenter repoURL 에 oci:// 를 쓰지 않는다(Argo CD 는 프로토콜을 빼고 적는다)")
        if "ServerSideApply=true" not in kp["spec"]["syncPolicy"].get("syncOptions", []):
            problems.append("karpenter 앱에 ServerSideApply=true 가 없다(CRD 가 커서 client-side apply 한도를 넘을 수 있다)")
        values = (REPO / "platform" / "karpenter" / "values.yaml").read_text(encoding="utf-8")
        live = "\n".join(l for l in values.splitlines() if not l.strip().startswith("#"))
        if "interruptionQueue" in live:
            problems.append("platform/karpenter/values.yaml 이 interruptionQueue 를 설정한다(만들지 않기로 한 결정 Q5)")
    mc = apps.get("monitoring-config")
    if mc and mc["spec"]["source"]["path"] != f"platform/monitoring/overlays/{env}":
        problems.append(f"monitoring-config 앱이 overlays/{env} 를 가리키지 않는다")
    lk = apps.get("loki")
    if lk:
        files = [vf for s in lk["spec"]["sources"] for vf in s.get("helm", {}).get("valueFiles", [])]
        if f"$values/platform/loki/values-{env}.yaml" not in files:
            problems.append(f"loki 앱이 values-{env}.yaml 을 읽지 않는다(환경별 버킷·보존 값)")
    return problems


# --- 노드 분리·Karpenter (R2) ---------------------------------------------------------------------------------------------
# 지금 허용하는 인스턴스 유형은 m7i-flex.large 하나다(결정 R-020 개정 2026-12-11: R6 비교 전에는 유형을 바꾸지 않는다). 새 유형을 허용하려면 여기에 vCPU 와 allocatable 을 추가한다.
VCPU = {"m7i-flex.large": 2}
ALLOCATABLE = {"m7i-flex.large": (1.93, 7.0)}   # 노드 allocatable (CPU 코어, 메모리 GiB). 2026-12-11 kubectl get nodes 실측
DAEMONSET_OVERHEAD = (0.2, 0.15)                 # 노드마다 DaemonSet 이 요청하는 합(CPU 코어, 메모리 GiB). 실측: aws-node 25m + kube-proxy 100m + ebs-csi-node 10m 등, 메모리 약 72Mi 에 여유
# 설계 쿼터와 환경별 NodePool 노드 한도(설계 초기값, 부하 측정으로 정한 값이 아니다). 계정 On-Demand Standard vCPU 쿼터는 32 상향을 전제로 한다(2026-12-11 확인한 현재 값은 16,
# 상향 미신청·미확인). 시스템 노드 그룹 최대는 infra 저장소 envs/<환경>/cluster/terraform.tfvars 의 node_max_size 와 같아야 한다(dev 3, prod 2. 이 저장소는 그 파일을 읽지 못해 적어 둔다).
DESIGN_QUOTA_VCPU = 32
SYSTEM_MNG_MAX_NODES = {"dev": 3, "prod": 2}
NODEPOOL_NODE_LIMITS = {"dev": {"general": 2, "inference": 4}, "prod": {"general": 3, "inference": 4}}
POOL_OF = {"inference-worker": "inference"}                          # 그 밖의 Pod 는 general
KARPENTER_CHART_VERSION = "1.15.4"


def pod_templates(objs: list[dict]) -> list[tuple[str, dict]]:
    """(이름, Pod spec) 목록. Deployment 와 Job 의 template 을 본다."""
    found = []
    for o in objs:
        if o["kind"] in ("Deployment", "StatefulSet", "DaemonSet", "Job"):
            found.append((f"{o['kind']}/{o['metadata']['name']}", o["spec"]["template"]["spec"]))
    return found


def pool_of_workload(name: str) -> str:
    return POOL_OF.get(name.split("/", 1)[1], "general")


def placement_problems(objs: list[dict]) -> list[str]:
    """모든 Pod 가 자기 NodePool 로만 가고(nodeAffinity 필수), 그 노드의 taint 를 통과(toleration)하는지. 쌍 중 하나만 있으면 시스템 노드에 놓이거나 어디에도 못 놓인다."""
    problems = []
    for name, spec in pod_templates(objs):
        pool = pool_of_workload(name)
        terms = (spec.get("affinity", {}).get("nodeAffinity", {}).get("requiredDuringSchedulingIgnoredDuringExecution", {}).get("nodeSelectorTerms") or [])
        values = {
            v
            for term in terms
            for expr in term.get("matchExpressions", [])
            if expr.get("key") == "pg/pool" and expr.get("operator") == "In"
            for v in expr.get("values", [])
        }
        if values != {pool}:
            problems.append(f"{name}: nodeAffinity(pg/pool In [{pool}])가 없거나 값이 다르다 ({sorted(values)})")
        tolerated = [
            t for t in spec.get("tolerations", [])
            if t.get("key") == "pg/pool" and t.get("operator") == "Equal" and t.get("value") == pool and t.get("effect") == "NoSchedule"
        ]
        if not tolerated:
            problems.append(f"{name}: toleration(pg/pool={pool}:NoSchedule)이 없다")
        # key 없는 Exists 는 "모든 taint" 를 통과시킨다. 단 effect 가 NoExecute 뿐인 것(EKS 애드온 기본값)은 NoSchedule taint 를 통과시키지 못해 해당하지 않는다.
        extra = [t for t in spec.get("tolerations", []) if t.get("operator") == "Exists" and not t.get("key") and t.get("effect") in (None, "NoSchedule")]
        if extra:
            problems.append(f"{name}: 모든 taint 를 통과시키는 toleration(operator: Exists)이 있다 — 분리가 깨진다")
    return problems


def k8s_quantity_to_cpu(value) -> float:
    s = str(value)
    return float(s[:-1]) / 1000 if s.endswith("m") else float(s)


def quantity_to_gib(value) -> float:
    s = str(value)
    for unit, factor in (("Gi", 1.0), ("Mi", 1 / 1024), ("Ki", 1 / 1024 / 1024)):
        if s.endswith(unit):
            return float(s[: -len(unit)]) * factor
    return float(s) / 1024 ** 3


def surge_of(deployment: dict, replicas: int) -> int:
    value = deployment["spec"].get("strategy", {}).get("rollingUpdate", {}).get("maxSurge", "25%")
    if isinstance(value, str) and value.endswith("%"):
        return -(-replicas * int(value[:-1]) // 100)   # 올림
    return int(value)


def general_demand(objs: list[dict]) -> tuple[float, float, list[str]]:
    """General NodePool 로 가는 Pod 의 최대 요청(CPU 코어, 메모리 GiB): HPA 최대(없으면 replicas) + 롤링 surge, 마이그레이션 Job 1개. 상세 줄도 돌려준다."""
    hpa_max = {h["spec"]["scaleTargetRef"]["name"]: h["spec"]["maxReplicas"] for h in objs if h["kind"] == "HorizontalPodAutoscaler"}
    cpu = mem = 0.0
    lines = []
    for o in objs:
        if o["kind"] not in ("Deployment", "Job") or pool_of_workload(f"{o['kind']}/{o['metadata']['name']}") != "general":
            continue
        name = o["metadata"]["name"]
        req = {}
        for c in o["spec"]["template"]["spec"]["containers"]:
            for k, v in c.get("resources", {}).get("requests", {}).items():
                req[k] = req.get(k, 0.0) + k_cpu_or_mem(k, v)
        if o["kind"] == "Job":
            pods = 1
        else:
            base = hpa_max.get(name, o["spec"].get("replicas", 1))
            pods = base + surge_of(o, base)
        cpu += pods * req.get("cpu", 0.0)
        mem += pods * req.get("memory", 0.0)
        lines.append(f"{name} {pods}개 × {req.get('cpu', 0.0):.2f}코어/{req.get('memory', 0.0):.2f}Gi")
    return cpu, mem, lines


def k_cpu_or_mem(key: str, value) -> float:
    return k8s_quantity_to_cpu(value) if key == "cpu" else quantity_to_gib(value)


def general_capacity_problems(objs: list[dict], pool: dict) -> list[str]:
    """General 앱의 최대 요청(롤링 surge 포함)이 NodePool 한도 안(노드 수 × (allocatable − DaemonSet))에 들어가는지."""
    reqs = {r["key"]: r["values"] for r in pool["spec"]["template"]["spec"]["requirements"]}
    itype = reqs["node.kubernetes.io/instance-type"][0]
    nodes = int(pool["spec"]["limits"]["nodes"])
    alloc_cpu, alloc_mem = ALLOCATABLE[itype]
    cap_cpu = nodes * (alloc_cpu - DAEMONSET_OVERHEAD[0])
    cap_mem = nodes * (alloc_mem - DAEMONSET_OVERHEAD[1])
    cpu, mem, _ = general_demand(objs)
    problems = []
    if cpu > cap_cpu:
        problems.append(f"General 최대 요청 CPU {cpu:.2f}코어 > 한도 안 수용량 {cap_cpu:.2f}코어(노드 {nodes}대)")
    if mem > cap_mem:
        problems.append(f"General 최대 요청 메모리 {mem:.2f}Gi > 한도 안 수용량 {cap_mem:.2f}Gi(노드 {nodes}대)")
    return problems


def test_pod_problems() -> list[str]:
    """platform/karpenter-config/tests/test-nodes.yaml: 단계 1 검증용 Pod 가 실제 앱과 같은 nodeAffinity+toleration 쌍으로 각 NodePool 을 겨냥하는지(오타로 노드가 안 생기는 것을 막는다)."""
    f = REPO / "platform" / "karpenter-config" / "tests" / "test-nodes.yaml"
    if not f.is_file():
        return [f"{f.relative_to(REPO)} 가 없다"]
    pods = [d for d in yaml.safe_load_all(f.read_text(encoding="utf-8")) if d and d["kind"] == "Pod"]
    wrapped = [{"kind": "Deployment", "metadata": {"name": p["metadata"]["name"]}, "spec": {"template": {"spec": p["spec"]}}} for p in pods]
    problems = []
    for w in wrapped:
        expected = "inference" if w["metadata"]["name"].endswith("inference") else "general"
        POOL_OF[w["metadata"]["name"]] = expected   # 이름 규칙: test-<풀>
        problems += placement_problems([w])
    if {p["metadata"]["name"] for p in pods} != {"test-general", "test-inference"}:
        problems.append("test-nodes.yaml 에 test-general, test-inference Pod 가 하나씩 있어야 한다")
    return problems


def render_karpenter_config(env: str) -> tuple[list[dict], str]:
    kubectl = shutil.which("kubectl")
    result = subprocess.run([kubectl, "kustomize", str(REPO / "platform" / "karpenter-config" / "overlays" / env)], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        return [], result.stderr.strip()[:800]
    return [d for d in yaml.safe_load_all(result.stdout) if d], result.stdout


def karpenter_problems(env: str, prefix: str, keda_max: int, worker_cpu: float, strategy: dict, app_objs: list[dict] | None = None) -> list[str]:
    """Karpenter 설정이 설계와 같은지: 환경 값, 분리, 인스턴스 유형, 한도(= 최대 Worker + surge)."""
    problems = []
    objs, text = render_karpenter_config(env)
    if not objs:
        return [f"karpenter-config overlays/{env} 렌더링 실패: {text}"]
    if "unset-cluster" in text:
        problems.append("렌더링 결과에 unset-cluster 가 남았다(overlay 가 덮어쓰지 못했다)")
    by_kind = {}
    for o in objs:
        by_kind.setdefault(o["kind"], {})[o["metadata"]["name"]] = o
    nodeclass = by_kind.get("EC2NodeClass", {}).get("default")
    pools = by_kind.get("NodePool", {})
    if not nodeclass:
        return problems + ["EC2NodeClass default 가 없다"]
    spec = nodeclass["spec"]
    if spec.get("instanceProfile") != f"{prefix}-karpenter-node" or "role" in spec:
        problems.append(f"EC2NodeClass 는 instanceProfile={prefix}-karpenter-node 만 써야 한다(role 과 동시에 쓸 수 없다): {spec.get('instanceProfile')}")
    for key in ("subnetSelectorTerms", "securityGroupSelectorTerms"):
        tags = [t.get("tags", {}).get("karpenter.sh/discovery") for t in spec.get(key, [])]
        if tags != [prefix]:
            problems.append(f"EC2NodeClass {key} 의 탐색 태그가 {prefix} 가 아니다: {tags}")
    alias = [a.get("alias", "") for a in spec.get("amiSelectorTerms", [])]
    if len(alias) != 1 or not re.fullmatch(r"al2023@v\d{8}", alias[0]):
        problems.append(f"AMI 가 al2023@v<날짜> 로 고정돼 있지 않다(latest 는 drift 로 Worker 노드를 예고 없이 교체한다): {alias}")
    meta = spec.get("metadataOptions", {})
    if meta.get("httpTokens") != "required":
        problems.append("IMDSv2(httpTokens: required)가 아니다")
    if set(pools) != {"general", "inference"}:
        return problems + [f"NodePool 은 general, inference 두 개여야 한다: {sorted(pools)}"]
    for name, pool in pools.items():
        tpl = pool["spec"]["template"]
        taints = [(t["key"], t["value"], t["effect"]) for t in tpl["spec"].get("taints", [])]
        if taints != [("pg/pool", name, "NoSchedule")]:
            problems.append(f"NodePool {name}: taint 가 pg/pool={name}:NoSchedule 하나가 아니다 {taints}")
        if tpl.get("metadata", {}).get("labels", {}).get("pg/pool") != name:
            problems.append(f"NodePool {name}: 라벨 pg/pool={name} 이 없다")
        reqs = {r["key"]: r["values"] for r in tpl["spec"]["requirements"]}
        if reqs.get("karpenter.sh/capacity-type") != ["on-demand"]:
            problems.append(f"NodePool {name}: On-Demand 만 허용해야 한다(Spot 없음, 결정 D): {reqs.get('karpenter.sh/capacity-type')}")
        types = reqs.get("node.kubernetes.io/instance-type", [])
        unknown = [x for x in types if x not in VCPU]
        if not types or unknown:
            problems.append(f"NodePool {name}: 허용 유형이 비었거나 Free plan 적격 목록 밖이다: {types} (모르는 유형 {unknown})")
        if tpl["spec"]["nodeClassRef"]["name"] != "default":
            problems.append(f"NodePool {name}: nodeClassRef 가 default 가 아니다")
        limits = pool["spec"].get("limits", {})
        if not {"cpu", "memory", "nodes"} <= set(limits):
            problems.append(f"NodePool {name}: limits 에 cpu·memory·nodes 가 모두 있어야 한다: {limits}")
        elif types and not unknown:
            max_nodes = int(limits["nodes"])
            if k8s_quantity_to_cpu(limits["cpu"]) < max_nodes * max(VCPU[x] for x in types):
                problems.append(f"NodePool {name}: limits.cpu({limits['cpu']}) 가 nodes({max_nodes}) × vCPU 보다 작다 — nodes 한도에 닿기 전에 cpu 가 먼저 막는다")
    inf = pools["inference"]
    inf_types = [r["values"] for r in inf["spec"]["template"]["spec"]["requirements"] if r["key"] == "node.kubernetes.io/instance-type"][0]
    if len(inf_types) != 1:
        problems.append(f"Inference NodePool 은 인스턴스 유형 하나로 고정해야 한다(PyTorch/ONNX 공정 비교): {inf_types}")
    surge = int(strategy.get("maxSurge", 0))
    if surge < 1 or int(strategy.get("maxUnavailable", 1)) != 0:
        problems.append(f"Worker 롤링이 maxSurge>=1 / maxUnavailable=0 이 아니다(공백 없는 롤링): {strategy}")
    need_nodes = keda_max + surge
    # 노드 1대에 Worker 2개가 들어가려면 요청 2개 + kubelet 예약·DaemonSet 요청(실측 약 0.3코어)이 vCPU 안에 들어와야 한다. 아니면 Pod 1개 = 노드 1대.
    one_per_node = worker_cpu * 2 > VCPU[inf_types[0]] - 0.3
    if one_per_node and int(inf["spec"]["limits"]["nodes"]) < need_nodes:
        problems.append(f"Inference limits.nodes({inf['spec']['limits']['nodes']}) < KEDA max({keda_max}) + surge({surge}) — 최대 규모에서 롤링이 Pending 에서 멈춘다")
    expected = NODEPOOL_NODE_LIMITS.get(env)
    if expected:
        for pool_name, want in expected.items():
            have = int(pools[pool_name]["spec"]["limits"]["nodes"])
            if have != want:
                problems.append(f"{env} {pool_name} NodePool limits.nodes 가 설계값 {want} 이 아니다: {have}")
        # 시스템 노드 그룹 최대 + 두 NodePool 한도가 설계 쿼터 안에 들어오는지(노드 그룹 업데이트 증가분은 따로 계산: infra README)
        total = SYSTEM_MNG_MAX_NODES[env] + sum(int(pools[n]["spec"]["limits"]["nodes"]) for n in ("general", "inference"))
        vcpu = total * VCPU[inf_types[0]]
        if vcpu > DESIGN_QUOTA_VCPU:
            problems.append(f"{env} 한도 합계 {total}대 = {vcpu} vCPU 가 설계 쿼터 {DESIGN_QUOTA_VCPU} 를 넘는다")
    if app_objs is not None:
        problems += general_capacity_problems(app_objs, pools["general"])
    disr = inf["spec"]["disruption"]
    if disr.get("consolidationPolicy") != "WhenEmpty":
        problems.append("Inference NodePool 은 WhenEmpty 여야 한다(Worker 가 있는 노드를 옮기면 처리 중인 작업이 끊긴다)")
    return problems


SLACK_ENVS = {"dev"}  # Alertmanager·Slack 을 켠 환경(IncidentOps 연동. platform/monitoring/values-<env>.yaml)


def monitoring_problems(env: str, prefix: str) -> list[str]:
    """platform/monitoring/overlays/<env> 렌더링: Grafana 비밀 이름이 이 환경의 접두어이고, Slack ExternalSecret 은 SLACK_ENVS 에만 있다."""
    kubectl = shutil.which("kubectl")
    result = subprocess.run([kubectl, "kustomize", str(REPO / "platform" / "monitoring" / "overlays" / env)],
                            capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        return [f"monitoring overlay 렌더링 실패: {result.stderr.strip()[:500]}"]
    objs = [d for d in yaml.safe_load_all(result.stdout) if d]
    problems = []
    externals = {o["metadata"]["name"]: o for o in objs if o["kind"] == "ExternalSecret"}
    if "grafana-admin" not in externals:
        problems.append("grafana-admin ExternalSecret 이 없다")
    else:
        keys = {d["remoteRef"]["key"] for d in externals["grafana-admin"]["spec"]["data"]}
        if keys != {f"{prefix}/grafana"}:
            problems.append(f"grafana 비밀 이름이 {prefix}/grafana 가 아니다: {sorted(keys)}")
    # IncidentOps I1: dev 는 Alertmanager 를 켜므로 Slack ExternalSecret 이 있어야 한다. prod 는 아직 연동하지 않는다(값이 없어 동기화가 계속 실패한다).
    if env in SLACK_ENVS:
        if "slack-webhook" not in externals:
            problems.append("slack-webhook ExternalSecret 이 없다(Alertmanager 가 마운트할 Secret 이 생기지 않는다)")
        else:
            keys = {d["remoteRef"]["key"] for d in externals["slack-webhook"]["spec"]["data"]}
            if keys != {f"{prefix}/slack"}:
                problems.append(f"slack 비밀 이름이 {prefix}/slack 이 아니다: {sorted(keys)}")
    elif "slack-webhook" in externals:
        problems.append("slack-webhook ExternalSecret 이 있다(이 환경은 Slack 연동 전이다. 값이 없어 동기화가 계속 실패한다)")
    return problems


IO_LABEL_KEYS = ("incidentops", "fault_class", "workload")  # IncidentOps 사건 키 전용 라벨(namespace 는 일반 라벨이라 따로 본다)
IO_SIGNAL_RULES = {  # IncidentOps I5: dev 에서만 서비스 신호로 쓰는 기존 규칙과 붙일 라벨
    "PGE2EP95High": {"incidentops": "true", "fault_class": "signal", "namespace": "parking-guardian", "workload": "pipeline"},
    "PGHttp5xxRateHigh": {"incidentops": "true", "fault_class": "signal", "namespace": "parking-guardian", "workload": "backend"},
}
IO_NULL_ROUTE = {"matchers": ['incidentops="true"', 'fault_class!="signal"'], "receiver": "null"}
# PR-3b(임시): 시험용 워크로드 하나의 not-ready 만 Collector 로 보낸다. 새 사건마다 유료 조사가 시작되므로 값 전체를 고정한다.
IO_COLLECTOR_ROUTE = {
    "matchers": ['incidentops="true"', 'namespace="parking-guardian"', 'workload="io-live-web3"', 'fault_class="not-ready"'],
    "receiver": "incidentops-collector", "group_by": ["environment", "cluster", "namespace", "workload", "fault_class"],
    "group_wait": "10s", "group_interval": "1m", "repeat_interval": "4h",
}
# 설정 복원 시험용 워크로드의 OOMKilled. 위 경로와 함께만 둔다.
IO_CONFIG_ROUTE = {**IO_COLLECTOR_ROUTE, "matchers": ['incidentops="true"', 'namespace="parking-guardian"', 'workload="io-lab-oom"', 'fault_class="oom"']}
IO_TOKEN_SECRET = "incidentops-collector-token"
IO_COLLECTOR_RECEIVER = {"name": "incidentops-collector", "webhook_configs": [{
    "url": "http://evidence-collector.monitoring.svc:8080/v1/alerts", "send_resolved": True,
    "http_config": {"authorization": {"type": "Bearer", "credentials_file": f"/etc/alertmanager/secrets/{IO_TOKEN_SECRET}/token"}, "follow_redirects": False},
}]}


def rule_alerts(objs: list[dict]) -> dict[str, dict]:
    """렌더된 PrometheusRule 들의 alert 규칙을 이름으로 모은다."""
    out = {}
    for o in objs:
        if o.get("kind") == "PrometheusRule":
            for g in o["spec"].get("groups", []):
                for r in g.get("rules", []):
                    if "alert" in r:
                        out[r["alert"]] = r
    return out


def incidentops_monitoring_problems(env: str, objs: list[dict]) -> list[str]:
    """IncidentOps 는 INCIDENTOPS_ENVS(dev) 전용: 라벨·라우팅이 그 환경에만 있고, 기존 PG 규칙의 조건·임계값·for 는 공통과 같다."""
    problems = []
    common = {}
    for f in sorted(RULES_DIR.glob("pg-alert*.yaml")):
        common |= rule_alerts([yaml.safe_load(f.read_text(encoding="utf-8"))])
    rendered = rule_alerts(objs)
    for name, base in common.items():
        r = rendered.get(name)
        if r is None:
            problems.append(f"{env} 렌더에 {name} 이 없다")
            continue
        if {k: v for k, v in r.items() if k != "labels"} != {k: v for k, v in base.items() if k != "labels"}:
            problems.append(f"{env}: {name} 의 expr·for·annotations 가 공통 규칙과 다르다(I5 는 라벨만 더한다)")
        extra = {k: v for k, v in (r.get("labels") or {}).items() if (base.get("labels") or {}).get(k) != v}
        want = IO_SIGNAL_RULES.get(name, {}) if env in INCIDENTOPS_ENVS else {}
        if extra != want:
            problems.append(f"{env}: {name} 의 추가 라벨이 {want} 가 아니다: {extra}")
    if env not in INCIDENTOPS_ENVS:
        leaked = sorted(n for n, r in rendered.items() if set(r.get("labels") or {}) & set(IO_LABEL_KEYS))
        if leaked:
            problems.append(f"{env} 에 IncidentOps 전용 라벨이 있는 규칙이 있다: {leaked}")
    # Alertmanager 라우팅: 공통 values.yaml 에는 IncidentOps 경로가 없고, dev 는 공통 경로 앞에 IncidentOps 경로만 더한다.
    # 허용하는 상태는 둘뿐이다: PR-3b 적용(Collector 경로 + null 경로 + 토큰 마운트) 또는 적용 전·되돌린 뒤(null 경로만). 일부만 있으면 실패한다
    mon = yaml.safe_load((MON / "values.yaml").read_text(encoding="utf-8"))
    cfg = (mon.get("alertmanager") or {}).get("config") or {}
    routes, receivers = cfg["route"].get("routes", []), cfg.get("receivers", [])
    if any("incidentops" in str(r.get("matchers")) for r in routes) or any(r.get("name") == "null" for r in receivers):
        problems.append("공통 values.yaml 에 IncidentOps 경로(null)가 있다(Prod 로 들어간다. values-dev.yaml 에만 둔다)")
    f = MON / f"values-{env}.yaml"
    per = (yaml.safe_load(f.read_text(encoding="utf-8")) or {}) if f.is_file() else {}
    pcfg = (per.get("alertmanager") or {}).get("config") or {}
    if env in INCIDENTOPS_ENVS:
        r2, v2 = (pcfg.get("route") or {}).get("routes"), pcfg.get("receivers")
        spec = (per.get("alertmanager") or {}).get("alertmanagerSpec")
        common_secrets = ((mon.get("alertmanager") or {}).get("alertmanagerSpec") or {}).get("secrets", [])
        linked = "incidentops-collector" in json.dumps([r2, v2, spec])
        if r2 != ([IO_COLLECTOR_ROUTE, IO_CONFIG_ROUTE] if linked else []) + [IO_NULL_ROUTE] + routes:
            problems.append(f"values-{env}.yaml 의 routes 가 [IncidentOps 경로(정해진 값)] + 공통 routes 가 아니다(조사 대상이 넓어졌거나 기존 PG 알림 경로가 바뀌었을 수 있다)")
        if v2 != [{"name": "null"}] + ([IO_COLLECTOR_RECEIVER] if linked else []) + receivers:
            problems.append(f"values-{env}.yaml 의 receivers 가 [null, (Collector)] + 공통 receivers 가 아니다")
        if spec != ({"secrets": common_secrets + [IO_TOKEN_SECRET]} if linked else None):
            problems.append(f"values-{env}.yaml 의 alertmanagerSpec 은 공통 secrets + {IO_TOKEN_SECRET}(Collector 연결 때만) 하나여야 한다")
    elif "incidentops" in json.dumps(per) or pcfg:
        problems.append(f"values-{env}.yaml 에 IncidentOps 라우팅 설정이 있다")
    return problems


# --- 관측성(R3) 검사 ---------------------------------------------------------------------------------------------------
# 1) Alertmanager·기존 Alert Rule 12개는 현재 상태 유지(DECISIONS R-024)  2) 차트 기본 규칙은 Recording 만(알림 0)
# 3) 지우는 지표(apiserver 버킷·Karpenter instance_type 등)를 대시보드·규칙이 쓰지 않음  4) 우리 대시보드가 쓰는 pg: 규칙 이름이 정의돼 있음
# 5) (helm 이 있을 때) 렌더된 기본 규칙에 alert 0 개, 기본 대시보드가 쓰는 Recording 이름이 모두 규칙으로 존재

MON = REPO / "platform" / "monitoring"
RULES_DIR = MON / "config" / "rules"
DASH_DIR = MON / "config" / "dashboards"
EXPECTED_ALERTS = {
    "PGWorkerNotReady", "PGWorkerDown", "PGE2EP95High", "PGWorkerMetricsMissing", "PGHttp5xxRateHigh", "PGPodCrashLooping",
    "PGPodPending", "PGDLQHasMessages", "PGQueueBacklogSustained", "PGPipelineOldestJobAge", "PGPipelineMetricsMissing", "PGAlertPipelineTest",
}
# kube-prometheus-stack 92.14.1 의 기본 규칙 그룹 중 alert 가 들어 있는 것(렌더로 확인). 이것이 켜지면 안 된다.
ALERT_RULE_GROUPS = [
    "alertmanager", "etcd", "configReloaders", "general", "kubeApiserverSlos", "kubeControllerManager", "kubeProxy",
    "kubeSchedulerAlerting", "kubeSchedulerRecording", "kubeStateMetrics", "network", "kubernetesApps", "kubernetesResources",
    "kubernetesStorage", "kubernetesSystem", "nodeExporterAlerting", "prometheus", "prometheusOperator", "windows",
]
_IDENT = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")


def drop_name_patterns(relabelings: list[dict]) -> list[re.Pattern]:
    """metricRelabelings 중 "지표 이름만 보고 지우는" drop 규칙의 정규식. le 같은 다른 라벨을 같이 보는 규칙은 제외한다(이름 전체를 지우지 않는다)."""
    out = []
    for r in relabelings or []:
        if r.get("action") == "drop" and r.get("sourceLabels") == ["__name__"]:
            out.append(re.compile(r["regex"]))
    return out


def dropped_names_used(patterns: list[re.Pattern], texts: dict[str, str]) -> list[str]:
    """texts(파일 이름 → 내용) 안에서 지우는 지표 이름이 쓰인 곳 목록. 식별자 전체가 정규식에 일치할 때만 센다."""
    found = []
    for where, text in texts.items():
        for ident in set(_IDENT.findall(text)):
            if any(p.fullmatch(ident) for p in patterns):
                found.append(f"{where}: {ident}")
    return sorted(found)


def alert_names(doc: dict) -> list[str]:
    return [r["alert"] for g in doc["spec"]["groups"] for r in g["rules"] if "alert" in r]


def record_names(doc: dict) -> set[str]:
    return {r["record"] for g in doc["spec"]["groups"] for r in g["rules"] if "record" in r}


def unknown_pg_rule_names(dashboard_texts: dict[str, str], records: set[str]) -> list[str]:
    """대시보드가 쓰는 pg: 로 시작하는 규칙 이름 중 정의되지 않은 것."""
    bad = []
    for where, text in dashboard_texts.items():
        for name in set(re.findall(r"pg:[a-zA-Z0-9_:]+", text)):
            if name not in records:
                bad.append(f"{where}: {name}")
    return sorted(bad)


def default_rule_gaps(rendered: list[dict]) -> tuple[int, list[str]]:
    """렌더된 차트 매니페스트에서 (기본 PrometheusRule 의 alert 개수, 기본 대시보드가 쓰는데 규칙이 없는 Recording 이름)."""
    records, alerts, used = set(), 0, set()
    for d in rendered:
        if d.get("kind") == "PrometheusRule":
            for g in d["spec"]["groups"]:
                for r in g["rules"]:
                    alerts += "alert" in r
                    if "record" in r:
                        records.add(r["record"])
        elif d.get("kind") == "ConfigMap" and "grafana_dashboard" in (d["metadata"].get("labels") or {}):
            for v in (d.get("data") or {}).values():
                # 규칙 이름 형태: 소문자·밑줄 토큰이 콜론으로 이어진 것(Grafana 변수 datasource:queryparam, 범례 tcp:50 같은 것은 아래에서 제외)
                used |= {m for m in re.findall(r"(?<![A-Za-z0-9_])(?::?[a-zA-Z_][a-zA-Z0-9_]*(?::[a-zA-Z0-9_]+)+)", v)
                         if not re.fullmatch(r"(datasource|tcp|udp):\w+", m)}
    return alerts, sorted(used - records)


PODMONITOR_FILE = MON / "config" / "podmonitors-gitops.yaml"


def podmonitor_gitops_problems(docs: list[dict], dashboard_texts: dict[str, str]) -> tuple[list[str], list[re.Pattern]]:
    """R3-6 PodMonitor 검사. (문제 목록, 지표 이름만 보고 지우는 정규식). 수집 설정만 허용하고, 같은 엔드포인트가 두 번 수집되지 않아야 한다."""
    problems: list[str] = []
    patterns: list[re.Pattern] = []
    seen: set[tuple] = set()
    for d in docs:
        if d.get("kind") != "PodMonitor":
            problems.append(f"podmonitors-gitops.yaml 에 PodMonitor 가 아닌 {d.get('kind')} 가 있다(수집 설정만 허용)")
            continue
        spec = d["spec"]
        ns = tuple(sorted((spec.get("namespaceSelector") or {}).get("matchNames", [])))
        sel = tuple(sorted(((spec.get("selector") or {}).get("matchLabels") or {}).items()))
        if not ns or not sel:
            problems.append(f"PodMonitor {d['metadata']['name']}: namespaceSelector.matchNames 와 selector.matchLabels 가 모두 필요하다(전체 Pod 수집 방지)")
        for ep in spec.get("podMetricsEndpoints", []):
            key = (ns, ep.get("port"), ep.get("path", "/metrics"))
            for other_ns, other_sel, other_port, other_path in seen:
                if set(ns) & set(other_ns) and ep.get("port") == other_port and ep.get("path", "/metrics") == other_path:
                    problems.append(f"PodMonitor {d['metadata']['name']}: 같은 네임스페이스·포트를 다른 PodMonitor 도 긁는다(중복 수집 위험)")
            seen.add((ns, sel, ep.get("port"), ep.get("path", "/metrics")))
            if ep.get("port") != "metrics":
                problems.append(f"PodMonitor {d['metadata']['name']}: 포트 이름이 metrics 가 아니다")
            patterns += drop_name_patterns(ep.get("metricRelabelings"))
    for hit in dropped_names_used(patterns, dashboard_texts):
        problems.append(f"PodMonitor 가 지우는 지표를 대시보드가 쓴다: {hit}")
    return problems, patterns


EXPECTED_DASHBOARDS = {  # 파일 -> (uid, 제목). 2026-12-11 재구성: 폴더 하나, 대시보드 4개
    "overview.json": ("pg-overview", "01 Overview"),
    "inference-autoscaling.json": ("pg-inference-autoscaling", "02 Inference & Autoscaling"),
    "infrastructure.json": ("pg-infrastructure", "03 Infrastructure"),
    "logs.json": ("pg-logs", "04 Logs"),
}
DASH_FOLDER = "Parking Guardian"


def all_dashboard_panels(dash: dict) -> list[dict]:
    out = []
    for p in dash.get("panels", []):
        out.append(p)
        out += p.get("panels", [])
    return out


def dashboard_design_problems() -> list[str]:
    """대시보드 4개 구조: 파일·uid·제목·태그·새로고침·시간 범위, 패널 id 중복 없음, 접힌 Row, 폴더 어노테이션 1개."""
    problems: list[str] = []
    files = {f.name for f in DASH_DIR.glob("*.json")}
    if files != set(EXPECTED_DASHBOARDS):
        problems.append(f"대시보드 JSON 파일이 4개가 아니다: 차이 {sorted(files ^ set(EXPECTED_DASHBOARDS))}")
    for name, (uid, title) in EXPECTED_DASHBOARDS.items():
        f = DASH_DIR / name
        if not f.exists():
            continue
        d = json.loads(f.read_text(encoding="utf-8"))
        if d.get("uid") != uid or d.get("title") != title:
            problems.append(f"{name}: uid/title 이 다르다({d.get('uid')}, {d.get('title')})")
        if d.get("tags") != ["parking-guardian"]:
            problems.append(f"{name}: 태그는 parking-guardian 하나여야 한다({d.get('tags')})")
        if d.get("refresh") != "30s" or (d.get("time") or {}).get("from") != "now-1h":
            problems.append(f"{name}: 새로고침 30s·시간 범위 now-1h 가 아니다")
        if re.search(r"phase|r3|r4", d.get("title", ""), re.I):
            problems.append(f"{name}: 제목에 phase/r3/r4 가 들어 있다")
        ids = [p["id"] for p in all_dashboard_panels(d)]
        if len(ids) != len(set(ids)):
            problems.append(f"{name}: 패널 id 가 중복된다")
        for p in d["panels"]:
            if p["type"] == "row" and p.get("collapsed") and not p.get("panels"):
                problems.append(f"{name}: 접힌 Row '{p['title']}' 에 패널이 없다")
            if p["type"] == "row" and not p.get("collapsed") and p.get("panels"):
                problems.append(f"{name}: 펼친 Row '{p['title']}' 에 중첩 패널이 있다(접힘 상태와 어긋남)")
    uids = [json.loads((DASH_DIR / n).read_text(encoding="utf-8"))["uid"] for n in files & set(EXPECTED_DASHBOARDS)]
    if len(uids) != len(set(uids)):
        problems.append("대시보드 uid 가 중복된다")
    kz = yaml.safe_load((MON / "config" / "kustomization.yaml").read_text(encoding="utf-8"))
    ann = ((kz.get("generatorOptions") or {}).get("annotations") or {}).get("grafana_folder")
    if ann != DASH_FOLDER:
        problems.append(f"grafana_folder 어노테이션이 '{DASH_FOLDER}' 가 아니다({ann})")
    gens = kz.get("configMapGenerator") or []
    if len(gens) != 4 or any("options" in g for g in gens):
        problems.append("configMapGenerator 는 4개여야 하고 개별 폴더 재정의(options)가 없어야 한다")
    return problems


def observability_problems() -> list[str]:
    problems: list[str] = []
    mon = yaml.safe_load((MON / "values.yaml").read_text(encoding="utf-8"))
    # 1) 현재 상태 유지
    if (mon.get("alertmanager") or {}).get("enabled") is not False:
        problems.append("공통 values.yaml 의 alertmanager.enabled 가 false 가 아니다(R-024: 켜는 것은 신규 프로젝트, 환경별 values-<env>.yaml 에서만)")
    for env in ("dev", "prod"):
        f = MON / f"values-{env}.yaml"
        on = f.is_file() and ((yaml.safe_load(f.read_text(encoding="utf-8")) or {}).get("alertmanager") or {}).get("enabled") is True
        if on != (env in SLACK_ENVS):
            problems.append(f"values-{env}.yaml 의 alertmanager.enabled 가 SLACK_ENVS 와 맞지 않는다(켜는 환경에는 Slack ExternalSecret 도 있어야 한다)")
    names = []
    for f in sorted(RULES_DIR.glob("pg-alert*.yaml")):
        names += alert_names(yaml.safe_load(f.read_text(encoding="utf-8")))
    if set(names) != EXPECTED_ALERTS or len(names) != len(EXPECTED_ALERTS):
        problems.append(f"기존 Alert Rule 12개가 달라졌다(R-024: PG 에서 수정·추가·삭제하지 않는다): 차이 {sorted(set(names) ^ EXPECTED_ALERTS)}")
    # 2) 기본 규칙은 Recording 만
    dr = mon.get("defaultRules") or {}
    if dr.get("create"):
        on = [g for g in ALERT_RULE_GROUPS if (dr.get("rules") or {}).get(g, True) is not False]
        if on:
            problems.append(f"defaultRules 의 알림 그룹이 켜져 있거나 지정되지 않았다(차트 기본값은 켜짐): {on}")
    # 3) 지우는 지표를 우리 파일이 쓰는지
    own = {str(f.relative_to(REPO)): f.read_text(encoding="utf-8") for f in list(DASH_DIR.glob("*.json")) + list(RULES_DIR.glob("*.yaml"))}
    api_patterns = drop_name_patterns(((mon.get("kubeApiServer") or {}).get("serviceMonitor") or {}).get("metricRelabelings"))
    karp = yaml.safe_load((REPO / "platform" / "karpenter" / "values.yaml").read_text(encoding="utf-8"))
    karp_patterns = drop_name_patterns(((karp.get("serviceMonitor") or {}).get("metricRelabelings")))
    pm_docs = [d for d in yaml.safe_load_all(PODMONITOR_FILE.read_text(encoding="utf-8")) if d] if PODMONITOR_FILE.exists() else []
    pm_problems, pm_patterns = podmonitor_gitops_problems(pm_docs, {k: v for k, v in own.items() if k.endswith(".json") or k.endswith(".yaml")})
    problems += pm_problems
    problems += dashboard_design_problems()
    # 지표 이름만으로는 어느 job 의 것인지 구분할 수 없다. apiserver·Karpenter 의 drop 규칙은 해당 지표를 쓰는 대시보드에만 적용하고,
    # Argo CD·ESO 대시보드(gitops-secrets.json)는 위 PodMonitor 의 자체 규칙으로만 검사한다(같은 이름의 controller_runtime_* 가 ESO 에서는 유지되므로).
    own_without_gitops = {k: v for k, v in own.items() if not k.endswith("gitops-secrets.json")}
    for hit in dropped_names_used(api_patterns + karp_patterns, own_without_gitops):
        problems.append(f"지우는 지표를 쓰고 있다: {hit}")
    # 4) 우리 대시보드의 pg: 규칙 이름
    rec = record_names(yaml.safe_load((RULES_DIR / "pg-recording.yaml").read_text(encoding="utf-8")))
    if alert_names(yaml.safe_load((RULES_DIR / "pg-recording.yaml").read_text(encoding="utf-8"))):
        problems.append("pg-recording.yaml 에 alert 가 있다(알림 규칙은 신규 프로젝트 소관)")
    for bad in unknown_pg_rule_names({k: v for k, v in own.items() if k.endswith(".json")}, rec):
        problems.append(f"대시보드가 정의되지 않은 규칙 이름을 쓴다: {bad}")
    return problems


# --- 로깅 R4 (Loki, Alloy) --------------------------------------------------------------------------------------------------
LOKI_DIR = REPO / "platform" / "loki"
ALLOY_CFG_DIR = MON / "config" / "alloy"
LOG_ENV = {  # 환경별 계획값(R4_PLAN §15): (일반 보존, warn·error 보존, PVC)
    "dev": ("168h", "336h", "5Gi"),
    "prod": ("720h", "2160h", "10Gi"),
}
LABEL_ALLOW = {"namespace", "app", "container", "level"}
LABEL_FORBIDDEN = {"job_id", "event_id", "session_id", "request_id", "machine_id", "command_id", "pod", "node"}
LOKI_TENANT = "pg"
BUCKET_OK = re.compile(r"pg-(dev|prod)-loki-(\d{12}|REPLACE_ME)")


def strip_alloy_comments(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.strip().startswith("//"))


def alloy_config_problems(name: str, text: str) -> list[str]:
    """Alloy 설정 한 파일: 인덱스 라벨 허용 목록, 테넌트, 재시도, 실험 기능(WAL) 미사용."""
    body = strip_alloy_comments(text)
    problems: list[str] = []
    keeps = re.findall(r"stage\.label_keep\s*\{[^}]*?values\s*=\s*\[([^\]]*)\]", body)
    if not keeps:
        problems.append(f"{name}: stage.label_keep 이 없다(허용 목록 밖의 라벨이 새어 나갈 수 있다)")
    for k in keeps:
        extra = set(re.findall(r'"([^"]+)"', k)) - LABEL_ALLOW
        if extra:
            problems.append(f"{name}: label_keep 이 허용 목록 밖의 라벨을 둔다: {sorted(extra)}")
    for block in re.findall(r"stage\.(?:labels|static_labels)\s*\{\s*values\s*=\s*\{([^}]*)\}", body):
        keys = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*=", block))
        if keys & LABEL_FORBIDDEN:
            problems.append(f"{name}: 라벨로 쓰면 안 되는 이름: {sorted(keys & LABEL_FORBIDDEN)}(카디널리티 폭증, structured metadata 로 둔다)")
        if keys - LABEL_ALLOW:
            problems.append(f"{name}: 허용 목록 밖의 라벨: {sorted(keys - LABEL_ALLOW)}")
    tenants = re.findall(r'tenant_id\s*=\s*"([^"]*)"', body)
    if not tenants or set(tenants) != {LOKI_TENANT}:
        problems.append(f"{name}: loki.write 의 tenant_id 가 {LOKI_TENANT} 가 아니다: {tenants}")
    if not re.search(r"max_backoff_retries\s*=\s*0\b", body):
        problems.append(f"{name}: max_backoff_retries = 0(무제한 재시도, 결정 §18)이 아니다")
    if re.search(r"^\s*wal\s*\{", body, re.M):
        problems.append(f"{name}: loki.write 의 실험적 wal 기능을 쓴다(결정 §18: 쓰지 않는다)")
    return problems


def loki_config_problems(env: str, common: dict, per_env: dict, grafana: dict) -> list[str]:
    """Loki 값(공통 + 환경), Grafana 값: 비공개 구성, 인증·테넌트, 보존, PVC 보존 정책, 버킷 이름."""
    problems: list[str] = []
    loki = common.get("loki") or {}
    sb = common.get("singleBinary") or {}
    if loki.get("auth_enabled") is not True:
        problems.append("loki.auth_enabled 가 true 가 아니다(테넌트 pg 전제)")
    if (common.get("gateway") or {}).get("enabled") is not False:
        problems.append("gateway.enabled 가 false 가 아니다(외부로 노출되는 컴포넌트를 만들지 않는다)")
    if (common.get("ingress") or {}).get("enabled") is not False:
        problems.append("ingress.enabled 가 false 가 아니다(Loki 는 외부에 공개하지 않는다)")
    if (sb.get("service") or {}).get("type") not in (None, "ClusterIP"):
        problems.append(f"singleBinary.service.type 이 ClusterIP 가 아니다: {sb['service']['type']}")
    if sb.get("replicas") != 1:
        problems.append("singleBinary.replicas 가 1 이 아니다")
    pers = sb.get("persistence") or {}
    if not (pers.get("enableStatefulSetAutoDeletePVC") is True and pers.get("whenDeleted") == "Retain" and pers.get("whenScaled") == "Retain"):
        problems.append("Loki PVC 보존 정책이 whenDeleted/whenScaled=Retain(+ enableStatefulSetAutoDeletePVC=true)이 아니다(결정 §18)")
    comp = loki.get("compactor") or {}
    if not (comp.get("retention_enabled") is True and comp.get("delete_request_store") == "s3"):
        problems.append("compactor.retention_enabled=true 와 delete_request_store=s3 가 필요하다(보존 삭제)")
    if (loki.get("limits_config") or {}).get("discover_log_levels") is not False:
        problems.append("limits_config.discover_log_levels 가 false 가 아니다(Alloy 가 level 을 정한다)")
    if (loki.get("limits_config") or {}).get("discover_service_name") != []:
        problems.append("limits_config.discover_service_name 이 [] 가 아니다(Loki 가 service_name 라벨을 자동으로 추가해 인덱스 라벨이 5개가 된다)")
    if not (loki.get("ingester") or {}).get("wal", {}).get("flush_on_shutdown"):
        problems.append("ingester.wal.flush_on_shutdown 이 true 가 아니다(롤링 재시작에서 로그 보호)")
    # 환경 값
    want_days, want_alert, want_pvc = LOG_ENV[env]
    lim = (per_env.get("loki") or {}).get("limits_config") or {}
    if lim.get("retention_period") != want_days:
        problems.append(f"values-{env}.yaml retention_period 가 {want_days} 가 아니다: {lim.get('retention_period')}")
    streams = lim.get("retention_stream") or []
    if not (len(streams) == 1 and streams[0].get("period") == want_alert and streams[0].get("selector") == '{level=~"warn|error"}' and streams[0].get("priority") == 10):
        problems.append(f"values-{env}.yaml retention_stream 이 warn|error {want_alert}(priority 10) 하나가 아니다: {streams}")
    if ((per_env.get("singleBinary") or {}).get("persistence") or {}).get("size") != want_pvc:
        problems.append(f"values-{env}.yaml PVC 크기가 {want_pvc} 가 아니다")
    buckets = ((((per_env.get("loki") or {}).get("storage")) or {}).get("bucketNames")) or {}
    names = {buckets.get("chunks"), buckets.get("ruler"), buckets.get("admin")}
    if len(names) != 1 or not all(isinstance(n, str) and BUCKET_OK.fullmatch(n) and n.startswith(f"pg-{env}-loki-") for n in names):
        problems.append(f"values-{env}.yaml 버킷 이름이 pg-{env}-loki-<계정ID 12자리 또는 REPLACE_ME> 하나가 아니다: {sorted(map(str, names))}")
    # 실제 배포되는 dev 는 자리표시자가 남으면 안 된다(Terraform 출력으로 채운 값). prod 는 아직 배포하지 않아 REPLACE_ME 를 허용한다
    if env == "dev" and any(isinstance(n, str) and "REPLACE_ME" in n for n in names):
        problems.append("values-dev.yaml 에 REPLACE_ME 가 남아 있다(scripts/export-loki-values.py --env dev 로 채운다)")
    # Grafana
    g = grafana.get("grafana") or {}
    res = g.get("resources") or {}
    if (res.get("requests") or {}).get("memory") != "384Mi" or (res.get("limits") or {}).get("memory") != "768Mi":
        problems.append("Grafana 메모리가 요청 384Mi / 상한 768Mi 가 아니다(결정 §18)")
    ds = [d for d in (g.get("additionalDataSources") or []) if d.get("type") == "loki"]
    if len(ds) != 1:
        problems.append("Grafana 에 Loki 데이터소스가 하나가 아니다")
    else:
        d = ds[0]
        if (d.get("jsonData") or {}).get("httpHeaderName1") != "X-Scope-OrgID" or (d.get("secureJsonData") or {}).get("httpHeaderValue1") != LOKI_TENANT:
            problems.append(f"Grafana Loki 데이터소스의 테넌트 헤더가 X-Scope-OrgID: {LOKI_TENANT} 가 아니다")
        if not str(d.get("url", "")).startswith("http://loki.monitoring.svc"):
            problems.append(f"Grafana Loki 데이터소스 URL 이 클러스터 내부 주소가 아니다: {d.get('url')}")
    return problems


def loki_exposure_problems(files: dict[str, str]) -> list[str]:
    """저장소의 쿠버네티스 매니페스트 중 Loki·Alloy 를 외부로 내보내는 Ingress / LoadBalancer / NodePort 가 있는지."""
    problems = []
    for name, text in files.items():
        try:
            docs = [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]
        except yaml.YAMLError:
            continue
        for d in docs:
            kind, meta = d.get("kind"), d.get("metadata") or {}
            blob = yaml.safe_dump(d)
            about = re.search(r"\b(loki|alloy)\b", blob, re.I) is not None
            if kind == "Ingress" and about:
                problems.append(f"{name}: Loki·Alloy 를 가리키는 Ingress {meta.get('name')} 가 있다(비공개 원칙)")
            if kind == "Service" and about and (d.get("spec") or {}).get("type") in ("LoadBalancer", "NodePort"):
                problems.append(f"{name}: Service {meta.get('name')} 가 {(d['spec'])['type']} 이다(비공개 원칙)")
    return problems


def logging_problems() -> list[str]:
    problems: list[str] = []
    common = yaml.safe_load((LOKI_DIR / "values.yaml").read_text(encoding="utf-8"))
    grafana = yaml.safe_load((MON / "values.yaml").read_text(encoding="utf-8"))
    for env in ENVS:
        per_env = yaml.safe_load((LOKI_DIR / f"values-{env}.yaml").read_text(encoding="utf-8"))
        problems += loki_config_problems(env, common, per_env, grafana)
    alloy_files = sorted(ALLOY_CFG_DIR.glob("*.alloy"))
    if len(alloy_files) != 2:
        problems.append(f"Alloy 설정 파일이 config.alloy, events.alloy 두 개가 아니다: {[f.name for f in alloy_files]}")
    for f in alloy_files:
        problems += alloy_config_problems(f.name, f.read_text(encoding="utf-8"))
    manifests = {}
    for base in ("apps", "platform", "argocd"):
        for f in (REPO / base).rglob("*.yaml"):
            if "values" in f.name:
                continue
            manifests[str(f.relative_to(REPO)).replace("\\", "/")] = f.read_text(encoding="utf-8")
    problems += loki_exposure_problems(manifests)
    # Alloy ServiceMonitor 가 지우는 지표를 우리 대시보드가 쓰는지
    patterns = []
    for name in ("values.yaml", "values-events.yaml"):
        av = yaml.safe_load((REPO / "platform" / "alloy" / name).read_text(encoding="utf-8"))
        patterns += drop_name_patterns((av.get("serviceMonitor") or {}).get("metricRelabelings"))
    dash = {str(f.relative_to(REPO)): f.read_text(encoding="utf-8") for f in DASH_DIR.glob("*.json")}
    for hit in dropped_names_used(patterns, {k: v for k, v in dash.items() if "logs" in k}):
        problems.append(f"Alloy 가 지우는 지표를 로그 대시보드가 쓴다: {hit}")
    return problems


def default_dashboard_problems() -> tuple[list[str], bool]:
    """helm 으로 monitoring 차트를 렌더해 기본 규칙 alert 0 개·기본 대시보드 규칙 이름 충족을 본다. (문제, 검사 수행 여부)"""
    helm = shutil.which("helm")
    app = (REPO / "argocd" / "envs" / "dev" / "apps" / "monitoring.yaml").read_text(encoding="utf-8")
    ver = re.search(r"targetRevision:\s*(\d+\.\d+\.\d+)", app)
    if not helm or not ver:
        return [], False
    r = subprocess.run([helm, "template", "monitoring", "prometheus-community/kube-prometheus-stack", "--version", ver.group(1), "-n", "monitoring",
                        "-f", str(MON / "values.yaml")], capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        return [], False  # 차트 저장소가 없으면(오프라인·CI) 건너뛴다
    alerts, missing = default_rule_gaps([d for d in yaml.safe_load_all(r.stdout) if d])
    problems = []
    if alerts:
        problems.append(f"렌더된 기본 PrometheusRule 에 alert 가 {alerts}개 있다(Recording 만 켜야 한다)")
    if missing:
        problems.append(f"기본 대시보드가 쓰는데 규칙이 없는 이름: {missing[:6]}{' ...' if len(missing) > 6 else ''}")
    return problems, True


def check_observability() -> None:
    print("\n=== 관측성(R3) ===")
    probs = observability_problems()
    check(not probs, "Alertmanager·Alert Rule 12개 유지, 기본 규칙 Recording 만, 지우는 지표 미사용, pg: 규칙 이름 정의됨")
    for p in probs:
        check(False, p)
    probs = logging_problems()
    check(not probs, "로깅(R4): Loki 비공개·테넌트 pg·환경별 보존/PVC·Retain, Alloy 라벨 허용 목록·WAL 미사용, Grafana 384/768Mi")
    for p in probs:
        check(False, p)
    probs, ran = default_dashboard_problems()
    if ran:
        check(not probs, "기본 규칙 alert 0 개, 기본 대시보드가 쓰는 Recording 규칙 이름이 모두 존재")
        for p in probs:
            check(False, p)
    else:
        print("  skip  helm/차트 저장소가 없어 기본 규칙·기본 대시보드 렌더 검사를 건너뜀(helm repo add prometheus-community 필요)")


# --- 렌더링 ----------------------------------------------------------------------------------------------------------

def render(env: str) -> tuple[list[dict], str, bool]:
    """(오브젝트 목록, YAML 텍스트, 가짜 config.env 를 썼는가). 저장소는 바꾸지 않는다(임시 복사본에서 렌더링)."""
    kubectl = shutil.which("kubectl")
    if not kubectl:
        sys.exit("kubectl 이 없다(kubectl kustomize 를 쓴다)")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "parking-guardian"
        shutil.copytree(APP_DIR, work)
        config = work / "overlays" / env / "env" / "config.env"
        faked = not config.exists()
        if faked:
            lines = []
            for raw in (work / "config.env.example").read_text(encoding="utf-8").splitlines():
                if not raw.strip() or raw.lstrip().startswith("#"):
                    continue
                lines.append(raw.split("  #")[0].rstrip())  # 줄 끝 설명(두 칸 + #)을 뗀다. dotenv 는 인라인 주석을 몰라서 값에 섞인다
            config.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        result = subprocess.run([kubectl, "kustomize", str(work / "overlays" / env)], capture_output=True, text=True, encoding="utf-8")
        if result.returncode != 0:
            check(False, f"[{env}] kubectl kustomize 실패:\n{result.stderr.strip()[:1500]}")
            return [], "", faked
        text = result.stdout
    objs = [d for d in yaml.safe_load_all(text) if d]
    return objs, text, faked


# --- R6-4 최종 Worker 구성(ONNX 단일) -----------------------------------------------------------------------------------

def worker_final_problems(objs: list[dict]) -> list[str]:
    """inference-worker 가 R6-3 에서 확정한 ONNX 구성인지 본다(PyTorch·실험 저장소 잔재, 모델 접두어, 설정, 리소스).
    값을 바꾸는 변경은 이 검사를 함께 바꿔야 통과한다 = 리뷰 대상이 된다."""
    problems = []
    dep = next((o for o in objs if o.get("kind") == "Deployment" and o["metadata"]["name"] == "inference-worker"), None)
    if dep is None:
        return ["inference-worker Deployment 가 없다"]
    spec = dep["spec"]["template"]["spec"]
    main = next(c for c in spec["containers"] if c["name"] == "inference-worker")
    repo = main["image"].rsplit(":", 1)[0]
    if not repo.endswith("/parking-guardian/inference-worker"):
        problems.append(f"Worker 이미지 저장소가 .../parking-guardian/inference-worker 가 아니다(실험용 -onnx 저장소 금지): {main['image']}")
    init = next(c for c in spec["initContainers"] if c["name"] == "fetch-models")
    args = "".join(init["args"])
    if "${MODEL_VERSION}-onnx/" not in args or "/models/onnx/" not in args:
        problems.append("fetch-models 가 ONNX 모델 접두어(<MODEL_VERSION>-onnx/ → /models/onnx/)를 받지 않는다")
    if '${MODEL_VERSION}/"' in args:
        problems.append("fetch-models 가 PyTorch 모델 접두어(<MODEL_VERSION>/)를 받는다")
    want_init = {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"memory": "512Mi"}}
    if init.get("resources") != want_init:
        problems.append(f"fetch-models 리소스가 R6-3 확정값 {want_init} 이 아니다: {init.get('resources')}")
    res = main.get("resources", {})
    if res.get("requests") != {"cpu": "1000m", "memory": "1.5Gi"} or res.get("limits") != {"memory": "2Gi"}:
        problems.append(f"Worker 리소스가 R6-3 확정값(request cpu 1000m·memory 1.5Gi, limit memory 2Gi, CPU limit 없음)이 아니다: {res}")
    cfgs = [o for o in objs if o.get("kind") == "ConfigMap" and o["metadata"]["name"].startswith("inference-worker-config")]
    data = cfgs[0].get("data", {}) if len(cfgs) == 1 else {}
    if len(cfgs) != 1 or data.get("INFERENCE_BACKEND") != "onnx" or data.get("ONNX_NUM_THREADS") != "1":
        problems.append(f"inference-worker-config 가 INFERENCE_BACKEND=onnx, ONNX_NUM_THREADS=1 이 아니다: {data}")
    if any("TORCH" in k or "YOLOV5" in k for k in data):
        problems.append("inference-worker-config 에 PyTorch 용 키(TORCH_*, YOLOV5_*)가 남아 있다")
    if dep["spec"]["template"]["metadata"].get("annotations", {}).get("pg/inference-backend"):
        problems.append("실험용 Pod 어노테이션 pg/inference-backend 가 남아 있다")
    return problems


# --- 환경별 검사 -------------------------------------------------------------------------------------------------------

def check_env(env: str, show: bool) -> None:
    print(f"\n=== {env} ===")
    objs, text, faked = render(env)
    if not objs:
        return
    if show:
        print(text)
    check(True, f"렌더링 성공 (리소스 {len(objs)}개)" + (" — config.env.example 의 가짜 값으로(구조 검증)" if faked else ""))
    idx = index(objs)
    cms = config_maps(objs)
    cm = {base_name(k): v for k, v in cms.items()}
    backend_cfg, worker_cfg = cm.get("backend-config", {}), cm.get("inference-worker-config", {})

    print("[1] 자리표시자·이미지")
    left = leftover_placeholders(text)
    check(not left, f"자리표시자가 남지 않았다{' — 남음: ' + ', '.join(left) if left else ''}")
    for kind, name in (("Deployment", "backend"), ("Deployment", "frontend"), ("Deployment", "inference-worker"), ("Deployment", "relay"), ("Job", "backend-migrate")):
        o = idx.get((kind, name))
        if not o:
            check(False, f"{kind} {name} 가 없다")
            continue
        main = [c for c in o["spec"]["template"]["spec"]["containers"]][0]
        image = main["image"]
        check(".dkr.ecr." in image and not image.endswith(":placeholder"), f"{name} 이미지가 ECR 주소이고 placeholder 가 아니다")
        tag = image.rsplit(":", 1)[-1]
        if env == "dev":   # prod 는 인프라를 만들지 않아 태그가 unset 인 것이 정상이다(렌더 검증 전용)
            check(re.fullmatch(r"[0-9a-f]{7,40}", tag) is not None, f"{name} 이미지 태그가 CI 가 갱신한 커밋 해시 형식이다({tag})")

    print("[2] Phase 1 잔재")
    check(not any(o["metadata"]["name"] == "inference" for o in objs), "inference 리소스가 없다")
    check("INFERENCE_URL" not in text, "INFERENCE_URL 이 없다")
    check("INFERENCE_BACKEND" not in backend_cfg, "backend-config 에 INFERENCE_BACKEND 가 없다(api 이미지 ENV 의 none 을 덮지 않는다)")
    check(worker_cfg.get("INFERENCE_BACKEND") == "onnx", f"inference-worker-config INFERENCE_BACKEND 가 onnx 다 ({worker_cfg.get('INFERENCE_BACKEND')})")
    probs = worker_final_problems(objs)
    for p in probs:
        check(False, p)
    check(not probs, "inference-worker: ONNX 단일 구성(저장소·모델 접두어·설정·Worker/init 리소스가 R6-3 확정값, PyTorch 잔재 없음)")
    check("inference-worker-onnx" not in text and "experiment-onnx" not in text, "실험용 inference-worker-onnx 저장소·experiment-onnx 잔재가 렌더에 없다")

    print("[3] 참조 무결성·비밀")
    problems = reference_problems(objs)
    for p in problems:
        check(False, p)
    check(not problems, "ConfigMap / Secret / ServiceAccount 참조가 모두 렌더링 결과 안에 있다")
    check(not any(o["kind"] == "Secret" for o in objs), "kind: Secret 이 렌더링 결과에 없다(비밀은 ESO 가 만든다)")
    pipeline = secrets_provided(objs).get("pipeline-secrets", set())
    check(pipeline == {"DB_USER", "DB_PASSWORD"}, "pipeline-secrets 는 DB 계정 2개뿐이다(Worker·Relay 최소 권한)")
    for name in ("inference-worker", "relay"):
        refs = [s["secretRef"]["name"] for c in containers_of(idx[("Deployment", name)]) for s in c.get("envFrom", []) if "secretRef" in s]
        check(refs == ["pipeline-secrets"], f"{name} 는 pipeline-secrets 만 쓴다 ({refs})")
    worker_env_order = [s.get("configMapRef", {}).get("name") for s in idx[("Deployment", "inference-worker")]["spec"]["template"]["spec"]["containers"][0]["envFrom"]]
    check([base_name(n) for n in worker_env_order if n].index("inference-worker-config") > [base_name(n) for n in worker_env_order if n].index("backend-config"),
          "inference-worker 의 envFrom 에서 inference-worker-config 가 backend-config 뒤에 온다(같은 키는 뒤가 이긴다)")

    print("[4] sync-wave")
    wp = hpa_wave_problems(objs)
    for p in wp:
        check(False, p)
    check(not wp, "HPA 가 대상 Deployment 보다 늦은 wave 다")
    w = {n: wave(idx[k]) for n, k in (("migrate", ("Job", "backend-migrate")), ("backend", ("Deployment", "backend")),
                                       ("inference-worker", ("Deployment", "inference-worker")), ("relay", ("Deployment", "relay")),
                                       ("keda", ("ScaledObject", "inference-worker")))}
    check(w["migrate"] < w["backend"] < w["inference-worker"] == w["relay"] < w["keda"], f"순서: 마이그레이션 < backend < inference-worker=relay < KEDA ({w})")
    worker_dep = idx[("Deployment", "inference-worker")]
    check(worker_dep["spec"].get("replicas") == 0, "inference-worker Deployment 는 replicas: 0 으로 만들어진다(이후 개수는 KEDA 가 정한다)")

    print(f"[5] {env} 설계값")
    hpa = idx[("HorizontalPodAutoscaler", "backend")]["spec"]
    fe = idx[("Deployment", "frontend")]["spec"]["replicas"]
    so = idx[("ScaledObject", "inference-worker")]["spec"]
    pdbs = {o["metadata"]["name"] for o in objs if o["kind"] == "PodDisruptionBudget"}
    spread = {n: idx[("Deployment", n)]["spec"]["template"]["spec"]["topologySpreadConstraints"][0]["whenUnsatisfiable"] for n in ("backend", "frontend", "inference-worker")}
    if env == "dev":
        check((hpa["minReplicas"], hpa["maxReplicas"]) == (1, 2), f"backend HPA 1~2 (dev: 비용 절감, 설계 초기값) ({hpa['minReplicas']}~{hpa['maxReplicas']})")
        check(fe == 1, f"frontend replicas 1 (dev: 비용 절감, 설계 초기값) ({fe})")
        check(not pdbs, f"PDB 없음(Pod 1개라 드레인을 막지 않게) ({sorted(pdbs)})")
        check(all(v == "ScheduleAnyway" for v in spread.values()), f"AZ 분산은 '가능하면'(ScheduleAnyway) ({spread})")
        check(backend_cfg.get("SEED_DEMO_DATA") == "1", "SEED_DEMO_DATA=1")
        check((so["minReplicaCount"], so["maxReplicaCount"]) == (0, 3), f"Worker KEDA 0~3 ({so['minReplicaCount']}~{so['maxReplicaCount']})")
    else:
        check((hpa["minReplicas"], hpa["maxReplicas"]) == (2, 4), f"backend HPA 2~4 ({hpa['minReplicas']}~{hpa['maxReplicas']})")
        check(fe == 2, f"frontend replicas 2 ({fe})")
        check(pdbs == {"backend", "frontend", "inference-worker"}, f"PDB backend, frontend, inference-worker ({sorted(pdbs)})")
        check(all(v == "DoNotSchedule" for v in spread.values()), f"AZ 분산 필수(DoNotSchedule) ({spread})")
        check(backend_cfg.get("SEED_DEMO_DATA") == "0", "SEED_DEMO_DATA=0 (prod 에 데모 데이터 없음)")
        check((so["minReplicaCount"], so["maxReplicaCount"]) == (2, 3), f"Worker KEDA 2~3 ({so['minReplicaCount']}~{so['maxReplicaCount']})")
        check(so["fallback"]["replicas"] == so["minReplicaCount"], f"Worker KEDA fallback.replicas 가 최소와 같다 ({so['fallback']['replicas']})")

    print("[6] Probe·종료 순서·nginx·Ingress")
    def probes(name: str) -> set[str]:
        c = idx[("Deployment", name)]["spec"]["template"]["spec"]["containers"][0]
        return {k.replace("Probe", "") for k in c if k.endswith("Probe")}
    check(probes("backend") == {"startup", "readiness", "liveness"}, f"backend probe {sorted(probes('backend'))}")
    check({"readiness", "liveness"} <= probes("frontend"), f"frontend probe {sorted(probes('frontend'))}")
    check({"startup", "readiness", "liveness"} <= probes("inference-worker") and {"startup", "readiness", "liveness"} <= probes("relay"), "inference-worker, relay 에 startup·readiness·liveness probe")
    for name, ready_max, live_max in (("inference-worker", 90, 180), ("relay", 60, 120)):
        c = idx[("Deployment", name)]["spec"]["template"]["spec"]["containers"][0]
        found = health_probe_problems(c, ready_max, live_max)
        check(not found, f"{name} 파일 신호 Probe 가 설계와 같다{' — ' + '; '.join(found) if found else ''}")
    for name in ("backend", "frontend"):
        c = idx[("Deployment", name)]["spec"]["template"]["spec"]["containers"][0]
        check("preStop" in c.get("lifecycle", {}), f"{name} 에 preStop(ALB 타깃 해제를 기다린다)")
    nginx = next((v["nginx.conf"] for k, v in cms.items() if base_name(k) == "frontend-nginx"), "")
    nginx_code = "\n".join(l for l in nginx.splitlines() if not l.strip().startswith("#"))  # 설명 주석은 뺀다
    check("location /assets/" in nginx_code and "/static/" not in nginx_code, "nginx 가 Vite 경로 /assets/ 를 캐시한다(옛 /static/ 아님)")
    check("location = /healthz" in nginx and "try_files $uri /index.html" in nginx, "nginx 에 /healthz 와 SPA 라우팅(try_files)이 있다")
    ing = idx[("Ingress", "parking-guardian")]
    ann = ing["metadata"]["annotations"]
    check(ann["alb.ingress.kubernetes.io/load-balancer-name"] == backend_cfg.get("ALB_NAME"), "ALB 이름이 config.env ALB_NAME 과 같다(infra dns-record 가 이 이름으로 조회)")
    check(ing["spec"]["rules"][0]["host"] == backend_cfg.get("APP_HOST"), "Ingress host 가 APP_HOST 와 같다")
    attr = ann["alb.ingress.kubernetes.io/load-balancer-attributes"]
    check(attr.endswith("access_logs.s3.bucket=" + backend_cfg.get("ALB_LOGS_BUCKET", "?")), "ALB 로그 버킷이 ALB_LOGS_BUCKET 과 같다")
    prefix = f"pg-{env}"  # infra 의 이름 접두어 규칙(name_prefix). 비밀 이름, ALB 이름이 이 접두어를 쓴다
    if not faked:
        check(backend_cfg.get("ALB_NAME") == prefix and backend_cfg.get("SECRET_NAME_APP") == f"{prefix}/app",
              f"config.env 의 ALB_NAME, SECRET_NAME_APP 이 접두어 {prefix} 규칙과 같다")
    mp = monitoring_problems(env, prefix)
    for p in mp:
        check(False, p)
    check(not mp, f"monitoring overlay: Grafana 비밀 이름이 {prefix}/grafana 이고 Slack ExternalSecret 이 " + (f"{prefix}/slack 이다" if env in SLACK_ENVS else "없다"))
    mon_objs = [d for d in yaml.safe_load_all(subprocess.run([shutil.which("kubectl"), "kustomize", str(MON / "overlays" / env)],
                                                             capture_output=True, text=True, encoding="utf-8").stdout) if d]
    iop = incidentops_monitoring_problems(env, mon_objs)
    for p in iop:
        check(False, p)
    check(not iop, f"monitoring: 기존 PG 규칙의 조건·임계값·for 는 공통과 같고, IncidentOps 라벨·null 경로는 " + ("dev 에만 있다" if env in INCIDENTOPS_ENVS else "없다"))
    print("[7] Argo CD 앱")
    ap = argocd_problems(env)
    for p in ap:
        check(False, p)
    check(not ap, f"argocd/envs/{env} 의 앱 5개가 이 환경의 경로를 가리키고 inference-worker replicas 를 무시한다")
    sc = [o for o in objs if o["kind"] == "ScaledObject"]
    clash = [h["metadata"]["name"] for h in objs if h["kind"] == "HorizontalPodAutoscaler" and h["spec"]["scaleTargetRef"]["name"] in {s["spec"]["scaleTargetRef"]["name"] for s in sc}]
    check(not clash, f"KEDA 대상 Deployment 에 별도 HPA 가 없다(충돌) {clash}")
    print("[8] 노드 분리·Karpenter")
    pp = placement_problems(objs)
    for p in pp:
        check(False, p)
    check(not pp, "모든 Pod(Deployment, Job)가 자기 NodePool 로만 가고(nodeAffinity) taint 를 통과(toleration)한다: inference-worker → inference, 나머지 → general")
    worker_spec = idx[("Deployment", "inference-worker")]["spec"]
    worker_cpu = k8s_quantity_to_cpu(worker_spec["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"])
    kp = karpenter_problems(env, prefix, so["maxReplicaCount"], worker_cpu, worker_spec["strategy"]["rollingUpdate"], objs)
    for p in kp:
        check(False, p)
    check(not kp, f"Karpenter 설정이 설계와 같다(탐색 태그·프로파일 {prefix}, AMI 고정, On-Demand, Inference 단일 유형, 한도 >= KEDA max + surge, WhenEmpty)")
    tp = test_pod_problems()
    for p in tp:
        check(False, p)
    check(not tp, "단계 1 검증용 테스트 Pod(tests/test-nodes.yaml)가 각 NodePool 을 정확히 겨냥한다")
    so_params = so["triggers"][0]["metadata"]
    check(so_params.get("scaleOnInFlight") == "true", f"KEDA scaleOnInFlight 가 명시적으로 true 다({so_params.get('scaleOnInFlight')})")
    accounts = set(re.findall(r"\b\d{12}\b", text))
    check(len(accounts) <= 1, f"렌더링 결과의 12자리 계정 ID 가 한 종류뿐이다({len(accounts)}종류) — 다른 계정 값이 섞이지 않았다")


def check_repo_secrets() -> None:
    print("\n=== 저장소 비밀 스캔 (공개 저장소) ===")
    findings = []
    files = tracked_and_new_files()
    for path in files:
        if path.suffix in SCAN_SKIP_SUFFIX or any(part in SCAN_SKIP_DIRS for part in path.relative_to(REPO).parts):
            continue
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        findings += secret_findings(text, str(path.relative_to(REPO)).replace("\\", "/"))
    for path in files:  # JSON(대시보드)은 키·웹훅·JWT 형태만 본다
        if path.suffix == ".json" and path.exists():
            findings += [f for f in secret_findings(path.read_text(encoding="utf-8"), str(path.relative_to(REPO))) if "값 할당" not in f]
    for f in findings:
        check(False, f)
    check(not findings, f"자격 증명처럼 보이는 값이 없다 (검사한 파일 {len(files)}개)")
    tracked_env = [p for p in files if p.name == ".env" or p.suffix in (".pem", ".key") or p.name.startswith("kubeconfig")]
    check(not tracked_env, "커밋 후보에 .env, 키 파일, kubeconfig 가 없다")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", choices=ENVS, help="한 환경만 (기본: 모두)")
    parser.add_argument("--print", action="store_true", help="렌더링 결과 YAML 도 출력")
    parser.add_argument("--no-secret-scan", action="store_true", help="저장소 비밀 스캔을 건너뛴다")
    args = parser.parse_args()
    for env in ([args.env] if args.env else ENVS):
        check_env(env, args.print)
    if not args.env:
        check_observability()
    if not args.no_secret_scan:
        check_repo_secrets()
    print()
    if failures:
        print(f"실패 {len(failures)}건")
        sys.exit(1)
    print("모든 검사 통과")


if __name__ == "__main__":
    main()
