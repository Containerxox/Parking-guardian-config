# parking-guardian-config

Parking Guardian 의 Kubernetes 매니페스트(Kustomize)와 Argo CD 설정을 담은 GitOps 레포지토리입니다. 이 레포의 `main` 브랜치가 클러스터의 원하는 상태이고, Argo CD 가 이를 클러스터에 반영합니다.

이 레포는 **공개(Public)** 입니다. 비밀번호, 토큰, 인증 키, Webhook URL 은 절대 넣지 않습니다. 그런 값은 AWS Secrets Manager 에만 있고 External Secrets Operator 가 클러스터로 가져옵니다. 이 레포에 있는 값은 식별자(계정 ID, 버킷 이름, ARN 등)뿐입니다.

## 배포 흐름

```text
App 레포 develop push -> GitHub Actions 가 이미지 빌드 후 ECR 푸시
  -> 이 레포의 dev overlay 이미지 태그 갱신 커밋
  -> dev 클러스터의 Argo CD 가 변경을 감지해 반영
prod: dev 에서 검증된 같은 이미지를 승격(promote)한다. 방식은 재설계 Stage 6 에서 정한다.
```

## 현재 배포 구성

- 비동기 구조: backend(API), frontend, inference-worker(AI 판정), relay(아웃박스 재발행)
- dev 와 prod 는 **별도 클러스터**이고 각자의 Argo CD 가 자기 환경 경로만 봅니다.
- Phase 1 의 `inference` 서비스는 없습니다.

## 구조

```text
apps/parking-guardian/
  base/                   환경과 무관한 공통 매니페스트
  components/inject-config/  config.env 값을 매니페스트의 자리표시자에 채우는 replacements
  overlays/<dev|prod>/
    kustomization.yaml    최상위. Argo CD 가 보는 경로(env/ 의 결과에 inject-config 를 적용)
    env/                  base + 환경 수치(HPA, replicas, PDB, AZ 분산) + config.env + 이미지 태그
argocd/envs/<dev|prod>/   root.yaml 과 Application 7개(platform, keda, karpenter, karpenter-config, monitoring, monitoring-config, parking-guardian)
platform/                 공용 설정(ClusterSecretStore, StorageClass), KEDA 값, Karpenter 값·노드 규격(karpenter-config/overlays/<환경>/), 모니터링(overlays/<환경>/ 이 비밀 이름 지정)
scripts/                  export-config-env.py(Terraform 출력 → config.env), check-render.py(렌더링·비밀 검사)
```

### 왜 overlay 가 두 층인가

`env/` 안에서 `images:` 가 이미지 태그를 붙이고, 그 위 층에서 replacements 가 레지스트리 주소를 채웁니다. 한 층에 합치면 kustomize 가 replacements 를 `images:` 보다 먼저 실행해서 태그가 적용되지 않습니다(렌더 결과가 `:placeholder` 로 남음). 앱 레포 CI 는 `overlays/dev/env/kustomization.yaml` 의 `newTag` 줄만 바꿉니다.

### 환경별 차이

| 항목 | dev | prod |
|---|---|---|
| 호스트 | `dev.pg.<도메인>` | `pg.<도메인>` |
| backend HPA | 1~2 | 2~4 |
| frontend | 1 | 2 |
| PDB | 없음(Pod 1개면 드레인을 막는다) | backend, frontend |
| AZ 분산 | 가능하면(ScheduleAnyway) | 필수(DoNotSchedule) |
| Worker(KEDA) | 0~1 | 1~2 |
| 데모 데이터(`SEED_DEMO_DATA`) | 1 | 0 |

수치는 설계상의 시작값이며 측정으로 정한 값이 아닙니다(Stage 8 에서 부하 측정으로 조정). Pod 를 여러 AZ 에 분산하는 것만으로 전체 시스템의 고가용성이 보장되지는 않습니다(DB, NAT 등은 별개).

## config.env 만들기

Terraform 이 만든 값(계정 ID, 버킷, ARN 등)을 `overlays/<환경>/env/config.env` 로 내보냅니다. 값은 식별자뿐이고 Argo CD 가 Git 에서 빌드하므로 커밋합니다. 직접 고치지 말고 다시 생성합니다.

```powershell
$env:AWS_PROFILE = "parking-guardian"        # Terraform State(S3)를 읽는 데 쓴다. AWS 에 쓰지 않는다
python scripts/export-config-env.py --env dev
```

모든 값은 Terraform 출력을 그대로 읽습니다(`alb_name` 출력이 State 에 없으면 스크립트가 어느 스택을 apply 해야 하는지 알려 주고 멈춥니다). prod 는 인프라를 만든 뒤에 같은 방법으로 만듭니다. 그 전에는 `config.env.example` 의 가짜 값으로 렌더링 구조만 검증합니다.

## 검증 (클러스터·AWS 불필요)

```powershell
$env:PYTHONUTF8 = "1"
python scripts/check-render.py            # dev, prod 렌더링 + Argo CD 앱 + 저장소 비밀 스캔
python -m pytest scripts/test_check_render.py
```

## 적용

Infra 레포로 EKS 와 Argo CD 를 먼저 구축하고, 이미지가 ECR 에 올라가 `newTag` 가 실제 태그가 된 **뒤에** 한 번만 실행합니다. 태그가 `unset` 인 채 동기화하면 `ImagePullBackOff` 가 됩니다. 비밀 값(Secrets Manager)과 모델(S3)도 먼저 준비해야 합니다.

```powershell
aws eks update-kubeconfig --name pg-dev --region ap-northeast-2
kubectl apply -f argocd/envs/dev/root.yaml
kubectl -n argocd get applications     # Synced / Healthy 확인
```

이후 변경은 Git 에 커밋하면 Argo CD 가 반영합니다. `kubectl` 로 직접 고친 내용은 Git 상태로 되돌려집니다.

## 알려진 한계 (Stage 5 시점)

- Alertmanager 는 꺼져 있고 Slack ExternalSecret 은 없습니다. Slack 연동은 Stage 7 에서 합니다(`platform/monitoring/values.yaml`, `platform/monitoring/overlays/*`).
- 대시보드 중 Phase 1 전용(`inference`, `phase-comparison`)은 데이터가 없습니다. Stage 7 에서 정리합니다.
- 렌더링과 구조 검사만 했고, 클러스터에서의 동작(Pod 기동, ALB 생성, 비밀 동기화)은 배포 후에 확인합니다.

## 관련 레포지토리

| Repository | 설명 | GitHub |
|---|---|---|
| App | 애플리케이션 소스 코드 및 AI 추론 로직 | [Containerxox/Parking-guardian](https://github.com/Containerxox/Parking-guardian) |
| Infra | Terraform 기반 AWS 인프라 구축 및 관리 | [Containerxox/parking-guardian-infra](https://github.com/Containerxox/parking-guardian-infra) |
| Config | Kubernetes 매니페스트 및 Argo CD GitOps 배포 설정 (이 레포) | [Containerxox/Parking-guardian-config](https://github.com/Containerxox/Parking-guardian-config) |
