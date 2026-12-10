#!/usr/bin/env python3
"""infra 리포의 Terraform 출력값 → apps/parking-guardian/overlays/<환경>/env/config.env

세 스택의 `terraform output -json` 을 읽어 config.env.example 과 같은 키 순서로 파일을 쓴다.
  shared  : ecr_repository_urls                    (환경과 무관, 계정에 하나)
  network : alb_security_group_id                  (envs/<환경>/network)
  data    : db_host, db_port, db_name, photos/models_bucket_name, app_fqdn, acm_certificate_arn,
            secret_names, db_master_secret_arn, judgement_queue_url, judgement_dlq_url,
            alb_name, alb_logs_bucket_name   (envs/<환경>/data)
MODEL_VERSION 은 Terraform 출력이 아니라 모델 버킷 안의 접두어(v1, v2, ...)라 인자로 받는다.

실행 전: AWS_PROFILE=parking-guardian (terraform output 이 S3 backend 의 State 를 읽는다. AWS 에 쓰지 않는다).
각 스택 폴더에서 `terraform init -backend-config=../../../backend.hcl` 이 한 번은 되어 있어야 한다.
  python scripts/export-config-env.py --env dev                       # infra 리포가 ../parking-guardian-infra 에 있을 때
  python scripts/export-config-env.py --env dev --infra D:/path/infra --model-version v2

이 PC 의 CRLF 문제 때문에 셸 스크립트가 아니라 Python 이다. 출력 파일은 LF, BOM 없음.
출력 config.env 는 Git 에 커밋한다(Argo CD 가 Git 에서 빌드). 값은 식별자뿐이고 자격 증명은 Secrets Manager 에만 있다.
저장소가 공개이므로, 이 스크립트는 자격 증명처럼 보이는 값이 섞이면 파일을 쓰지 않고 실패한다.

data 스택에 출력 alb_name, alb_logs_bucket_name 이 없으면(옛 State) 실패한다. infra 에서 data 스택을 apply 해야 State 에 생긴다
(출력만 추가된 변경이라 실제 리소스는 바뀌지 않는다).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ENVS = ("dev", "prod")

# 자격 증명처럼 보이는 값을 막는 안전장치. AWS 액세스 키, 개인 키, JWT, Slack 웹훅 주소
SECRET_PATTERNS = [
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."),
    re.compile(r"hooks\.slack\.com"),
    re.compile(r"(?i)(password|passwd|secret_key|token)\s*="),
]


def terraform_output(stack_dir: Path) -> dict:
    """`terraform output -json` 을 실행해 {이름: 값} 으로 돌려준다."""
    if not (stack_dir / "versions.tf").exists():
        sys.exit(f"스택 폴더가 아니다: {stack_dir}")
    result = subprocess.run(
        ["terraform", f"-chdir={stack_dir}", "output", "-json"],
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode != 0:
        sys.exit(f"terraform output 실패 ({stack_dir.name}):\n{result.stderr}")
    raw = json.loads(result.stdout)
    if not raw:
        sys.exit(f"{stack_dir.name} 스택의 출력이 비어 있다. init/apply 가 됐는지, AWS_PROFILE 이 맞는지 확인.")
    return {k: v["value"] for k, v in raw.items()}


def require(outputs: dict, key: str, stack: str) -> object:
    """Terraform 출력에서 키를 읽는다. 없으면 어느 스택을 apply 해야 하는지 알려 주고 종료한다."""
    if key not in outputs:
        sys.exit(f"{stack} 스택의 출력 {key} 가 State 에 없다. infra 에서 그 스택을 apply 해 출력을 State 에 반영한다.")
    return outputs[key]


def build_values(shared: dict, network: dict, data: dict, model_version: str) -> dict:
    """config.env 의 키·값. 키 순서와 이름은 config.env.example 과 같다."""
    ecr = shared["ecr_repository_urls"]
    photos = data["photos_bucket_name"]
    return {
        "AWS_REGION": "ap-northeast-2",
        "DB_HOST": data["db_host"],
        "DB_PORT": str(data["db_port"]),
        "DB_NAME": data["db_name"],
        "S3_BUCKET": photos,
        "CORS_ORIGINS": f"https://{data['app_fqdn']}",
        "SQS_QUEUE_URL": data["judgement_queue_url"],
        "SQS_DLQ_URL": data["judgement_dlq_url"],
        "MODELS_BUCKET": data["models_bucket_name"],
        "MODEL_VERSION": model_version,
        "ECR_BACKEND": ecr["backend"],
        "ECR_FRONTEND": ecr["frontend"],
        "ECR_INFERENCE_WORKER": ecr["inference-worker"],
        "APP_HOST": data["app_fqdn"],
        "ACM_CERTIFICATE_ARN": data["acm_certificate_arn"],
        "ALB_SECURITY_GROUP_ID": network["alb_security_group_id"],
        "ALB_NAME": require(data, "alb_name", "data"),
        "ALB_LOGS_BUCKET": require(data, "alb_logs_bucket_name", "data"),
        "SECRET_NAME_APP": data["secret_names"]["app"],
        "SECRET_NAME_SEED": data["secret_names"]["seed"],
        "RDS_SECRET_ARN": data["db_master_secret_arn"],
    }


def check_values(values: dict) -> None:
    """빈 값과 자격 증명처럼 보이는 값을 막는다. 문제가 있으면 종료한다."""
    missing = [k for k, v in values.items() if not v]
    if missing:
        sys.exit(f"값이 비어 있다: {missing}")
    for key, value in values.items():
        line = f"{key}={value}"
        for pattern in SECRET_PATTERNS:
            if pattern.search(line):
                sys.exit(f"자격 증명처럼 보이는 값이라 쓰지 않는다: 키 {key} (패턴 {pattern.pattern})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", required=True, choices=ENVS, help="환경 (overlays/<env>/env/config.env 를 만든다)")
    parser.add_argument("--infra", type=Path, default=REPO_ROOT.parent / "parking-guardian-infra",
                        help="parking-guardian-infra 리포 경로 (기본: 이 리포 옆)")
    parser.add_argument("--model-version", default="v1", help="모델 버킷 안 접두어 (기본 v1)")
    parser.add_argument("--out", type=Path, default=None, help="출력 파일 (기본 apps/parking-guardian/overlays/<env>/env/config.env)")
    args = parser.parse_args()

    out = args.out or (REPO_ROOT / "apps" / "parking-guardian" / "overlays" / args.env / "env" / "config.env")
    if not os.environ.get("AWS_PROFILE"):
        print("경고: AWS_PROFILE 이 비어 있다. 기본 프로필(다른 계정일 수 있음)로 State 를 읽는다.", file=sys.stderr)

    tf = args.infra / "terraform"
    shared = terraform_output(tf / "shared")
    network = terraform_output(tf / "envs" / args.env / "network")
    data = terraform_output(tf / "envs" / args.env / "data")

    values = build_values(shared, network, data, args.model_version)
    check_values(values)

    lines = ["# generated by scripts/export-config-env.py. 수정하지 말고 다시 생성해 커밋한다(식별자만, 자격 증명 없음)."]
    lines += [f"{k}={v}" for k, v in values.items()]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {out} ({len(values)} keys)")


if __name__ == "__main__":
    main()
