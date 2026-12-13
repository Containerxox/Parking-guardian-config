# parking-guardian-config

Parking Guardian 의 Kubernetes 매니페스트(Kustomize)와 Argo CD 설정을 담은 GitOps 레포지토리입니다. 이 레포의 `main` 브랜치가 클러스터의 원하는 상태이고, Argo CD 가 이를 클러스터에 반영합니다. 앱 안에서 일어나는 일은 App 레포, AWS 리소스는 Infra 레포가 맡고, 이 레포는 **클러스터 안의 배포, 자동 확장, 모니터링, 로깅**을 담당합니다.

이 레포는 **공개(Public)** 입니다. 비밀번호, 토큰, 인증 키, Webhook URL 은 절대 넣지 않습니다. 그런 값은 AWS Secrets Manager 에만 있고 External Secrets Operator 가 클러스터로 가져옵니다. 이 레포에 있는 값은 식별자(계정 ID, 버킷 이름, ARN 등)뿐입니다.

## 배포 흐름

```text
App 레포 develop push -> GitHub Actions 가 이미지 빌드 후 ECR 푸시
  -> 이 레포의 dev overlay 이미지 태그 갱신 커밋
  -> dev 클러스터의 Argo CD 가 변경을 감지해 반영
prod: dev 에서 검증한 같은 이미지 태그를 prod overlay 의 newTag 에 커밋해 승격(promote)한다
  -> prod 클러스터의 Argo CD 가 변경을 감지해 반영
```

- 이미지는 한 번만 빌드합니다. dev 와 prod 는 같은 이미지를 쓰고 환경별 값은 overlay 에서만 다릅니다.
- prod 는 CI 가 자동으로 바꾸지 않습니다. 태그를 올리는 커밋이 곧 배포이므로 사람이 확인하고 커밋합니다.

## 현재 배포 구성

- 비동기 구조: backend(API), frontend, inference-worker(AI 판정), relay(아웃박스 재발행). 서비스 동작은 App 레포를 참고하세요.
- dev 와 prod 는 **별도 클러스터**이고 각자의 Argo CD 가 자기 환경 경로만 봅니다.
- Argo CD 는 환경마다 **root Application 1개와 하위 Application 10개**(platform, keda, karpenter, karpenter-config, monitoring, monitoring-config, alloy, alloy-events, loki, parking-guardian)를 관리합니다. root 는 `argocd/envs/<환경>/apps/` 의 나머지를 만들고, 최초 한 번만 직접 적용합니다.
- dev 와 prod 모두 실제 AWS(EKS)에 배포해 Pod 기동, 로그인, 사진 접수와 AI 판정, 메트릭과 로그 수집이 되는 것을 확인했습니다. prod 는 확인 후 내려 두었고 상시 운영하지 않습니다.

## 구조

```text
apps/parking-guardian/
  base/                   환경과 무관한 공통 매니페스트
  components/inject-config/  config.env 값을 매니페스트의 자리표시자에 채우는 replacements
  overlays/<dev|prod>/
    kustomization.yaml    최상위. Argo CD 가 보는 경로(env/ 의 결과에 inject-config 를 적용)
    env/                  base + 환경 수치(HPA, replicas, PDB, AZ 분산) + config.env + 이미지 태그
argocd/envs/<dev|prod>/   root.yaml 과 하위 Application 10개
platform/                 공용 설정(ClusterSecretStore, StorageClass)과 환경 공통 도구
  keda/  karpenter/  karpenter-config/   자동 확장(값, 노드 규격은 karpenter-config/overlays/<환경>/)
  monitoring/  alloy/  loki/             모니터링과 로깅(환경별 값은 overlays/ 또는 values-<환경>.yaml)
scripts/                  export-config-env.py(Terraform 출력 → config.env), export-loki-values.py(Loki 버킷 이름),
                          check-render.py(렌더링·비밀 검사), check-logging.py(로그 수집 점검)
```

### 왜 overlay 가 두 층인가

`env/` 안에서 `images:` 가 이미지 태그를 붙이고, 그 위 층에서 replacements 가 레지스트리 주소를 채웁니다. 한 층에 합치면 kustomize 가 replacements 를 `images:` 보다 먼저 실행해서 태그가 적용되지 않습니다(렌더 결과가 `:placeholder` 로 남음). 앱 레포 CI 는 `overlays/dev/env/kustomization.yaml` 의 `newTag` 줄만 바꿉니다.

### 환경별 차이

| 항목 | dev | prod |
|---|---|---|
| 호스트 | `dev.pg.<도메인>` | `pg.<도메인>` |
| backend HPA | 2~4 | 2~4 |
| frontend | 2 | 2 |
| Worker(KEDA) | 0~3 | 1~2 |
| PDB | 없음 | backend, frontend |
| AZ 분산(topology spread) | 가능하면(ScheduleAnyway) | 필수(DoNotSchedule) |
| 데모 데이터(`SEED_DEMO_DATA`) | 1 | 0 |
| Loki 로그 보존 / 볼륨 | 7일 / 5Gi | 30일 / 10Gi |

- dev 에는 PDB 가 없습니다. Worker 가 0~3 까지 오르내리고 노드도 자주 바뀌므로 드레인을 막지 않게 한 것입니다.
- Pod 를 여러 AZ 에 분산하는 것만으로 전체 시스템의 고가용성이 보장되지는 않습니다(DB, NAT 등은 별개).
- prod 는 첫 SUPER_ADMIN 계정이 없습니다(`SEED_DEMO_DATA=0`). 최초 관리자는 Backend Pod 안에서 한 번 직접 만들어야 합니다.

## 자동 확장

Pod 는 두 가지로, 노드는 Karpenter 로 늘리고 줄입니다. 값은 `apps/parking-guardian/base/` 와 `platform/karpenter-config/base/` 의 매니페스트에 있습니다.

| 대상 | 방식 | 기준과 범위 |
|---|---|---|
| backend | HPA | CPU 사용률 70%(요청 200m 기준), 2~4개. 올릴 때는 바로, 내릴 때는 120초 안정화 |
| inference-worker | KEDA ScaledObject | SQS 대기 메시지 5개당 1개, 15초마다 확인. dev 0~3, prod 1~2. 내릴 때는 300초 안정화 |
| general 노드 | Karpenter NodePool | backend, frontend, relay 용. m7i-flex.large, On-Demand, 최대 2대(CPU 4). 비거나 합칠 수 있으면 5분 뒤 정리, 한 번에 1대 |
| inference 노드 | Karpenter NodePool | Worker 용(taint 로 다른 Pod 와 분리). 같은 인스턴스 유형, 최대 4대(CPU 8). Worker 가 없는 노드는 60초 뒤 정리 |
| 기본 노드 | EKS 관리형 노드 그룹 | Argo CD, KEDA, Karpenter 등 시스템 Pod. 개수는 Infra 레포에서 관리 |

- dev 의 Worker 는 큐가 비면 0개까지 줄어듭니다. 다시 늘 때는 노드 생성과 모델 다운로드 시간이 걸립니다.
- SQS FIFO 는 같은 장비의 메시지를 순서대로 처리하므로, Worker 를 늘려도 한 장비의 작업이 병렬로 처리되지는 않습니다.
- Karpenter 가 만든 노드는 Terraform State 에 없습니다. 환경을 내릴 때는 아래 [운영 메모](#운영-메모)의 순서를 지킵니다.

## 모니터링과 로깅

| 구분 | 구성 |
|---|---|
| 메트릭 | Prometheus(kube-prometheus-stack). backend, inference-worker, relay, Argo CD, KEDA, Karpenter 등을 PodMonitor/ServiceMonitor 로 수집. 보존 15일, 볼륨 10Gi |
| 대시보드 | Grafana. `overview`, `inference-autoscaling`, `infrastructure`, `logs` 4개(`platform/monitoring/config/dashboards/`) |
| 규칙 | 알림 규칙과 대시보드 계산용 기록 규칙(PrometheusRule)이 `platform/monitoring/config/rules/` 에 있음 |
| 로그 수집 | Grafana Alloy. 노드마다 Pod 로그를 수집하는 `alloy` 와 Kubernetes 이벤트를 수집하는 `alloy-events` |
| 로그 저장 | Loki(단일 인스턴스 구성). 청크는 S3, 인덱스·WAL 은 볼륨에 저장 |
| 조회 | Grafana 에서 Prometheus 와 Loki 를 함께 연결 |

- backend, worker, relay 는 JSON 로그를 출력합니다. `job_id`, `event_id`, `session_id` 같은 ID 는 로그 본문에서 검색하고 **Loki 라벨로는 쓰지 않습니다**(값이 너무 많아 색인이 커지기 때문).
- **Alertmanager 는 꺼져 있습니다.** 규칙은 Prometheus 에서 평가되지만 Slack 등으로 알림을 보내지는 않습니다(Slack Webhook 용 ExternalSecret 도 overlay 에서 제외).
- Grafana 관리자 계정은 Secrets Manager 의 값을 ExternalSecret 이 가져옵니다.

## config.env 만들기

Terraform 이 만든 값(계정 ID, 버킷, ARN 등)을 `overlays/<환경>/env/config.env` 로 내보냅니다. 값은 식별자뿐이고 Argo CD 가 Git 에서 빌드하므로 커밋합니다. 직접 고치지 말고 다시 생성합니다.

```powershell
$env:AWS_PROFILE = "parking-guardian"        # Terraform State(S3)를 읽는 데 쓴다. AWS 에 쓰지 않는다
python scripts/export-config-env.py --env dev
python scripts/export-loki-values.py --env dev   # platform/loki/values-dev.yaml 의 Loki 버킷 이름
```

모든 값은 Terraform 출력을 그대로 읽습니다(출력이 State 에 없으면 스크립트가 어느 스택을 apply 해야 하는지 알려 주고 멈춥니다). prod 도 같은 방법으로 `--env prod` 를 지정합니다. Loki 버킷 이름이 비어 있으면(`REPLACE_ME`) `check-render.py` 가 실패하고, 그대로 배포하면 Loki 가 기동하지 못합니다.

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
kubectl -n argocd get applications     # 11개(root 포함) Synced / Healthy 확인
```

prod 는 `pg-prod`, `argocd/envs/prod/root.yaml` 로 같은 순서를 따릅니다. 이후 변경은 Git 에 커밋하면 Argo CD 가 반영합니다. `kubectl` 로 직접 고친 내용은 Git 상태로 되돌려집니다.

## 운영 메모

- Argo CD 는 `main` 을 추적하고 자동 동기화(prune, selfHeal)를 켜 둡니다. 그래서 **`main` 에 병합하면 곧 배포**입니다.
- 환경을 내릴 때 순서: `karpenter-config` 앱(NodePool)을 먼저 지워 Karpenter 노드가 0 이 된 것을 확인하고, 나머지 앱을 지웁니다. Prometheus, Loki 의 PVC 는 Argo CD 가 지우지 않으므로 수동으로 삭제합니다(EBS 가 남으면 과금됩니다). 그 뒤 Infra 레포에서 `platform`, `cluster` 순으로 삭제합니다.
- 시험 목적으로 일시 중지할 때는 Argo CD 자동 동기화를 끄고 Deployment 와 노드를 줄입니다. 다시 켤 때는 root 의 자동 동기화부터 복원합니다.
- Prometheus, Loki 의 볼륨은 한 AZ 에 묶이므로, 노드가 다른 AZ 에만 있으면 해당 Pod 가 Pending 이 될 수 있습니다.

## 관련 레포지토리

| Repository | 설명 | GitHub |
|---|---|---|
| App | 애플리케이션 소스 코드 및 AI 추론 로직 | [Containerxox/Parking-guardian](https://github.com/Containerxox/Parking-guardian) |
| Infra | Terraform 기반 AWS 인프라 구축 및 관리 | [Containerxox/parking-guardian-infra](https://github.com/Containerxox/parking-guardian-infra) |
| Config | Kubernetes 매니페스트 및 Argo CD GitOps 배포 설정 (이 레포) | [Containerxox/Parking-guardian-config](https://github.com/Containerxox/Parking-guardian-config) |
