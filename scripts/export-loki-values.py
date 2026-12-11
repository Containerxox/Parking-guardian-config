#!/usr/bin/env python3
"""infra 리포 data 스택의 Terraform 출력 loki_bucket_name → platform/loki/values-<환경>.yaml 의 버킷 이름 세 곳.

  python scripts/export-loki-values.py --env dev                       # infra 리포가 ../parking-guardian-infra 에 있을 때
  python scripts/export-loki-values.py --env dev --infra D:/path/infra
  python scripts/export-loki-values.py --env dev --bucket pg-dev-loki-123456789012   # terraform 없이 직접 지정(이름 형식만 검사)

실행 전: AWS_PROFILE=parking-guardian (terraform output 이 S3 backend 의 State 를 읽는다. AWS 에 쓰지 않는다).
data 스택에 출력 loki_bucket_name 이 없으면(apply 전) 실패한다. 값은 식별자(버킷 이름)뿐이고 자격 증명이 아니다.
같은 파일에서 REPLACE_ME 또는 이전 버킷 이름만 바꾸고 나머지(보존·PVC)는 건드리지 않는다.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ENVS = ("dev", "prod")
NAME_RE = re.compile(r"pg-(dev|prod)-loki-\d{12}")
LINE_RE = re.compile(r"^(\s+(?:chunks|ruler|admin):\s*)(\S+)\s*$", re.M)


def bucket_from_terraform(infra: Path, env: str) -> str:
    stack = infra / "terraform" / "envs" / env / "data"
    if not (stack / "versions.tf").exists():
        sys.exit(f"스택 폴더가 아니다: {stack}")
    r = subprocess.run(["terraform", f"-chdir={stack}", "output", "-json"], capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        sys.exit(f"terraform output 실패:\n{r.stderr}")
    out = json.loads(r.stdout or "{}")
    if "loki_bucket_name" not in out:
        sys.exit("data 스택 출력에 loki_bucket_name 이 없다. infra 의 data 스택을 apply(승인 후)해야 생긴다.")
    return out["loki_bucket_name"]["value"]


def write_values(env: str, bucket: str, root: Path = REPO_ROOT) -> int:
    if not NAME_RE.fullmatch(bucket) or not bucket.startswith(f"pg-{env}-loki-"):
        sys.exit(f"버킷 이름 형식이 pg-{env}-loki-<계정 ID 12자리> 가 아니다: {bucket}")
    path = root / "platform" / "loki" / f"values-{env}.yaml"
    text = path.read_text(encoding="utf-8")
    new, n = LINE_RE.subn(lambda m: f"{m.group(1)}{bucket}", text)
    if n != 3:
        sys.exit(f"{path.name} 에서 chunks/ruler/admin 세 줄을 찾지 못했다(찾은 수 {n})")
    path.write_text(new, encoding="utf-8", newline="\n")
    return n


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", required=True, choices=ENVS)
    ap.add_argument("--infra", type=Path, default=REPO_ROOT.parent / "parking-guardian-infra")
    ap.add_argument("--bucket", help="terraform 없이 버킷 이름을 직접 지정")
    args = ap.parse_args()
    bucket = args.bucket or bucket_from_terraform(args.infra, args.env)
    write_values(args.env, bucket)
    print(f"platform/loki/values-{args.env}.yaml 의 버킷 이름을 {bucket} 로 바꿨다. 커밋 전에 git diff 로 확인한다.")


if __name__ == "__main__":
    main()
