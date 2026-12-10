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
"""
from __future__ import annotations

import argparse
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
            if path and not (REPO / path).is_dir():
                problems.append(f"{f.name}: path {path} 가 저장소에 없다")
            for vf in s.get("helm", {}).get("valueFiles", []):
                if vf.startswith("$values/") and not (REPO / vf.removeprefix("$values/")).is_file():
                    problems.append(f"{f.name}: valueFile {vf} 가 저장소에 없다")
    expected = {"platform", "keda", "monitoring", "monitoring-config", "parking-guardian"}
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
    mc = apps.get("monitoring-config")
    if mc and mc["spec"]["source"]["path"] != f"platform/monitoring/overlays/{env}":
        problems.append(f"monitoring-config 앱이 overlays/{env} 를 가리키지 않는다")
    return problems


def monitoring_problems(env: str, prefix: str) -> list[str]:
    """platform/monitoring/overlays/<env> 렌더링: Grafana 비밀 이름이 이 환경의 접두어이고, Slack ExternalSecret 은 Stage 7 까지 없다."""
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
    if "slack-webhook" in externals:
        problems.append("slack-webhook ExternalSecret 이 있다(Slack 연동은 Stage 7 에서 한다. 값이 없어 동기화가 계속 실패한다)")
    return problems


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
    check(worker_cfg.get("INFERENCE_BACKEND") in ("yolo", "onnx"), f"inference-worker-config INFERENCE_BACKEND 가 yolo/onnx 다 ({worker_cfg.get('INFERENCE_BACKEND')})")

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
    spread = {n: idx[("Deployment", n)]["spec"]["template"]["spec"]["topologySpreadConstraints"][0]["whenUnsatisfiable"] for n in ("backend", "frontend")}
    if env == "dev":
        check((hpa["minReplicas"], hpa["maxReplicas"]) == (1, 2), f"backend HPA 1~2 ({hpa['minReplicas']}~{hpa['maxReplicas']})")
        check(fe == 1, f"frontend replicas 1 ({fe})")
        check(not pdbs, f"PDB 없음(Pod 1개라 드레인을 막지 않게) ({sorted(pdbs)})")
        check(all(v == "ScheduleAnyway" for v in spread.values()), f"AZ 분산은 '가능하면'(ScheduleAnyway) ({spread})")
        check(backend_cfg.get("SEED_DEMO_DATA") == "1", "SEED_DEMO_DATA=1")
        check((so["minReplicaCount"], so["maxReplicaCount"]) == (0, 1), f"Worker KEDA 0~1 ({so['minReplicaCount']}~{so['maxReplicaCount']})")
    else:
        check((hpa["minReplicas"], hpa["maxReplicas"]) == (2, 4), f"backend HPA 2~4 ({hpa['minReplicas']}~{hpa['maxReplicas']})")
        check(fe == 2, f"frontend replicas 2 ({fe})")
        check(pdbs == {"backend", "frontend"}, f"PDB backend, frontend ({sorted(pdbs)})")
        check(all(v == "DoNotSchedule" for v in spread.values()), f"AZ 분산 필수(DoNotSchedule) ({spread})")
        check(backend_cfg.get("SEED_DEMO_DATA") == "0", "SEED_DEMO_DATA=0 (prod 에 데모 데이터 없음)")
        check((so["minReplicaCount"], so["maxReplicaCount"]) == (1, 2), f"Worker KEDA 1~2 ({so['minReplicaCount']}~{so['maxReplicaCount']})")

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
    check(not mp, f"monitoring overlay: Grafana 비밀 이름이 {prefix}/grafana 이고 Slack ExternalSecret 이 없다")
    print("[7] Argo CD 앱")
    ap = argocd_problems(env)
    for p in ap:
        check(False, p)
    check(not ap, f"argocd/envs/{env} 의 앱 5개가 이 환경의 경로를 가리키고 inference-worker replicas 를 무시한다")
    sc = [o for o in objs if o["kind"] == "ScaledObject"]
    clash = [h["metadata"]["name"] for h in objs if h["kind"] == "HorizontalPodAutoscaler" and h["spec"]["scaleTargetRef"]["name"] in {s["spec"]["scaleTargetRef"]["name"] for s in sc}]
    check(not clash, f"KEDA 대상 Deployment 에 별도 HPA 가 없다(충돌) {clash}")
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
    if not args.no_secret_scan:
        check_repo_secrets()
    print()
    if failures:
        print(f"실패 {len(failures)}건")
        sys.exit(1)
    print("모든 검사 통과")


if __name__ == "__main__":
    main()
