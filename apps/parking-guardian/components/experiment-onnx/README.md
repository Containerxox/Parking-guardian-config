# experiment-onnx (R6)

inference-worker 를 PyTorch 대신 ONNX Runtime 으로 돌리는 **실험용** Kustomize Component. 기본 overlay 에는 없다. 설계 이유는 kustomization.yaml 머리말.

## 켜기 (R6-2, 승인 후)
1. 전제: ECR 저장소 `parking-guardian/inference-worker-onnx` 존재(infra shared apply), ONNX 이미지 push 완료(태그 확인), 모델 S3 `v1-onnx/` 업로드 완료.
2. `onnx-image.env` 를 만든다(`onnx-image.env.example` 참고, 실제 저장소 주소).
3. `worker-onnx-patch.yaml` 의 이미지 태그 `unset` 을 실제 태그로 바꾼다.
4. `overlays/dev/kustomization.yaml` 의 `components:` 에 `../../components/experiment-onnx` 를 `inject-config` 뒤에 추가해 커밋한다 → Argo CD 가 Deployment 를 롤링(replicas 는 KEDA 가 정하므로 0 이면 Pod 없음).
5. 측정 전 `python benchmarks/r6/e2e_bench.py guard --backend onnx` 로 구성(이미지·환경변수·다른 Worker 없음)을 확인한다.

## 되돌리기
`overlays/dev/kustomization.yaml` 에서 위 한 줄을 지우고 커밋한다. PyTorch 이미지·`v1/` 모델은 건드린 적이 없으므로 그대로 복원된다.
(원하면 `onnx-image.env` 와 patch 의 태그도 정리한다. S3 `v1-onnx/` 와 ECR 저장소는 R6-4 에서 유지·삭제를 정한다.)

## 검증
`scripts/check-render.py` 가 이 컴포넌트를 dev 에 더해 렌더하고 확인한다: Deployment 는 inference-worker 하나뿐, 이미지는 ...inference-worker-onnx, INFERENCE_BACKEND=onnx,
모델 접두어 `-onnx`, 다른 Worker 관련 오브젝트(Deployment·ScaledObject)가 늘지 않음.
