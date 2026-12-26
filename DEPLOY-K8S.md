# Local Kubernetes + Argo CD 배포

기존 FastAPI/SQLite FTS5 애플리케이션을 변경하지 않고 컨테이너로 패키징합니다.
원래 `requirements.txt`의 과거 LLM 실험 의존성은 유지하고, 현재 웹 서버에 필요한 패키지만
`requirements-runtime.txt`로 설치합니다. LibreOffice, Poppler, Noto CJK 폰트는 이미지에 포함됩니다.

## 1. 사전 확인

k8s01에서 실행합니다.

```bash
kubectl get nodes -o wide
kubectl get nodes -L kubernetes.io/arch
kubectl get storageclass
kubectl get pods -n argocd
```

현재 CI는 Linux AMD64 이미지를 생성합니다. ARM64 노드가 있다면 AMD64 노드에 배치하거나
멀티 아키텍처 이미지를 빌드해야 합니다. PVC는 기본 StorageClass로 100Gi를 요청합니다.
**SQLite WAL을 사용하므로 NFS/SMB 공유 파일시스템에 DB를 두지 마세요.**
기본 StorageClass가 없다면 또는 NFS/SMB라면 `k8s/pvc.yaml`의
`storageClassName`을 클러스터에서 사용 가능한 로컬 파일시스템/블록 스토리지 클래스로 설정하세요.
로컬 스토리지는 다른 Node에서 자동으로 접근할 수 없을 수 있습니다.
기존 문서 및 DB는 Git에 올리지 말고 별도 백업/복원 절차를 수행하세요.

## 2. 이미지 빌드

main 브랜치로 변경이 병합되면 GitHub Actions의 **Build and publish container**가
Docker Build 및 /healthz와 홈페이지 Smoke Test를 수행하고 GHCR에 다음 두 태그를 Push합니다.

- `ghcr.io/sonmap/ppt_document_llm:main` (초기 테스트용)
- `ghcr.io/sonmap/ppt_document_llm:sha-<전체 커밋 SHA>` (고정 버전)

수동 실행은 GitHub Actions에서 main 브랜치와 Run workflow를 선택할 수 있습니다.
최초 패키지는 GitHub Container Registry 설정에 따라 비공개일 수 있습니다.
공개 소스 이미지의 공개가 적절한 경우 패키지 설정에서 visibility를 Public으로 변경하거나,
비공개 패키지는 아래와 같이 해당 Namespace의 imagePullSecret을 구성하세요.
토큰은 Git/YAML에 저장하지 않습니다.

```bash
kubectl create namespace ppt-document --dry-run=client -o yaml | kubectl apply -f -
read -r -p "GitHub username: " GHCR_USER
read -rs -p "GHCR read:packages token: " GHCR_TOKEN; echo
kubectl create secret docker-registry ghcr-pull -n ppt-document \
  --docker-server=ghcr.io --docker-username="$GHCR_USER" --docker-password="$GHCR_TOKEN"
unset GHCR_TOKEN GHCR_USER
```

비공개 이미지의 경우 `k8s/deployment.yaml`의 Pod spec에
`imagePullSecrets: [{name: ghcr-pull}]`을 추가하여 커밋한 후 Sync하세요.
공개 이미지는 Secret이 필요 없습니다. 패키지 접근 권한 및 GitHub Actions 권한을 확인하세요.

## 3. Argo CD 등록 (k8s01)

이미지 Push 성공과 올바른 StorageClass를 확인하고, 초기에는 수동 Sync로 진행합니다.

```bash
kubectl apply -f https://raw.githubusercontent.com/sonmap/ppt_document_LLM/main/argocd/application.yaml
kubectl get applications -n argocd
```

Argo CD UI에서 ppt-document-llm → Diff 확인 → Sync → Synchronize.
기본 구성은 Auto Sync를 활성화하지 않습니다.

```bash
kubectl get pvc,deploy,pod,svc -n ppt-document -o wide
kubectl rollout status deployment/ppt-document-llm -n ppt-document --timeout=300s
kubectl logs -n ppt-document deployment/ppt-document-llm --tail=50
```

PVC Pending: StorageClass/provisioner/Node affinity 확인. ImagePullBackOff: GHCR 연결, 패키지 가시성 및 pull secret 확인.

## 4. 웹 접속 (SSH + Port Forward)

Windows PowerShell:

```powershell
ssh -L 18001:127.0.0.1:18001 son@10.10.10.20
```

SSH 접속 후 k8s01:

```bash
kubectl port-forward -n ppt-document svc/ppt-document-llm 18001:8001
```

Windows 브라우저: http://localhost:18001/
상태 확인: http://localhost:18001/healthz

원래 애플리케이션에는 인증 없는 문서 업로드/다운로드 및 관리 엔드포인트가 있으므로
외부 공개용 LB/Ingress를 만들지 않습니다. 외부 공개 전 인증과 HTTPS, 접근 제한이 필요합니다.

## 5. 데이터와 운영 정책

- `/app/data`의 문서 원본, 변환 PDF, 썸네일 및 SQLite DB 전체를 PVC에 저장합니다.
- 1 Replica, 1 Uvicorn Worker, Recreate 전략으로 동시 배포를 방지합니다 (갱신 중 짧은 중단).
- 처음에는 빈 PVC가 생성됩니다. 기존 데이터를 자동 이전하지 않습니다.
- 백업은 쓰기를 중지한 상태 또는 SQLite 온라인 백업 방식으로 DB 및 문서 파일을 일관되게 수행하세요.
- PVC에 Argo CD Prune/Delete 보호 설정을 적용했습니다. 직접 PVC를 지우면 StorageClass reclaim policy에 따라 실제 데이터가 삭제될 수 있습니다.
- 초기 PoC는 `main` 태그를 사용하지만, 이미지 내용만 바뀌어도 Argo CD는 Deployment 변경을 감지하지 않습니다. 이후에는 Actions가 만든 `sha-<전체 커밋 SHA>` 태그를 `k8s/deployment.yaml`로 변경하여 Git에 커밋한 뒤 Sync하세요.
- 노드 CPU/메모리 및 문서 변환 부하에 따라 requests/limits와 PVC 용량을 조정하세요.
- 2개 이상 Replica로 확장하려면 DB 및 파일 공유 구조를 별도 설계하세요.

## Docker 단독 테스트 (선택)

```bash
docker build -t ppt-document-llm:local .
docker run --rm -p 127.0.0.1:8001:8001 \
  -v ppt-document-data:/app/data ppt-document-llm:local
```

이 구성은 기존 소스에 대한 최초 배포 템플릿으로, 실제 클러스터의 스토리지와 Registry 연결 상태를 확인해야 합니다.
