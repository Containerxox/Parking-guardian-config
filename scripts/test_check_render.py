#!/usr/bin/env python3
"""scripts/check-render.py 와 scripts/export-config-env.py 의 판단 로직 테스트.

실행: python -m pytest scripts/test_check_render.py   (PYTHONUTF8=1)
검사가 "통과만 하는" 검사가 아니라 실제로 잘못된 입력을 잡는지(부정 테스트)를 확인한다. 클러스터·AWS 는 쓰지 않는다.
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cr = _load("check_render", "check-render.py")
ex = _load("export_config", "export-config-env.py")

WAVE = "argocd.argoproj.io/sync-wave"


def deployment(name, wave=None):
    annotations = {WAVE: wave} if wave is not None else {}
    return {"kind": "Deployment", "metadata": {"name": name, "annotations": annotations}}


def hpa(name, wave=None, target=None):
    annotations = {WAVE: wave} if wave is not None else {}
    return {"kind": "HorizontalPodAutoscaler", "metadata": {"name": name, "annotations": annotations},
            "spec": {"scaleTargetRef": {"kind": "Deployment", "name": target or name}}}


# --- sync-wave ---------------------------------------------------------------------------------------------------------

def test_an_hpa_without_a_wave_is_reported():
    """wave 표시가 없으면 0 이라 Argo CD 가 대상이 없는 HPA 를 기다리며 첫 배포가 멈춘다."""
    problems = cr.hpa_wave_problems([deployment("backend", "2"), hpa("backend")])
    assert any("backend" in p for p in problems)


def test_an_hpa_in_the_same_wave_as_its_deployment_is_reported():
    assert cr.hpa_wave_problems([deployment("backend", "2"), hpa("backend", "2")]) != []


def test_an_hpa_after_its_deployment_passes():
    assert cr.hpa_wave_problems([deployment("backend", "2"), hpa("backend", "3")]) == []


def test_an_hpa_whose_target_is_missing_is_reported():
    assert cr.hpa_wave_problems([hpa("backend", "3")]) != []


# --- 참조 무결성 ---------------------------------------------------------------------------------------------------------

def workload(env_from=None, service_account=None, env=None):
    container = {"name": "c", "image": "x", "envFrom": env_from or [], "env": env or []}
    spec = {"containers": [container]}
    if service_account:
        spec["serviceAccountName"] = service_account
    return {"kind": "Deployment", "metadata": {"name": "w"}, "spec": {"template": {"spec": spec}}}


def config_map(name, data):
    return {"kind": "ConfigMap", "metadata": {"name": name}, "data": data}


def test_a_missing_config_map_is_reported():
    objs = [workload(env_from=[{"configMapRef": {"name": "nope"}}])]
    assert any("nope" in p for p in cr.reference_problems(objs))


def test_a_missing_service_account_is_reported():
    assert any("ServiceAccount" in p for p in cr.reference_problems([workload(service_account="ghost")]))


def test_a_secret_that_no_external_secret_creates_is_reported():
    objs = [workload(env_from=[{"secretRef": {"name": "backend-secrets"}}])]
    assert any("backend-secrets" in p for p in cr.reference_problems(objs))


def test_a_missing_config_map_key_is_reported():
    ref = {"name": "E", "valueFrom": {"configMapKeyRef": {"name": "cfg", "key": "MODELS_BUCKET"}}}
    objs = [config_map("cfg", {"OTHER": "1"}), workload(env=[ref])]
    assert any("MODELS_BUCKET" in p for p in cr.reference_problems(objs))


def test_complete_references_pass():
    ref = {"name": "E", "valueFrom": {"configMapKeyRef": {"name": "cfg", "key": "K"}}}
    objs = [config_map("cfg", {"K": "1"}), workload(env_from=[{"configMapRef": {"name": "cfg"}}], env=[ref])]
    assert cr.reference_problems(objs) == []


# --- 자리표시자 ---------------------------------------------------------------------------------------------------------

def test_a_leftover_placeholder_value_is_reported():
    text = "metadata:\n  annotations:\n    alb.ingress.kubernetes.io/load-balancer-name: ALB_NAME\n"
    assert "ALB_NAME" in cr.leftover_placeholders(text)


def test_a_placeholder_inside_an_attribute_string_is_reported():
    text = "    a: idle_timeout.timeout_seconds=120,access_logs.s3.prefix=alb,access_logs.s3.bucket=ALB_LOGS_BUCKET\n"
    assert "ALB_LOGS_BUCKET" in cr.leftover_placeholders(text)


def test_a_config_map_key_name_is_not_a_leftover_placeholder():
    """ConfigMap 의 키 이름(ALB_NAME: pg-dev)은 자리표시자가 아니다."""
    assert cr.leftover_placeholders("data:\n  ALB_NAME: pg-dev\n  APP_HOST: dev.pg.example.com\n") == []


def test_a_hash_suffix_is_removed_from_generated_names():
    assert cr.base_name("backend-config-6hdkc4c648") == "backend-config"
    assert cr.base_name("queue-config") == "queue-config"


# --- 비밀 스캔 ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "key = " + "AKIA" + "ABCDEFGHIJKLMNOP",
    "-----BEGIN " + "RSA PRIVATE KEY-----",
    "url: https://hooks." + "slack.com/services/T000/B000/abcdefgh12345678",
    "token: " + "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghij",
    "pass" + "word: Sup3rS3cretValue99",
    "export GITHUB_TOKEN=" + "ghp" + "_abcdefghijklmnopqrstuvwxyz0123456789",
])
def test_secret_scan_catches_credential_shaped_values(line):
    assert cr.secret_findings(line + "\n", "x.yaml") != []


@pytest.mark.parametrize("line", [
    "      - secretKey: SECRET_KEY",
    "        key: SECRET_NAME_APP",
    "  secretRef:",
    "  SEED_DEVICE_KEY_SECRET: ${value}",
    "password: <입력>",
    "token: null",
    "# 비밀번호는 Secrets Manager 에만 있다",
])
def test_secret_scan_allows_names_and_placeholders(line):
    assert cr.secret_findings(line + "\n", "x.yaml") == []


def test_a_secret_in_a_comment_is_still_caught_for_keys_and_webhooks():
    assert cr.secret_findings("# 예: https://hooks." + "slack.com/services/T000/B000/abcdefgh12345678\n", "x.md") != []


# --- export-config-env.py ----------------------------------------------------------------------------------------------

SHARED = {"ecr_repository_urls": {"backend": "1.dkr.ecr.r.amazonaws.com/pg/backend", "frontend": "1.dkr.ecr.r.amazonaws.com/pg/frontend",
                                  "inference-worker": "1.dkr.ecr.r.amazonaws.com/pg/inference-worker"}}
NETWORK = {"alb_security_group_id": "sg-0123456789abcdef0"}
DATA = {"db_host": "pg-dev.x.r.rds.amazonaws.com", "db_port": 5432, "db_name": "parking_guardian",
        "photos_bucket_name": "pg-dev-photos-123456789012", "models_bucket_name": "pg-dev-models-123456789012",
        "app_fqdn": "dev.pg.example.com", "acm_certificate_arn": "arn:aws:acm:r:123456789012:certificate/abc",
        "secret_names": {"app": "pg-dev/app", "seed": "pg-dev/seed"},
        "db_master_secret_arn": "arn:aws:secretsmanager:r:123456789012:secret:rds!db-1-abc",
        "judgement_queue_url": "https://sqs.r.amazonaws.com/123456789012/pg-dev-judgement.fifo",
        "judgement_dlq_url": "https://sqs.r.amazonaws.com/123456789012/pg-dev-judgement-dlq.fifo",
        "alb_name": "pg-dev", "alb_logs_bucket_name": "pg-dev-alb-logs-123456789012"}


def test_export_reads_the_alb_name_and_log_bucket_from_terraform_outputs():
    v = ex.build_values(SHARED, NETWORK, DATA, "v1")
    assert v["ALB_NAME"] == "pg-dev"
    assert v["ALB_LOGS_BUCKET"] == "pg-dev-alb-logs-123456789012"
    assert v["CORS_ORIGINS"] == "https://dev.pg.example.com"
    assert "ECR_INFERENCE" not in v


def test_export_tells_which_stack_to_apply_when_an_output_is_missing(capsys):
    old_state = {k: v for k, v in DATA.items() if k != "alb_name"}
    with pytest.raises(SystemExit) as exc:
        ex.build_values(SHARED, NETWORK, old_state, "v1")
    assert "alb_name" in str(exc.value) and "apply" in str(exc.value)


def test_export_keys_match_the_example_file():
    """config.env.example 의 키 목록과 스크립트가 만드는 키가 같아야 한다(계약)."""
    example = (SCRIPTS.parent / "apps" / "parking-guardian" / "config.env.example").read_text(encoding="utf-8")
    example_keys = {l.split("=", 1)[0] for l in example.splitlines() if "=" in l and not l.lstrip().startswith("#")}
    assert example_keys == set(ex.build_values(SHARED, NETWORK, DATA, "v1"))


def test_export_refuses_a_credential_shaped_value():
    v = ex.build_values(SHARED, NETWORK, DATA, "v1")
    v["DB_HOST"] = "AKIA" + "ABCDEFGHIJKLMNOP"
    with pytest.raises(SystemExit):
        ex.check_values(v)


def test_export_refuses_an_empty_value():
    v = ex.build_values(SHARED, NETWORK, DATA, "v1")
    v["ACM_CERTIFICATE_ARN"] = ""
    with pytest.raises(SystemExit):
        ex.check_values(v)


# --- 파일 신호 Probe (R1) ---------------------------------------------------------------------------------------------

def _probe_container(ready_sec=90, live_sec=180):
    f = "f=/tmp/pg-health; "
    return {"env": [{"name": "HEALTH_FILE_DIR", "value": "/tmp/pg-health"}],
            "startupProbe": {"exec": {"command": ["test", "-f", "/tmp/pg-health/ready"]}},
            "readinessProbe": {"exec": {"command": ["sh", "-c", f + f"test -f $f/ready && [ $(( $(date +%s) - $(stat -c %Y $f/alive) )) -lt {ready_sec} ]"]}},
            "livenessProbe": {"exec": {"command": ["sh", "-c", f + f"[ $(( $(date +%s) - $(stat -c %Y $f/alive) )) -lt {live_sec} ]"]}}}


def test_a_correct_health_probe_set_passes():
    assert cr.health_probe_problems(_probe_container(), 90, 180) == []


def test_a_missing_health_dir_env_is_reported():
    c = _probe_container()
    c["env"] = []
    assert "HEALTH_FILE_DIR" in cr.health_probe_problems(c, 90, 180)[0]


def test_a_tcp_probe_is_reported():
    c = _probe_container()
    c["livenessProbe"] = {"tcpSocket": {"port": "metrics"}}
    assert any("exec Probe" in p for p in cr.health_probe_problems(c, 90, 180))


def test_a_readiness_that_ignores_the_heartbeat_is_reported():
    c = _probe_container()
    c["readinessProbe"] = {"exec": {"command": ["test", "-f", "/tmp/pg-health/ready"]}}
    assert any("heartbeat" in p for p in cr.health_probe_problems(c, 90, 180))


def test_a_liveness_that_ignores_the_heartbeat_is_reported():
    c = _probe_container()
    c["livenessProbe"] = {"exec": {"command": ["test", "-f", "/tmp/pg-health/ready"]}}
    assert any("alive" in p for p in cr.health_probe_problems(c, 90, 180))


def test_readiness_must_be_stricter_than_liveness():
    assert any("임계" in p for p in cr.health_probe_problems(_probe_container(ready_sec=200, live_sec=180), 90, 180))
    assert any("임계" in p for p in cr.health_probe_problems(_probe_container(ready_sec=180, live_sec=180), 200, 200))


# --- 렌더링 전체(kubectl 필요) ------------------------------------------------------------------------------------------

def test_the_repository_render_passes_every_check():
    """저장소 그대로 dev, prod 모두 통과해야 한다. kubectl 이 없으면 건너뛴다."""
    import shutil
    if not shutil.which("kubectl"):
        pytest.skip("kubectl 이 없다")
    result = subprocess.run([sys.executable, str(SCRIPTS / "check-render.py"), "--no-secret-scan"],
                            capture_output=True, text=True, encoding="utf-8", env={**__import__("os").environ, "PYTHONUTF8": "1"})
    assert result.returncode == 0, result.stdout[-3000:]


# --- Argo CD 앱 -------------------------------------------------------------------------------------------------------

def _repo_copy(tmp_path, monkeypatch):
    import shutil
    for d in ("argocd", "platform", "apps"):
        shutil.copytree(SCRIPTS.parent / d, tmp_path / d)
    monkeypatch.setattr(cr, "REPO", tmp_path)
    return tmp_path


def test_the_repositorys_argocd_apps_are_consistent_for_both_environments():
    assert cr.argocd_problems("dev") == []
    assert cr.argocd_problems("prod") == []


def test_an_argocd_app_pointing_to_a_missing_path_is_caught(tmp_path, monkeypatch):
    repo = _repo_copy(tmp_path, monkeypatch)
    f = repo / "argocd" / "envs" / "dev" / "apps" / "platform.yaml"
    f.write_text(f.read_text(encoding="utf-8").replace("path: platform", "path: platform-typo"), encoding="utf-8")
    assert any("platform-typo" in p for p in cr.argocd_problems("dev"))


def test_the_dev_cluster_app_pointing_to_the_prod_overlay_is_caught(tmp_path, monkeypatch):
    repo = _repo_copy(tmp_path, monkeypatch)
    f = repo / "argocd" / "envs" / "dev" / "apps" / "parking-guardian.yaml"
    f.write_text(f.read_text(encoding="utf-8").replace("overlays/dev", "overlays/prod"), encoding="utf-8")
    assert any("overlays/dev" in p for p in cr.argocd_problems("dev"))


def test_dropping_the_worker_replicas_ignore_rule_is_caught(tmp_path, monkeypatch):
    repo = _repo_copy(tmp_path, monkeypatch)
    f = repo / "argocd" / "envs" / "dev" / "apps" / "parking-guardian.yaml"
    f.write_text(f.read_text(encoding="utf-8").replace("/spec/replicas", "/spec/other"), encoding="utf-8")
    assert any("replicas" in p for p in cr.argocd_problems("dev"))


# --- IncidentOps Collector 배포 값(PR-3a) --------------------------------------------------------------------------------
_PR3A_TMPL = """    kustomize:
      images:
        - incidentops/collector={repo}@sha256:{digest}
      patches:
        - target:
            kind: Deployment
            name: evidence-collector
          patch: |-
            - op: test
              path: /spec/template/spec/containers/0/env/0/name
              value: IO_SLACK_CHANNEL
            - op: replace
              path: /spec/template/spec/containers/0/env/0/value
              value: {channel}
"""


def _with_pr3a(tmp_path, monkeypatch, repo=None, digest="a" * 64, channel="C0123456789", extra=""):
    r = _repo_copy(tmp_path, monkeypatch)
    env = dict(l.split("=", 1) for l in (r / "apps/parking-guardian/overlays/dev/env/config.env").read_text(encoding="utf-8").splitlines() if "=" in l and not l.startswith("#"))
    repo = repo or env["ECR_BACKEND"].split("/", 1)[0] + "/incidentops/collector"
    f = r / "argocd/envs/dev/apps/incidentops.yaml"
    app = cr.yaml.safe_load(f.read_text(encoding="utf-8"))
    block = cr.yaml.safe_load(_PR3A_TMPL.format(repo=repo, digest=digest, channel=channel) + extra)["kustomize"]
    app["spec"]["source"]["kustomize"] = block  # 저장소의 실제 값(있으면)을 시험 값으로 통째로 바꾼다
    f.write_text(cr.yaml.safe_dump(app, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return cr.argocd_problems("dev")


def test_the_repositorys_pr3a_values_pass_and_removing_them_is_allowed(tmp_path, monkeypatch):
    # 저장소의 실제 incidentops 앱(PR-3a 적용 상태)은 통과하고, kustomize 블록이 없는 상태(PR-3a 이전)도 허용된다
    r = _repo_copy(tmp_path, monkeypatch)
    assert cr.argocd_problems("dev") == []
    f = r / "argocd/envs/dev/apps/incidentops.yaml"
    app = cr.yaml.safe_load(f.read_text(encoding="utf-8"))
    app["spec"]["source"].pop("kustomize", None)
    f.write_text(cr.yaml.safe_dump(app, allow_unicode=True, sort_keys=False), encoding="utf-8")
    assert cr.argocd_problems("dev") == []


def test_pr3a_with_real_registry_digest_and_channel_passes(tmp_path, monkeypatch):
    assert _with_pr3a(tmp_path, monkeypatch) == []


def test_pr3a_placeholders_left_are_caught(tmp_path, monkeypatch):
    p = _with_pr3a(tmp_path, monkeypatch, repo="__COLLECTOR_ECR_REPOSITORY__", digest="__COLLECTOR_DIGEST__", channel="__SLACK_CHANNEL_ID__")
    assert any("kustomize.images" in x for x in p) and any("IO_SLACK_CHANNEL" in x for x in p)


def test_pr3a_tag_instead_of_digest_is_caught(tmp_path, monkeypatch):
    assert any("kustomize.images" in x for x in _with_pr3a(tmp_path, monkeypatch, digest="latest"))


def test_pr3a_registry_of_another_account_is_caught(tmp_path, monkeypatch):
    p = _with_pr3a(tmp_path, monkeypatch, repo="111122223333.dkr.ecr.ap-northeast-2.amazonaws.com/incidentops/collector")
    assert any("ECR_BACKEND" in x for x in p)


def test_pr3a_alertmanager_values_are_caught(tmp_path, monkeypatch):
    extra = """        - target:
            kind: Alertmanager
          patch: |-
            - op: add
              path: /spec/secrets
              value: [incidentops-collector-token]
"""
    p = _with_pr3a(tmp_path, monkeypatch, extra=extra)
    assert any("Alertmanager" in x for x in p) and any("patches" in x for x in p)


_LISTENER_PATCH = """        - target:
            kind: Deployment
            name: approval-listener
          patch: |-
            - op: test
              path: /spec/template/spec/containers/0/env/0/name
              value: IO_SLACK_CHANNEL
            - op: replace
              path: /spec/template/spec/containers/0/env/0/value
              value: {channel}
"""


def _with_listener(tmp_path, monkeypatch, image=True, patch=True, channel="C0123456789", digest="b" * 64, registry=None):
    r = _repo_copy(tmp_path, monkeypatch)
    env = dict(l.split("=", 1) for l in (r / "apps/parking-guardian/overlays/dev/env/config.env").read_text(encoding="utf-8").splitlines() if "=" in l and not l.startswith("#"))
    reg = env["ECR_BACKEND"].split("/", 1)[0]
    f = r / "argocd/envs/dev/apps/incidentops.yaml"
    app = cr.yaml.safe_load(f.read_text(encoding="utf-8"))
    text = _PR3A_TMPL.format(repo=reg + "/incidentops/collector", digest="a" * 64, channel="C0123456789")
    block = cr.yaml.safe_load(text + (_LISTENER_PATCH.format(channel=channel) if patch else ""))["kustomize"]
    if image:
        block["images"].append(f"incidentops/listener={registry or reg}/incidentops/listener@sha256:{digest}")
    app["spec"]["source"]["kustomize"] = block
    f.write_text(cr.yaml.safe_dump(app, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return cr.argocd_problems("dev")


def test_listener_image_and_patch_together_pass(tmp_path, monkeypatch):
    assert _with_listener(tmp_path, monkeypatch) == []


@pytest.mark.parametrize("kw", [{"image": False}, {"patch": False}, {"channel": "C9999999999"}, {"digest": "latest"},
                                {"registry": "111122223333.dkr.ecr.ap-northeast-2.amazonaws.com"}])
def test_listener_value_mistakes_are_caught(tmp_path, monkeypatch, kw):
    assert _with_listener(tmp_path, monkeypatch, **kw) != []


# --- 노드 분리·Karpenter (R2) ---------------------------------------------------------------------------------------------
def placed(name, pool, kind="Deployment", affinity=True, toleration=True, wildcard=False):
    spec = {}
    if affinity:
        spec["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
            {"matchExpressions": [{"key": "pg/pool", "operator": "In", "values": [pool]}]}]}}}
    tols = []
    if toleration:
        tols.append({"key": "pg/pool", "operator": "Equal", "value": pool, "effect": "NoSchedule"})
    if wildcard:
        tols.append({"operator": "Exists"})
    spec["tolerations"] = tols
    return {"kind": kind, "metadata": {"name": name}, "spec": {"template": {"spec": spec}}}


def test_placement_accepts_each_workload_on_its_own_pool():
    objs = [placed("backend", "general"), placed("relay", "general"), placed("backend-migrate", "general", kind="Job"), placed("inference-worker", "inference")]
    assert cr.placement_problems(objs) == []


def test_placement_rejects_missing_affinity_or_toleration():
    # 한쪽만 있으면 시스템 노드에 놓이거나 taint 에 막혀 어디에도 못 놓인다
    assert any("nodeAffinity" in p for p in cr.placement_problems([placed("backend", "general", affinity=False)]))
    assert any("toleration" in p for p in cr.placement_problems([placed("backend", "general", toleration=False)]))


def test_placement_rejects_a_worker_on_the_general_pool_and_wildcard_toleration():
    assert cr.placement_problems([placed("inference-worker", "general")]) != []   # Worker 는 inference 여야 한다
    assert any("Exists" in p for p in cr.placement_problems([placed("relay", "general", wildcard=True)]))


def karpenter_objs():
    objs, _ = cr.render_karpenter_config("dev")
    return objs


def run_karpenter(objs, keda_max=3, strategy=None, env="dev"):
    original = cr.render_karpenter_config
    cr.render_karpenter_config = lambda e: (objs, yaml_text(objs))
    try:
        return cr.karpenter_problems(env, f"pg-{env}", keda_max, 1.0, strategy or {"maxSurge": 1, "maxUnavailable": 0})
    finally:
        cr.render_karpenter_config = original


def yaml_text(objs):
    import yaml
    return yaml.safe_dump_all(objs)


def pool(objs, name):
    return next(o for o in objs if o["kind"] == "NodePool" and o["metadata"]["name"] == name)


def test_karpenter_real_dev_render_has_no_problems():
    assert run_karpenter(karpenter_objs()) == []


def test_karpenter_rejects_limit_below_keda_max_plus_surge():
    objs = karpenter_objs()
    pool(objs, "inference")["spec"]["limits"]["nodes"] = "3"   # KEDA 3 + surge 1 = 4 가 필요
    assert any("surge" in p for p in run_karpenter(objs))


def test_karpenter_rejects_cpu_limit_smaller_than_nodes():
    objs = karpenter_objs()
    pool(objs, "inference")["spec"]["limits"]["cpu"] = "6"   # 4 노드 × 2 vCPU = 8
    assert any("limits.cpu" in p for p in run_karpenter(objs))


def test_karpenter_rejects_spot_and_unlisted_instance_type_and_multi_type_inference():
    objs = karpenter_objs()
    reqs = pool(objs, "inference")["spec"]["template"]["spec"]["requirements"]
    reqs[0]["values"] = ["on-demand", "spot"]
    assert any("On-Demand" in p for p in run_karpenter(objs))
    objs = karpenter_objs()
    reqs = pool(objs, "inference")["spec"]["template"]["spec"]["requirements"]
    next(r for r in reqs if r["key"] == "node.kubernetes.io/instance-type")["values"] = ["m7i-flex.large", "c7i-flex.large"]
    assert any("하나로 고정" in p for p in run_karpenter(objs))
    objs = karpenter_objs()
    next(r for r in pool(objs, "general")["spec"]["template"]["spec"]["requirements"] if r["key"] == "node.kubernetes.io/instance-type")["values"] = ["m5.4xlarge"]
    assert any("적격 목록" in p for p in run_karpenter(objs))


def test_karpenter_rejects_wrong_discovery_tag_latest_ami_and_missing_taint():
    objs = karpenter_objs()
    nodeclass = next(o for o in objs if o["kind"] == "EC2NodeClass")
    nodeclass["spec"]["securityGroupSelectorTerms"][0]["tags"]["karpenter.sh/discovery"] = "pg-prod"
    nodeclass["spec"]["amiSelectorTerms"] = [{"alias": "al2023@latest"}]
    problems = run_karpenter(objs)
    assert any("탐색 태그" in p for p in problems) and any("고정" in p for p in problems)
    objs = karpenter_objs()
    pool(objs, "general")["spec"]["template"]["spec"]["taints"] = []
    assert any("taint" in p for p in run_karpenter(objs))


def test_karpenter_rejects_rolling_without_surge_and_consolidating_inference_nodes():
    assert any("maxSurge" in p for p in run_karpenter(karpenter_objs(), strategy={"maxSurge": 0, "maxUnavailable": 1}))
    objs = karpenter_objs()
    pool(objs, "inference")["spec"]["disruption"]["consolidationPolicy"] = "WhenEmptyOrUnderutilized"
    assert any("WhenEmpty" in p for p in run_karpenter(objs))


def test_wildcard_check_ignores_noexecute_only_toleration_but_flags_a_catch_all():
    # EKS 애드온 기본값(NoExecute Exists)은 NoSchedule taint 를 통과시키지 못한다 → 오탐 아님
    o = placed("backend", "general")
    o["spec"]["template"]["spec"]["tolerations"].append({"operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 300})
    assert cr.placement_problems([o]) == []
    o["spec"]["template"]["spec"]["tolerations"].append({"operator": "Exists"})   # 모든 taint 통과
    assert any("Exists" in p for p in cr.placement_problems([o]))


def test_general_capacity_accepts_real_render_and_rejects_demand_over_limit():
    objs, _, _ = cr.render("dev")
    karp, _ = cr.render_karpenter_config("dev")
    general = next(o for o in karp if o["kind"] == "NodePool" and o["metadata"]["name"] == "general")
    assert cr.general_capacity_problems(objs, general) == []
    cpu, mem, _ = cr.general_demand(objs)
    assert 0.5 < cpu < 1.5 and 0.5 < mem < 3   # 실측 근거 값(dev 최대 약 0.9코어 / 1.4Gi)과 크게 어긋나지 않는다
    for o in objs:   # backend 요청을 부풀리면 한도(노드 2대) 초과를 잡는다
        if o["kind"] == "Deployment" and o["metadata"]["name"] == "backend":
            o["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"] = "2"
    assert any("CPU" in p for p in cr.general_capacity_problems(objs, general))


def test_general_pool_is_m7i_only_and_test_pods_target_the_pools():
    objs = karpenter_objs()
    general_types = next(r["values"] for r in pool(objs, "general")["spec"]["template"]["spec"]["requirements"] if r["key"] == "node.kubernetes.io/instance-type")
    assert general_types == ["m7i-flex.large"]
    assert cr.test_pod_problems() == []


# --- 관측성(R3) 검사 -------------------------------------------------------------------------------------------------

def test_drop_name_patterns_only_name_based_rules():
    rel = [
        {"action": "drop", "sourceLabels": ["__name__", "le"], "regex": "(a|b)_bucket;(0.1|0.2)"},  # le 를 같이 보는 규칙은 이름 전체를 지우지 않는다
        {"action": "drop", "sourceLabels": ["__name__"], "regex": "apiserver_request_body_size_bytes_bucket"},
        {"action": "keep", "sourceLabels": ["__name__"], "regex": "x"},
    ]
    pats = cr.drop_name_patterns(rel)
    assert len(pats) == 1 and pats[0].fullmatch("apiserver_request_body_size_bytes_bucket")


def test_dropped_names_used_catches_exact_use_only():
    pats = cr.drop_name_patterns([{"action": "drop", "sourceLabels": ["__name__"], "regex": "apiserver_response_sizes_bucket"}])
    hits = cr.dropped_names_used(pats, {"d.json": 'histogram_quantile(0.9, rate(apiserver_response_sizes_bucket[5m]))'})
    assert hits == ["d.json: apiserver_response_sizes_bucket"]
    # 같은 이름의 _count/_sum, 접두어만 같은 이름은 지우지 않으므로 사용해도 된다
    assert cr.dropped_names_used(pats, {"d.json": "rate(apiserver_response_sizes_count[5m]) apiserver_response_sizes_bucket_extra"}) == []


def test_dropped_names_used_supports_prefix_pattern():
    pats = cr.drop_name_patterns([{"action": "drop", "sourceLabels": ["__name__"], "regex": "karpenter_cloudprovider_instance_type_.*"}])
    assert cr.dropped_names_used(pats, {"r.yaml": "karpenter_cloudprovider_instance_type_price_estimate > 1"})
    assert cr.dropped_names_used(pats, {"r.yaml": "karpenter_nodeclaims_created_total"}) == []


def test_alert_and_record_names():
    doc = {"spec": {"groups": [{"rules": [{"alert": "A", "expr": "1"}, {"record": "pg:x", "expr": "1"}]}]}}
    assert cr.alert_names(doc) == ["A"] and cr.record_names(doc) == {"pg:x"}


def test_unknown_pg_rule_names():
    texts = {"d.json": '"expr": "pg:node_count:count_by_pool_zone + pg:typo:name"'}
    assert cr.unknown_pg_rule_names(texts, {"pg:node_count:count_by_pool_zone"}) == ["d.json: pg:typo:name"]


def test_default_rule_gaps_counts_alerts_and_missing_records():
    rule = {"kind": "PrometheusRule", "spec": {"groups": [{"rules": [{"record": "a:b:c"}, {"alert": "X"}]}]}}
    dash = {"kind": "ConfigMap", "metadata": {"labels": {"grafana_dashboard": "1"}},
            "data": {"d.json": 'sum(a:b:c) sum(missing_rule:x:y) :node_memory_MemAvailable_bytes:sum datasource:queryparam tcp:50'}}
    alerts, missing = cr.default_rule_gaps([rule, dash])
    assert alerts == 1
    assert missing == [":node_memory_MemAvailable_bytes:sum", "missing_rule:x:y"]  # Grafana 변수·범례 문자열은 제외, 대문자·앞 콜론 이름은 통째로


def test_observability_problems_clean_on_repo():
    """현재 저장소 상태: Alertmanager 비활성, Alert Rule 12개 그대로, 지우는 지표 미사용, pg: 이름 정의됨."""
    assert cr.observability_problems() == []


# --- R3-6: PodMonitor(Argo CD·ESO) 검사 ---------------------------------------------------------------------------

def _pm(name="argocd", ns="argocd", labels=None, regex="grpc_server_.*", port="metrics"):
    return {"kind": "PodMonitor", "metadata": {"name": name},
            "spec": {"namespaceSelector": {"matchNames": [ns]}, "selector": {"matchLabels": labels or {"a": "b"}},
                     "podMetricsEndpoints": [{"port": port, "metricRelabelings": [{"action": "drop", "sourceLabels": ["__name__"], "regex": regex}]}]}}


def test_podmonitor_clean_case():
    probs, pats = cr.podmonitor_gitops_problems([_pm()], {"d.json": "argocd_app_info"})
    assert probs == [] and len(pats) == 1


def test_podmonitor_dropped_metric_used_by_dashboard_is_caught():
    probs, _ = cr.podmonitor_gitops_problems([_pm(regex="argocd_app_info")], {"d.json": "sum(argocd_app_info)"})
    assert any("argocd_app_info" in p for p in probs)


def test_podmonitor_without_namespace_or_selector_is_caught():
    bad = _pm(); bad["spec"]["namespaceSelector"] = {}
    probs, _ = cr.podmonitor_gitops_problems([bad], {})
    assert any("namespaceSelector" in p for p in probs)


def test_podmonitor_duplicate_scrape_of_same_namespace_port_is_caught():
    probs, _ = cr.podmonitor_gitops_problems([_pm("a"), _pm("b", labels={"c": "d"})], {})
    assert any("중복" in p for p in probs)


def test_podmonitor_file_rejects_non_podmonitor_kinds():
    probs, _ = cr.podmonitor_gitops_problems([{"kind": "PrometheusRule", "metadata": {"name": "x"}, "spec": {}}], {})
    assert any("PodMonitor 가 아닌" in p for p in probs)


def test_podmonitor_wrong_port_name_is_caught():
    probs, _ = cr.podmonitor_gitops_problems([_pm(port="http")], {})
    assert any("포트 이름" in p for p in probs)


# --- R4 로깅 검사 -------------------------------------------------------------------------------------------------------
import copy  # noqa: E402

import yaml  # noqa: E402

_REPO = SCRIPTS.parent


def _loki():
    common = yaml.safe_load((_REPO / "platform/loki/values.yaml").read_text(encoding="utf-8"))
    per = {e: yaml.safe_load((_REPO / f"platform/loki/values-{e}.yaml").read_text(encoding="utf-8")) for e in ("dev", "prod")}
    grafana = yaml.safe_load((_REPO / "platform/monitoring/values.yaml").read_text(encoding="utf-8"))
    return common, per, grafana


GOOD_ALLOY = '''
loki.process "x" {
  stage.labels {
    values = { level = "" }
  }
  stage.label_keep {
    values = ["namespace", "app", "container", "level"]
  }
}
loki.write "loki" {
  endpoint {
    tenant_id           = "pg"
    max_backoff_retries = 0
  }
}
'''


def test_logging_real_config_has_no_problems():
    common, per, grafana = _loki()
    for env in ("dev", "prod"):
        assert cr.loki_config_problems(env, common, per[env], grafana) == []
    for f in (_REPO / "platform/monitoring/config/alloy").glob("*.alloy"):
        assert cr.alloy_config_problems(f.name, f.read_text(encoding="utf-8")) == []


def test_alloy_good_sample_passes():
    assert cr.alloy_config_problems("x", GOOD_ALLOY) == []


def test_alloy_id_as_label_is_caught():
    bad = GOOD_ALLOY.replace('values = { level = "" }', 'values = { level = "", job_id = "" }')
    assert any("job_id" in p for p in cr.alloy_config_problems("x", bad))


def test_alloy_label_keep_outside_allow_list_is_caught():
    bad = GOOD_ALLOY.replace('"level"]', '"level", "pod"]')
    assert any("허용 목록 밖" in p for p in cr.alloy_config_problems("x", bad))


def test_alloy_missing_label_keep_is_caught():
    bad = GOOD_ALLOY.replace("stage.label_keep", "stage.other")
    assert any("label_keep" in p for p in cr.alloy_config_problems("x", bad))


def test_alloy_wrong_tenant_is_caught():
    assert any("tenant_id" in p for p in cr.alloy_config_problems("x", GOOD_ALLOY.replace('"pg"', '"other"')))


def test_alloy_limited_retries_is_caught():
    assert any("max_backoff_retries" in p for p in cr.alloy_config_problems("x", GOOD_ALLOY.replace("= 0", "= 10")))


def test_alloy_experimental_wal_is_caught_but_comment_is_not():
    with_wal = GOOD_ALLOY.replace("tenant_id", "wal {\n enabled = true\n }\n tenant_id")
    assert any("wal" in p for p in cr.alloy_config_problems("x", with_wal))
    assert cr.alloy_config_problems("x", GOOD_ALLOY + "\n// wal { 는 쓰지 않는다\n") == []


@pytest.mark.parametrize("mutate,needle", [
    (lambda c, p, g: c["loki"].__setitem__("auth_enabled", False), "auth_enabled"),
    (lambda c, p, g: c["gateway"].__setitem__("enabled", True), "gateway"),
    (lambda c, p, g: c["ingress"].__setitem__("enabled", True), "ingress"),
    (lambda c, p, g: c["singleBinary"].__setitem__("service", {"type": "LoadBalancer"}), "ClusterIP"),
    (lambda c, p, g: c["singleBinary"]["persistence"].__setitem__("whenDeleted", "Delete"), "Retain"),
    (lambda c, p, g: c["loki"]["compactor"].__setitem__("retention_enabled", False), "retention_enabled"),
    (lambda c, p, g: c["loki"]["limits_config"].__setitem__("discover_log_levels", True), "discover_log_levels"),
    (lambda c, p, g: c["loki"]["limits_config"].pop("discover_service_name"), "service_name"),
    (lambda c, p, g: p["loki"]["limits_config"].__setitem__("retention_period", "24h"), "retention_period"),
    (lambda c, p, g: p["loki"]["limits_config"]["retention_stream"][0].__setitem__("period", "24h"), "retention_stream"),
    (lambda c, p, g: p["singleBinary"]["persistence"].__setitem__("size", "1Gi"), "PVC"),
    (lambda c, p, g: p["loki"]["storage"]["bucketNames"].__setitem__("ruler", "pg-prod-loki-123456789012"), "버킷"),
    (lambda c, p, g: g["grafana"]["resources"]["limits"].__setitem__("memory", "512Mi"), "Grafana 메모리"),
    (lambda c, p, g: g["grafana"]["additionalDataSources"][0]["secureJsonData"].__setitem__("httpHeaderValue1", "x"), "테넌트"),
])
def test_loki_config_violations_are_caught(mutate, needle):
    common, per, grafana = _loki()
    common, p, grafana = copy.deepcopy(common), copy.deepcopy(per["dev"]), copy.deepcopy(grafana)
    mutate(common, p, grafana)
    probs = cr.loki_config_problems("dev", common, p, grafana)
    assert any(needle in x for x in probs), probs


def test_loki_bucket_placeholder_is_allowed_but_other_env_prefix_is_not():
    common, per, grafana = _loki()
    assert cr.loki_config_problems("dev", common, per["dev"], grafana) == []   # REPLACE_ME 또는 실제 계정 ID
    p = copy.deepcopy(per["dev"])
    for k in ("chunks", "ruler", "admin"):
        p["loki"]["storage"]["bucketNames"][k] = "pg-prod-loki-123456789012"
    assert any("버킷" in x for x in cr.loki_config_problems("dev", common, p, grafana))


def test_loki_exposure_ingress_and_loadbalancer_are_caught():
    ing = "apiVersion: networking.k8s.io/v1\nkind: Ingress\nmetadata: {name: x}\nspec:\n  rules:\n  - host: loki.example.com\n"
    lb = "apiVersion: v1\nkind: Service\nmetadata: {name: loki}\nspec:\n  type: LoadBalancer\n"
    ok_svc = "apiVersion: v1\nkind: Service\nmetadata: {name: loki}\nspec:\n  type: ClusterIP\n"
    assert cr.loki_exposure_problems({"a.yaml": ing}) and cr.loki_exposure_problems({"b.yaml": lb})
    assert cr.loki_exposure_problems({"c.yaml": ok_svc}) == []


# --- export-loki-values.py ---------------------------------------------------------------------------------------------
exl = _load("export_loki", "export-loki-values.py")


def _tmp_values(tmp_path, env="dev"):
    d = tmp_path / "platform" / "loki"
    d.mkdir(parents=True)
    f = d / f"values-{env}.yaml"
    f.write_text((_REPO / "platform/loki" / f"values-{env}.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    return f


def test_export_loki_values_replaces_only_three_bucket_lines(tmp_path):
    f = _tmp_values(tmp_path)
    before = f.read_text(encoding="utf-8")
    assert exl.write_values("dev", "pg-dev-loki-123456789012", tmp_path) == 3
    after = f.read_text(encoding="utf-8")
    assert after.count("pg-dev-loki-123456789012") == 3
    assert [l for l in before.splitlines() if "loki-" not in l] == [l for l in after.splitlines() if "loki-" not in l]


@pytest.mark.parametrize("env,bucket", [("dev", "pg-prod-loki-123456789012"), ("dev", "pg-dev-loki-12345"), ("dev", "mybucket"), ("prod", "pg-dev-loki-123456789012")])
def test_export_loki_values_rejects_wrong_names(tmp_path, env, bucket):
    _tmp_values(tmp_path, env)
    with pytest.raises(SystemExit):
        exl.write_values(env, bucket, tmp_path)


def test_dev_placeholder_bucket_is_rejected_but_prod_is_allowed():
    common, per, grafana = _loki()
    dev = copy.deepcopy(per["dev"])
    for k in ("chunks", "ruler", "admin"):
        dev["loki"]["storage"]["bucketNames"][k] = "pg-dev-loki-REPLACE_ME"
    assert any("REPLACE_ME" in x for x in cr.loki_config_problems("dev", common, dev, grafana))
    prod = copy.deepcopy(per["prod"])
    for k in ("chunks", "ruler", "admin"):
        prod["loki"]["storage"]["bucketNames"][k] = "pg-prod-loki-REPLACE_ME"
    assert cr.loki_config_problems("prod", common, prod, grafana) == []


# --- 대시보드 4개 구조 검사 (2026-12-11 재구성) ----------------------------------------------------------------------

def _dash_copy(tmp_path, monkeypatch):
    import json
    import shutil
    for f in cr.DASH_DIR.glob("*.json"):
        shutil.copy(f, tmp_path / f.name)
    monkeypatch.setattr(cr, "DASH_DIR", tmp_path)
    return json


def test_dashboard_design_passes_for_repo():
    assert cr.dashboard_design_problems() == []


@pytest.mark.parametrize("key,value,expect", [
    ("tags", ["parking-guardian", "phase2"], "태그"),
    ("refresh", "10s", "새로고침"),
    ("title", "01 Overview (Phase 2)", "uid/title"),
])
def test_dashboard_design_catches_bad_metadata(tmp_path, monkeypatch, key, value, expect):
    json = _dash_copy(tmp_path, monkeypatch)
    f = tmp_path / "overview.json"
    d = json.loads(f.read_text(encoding="utf-8"))
    d[key] = value
    f.write_text(json.dumps(d), encoding="utf-8")
    assert any(expect in p for p in cr.dashboard_design_problems())


def test_dashboard_design_catches_duplicate_panel_id_and_extra_file(tmp_path, monkeypatch):
    json = _dash_copy(tmp_path, monkeypatch)
    f = tmp_path / "logs.json"
    d = json.loads(f.read_text(encoding="utf-8"))
    d["panels"][1]["id"] = d["panels"][0]["id"]
    f.write_text(json.dumps(d), encoding="utf-8")
    (tmp_path / "old-phase2.json").write_text("{}", encoding="utf-8")
    probs = cr.dashboard_design_problems()
    assert any("id 가 중복" in p for p in probs)
    assert any("4개가 아니다" in p for p in probs)


def test_dashboard_design_catches_collapsed_row_mismatch(tmp_path, monkeypatch):
    json = _dash_copy(tmp_path, monkeypatch)
    f = tmp_path / "infrastructure.json"
    d = json.loads(f.read_text(encoding="utf-8"))
    for p in d["panels"]:
        if p["type"] == "row" and p["collapsed"]:
            p["panels"] = []
            break
    f.write_text(json.dumps(d), encoding="utf-8")
    assert any("접힌 Row" in p for p in cr.dashboard_design_problems())


# --- R6-4 최종 Worker 구성 ------------------------------------------------------------------------------------------------

def _final_objs():
    dep = {"kind": "Deployment", "metadata": {"name": "inference-worker"},
           "spec": {"template": {"metadata": {"annotations": {}}, "spec": {
               "initContainers": [{"name": "fetch-models", "args": ['aws s3 sync "s3://${MODELS_BUCKET}/${MODEL_VERSION}-onnx/" /models/onnx/'],
                                   "resources": {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"memory": "512Mi"}}}],
               "containers": [{"name": "inference-worker", "image": "123.dkr.ecr/parking-guardian/inference-worker:t",
                               "resources": {"requests": {"cpu": "1000m", "memory": "1.5Gi"}, "limits": {"memory": "2Gi"}}}]}}}}
    cfg = {"kind": "ConfigMap", "metadata": {"name": "inference-worker-config-abc"},
           "data": {"INFERENCE_BACKEND": "onnx", "ONNX_NUM_THREADS": "1"}}
    return [dep, cfg]


def test_final_worker_config_is_ok():
    assert cr.worker_final_problems(_final_objs()) == []


def test_final_worker_config_catches_pytorch_leftovers_and_wrong_values():
    bad = _final_objs()
    spec = bad[0]["spec"]["template"]["spec"]
    spec["containers"][0]["image"] = "123.dkr.ecr/parking-guardian/inference-worker-onnx:t"
    spec["initContainers"][0]["args"] = ['aws s3 sync "s3://${MODELS_BUCKET}/${MODEL_VERSION}/" /models/']
    spec["initContainers"][0]["resources"]["limits"]["memory"] = "256Mi"
    spec["containers"][0]["resources"]["requests"]["cpu"] = "800m"
    bad[1]["data"] = {"INFERENCE_BACKEND": "yolo", "TORCH_NUM_THREADS": "1"}
    bad[0]["spec"]["template"]["metadata"]["annotations"] = {"pg/inference-backend": "onnx"}
    probs = cr.worker_final_problems(bad)
    assert len(probs) == 8, probs


# --- IncidentOps 는 dev 전용(PR-2 I3·I5): 라벨·null 경로가 Prod 로 새지 않고, 기존 PG 규칙·경로가 바뀌지 않는다 ---------

def _mon_copy(tmp_path, monkeypatch):
    repo = _repo_copy(tmp_path, monkeypatch)
    monkeypatch.setattr(cr, "MON", repo / "platform" / "monitoring")
    monkeypatch.setattr(cr, "RULES_DIR", repo / "platform" / "monitoring" / "config" / "rules")
    return repo


def _io(env, repo):
    out = subprocess.run(["kubectl", "kustomize", str(repo / "platform" / "monitoring" / "overlays" / env)], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return cr.incidentops_monitoring_problems(env, [d for d in cr.yaml.safe_load_all(out) if d])


def _edit(path, old, new):
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_incidentops_labels_and_routes_are_dev_only_in_the_repository(tmp_path, monkeypatch):
    repo = _mon_copy(tmp_path, monkeypatch)
    assert _io("dev", repo) == []
    assert _io("prod", repo) == []


def test_incidentops_labels_in_the_common_rule_file_reach_prod_and_are_caught(tmp_path, monkeypatch):
    repo = _mon_copy(tmp_path, monkeypatch)
    _edit(repo / "platform/monitoring/config/rules/pg-alerts.yaml", "severity: critical\n", "severity: critical\n            incidentops: \"true\"\n")
    assert any("IncidentOps 전용 라벨" in p for p in _io("prod", repo))


def test_a_null_route_in_the_common_values_is_caught(tmp_path, monkeypatch):
    repo = _mon_copy(tmp_path, monkeypatch)
    _edit(repo / "platform/monitoring/values.yaml", "      routes:\n", "      routes:\n        - matchers: ['incidentops=\"true\"']\n          receiver: \"null\"\n")
    assert any("공통 values.yaml 에 IncidentOps 경로" in p for p in _io("prod", repo))


def test_dropping_an_existing_pg_route_in_dev_is_caught(tmp_path, monkeypatch):
    repo = _mon_copy(tmp_path, monkeypatch)
    _edit(repo / "platform/monitoring/values-dev.yaml", "        - matchers: ['severity=\"warning\"']\n          receiver: slack\n          repeat_interval: 4h\n", "")
    assert any("기존 PG 알림 경로" in p for p in _io("dev", repo))


def test_a_label_patch_that_lands_on_the_wrong_rule_is_caught(tmp_path, monkeypatch):
    repo = _mon_copy(tmp_path, monkeypatch)
    _edit(repo / "platform/monitoring/overlays/dev/kustomization.yaml", "/spec/groups/0/rules/2/labels/incidentops", "/spec/groups/0/rules/1/labels/incidentops")
    probs = _io("dev", repo)
    assert any("PGWorkerDown" in p for p in probs) and any("PGE2EP95High" in p for p in probs)


def test_changing_a_pg_rule_threshold_in_the_dev_overlay_is_caught(tmp_path, monkeypatch):
    repo = _mon_copy(tmp_path, monkeypatch)
    _edit(repo / "platform/monitoring/overlays/dev/kustomization.yaml", "      - op: add\n        path: /spec/groups/1/rules/0/labels/workload\n",
          "      - op: replace\n        path: /spec/groups/1/rules/0/for\n        value: 1m\n      - op: add\n        path: /spec/groups/1/rules/0/labels/workload\n")
    assert any("PGHttp5xxRateHigh 의 expr·for" in p for p in _io("dev", repo))


def test_incidentops_routing_in_a_prod_values_file_is_caught(tmp_path, monkeypatch):
    repo = _mon_copy(tmp_path, monkeypatch)
    (repo / "platform/monitoring/values-prod.yaml").write_text("alertmanager:\n  config:\n    receivers:\n      - name: \"null\"\n", encoding="utf-8")
    assert any("values-prod.yaml 에 IncidentOps 라우팅" in p for p in _io("prod", repo))


# PR-3b: Collector 경로는 시험용 워크로드 하나의 not-ready 로 고정한다
@pytest.mark.parametrize("old,new", [
    ("'workload=\"io-live-web3\"', ", ""),                                            # 모든 워크로드의 not-ready
    ("workload=\"io-live-web3\"", "workload=\"backend\""),                            # 실제 서비스
    ("'workload=\"io-live-web3\"', 'fault_class=\"not-ready\"'", "'workload=\"io-live-web3\"'"),  # 모든 장애 유형
    ("          receiver: incidentops-collector\n", "          receiver: incidentops-collector\n          continue: true\n"),
    ("        - matchers: ['incidentops=\"true\"', 'fault_class!=\"signal\"']\n          receiver: \"null\"\n", ""),  # 차단 경로 삭제
    ("send_resolved: true\n            http_config", "send_resolved: false\n            http_config"),
    ("credentials_file: /etc/alertmanager/secrets/incidentops-collector-token/token", "credentials: plain-token"),
    ("      - incidentops-collector-token\n", ""),                                    # 토큰 마운트 누락
    ("      - slack-webhook\n", ""),                                                  # 기존 Slack 비밀 누락
    ("'workload=\"io-lab-oom\"', ", ""),                                              # 모든 워크로드의 OOM
    ("'workload=\"io-lab-oom\"', 'fault_class=\"oom\"'", "'workload=\"io-lab-oom\"'"),     # 같은 장애로 조사 2건
])
def test_widening_or_breaking_the_collector_route_is_caught(tmp_path, monkeypatch, old, new):
    repo = _mon_copy(tmp_path, monkeypatch)
    _edit(repo / "platform/monitoring/values-dev.yaml", old, new)
    assert _io("dev", repo) != []


def test_reverting_the_collector_link_completely_is_allowed(tmp_path, monkeypatch):
    repo = _mon_copy(tmp_path, monkeypatch)
    f = repo / "platform/monitoring/values-dev.yaml"
    v = yaml.safe_load(f.read_text(encoding="utf-8"))
    am = v["alertmanager"]
    am.pop("alertmanagerSpec")
    del am["config"]["route"]["routes"][:2]  # Collector 경로 두 개(io-live-web3, io-lab-oom)
    am["config"]["receivers"].pop(1)
    f.write_text(yaml.safe_dump(v, allow_unicode=True, sort_keys=False), encoding="utf-8")
    assert _io("dev", repo) == []


# --- Blackbox Exporter(IncidentOps http-probe, dev 전용) -------------------------------------------------------------------

def _bb_values(repo):
    return repo / "platform" / "blackbox-exporter" / "values.yaml"


def test_blackbox_exporter_is_dev_only_and_consistent():
    assert cr.blackbox_exporter_problems(yaml.safe_load((SCRIPTS.parent / "argocd/envs/dev/apps/blackbox-exporter.yaml").read_text(encoding="utf-8"))) == []
    assert not (SCRIPTS.parent / "argocd/envs/prod/apps/blackbox-exporter.yaml").exists()


def test_blackbox_unpinned_chart_is_caught(tmp_path, monkeypatch):
    repo = _repo_copy(tmp_path, monkeypatch)
    f = repo / "argocd/envs/dev/apps/blackbox-exporter.yaml"
    f.write_text(f.read_text(encoding="utf-8").replace("targetRevision: 12.1.1", "targetRevision: 12.*"), encoding="utf-8")
    assert any("고정" in p for p in cr.argocd_problems("dev"))


def test_blackbox_external_exposure_is_caught(tmp_path, monkeypatch):
    repo = _repo_copy(tmp_path, monkeypatch)
    f = _bb_values(repo)
    t = f.read_text(encoding="utf-8")
    f.write_text(t.replace("  type: ClusterIP", "  type: LoadBalancer"), encoding="utf-8")
    assert any("ClusterIP" in p for p in cr.argocd_problems("dev"))
    f.write_text(t.replace("ingress:\n  enabled: false", "ingress:\n  enabled: true"), encoding="utf-8")
    assert any("ingress" in p for p in cr.argocd_problems("dev"))


def test_blackbox_extra_module_or_redirects_are_caught(tmp_path, monkeypatch):
    repo = _repo_copy(tmp_path, monkeypatch)
    f = _bb_values(repo)
    t = f.read_text(encoding="utf-8")
    f.write_text(t.replace("  modules:\n", "  modules:\n    tcp_connect:\n      prober: tcp\n"), encoding="utf-8")
    assert any("http_2xx 하나" in p for p in cr.argocd_problems("dev"))
    f.write_text(t.replace("follow_redirects: false", "follow_redirects: true"), encoding="utf-8")
    assert any("follow_redirects" in p for p in cr.argocd_problems("dev"))


def test_blackbox_missing_in_dev_is_caught(tmp_path, monkeypatch):
    repo = _repo_copy(tmp_path, monkeypatch)
    (repo / "argocd/envs/dev/apps/blackbox-exporter.yaml").unlink()
    assert any("Application 목록" in p for p in cr.argocd_problems("dev"))
