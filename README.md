# parking-guardian-config

Parking Guardian의 Kubernetes Manifest와 Argo CD 설정을 관리하는 GitOps 레포지토리입니다. 배포, 자동 확장, 모니터링 및 로깅을 구성합니다.

## CI/CD 배포 흐름

```text
App (develop push)
    → GitHub Actions (이미지 빌드)
    → Amazon ECR (이미지 Push)
    → Config (Dev 이미지 태그 변경)
    → Argo CD (Sync)
    → Dev EKS
```

Prod는 Dev에서 검증한 이미지 태그를 Prod Overlay에 반영하여 배포합니다. 환경마다 Root Application 1개와 하위 Application 10개를 관리합니다.

## 레포지토리 구조

```text
apps/parking-guardian/
├── base/                   공통 Manifest
├── components/             환경 설정 주입
└── overlays/
    ├── dev/                Dev 환경 설정
    └── prod/               Prod 환경 설정
argocd/envs/                환경별 Argo CD Application
platform/                   KEDA, Karpenter, Monitoring, Alloy, Loki 등
scripts/                    설정 생성 및 검증
```

Kustomize의 환경별 `env/`에서 이미지 태그를 지정하고, 상위 Overlay에서 환경 설정을 주입합니다.

## Dev / Prod 배포 구성

| 항목 | Dev | Prod |
|---|---|---|
| EKS | 독립 클러스터 | 독립 클러스터 |
| Frontend | 1개 | 2개 |
| Backend (HPA) | 1~2개 | 2~4개 |
| Relay | 1개 | 1개 |
| Worker (KEDA) | 0~3개 | 2~3개 |
| PDB | 미적용 | Backend, Frontend, Worker |
| AZ 분산 | ScheduleAnyway (가능하면) | DoNotSchedule (필수: Backend, Frontend, Worker) |
| Loki 로그 보존 | 7일 | 30일 |

- Dev는 개발·기능 검증용으로 비용 절감을 우선하고, Prod는 서비스 가용성과 안정적인 AI 추론을 우선하도록 구성했습니다.
- 위 Replica 수는 부하 시험으로 정한 최적값이 아니라 **설계상의 초기값**입니다. HPA·KEDA의 확장 기준은 두 환경이 같습니다.
- Dev와 Prod의 배포와 서비스 정상 동작을 확인했습니다. Prod는 이전 설정(Worker 1~2개)으로 검증한 뒤 삭제했고, 현재 Prod 설정(Worker 2~3개, Worker PDB, Worker AZ 분산 필수)으로는 구축·검증하지 않았습니다.
- 75분 부하 시험(R7)은 Dev에서 Frontend 2개, Backend HPA 2~4개, Worker 0~3개 설정으로 실행한 기록이며, 현재 Dev 설정과 다릅니다.

## 자동 확장

| 도구 | 대상 | 확장 기준 |
|---|---|---|
| HPA | Backend Pod | CPU 사용률 70% (Request 기준) |
| KEDA | AI Worker Pod | SQS 메시지 수 (목표 5개) |
| Karpenter | EC2 Node | Pod 스케줄링 요구 및 리소스 |

- System Node Group: Argo CD, KEDA, Karpenter 등 시스템 Pod 실행
- General NodePool: Backend, Frontend, Relay 실행
- Inference NodePool: AI Worker 전용 노드
- Dev Worker는 유휴 시 0개까지 축소하며, Karpenter는 불필요한 노드를 정리합니다. Prod Worker는 최소 2개를 유지합니다.
- 노드 한도(설계 초기값): General NodePool은 Dev 2대, Prod 3대(교체 노드 여유), Inference NodePool은 두 환경 모두 4대, System Node Group은 Dev 0/2/3, Prod 2/2/2입니다.
- 계정 vCPU 쿼터는 32 상향을 전제로 설계했습니다(확인한 현재 값은 16, 상향은 미신청). 노드 수·vCPU 계산과 Dev·Prod 동시 운영·업데이트 제한은 Infra 저장소 README의 "vCPU 쿼터와 동시 운영 제한"에 있습니다.

## 모니터링 및 로깅

| 도구 | 역할 |
|---|---|
| Prometheus | 애플리케이션 및 Kubernetes 메트릭 수집 |
| Grafana | 메트릭 및 로그 시각화 |
| Alloy | Pod 로그 및 Kubernetes 이벤트 수집 |
| Loki | 로그 저장 및 검색 (S3 연동) |

- Grafana 대시보드: Overview, Inference & Autoscaling, Infrastructure, Logs
- JSON 구조화 로그의 `job_id`, `event_id`, `session_id`로 작업 추적
- Prometheus 알림 규칙은 구성되어 있으나 Alertmanager는 비활성 상태입니다.

## 배포 방법

Infra 레포로 EKS와 기반 도구를 구축한 뒤 ECR 이미지, Secrets Manager 비밀 값, S3 모델을 준비합니다.

```powershell
# 저장소 루트에서 실행
$env:AWS_PROFILE = "parking-guardian"
python scripts/export-config-env.py --env dev
python scripts/export-loki-values.py --env dev
python scripts/check-render.py
```

환경별 이미지 태그와 생성된 설정을 확인하여 Git에 반영한 뒤 Root Application을 적용합니다.

```powershell
aws eks update-kubeconfig --name pg-dev --region ap-northeast-2
kubectl apply -f argocd/envs/dev/root.yaml
kubectl -n argocd get applications
```

Prod는 `--env prod`, `pg-prod`, `argocd/envs/prod/root.yaml`을 사용합니다. 최초 관리자 계정은 별도로 생성해야 합니다.

이후 변경은 Config 레포의 `main` 브랜치를 통해 반영합니다. 비밀번호, 토큰 및 Webhook URL은 Git에 저장하지 않고 Secrets Manager와 ESO로 관리합니다.

## 관련 레포지토리

| Repository | 역할 |
|---|---|
| [App](https://github.com/Containerxox/Parking-guardian) | 애플리케이션 및 AI 추론 |
| [Infra](https://github.com/Containerxox/parking-guardian-infra) | Terraform 기반 AWS 인프라 |
| [Config](https://github.com/Containerxox/Parking-guardian-config) | Kubernetes 및 GitOps 배포 |
