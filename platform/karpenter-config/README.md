# Karpenter 노드 구성과 운영 (R2)

노드를 세 갈래로 나눈다. **워크로드는 Taint + Toleration + nodeAffinity 로 갈라지고, 전부 Git 에 선언돼 있다.**

| 노드 집단 | 만드는 쪽 | 올라가는 것 | 분리 방식 |
|---|---|---|---|
| 시스템 Managed Node Group `pg-<환경>-main` | Terraform(cluster 스택) | Karpenter 컨트롤러, Argo CD, ESO, KEDA, LB 컨트롤러, CoreDNS, EBS CSI, metrics-server, Prometheus·Grafana(PVC) | taint 없음. **앱 Pod 는 nodeAffinity 로 이 노드를 피한다**(앱 쪽 필수 규칙) |
| General NodePool | Karpenter | backend, frontend, relay, 마이그레이션 Job | 라벨 `pg/pool=general`, taint `pg/pool=general:NoSchedule` |
| Inference NodePool | Karpenter | inference-worker | 라벨 `pg/pool=inference`, taint `pg/pool=inference:NoSchedule` |

- 앱 Pod 는 **nodeAffinity(필수) + toleration** 쌍을 가진다. 한쪽만 있으면 시스템 노드에 놓이거나 어디에도 못 놓인다. `scripts/check-render.py` 가 모든 Deployment·Job 에서 이 쌍과 값(inference-worker → inference, 나머지 → general)을 검사한다.
- 시스템 MNG 에 taint 를 달지 않은 이유: 시스템 Pod(Argo CD, ESO, CoreDNS 등)는 대부분 Helm 차트로 설치돼 toleration 을 일일이 넣어야 하고, 하나라도 빠지면 클러스터 기반이 Pending 이 된다. 대신 Karpenter 노드에 taint 를 달아 시스템 Pod 가 거기로 새지 않게 하고, 앱 Pod 는 nodeAffinity 로 시스템 노드를 피한다.
- **DaemonSet**: 현재 6개(aws-node, kube-proxy, ebs-csi-node, eks-pod-identity-agent, ebs-csi-node-windows, node-exporter)는 모두 `tolerations: Exists` 또는 `NoSchedule Exists` 를 가져 두 NodePool 노드에 정상 배치된다(2026-12-11 `kubectl get ds -A -o json` 확인). **앞으로 추가하는 DaemonSet(R4 Alloy 등)은 반드시 같은 toleration 을 단다** — 빠지면 그 노드의 로그·지표만 조용히 빠진다.
- Worker 의 AWS 권한은 Pod Identity 라 노드에 `eks-pod-identity-agent` DaemonSet 이 먼저 떠 있어야 한다. 새 노드에서 에이전트보다 Worker 가 먼저 뜨면 첫 자격 증명 요청이 실패할 수 있다 [미검증, V2 에서 관찰].

## 노드가 클러스터에 합류하는 조건 (하나라도 빠지면 EC2 는 뜨지만 Node 가 안 생긴다)
1. **IAM**: Karpenter 전용 노드 역할 `pg-<환경>-karpenter-node` + 같은 이름의 인스턴스 프로파일(infra `iam_karpenter.tf`). EC2NodeClass 의 `instanceProfile` 이 이 이름이다.
2. **EKS Access Entry**: 위 노드 역할에 type `EC2_LINUX`. 인증 모드가 API 라 aws-auth ConfigMap 이 아니라 이것이 kubelet 신원을 노드로 매핑한다. MNG 는 EKS 가 자동으로 만들지만 Karpenter 노드 역할은 직접 만들어야 한다.
3. **서브넷·보안 그룹 탐색 태그** `karpenter.sh/discovery=pg-<환경>`: 서브넷(network 모듈, 기존), node SG(network 모듈, R2 에서 추가), EKS 클러스터 SG(cluster 모듈 `aws_ec2_tag`, R2 에서 추가). 클러스터 SG 가 빠지면 노드가 컨트롤 플레인과 통신하지 못한다.
4. **컨트롤러 IAM**: Pod Identity 연결 `karpenter/karpenter` ↔ 컨트롤러 역할. 클러스터 태그 조건으로 Karpenter 가 만든 EC2 만 종료·태그할 수 있다.
5. **AMI**: `al2023@v20261204` 고정(시스템 MNG 와 같은 릴리스). SSM 공개 파라미터 존재를 확인했다.

## 설치 순서
1. (Infra) `cluster` 스택, `network` 스택(태그만) apply — 노드 역할·프로파일·Access Entry·컨트롤러 역할·Pod Identity·SG 태그.
2. (Config) `karpenter` 앱: Namespace, **CRD(차트 `crds/` 에 포함)**, 컨트롤러. ServerSideApply.
3. (Config) `karpenter-config` 앱: EC2NodeClass, NodePool. CRD 가 없으면 retry 로 기다린다.
4. 그 뒤에야 `parking-guardian` 앱의 Pod 가 General 노드를 받는다. **Karpenter 가 동작하지 않으면 일반 앱도 Pending 이다**(시스템 MNG 에 놓이지 않기 때문).

## 단계별 배포 절차 (앱 배치 정책을 바꾸기 전에 Karpenter 를 먼저 검증한다)
앱의 nodeAffinity 를 먼저 올리면 backend 등이 "아직 없는 General 노드" 를 기다리며 Pending 이 된다. 그래서 둘로 나눠 병합한다.
1. **단계 1 병합**(브랜치 `redesign/r2-karpenter`): karpenter·karpenter-config 앱만. 앱 Pod 는 그대로 시스템 MNG 에 있다. 이때 Infra(Terraform)는 이미 적용돼 있어야 한다.
   - 확인 1: `kubectl -n karpenter get pods`(컨트롤러 2개 Running), `kubectl get ec2nodeclass,nodepool`(Ready=True), 로그에 AccessDenied 없음.
2. **테스트 Pod 로 노드 생성·합류 검증**: `kubectl apply -f platform/karpenter-config/tests/test-nodes.yaml`
   - 노드 생성: `kubectl get nodeclaims -w` → `kubectl get nodes -L pg/pool,node.kubernetes.io/instance-type,topology.kubernetes.io/zone`
   - 격리: 시스템 Pod(argocd, coredns 등)와 앱 Pod 가 새 노드에 없고 test Pod 만 있는지(`kubectl get pods -A -o wide --field-selector spec.nodeName=<노드>`)
   - DaemonSet: 새 노드마다 aws-node, kube-proxy, ebs-csi-node, eks-pod-identity-agent, node-exporter 가 Running 인지
   - SG: `aws ec2 describe-instances` 로 새 EC2 에 붙은 SG 가 node SG + 클러스터 SG 둘뿐인지(ALB·RDS SG 는 아님)
   - RDS: `kubectl -n karpenter-test run nc --rm -it --restart=Never --image=busybox --overrides=<general 노드 배치 override> -- nc -zv <DB_HOST> 5432`(DB_HOST 는 `kubectl -n parking-guardian get cm -o name | grep backend-config` 의 ConfigMap 에서 읽는다)
   - 시간: Pod 생성 → NodeClaim → 노드 Ready → Pod Running 시각을 기록한다(V2 기준값).
   - 정리: `kubectl delete -f ...` 후 노드가 자동 삭제되는지(Inference 60초, General 5분 뒤).
3. **검증이 끝난 뒤에만 단계 2 병합**(브랜치 `redesign/r2-placement`): 앱 nodeAffinity+toleration, KEDA max 3, Worker 롤링 surge 1. 이때 backend 등은 롤링으로 General 노드로 옮겨 간다 — 새 Pod 가 Pending 인 동안 구 Pod 가 서비스한다(maxUnavailable 0).
   - 문제가 생기면 단계 2 병합을 `git revert` 한다(앱이 시스템 MNG 로 돌아온다). Argo 가 자동 sync 롤백을 못 하는 경우(R-019)는 `terminate-op` 절차.

## 한도와 비용 상한
| NodePool | 유형 | limits (dev) | limits (prod) | 계산 근거 |
|---|---|---|---|---|
| inference | m7i-flex.large | cpu 8 / mem 32Gi / nodes 4 | 같음 | KEDA 최대 3 + 롤링 surge 1, Worker 1개 = 노드 1대 |
| general | m7i-flex.large | cpu 4 / mem 16Gi / nodes 2 | **cpu 6 / mem 24Gi / nodes 3** | 앱 최대 요청(롤링 surge 포함) 약 0.9코어·1.4Gi + 노드마다 DaemonSet 약 0.2코어·0.15Gi → 노드 1대에 들어감. dev 2대는 교체 여유, prod 는 AZ 필수 분산으로 평상시 2대이므로 3대째를 교체 노드용 여유로 둔다 |

- 두 풀 모두 m7i-flex.large 로 통일했다. **R6(PyTorch·ONNX 비교) 이후** 워크로드별 CPU·메모리 사용량과 부하 시험으로 유형·사양을 다시 정한다.
- 위 한도와 Replica 수는 부하 시험으로 정한 최적값이 아니라 **설계상의 초기값**이다. R7 부하 시험(dev, 2026-12-13)은 Frontend 2, Backend HPA 2~4, Worker 0~3 설정으로 실행한 기록이고 현재 dev 설정(Frontend 1, HPA 1~2)과 다르다. R7 에서 관찰된 노드 수는 3 → 최대 6 → 3대(12 vCPU)다.
- **계정 vCPU 쿼터는 32 를 전제로 설계한다.** 2026-12-11 `service-quotas` 로 확인한 현재 값은 On-Demand Standard 16 이고, 32 로의 상향은 아직 신청하지 않았으며 승인 여부도 확인하지 못했다. 한도 합계(시스템 노드 그룹 최대 + General + Inference)는 dev 2+2+4 = 8대(16 vCPU), prod 2+3+4 = 9대(18 vCPU)다. **쿼터 16 에서는 prod 설정이 맞지 않는다**(dev 는 같다).
- 평상시·최대 부하·롤링 업데이트·노드 교체·시스템 노드 그룹 업데이트 때의 노드 수와 vCPU 계산, Dev·Prod 동시 운영과 동시 업데이트 제한은 infra 저장소 README 의 "vCPU 쿼터와 동시 운영 제한" 에 있다. 시스템 노드 그룹 업데이트는 AZ 수의 2배(최대 +4대)까지 일시 증가한다(AWS 문서, 실측 없음).
- Karpenter 는 교체되는 노드와 그 교체 노드를 모두 `limits.nodes` 에 센다(공식 문서). 그래서 한도에 이미 닿아 있으면 드리프트·통합 교체가 한도에서 기다릴 수 있다.
- **Karpenter 버전과 limits 검증**: 사용 중인 차트는 1.15.4(`argocd/envs/<환경>/apps/karpenter.yaml`), NodePool API 는 `karpenter.sh/v1` 이다. `limits.nodes` 는 현재 공식 문서(v1.15 표시)에 cpu·memory 와 함께 있는 필드로 적혀 있다(도입 버전은 문서에서 확인하지 못했다). dev 에서 1.15.4 와 `nodes`·cpu·memory 한도가 있는 NodePool 이 적용돼 노드가 만들어졌다(R2). 한도에 닿았을 때의 동작(노드 생성 거부, 교체 대기)은 실제로 시험하지 않았다 [미검증].
- 대시보드·기록 규칙의 "쿼터 16" 표기(`platform/monitoring/config/dashboards/build_dashboards.py`, `platform/monitoring/config/rules/pg-recording.yaml`)는 현재 실제 값이다. 쿼터가 32 로 올라간 것이 확인된 뒤에 바꾼다.

## 삭제 순서 (EC2 가 고아로 남아 과금되는 것을 막는다)
1. Worker 가 큐를 더 처리하지 않게 한다(필요하면 KEDA 정지 또는 큐 비움).
2. `karpenter-config` 앱 삭제(또는 NodePool 삭제) → Karpenter 가 노드를 드레인하고 종료한다.
3. 확인: `kubectl get nodeclaims` 가 비었고 `aws ec2 describe-instances --filters Name=tag-key,Values=karpenter.sh/nodepool Name=instance-state-name,Values=pending,running,stopping` 이 0.
4. `karpenter` 앱 삭제 → 그다음 Infra `platform`, `cluster` destroy. (Karpenter 를 먼저 지우면 EC2 가 남고 서브넷·SG 삭제가 막힌다.)

## 알려진 한계
- **interruption queue 없음**(결정 Q5): EC2 예정 퇴역·상태 변경 이벤트를 Karpenter 가 모른다. 노드가 사라지면 Pod 가 Pending 이 되어 새 노드로 복구된다. 복구 시간은 R7 에서 측정한다.
- General NodePool 의 `WhenEmptyOrUnderutilized`: dev 의 backend·frontend 는 Pod 1개·PDB 없음이라 노드 통합 때 잠시 끊길 수 있다 [미검증, 시험으로 기록].
- 컨트롤러 IAM 의 `iam:GetInstanceProfile` 필요 여부와 노드 `httpPutResponseHopLimit: 1` 의 부작용은 공식 문서로 확인하지 못했다 [미검증, 설치 후 EC2NodeClass Ready 와 노드 합류로 확인].
