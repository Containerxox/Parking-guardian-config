#!/usr/bin/env python3
"""R4 로깅 설정 검증 (Docker 필요, 네트워크 차단된 로컬 컨테이너만 사용한다. 클러스터·AWS 에 아무것도 하지 않는다).

하는 일(순서대로, 하나라도 실패하면 종료 코드 1):
  1. Loki  : 차트(grafana-community/loki 22.0.0)를 환경(dev, prod)별로 렌더 → 설정(config.yaml)을 `loki -verify-config` 로 검사
  2. Alloy : platform/monitoring/config/alloy/*.alloy 를 `alloy validate`, `alloy fmt --test` 로 검사
  3. 기능   : 격리 Docker 네트워크에서 Loki + Alloy 를 띄우고 config.alloy 의 loki.process 구간에 시험 로그를 흘려
             - 라벨이 허용 목록(namespace, app, container, level) 안에 있는지, level 이 5종뿐인지
             - structured metadata(job_id 등)로 조회되는지, 비밀(이메일·Bearer·AWS 키·password)이 지워졌는지
             - 테넌트 헤더 없이는 조회가 거부되는지
             를 실제 질의로 확인한다. 수집 구간(discovery.kubernetes)은 쿠버네티스에서만 동작하므로 파일 읽기로 바꿔 끼운다.

이미지는 digest 로 고정한다(아래 상수). 실행: python scripts/check-logging.py [--skip-functional]
사용 안 함: 로컬 바이너리 직접 실행, 클러스터 Job. (R4_PLAN §17-6, §18)
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOKI_IMAGE = "grafana/loki@sha256:4c86f2ad5003304c8da84d29da2279b04eb999d716f8089c88e4fa4a44b0781e"  # 3.7.11
ALLOY_IMAGE = "grafana/alloy@sha256:74a1164f67d9ca7aa08e2d83cbe757bfcc1347376f89b90ac41ab1b668881ee9"  # v1.22.1
PYTHON_IMAGE = "python:3.12-slim"
LOKI_CHART = ("grafana-community/loki", "22.0.0")
ALLOY_DIR = ROOT / "platform/monitoring/config/alloy"
ALLOWED_LABELS = {"namespace", "app", "container", "level"}
LEVELS = {"debug", "info", "warn", "error", "unknown"}
FAILED: list[str] = []


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    # MSYS_NO_PATHCONV: Git Bash 가 컨테이너 안 경로(/cfg)를 윈도 경로로 바꾸지 않게 한다
    import os
    env = dict(os.environ, MSYS_NO_PATHCONV="1")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env, **kw)


def ok(name: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'통과' if cond else '실패'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def mount(path: Path) -> str:
    return f"{path.as_posix()}:/cfg:ro"


# ---------------------------------------------------------------- 1. Loki
def check_loki() -> None:
    print("1. Loki 설정 (차트 렌더 → -verify-config)")
    import yaml
    for env in ("dev", "prod"):
        r = run(["helm", "template", "loki", LOKI_CHART[0], "--version", LOKI_CHART[1], "-n", "monitoring",
                 "-f", str(ROOT / "platform/loki/values.yaml"), "-f", str(ROOT / f"platform/loki/values-{env}.yaml")])
        if r.returncode != 0:
            ok(f"{env}: helm template", False, r.stderr[:200])
            continue
        cfg = next((d["data"]["config.yaml"] for d in yaml.safe_load_all(r.stdout)
                    if d and d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "loki"), None)
        ok(f"{env}: 설정 ConfigMap 존재", cfg is not None)
        if cfg is None:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "loki.yaml").write_text(cfg, encoding="utf-8")
            v = run(["docker", "run", "--rm", "--network", "none", "--read-only", "-v", mount(Path(tmp)), LOKI_IMAGE,
                     "-config.file=/cfg/loki.yaml", "-verify-config"])
        ok(f"{env}: loki -verify-config", v.returncode == 0 and "config is valid" in (v.stdout + v.stderr), (v.stdout + v.stderr)[-300:])


# ---------------------------------------------------------------- 2. Alloy 정적
def check_alloy_static() -> None:
    print("2. Alloy 설정 (validate, fmt --test)")
    # 윈도 작업 폴더는 CRLF 일 수 있다(git autocrlf). Argo CD 는 리눅스에서 LF 로 받으므로 LF 로 정규화한 사본으로 검사한다
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        for f in sorted(ALLOY_DIR.glob("*.alloy")):
            (d / f.name).write_bytes(f.read_bytes().replace(b"\r\n", b"\n"))
        for f in sorted(d.glob("*.alloy")):
            base = ["docker", "run", "--rm", "--network", "none", "--read-only", "-e", "NODE_NAME=testnode", "-v", mount(d), ALLOY_IMAGE]
            v = run(base + ["validate", f"/cfg/{f.name}"])
            ok(f"{f.name}: alloy validate", v.returncode == 0, (v.stdout + v.stderr)[-300:])
            t = run(base + ["fmt", "--test", f"/cfg/{f.name}"])
            ok(f"{f.name}: alloy fmt --test", t.returncode == 0, "alloy fmt 로 서식을 맞춘다")


# ---------------------------------------------------------------- 3. 기능
LOKI_TEST_CONFIG = """\
auth_enabled: true
server: {http_listen_port: 3100, log_level: warn}
common:
  path_prefix: /tmp/loki
  replication_factor: 1
  ring: {kvstore: {store: inmemory}, instance_addr: 127.0.0.1}
  storage: {filesystem: {chunks_directory: /tmp/loki/chunks, rules_directory: /tmp/loki/rules}}
schema_config:
  configs:
    - {from: "2024-04-01", store: tsdb, object_store: filesystem, schema: v13, index: {prefix: loki_index_, period: 24h}}
limits_config:
  allow_structured_metadata: true
  discover_log_levels: false
  discover_service_name: []
  max_label_names_per_series: 8
  reject_old_samples: false
  retention_period: 168h
  retention_stream:
    - {selector: '{level=~"warn|error"}', priority: 10, period: 336h}
compactor: {working_directory: /tmp/loki/compactor, retention_enabled: true, delete_request_store: filesystem}
pattern_ingester: {enabled: false}
analytics: {reporting_enabled: false}
"""

# 가짜 키는 실행 시점에 조합한다(저장소 비밀 스캐너가 파일 안의 AKIA… 형태를 진짜 키로 오탐한다)
FAKE_AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"

# CRI 형식 한 줄: <시각> <stdout|stderr> <F|P> <본문>
JSON = lambda **f: json.dumps(f, ensure_ascii=False)  # noqa: E731
CASES = {
    # 파일 이름: (라벨, 줄 목록)
    "backend": ({"namespace": "parking-guardian", "app": "backend", "container": "backend", "pod": "backend-abc", "node": "n1"}, [
        JSON(ts="t", level="info", logger="x", service="backend", msg="job j1 accepted", event="job_accepted", job_id="j1", event_id="e1", session_id="s1", seq=1),
        JSON(ts="t", level="warn", logger="x", service="relay", msg="relay send failed", event="job_publish_failed", job_id="j2"),
        JSON(ts="t", level="error", logger="x", service="backend", msg="boom admin@example.com Authorization: Bearer abcdef1234567890 key " + FAKE_AWS_KEY + " password=hunter2 https://b.s3.amazonaws.com/o?X-Amz-Signature=deadbeef&a=1"),
        JSON(ts="t", level="WARNING", logger="x", service="backend", msg="odd level name"),
        JSON(ts="t", level="bogus", logger="x", service="backend", msg="unknown level value"),
    ]),
    "frontend": ({"namespace": "parking-guardian", "app": "frontend", "container": "frontend", "pod": "frontend-abc", "node": "n1"}, [
        '10.0.0.1 - - [11/Dec/2026:07:20:00 +0000] "GET / HTTP/1.1" 200 612 "-" "Mozilla" "-"',
        '10.0.0.1 - - [11/Dec/2026:07:20:01 +0000] "GET /api/v1/x HTTP/1.1" 502 150 "-" "Mozilla" "-"',
        '10.0.0.1 - - [11/Dec/2026:07:20:02 +0000] "POST /api/v1/y HTTP/1.1" 429 10 "-" "Mozilla" "-"',
        '10.0.0.1 - - [11/Dec/2026:07:20:03 +0000] "GET /nope HTTP/1.1" 404 10 "-" "Mozilla" "-"',
    ]),
    "argocd": ({"namespace": "argocd", "app": "argocd-server", "container": "server", "pod": "argocd-abc", "node": "n2"}, [
        'time="2026-12-11T07:20:00Z" level=warning msg="slow git fetch"',
        'time="2026-12-11T07:20:01Z" level=error msg="sync failed"',
        'time="2026-12-11T07:20:02Z" level=info msg="Reconciliation completed"',
        "a plain line without any level",
    ]),
}
# 질의 → 기대 건수 또는 조건
LABELS_EXPECT = {
    ('{namespace="parking-guardian",app="backend",level="info"}', 1),
    ('{namespace="parking-guardian",app="backend",level="warn"}', 2),   # warn + WARNING
    ('{namespace="parking-guardian",app="backend",level="error"}', 1),
    ('{namespace="parking-guardian",app="backend",level="unknown"}', 1),  # bogus
    ('{app="frontend",level="info"}', 2),     # 200, 404
    ('{app="frontend",level="error"}', 1),    # 502
    ('{app="frontend",level="warn"}', 1),     # 429
    ('{namespace="argocd",level="warn"}', 1),
    ('{namespace="argocd",level="error"}', 1),
    ('{namespace="argocd",level="info"}', 1),
    ('{namespace="argocd",level="unknown"}', 1),  # 레벨 없는 줄
}
SECRETS = ["admin@example.com", "abcdef1234567890", FAKE_AWS_KEY, "hunter2", "deadbeef"]


def build_test_alloy() -> str:
    src = (ALLOY_DIR / "config.alloy").read_text(encoding="utf-8")
    m = re.search(r"// --- BEGIN discovery ---.*?// --- END discovery ---", src, re.S)
    if not m:
        raise SystemExit("config.alloy 에 BEGIN/END discovery 표시가 없다")
    targets = ", ".join(
        '{"__path__" = "/logs/%s.log", %s}' % (n, ", ".join(f'"{k}" = "{v}"' for k, v in lab.items())) for n, (lab, _) in CASES.items())
    swap = ('local.file_match "pods" {\n  path_targets = [%s]\n}\n\nloki.source.file "pods" {\n  targets = local.file_match.pods.targets\n'
            '  forward_to = [loki.process.pods.receiver]\n}\n' % targets)
    out = src[:m.start()] + swap + src[m.end():]
    return out.replace("http://loki.monitoring.svc.cluster.local:3100", "http://loki:3100")


def dashboard_loki_queries() -> list[str]:
    """logs.json 의 Loki 질의(변수는 값으로 치환). 문법 오류면 Loki 가 HTTP 400 을 돌려준다."""
    dash = json.loads((ROOT / "platform/monitoring/config/dashboards/logs.json").read_text(encoding="utf-8"))
    out = []
    for p in dash["panels"]:
        if (p.get("datasource") or {}).get("type") == "loki":
            for tg in p["targets"]:
                e = tg["expr"].replace("$__interval", "1m")
                for v in ("namespace", "app", "container", "level", "job_id", "event_id", "session_id", "request_id"):
                    e = e.replace("$" + v, ".+")
                out.append(e.replace("$search", ""))
    return out


PY_QUERY = r'''
import json, sys, time, urllib.request, urllib.parse, urllib.error
BASE = "http://loki:3100"
START = str(time.time_ns() - 3600 * 10**9)   # 최근 1시간(Loki 최대 조회 범위 안)
def get(path, params=None, tenant="pg"):
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"X-Scope-OrgID": tenant} if tenant else {})
    try:
        with urllib.request.urlopen(req, timeout=20) as r: return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e: return e.code, {"error": e.read().decode()[:200]}
out = {}
out["labels"] = get("/loki/api/v1/labels")[1].get("data", [])
out["level_values"] = get("/loki/api/v1/label/level/values")[1].get("data", [])
out["no_tenant_status"] = get("/loki/api/v1/labels", tenant=None)[0]
out["dash"] = {}
for q in json.loads(sys.argv[2]):
    s, d = get("/loki/api/v1/query_range", {"query": q, "limit": 10, "start": START, "step": "60"})
    out["dash"][q] = s
out["counts"] = {}
for q in json.loads(sys.argv[1]):
    s, d = get("/loki/api/v1/query_range", {"query": q, "limit": 100, "start": START})
    out["counts"][q] = sum(len(x["values"]) for x in d.get("data", {}).get("result", [])) if s == 200 else "HTTP %s" % s
s, d = get("/loki/api/v1/query_range", {"query": '{namespace="parking-guardian"} | job_id="j1"', "limit": 10, "start": START})
out["job_id_hits"] = sum(len(x["values"]) for x in d.get("data", {}).get("result", [])) if s == 200 else "HTTP %s" % s
s, d = get("/loki/api/v1/query_range", {"query": '{namespace=~".+"}', "limit": 1000, "start": START})
out["all_lines"] = [v[1] for x in d.get("data", {}).get("result", []) for v in x["values"]]
s, d = get("/loki/api/v1/series", {"match[]": '{namespace=~".+"}', "start": START})
out["stream_labels"] = sorted({tuple(sorted(x)) for x in d.get("data", [])})
print(json.dumps(out))
'''


def check_functional() -> None:
    print("3. 기능 시험 (격리 Docker 네트워크: Loki + Alloy + 시험 로그)")
    net, suf = "pgtest-net", str(int(time.time()))
    loki_c, alloy_c = f"pgtest-loki-{suf}", f"pgtest-alloy-{suf}"
    created = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmpd = Path(tmp)
            (tmpd / "logs").mkdir()
            for n, (_, lines) in CASES.items():
                # 시각은 "지금 - 5분" 부터 1초씩(미래 시각은 조회에서 빠진다)
                base = datetime.now(timezone.utc) - timedelta(minutes=5)
                body = "".join(f"{(base + timedelta(seconds=i)).strftime('%Y-%m-%dT%H:%M:%S')}.123456789Z stdout F {l}\n" for i, l in enumerate(lines))
                (tmpd / "logs" / f"{n}.log").write_text(body, encoding="utf-8")
            (tmpd / "loki.yaml").write_text(LOKI_TEST_CONFIG, encoding="utf-8")
            (tmpd / "test.alloy").write_text(build_test_alloy(), encoding="utf-8")
            run(["docker", "network", "rm", net])
            r = run(["docker", "network", "create", "--internal", net])  # --internal: 외부 통신 차단
            ok("격리 네트워크 생성(--internal)", r.returncode == 0, r.stderr)
            created.append(("net", net))
            r = run(["docker", "run", "-d", "--name", loki_c, "--network", net, "--network-alias", "loki", "--read-only",
                     "--tmpfs", "/tmp", "-v", f"{(tmpd / 'loki.yaml').as_posix()}:/etc/loki.yaml:ro", LOKI_IMAGE, "-config.file=/etc/loki.yaml"])
            ok("Loki 컨테이너 시작", r.returncode == 0, r.stderr)
            created.append(("c", loki_c))
            for _ in range(60):  # Loki ready 대기
                p = run(["docker", "run", "--rm", "--network", net, PYTHON_IMAGE, "python", "-c",
                         "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://loki:3100/ready',timeout=3).read().startswith(b'ready') else 1)"])
                if p.returncode == 0:
                    break
                time.sleep(2)
            ok("Loki ready", p.returncode == 0, (p.stderr or "")[-200:])
            r = run(["docker", "run", "-d", "--name", alloy_c, "--network", net, "--read-only", "--tmpfs", "/tmp",
                     "-e", "NODE_NAME=testnode", "-v", f"{(tmpd / 'logs').as_posix()}:/logs:ro",
                     "-v", f"{(tmpd / 'test.alloy').as_posix()}:/etc/test.alloy:ro", ALLOY_IMAGE,
                     "run", "/etc/test.alloy", "--storage.path=/tmp/alloy", "--disable-reporting"])
            ok("Alloy 컨테이너 시작", r.returncode == 0, r.stderr)
            created.append(("c", alloy_c))
            time.sleep(25)  # 읽기 + batch_wait 1초 + 색인 여유
            queries = sorted(q for q, _ in LABELS_EXPECT)
            p = run(["docker", "run", "--rm", "--network", net, PYTHON_IMAGE, "python", "-c", PY_QUERY, json.dumps(queries), json.dumps(dashboard_loki_queries())])
            if p.returncode != 0:
                ok("질의 실행", False, p.stderr[-300:])
                return
            res = json.loads(p.stdout)
            labels = set(res["labels"])
            ok("라벨이 허용 목록 안", labels <= ALLOWED_LABELS, f"허용 밖: {sorted(labels - ALLOWED_LABELS)}")
            ok("level 값이 5종 안", set(res["level_values"]) <= LEVELS, f"{res['level_values']}")
            ok("모든 스트림(series)의 인덱스 라벨 키가 허용 목록 안", bool(res["stream_labels"]) and all(set(s) <= ALLOWED_LABELS for s in res["stream_labels"]), str(res["stream_labels"]))
            for q, want in sorted(LABELS_EXPECT):
                got = res["counts"].get(q)
                ok(f"건수 {q} = {want}", got == want, f"실제 {got}")
            for q, status in res["dash"].items():
                ok(f"대시보드 LogQL 문법 {q[:70]}", status == 200, f"HTTP {status}")
            ok("structured metadata 로 job_id 조회(| job_id=\"j1\")", res["job_id_hits"] == 1, f"실제 {res['job_id_hits']}")
            blob = "\n".join(res["all_lines"])
            ok("저장된 로그 줄 수 = 13(시험 입력 전부)", len(res["all_lines"]) == 13, f"실제 {len(res['all_lines'])}")
            for s in SECRETS:
                ok(f"마스킹: '{s[:8]}…' 이 저장된 로그에 없음", s not in blob)
            ok("마스킹 표시([redacted]/[aws-key]/[email]) 존재", "[redacted]" in blob and "[aws-key]" in blob and "[email]" in blob)
            ok("테넌트 헤더 없이 조회 거부(HTTP 401)", res["no_tenant_status"] == 401, f"실제 {res['no_tenant_status']}")
            logs = run(["docker", "logs", alloy_c])
            errs = [l for l in (logs.stdout + logs.stderr).splitlines() if "level=error" in l]
            ok("Alloy 로그에 error 없음", not errs, errs[0][:200] if errs else "")
    finally:
        for kind, name in reversed(created):
            run(["docker", "rm", "-f", name] if kind == "c" else ["docker", "network", "rm", name])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-functional", action="store_true", help="3번(기능 시험)을 건너뛴다")
    args = ap.parse_args()
    if run(["docker", "info"]).returncode != 0:
        print("Docker 가 실행 중이어야 한다(Docker Desktop 을 켠다).")
        return 2
    check_loki()
    check_alloy_static()
    if not args.skip_functional:
        check_functional()
    print("\n" + ("모두 통과" if not FAILED else f"실패 {len(FAILED)}건: " + "; ".join(FAILED)))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
