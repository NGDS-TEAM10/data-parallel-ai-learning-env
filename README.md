# NGDS 데이터 병렬 학습 환경

하나의 K3s 클러스터에서 PyTorch 분산 학습을 실행하고, Calculator별 배치 조정과 훈련 지표를 비교한다. 관리 노드에서 Grafana, Operations, Coordinator, Prometheus, Trainer, JobSet, NFS 서버를 운영한다. 선택한 컴퓨팅 노드마다 Worker Pod를 하나씩 실행한다.

## 시스템 설치

### 설치 완료 구성

```mermaid
flowchart TB
    browser["사용자 PC · 브라우저"]

    subgraph cluster["K3s 클러스터"]
        subgraph management["관리 노드 · K3s 서버"]
            subgraph base["클러스터 기반"]
                api["K3s API · CoreDNS · local-path"]
                controllers["Kubeflow Trainer · JobSet 컨트롤러"]
            end

            subgraph platform["NGDS 상시 서비스"]
                grafanaSvc["Grafana ClusterIP Service"]
                grafana["Grafana Pod · 학습 제어 · 벤치마크"]
                operations["Operations Pod · 실행 관리"]
                prometheus["Prometheus Pod"]
                localVolumes["Grafana · Prometheus 로컬 PVC"]
            end

            subgraph storage["NFS 공유 저장소"]
                nfsSvc["NFS Service"]
                nfs["NFS Ganesha Pod · 1개"]
                nfsDisk["NFS 로컬 영속 PVC"]
            end

            coordinator["실행별 Coordinator Service / Pod<br/>Calculator 동적 로딩"]
        end

        subgraph shared["클러스터 공통 리소스"]
            jobs["TrainJob → JobSet → Job<br/>노드별 자원 지정 시 JobSet → Job"]
            claims["RWX PVC · runs / implementations"]
            settings["ConfigMap · Secret · ServiceAccount · RBAC"]
        end

        subgraph compute["컴퓨팅 노드 · 2대 예시"]
            subgraph nodeA["노드 A"]
                workerA["Worker Pod · rank 0"]
            end
            subgraph nodeB["노드 B"]
                workerB["Worker Pod · rank 1"]
            end
        end

        exporters["노드별 Node Exporter · kubelet/cAdvisor<br/>NVIDIA GPU Exporter"]
    end

    browser -->|kubectl port-forward · 127.0.0.1:3000| grafanaSvc
    grafanaSvc --> grafana
    grafana -->|Run API| operations
    grafana -->|PromQL| prometheus
    grafana --> localVolumes
    prometheus --> localVolumes
    operations -->|실행 리소스 생성| api
    api --> coordinator
    api --> controllers
    controllers --> jobs
    jobs --> workerA
    jobs --> workerB
    workerA <-->|PyTorch DDP · Gloo / NCCL| workerB
    workerA -->|rank 관측| coordinator
    workerB -->|rank 관측| coordinator
    workerA -. OTLP .-> prometheus
    workerB -. OTLP .-> prometheus
    prometheus -. scrape .-> exporters
    coordinator -. 선택 지표 조회 .-> prometheus
    operations -->|실행 기록 · 결과 집계| claims
    coordinator -->|구현체 · 복구 상태 읽기| claims
    workerA --> claims
    workerB --> claims
    claims --> nfsSvc
    nfsSvc --> nfs
    nfs --> nfsDisk
```

Coordinator와 Worker는 학습을 제출할 때 생성되며, 각 Worker는 선택한 컴퓨팅 노드에 하나씩 배치된다. 노드별 자원을 지정한 실행에서는 JobSet이 rank마다 별도의 Worker 템플릿을 사용한다.

### 1. 관리 노드와 컴퓨팅 노드 준비

**관리 노드와 컴퓨팅 노드는 Linux 실행 환경이 필요하다.** 사용자 PC는 `kubectl`과 Helm으로 클러스터를 설치·관리하고 Grafana에 접속한다. [K3s 운영체제 요구 사항](https://docs.k3s.io/installation/requirements#operating-systems)

관리 노드 1대와 컴퓨팅 노드 2대 이상을 같은 사설망에 연결한다. 아래 노드 설치 명령은 `apt`를 사용하는 Linux 환경을 기준으로 한다. 모든 노드에서 NFSv4 클라이언트를 설치한다.

```sh
sudo apt-get update
sudo apt-get install -y ca-certificates curl nfs-common
```

컴퓨팅 노드와 사용자 PC에서 관리 노드의 Kubernetes API 포트 TCP 6443에 접근할 수 있어야 한다. 기본 Flannel VXLAN을 쓰는 노드끼리는 UDP 8472와 TCP 10250을 허용하고, 노드에서 NFS Service의 TCP 2049에 도달할 수 있게 한다. 관리 노드에는 NFS 데이터와 관측 데이터를 저장할 로컬 디스크가 필요하다. [K3s 네트워크 요구 사항](https://docs.k3s.io/installation/requirements#networking)

Kubeflow 런타임 설치 Pod는 Alpine 패키지 저장소(`dl-cdn.alpinelinux.org`)에 HTTPS로 접근한다. 설치 전에 Pod에서 외부 도메인을 해석할 수 있는지 확인한다. 이 경우 K3s의 `resolv-conf`에 Pod에서 도달할 수 있는 DNS 서버를 지정한 파일을 사용한다. [K3s DNS 설정](https://docs.k3s.io/advanced#configuring-dns-resolution)

### 2. K3s 서버 설치와 Agent 가입

관리 노드에서 `NGDS_SERVER_ADDR`을 모든 노드와 사용자 PC에서 접근할 수 있는 사설 IP 또는 DNS 이름으로 설정한다. Trainer 2.4에는 Kubernetes 1.31 이상이 필요하다. [K3s 설치](https://docs.k3s.io/quick-start) · [Trainer 요구 사항](https://trainer.kubeflow.org/en/latest/operator-guides/installation.html#prerequisites)

```sh
NGDS_SERVER_ADDR=192.168.1.10
curl -fsSL https://get.k3s.io | sh -s - server --tls-san "$NGDS_SERVER_ADDR"

sudo k3s --version
sudo cat /var/lib/rancher/k3s/server/node-token
sudo install -m 0600 -o "$(id -u)" /etc/rancher/k3s/k3s.yaml "$HOME/ngds-kubeconfig.yaml"
```

출력된 K3s 버전과 가입 토큰을 사용해 각 컴퓨팅 노드에서 다음 명령을 실행한다. 예시 주소와 버전은 관리 노드의 실제 값으로 바꾼다.

```sh
NGDS_SERVER_ADDR=192.168.1.10
NGDS_K3S_VERSION='v1.34.13+k3s1'
read -r -s NGDS_AGENT_TOKEN
printf '\n'
curl -fsSL https://get.k3s.io |
  INSTALL_K3S_VERSION="$NGDS_K3S_VERSION" \
  K3S_URL="https://$NGDS_SERVER_ADDR:6443" \
  K3S_TOKEN="$NGDS_AGENT_TOKEN" sh -s - agent
unset NGDS_AGENT_TOKEN
```

### 3. 사용자 PC에 kubectl과 Helm 설치

사용자 PC에서 서버의 Kubernetes 버전에 맞춰 `kubectl`을 설치한다. `NGDS_K3S_VERSION`에는 앞에서 확인한 서버 버전을 넣는다. [kubectl 설치 문서](https://kubernetes.io/docs/tasks/tools/)

```sh
NGDS_K3S_VERSION='v1.34.13+k3s1'
NGDS_CLIENT_OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
case "$(uname -m)" in
  x86_64) NGDS_CLIENT_ARCH=amd64 ;;
  aarch64|arm64) NGDS_CLIENT_ARCH=arm64 ;;
esac

NGDS_TOOLS_DIR="$(mktemp -d)"
NGDS_KUBECTL_URL="https://dl.k8s.io/release/${NGDS_K3S_VERSION%%+*}/bin/$NGDS_CLIENT_OS/$NGDS_CLIENT_ARCH/kubectl"

(
  cd "$NGDS_TOOLS_DIR" &&
  curl -fsSLo kubectl "$NGDS_KUBECTL_URL" &&
  curl -fsSLo kubectl.sha256 "$NGDS_KUBECTL_URL.sha256" &&
  printf '%s  kubectl\n' "$(cat kubectl.sha256)" | shasum -a 256 -c - &&
  sudo mkdir -p /usr/local/bin &&
  sudo install -m 0755 kubectl /usr/local/bin/kubectl
)

curl -fsSLo "$NGDS_TOOLS_DIR/get-helm-3" \
  https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 &&
  bash "$NGDS_TOOLS_DIR/get-helm-3"

kubectl version --client
helm version --short
```

관리 노드에서 만든 `ngds-kubeconfig.yaml`을 사용자 PC의 홈 디렉터리에 복사한다. 해당 파일에 클러스터 관리자 자격 증명이 들어 있으므로 저장소 밖에 보관한다. 이후 설치 명령은 아래의 `KUBECONFIG`를 설정한 터미널에서 실행한다. [K3s 클러스터 접속 문서](https://docs.k3s.io/cluster-access)

```sh
NGDS_SERVER_ADDR=192.168.1.10
mkdir -p "$HOME/.kube"
install -m 0600 "$HOME/ngds-kubeconfig.yaml" "$HOME/.kube/ngds.yaml"
export KUBECONFIG="$HOME/.kube/ngds.yaml"
kubectl config set-cluster default --server="https://$NGDS_SERVER_ADDR:6443"

kubectl get nodes -o wide
kubectl get storageclass local-path
```

`kubectl get nodes`에 표시된 실제 관리·컴퓨팅 노드 이름으로 아래 예시를 바꾼다. 컴퓨팅 노드의 상태는 `Ready`여야 한다.

```sh
export MANAGEMENT_NODE='manager'
kubectl label node worker-1 worker-2 ngds/role=compute --overwrite
```

### 4. GPU 컴퓨팅 노드 준비

GPU를 사용할 컴퓨팅 노드에 NVIDIA 드라이버와 NVIDIA Container Toolkit을 설치한다. 각 노드에서 `nvidia-smi`가 GPU를 표시하는지 확인하고, K3s가 NVIDIA 런타임을 기본으로 사용하도록 설정한다. [NVIDIA Toolkit 설치](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) · [K3s GPU 런타임 설정](https://docs.k3s.io/advanced#nvidia-container-runtime-support)

```sh
sudo mkdir -p /etc/rancher/k3s/config.yaml.d
printf 'default-runtime: nvidia\n' |
  sudo tee /etc/rancher/k3s/config.yaml.d/20-ngds-gpu.yaml >/dev/null
sudo systemctl restart k3s-agent
```

사용자 PC에서 GPU가 있는 노드에 라벨을 붙이고 NVIDIA Device Plugin을 설치한다. `gpu-worker-1`과 `gpu-worker-2`는 실제 노드 이름으로 바꾼다. [NVIDIA Device Plugin 설치](https://github.com/NVIDIA/k8s-device-plugin#deployment-via-helm)

```sh
kubectl label node gpu-worker-1 gpu-worker-2 nvidia.com/gpu.present=true --overwrite
helm repo add nvdp https://nvidia.github.io/k8s-device-plugin
helm repo update nvdp
helm upgrade --install nvdp nvdp/nvidia-device-plugin \
  --namespace nvidia-device-plugin --create-namespace \
  --version 0.19.1 --set runtimeClassName=nvidia
kubectl get nodes -o 'custom-columns=NAME:.metadata.name,GPU:.status.allocatable.nvidia\.com/gpu'
```

같은 CUDA Worker 이미지로 NCCL 통신을 검증한 노드에 같은 `ngds/gpu-group` 값을 지정한다. Grafana의 GPU 실행은 이 그룹 안에서 노드를 선택한다.

```sh
kubectl label node gpu-worker-1 gpu-worker-2 ngds/gpu-group=verified-group --overwrite
```

CUDA Worker 이미지를 지정하면 설치 스크립트가 GPU 노드마다 `nvidia-smi` 기반 Exporter를 배포한다. Prometheus가 장치 사용률과 메모리 사용량·총량을 수집한다.

### 5. 이미지 빌드와 시스템 배포

#### Docker와 Buildx 설치

이미지를 빌드할 호스트에 Docker와 Buildx를 설치한다. 자체 레지스트리를 사용할 때는 같은 호스트에서 레지스트리 컨테이너도 실행한다. K3s 노드는 내장 containerd로 이미지를 받는다.

**macOS**에서는 Docker Desktop을 설치하고 실행한 뒤 최초 설정을 마친다. [Homebrew Docker Desktop](https://formulae.brew.sh/cask/docker-desktop) · [Docker Desktop 설치](https://docs.docker.com/desktop/setup/install/mac-install/)

```sh
brew install --cask docker-desktop
open -a Docker
docker version
docker buildx version
```

**Ubuntu 24.04**에서는 Docker Engine과 Buildx를 설치한다. 이후 이 절의 Docker 명령은 `sudo docker`로 실행한다. [Ubuntu의 Docker 패키지](https://packages.ubuntu.com/noble/docker.io) · [지원되는 다른 Linux 배포판](https://docs.docker.com/engine/install/)

```sh
sudo apt-get update
sudo apt-get install -y docker.io docker-buildx
sudo systemctl enable --now docker
sudo docker version
sudo docker buildx version
```

`docker version` 출력에 `Server`가 표시되면 엔진에 연결된 상태다.

#### Docker로 자체 레지스트리 실행

빌드 호스트에서 `NGDS_REGISTRY_IP`를 관리 노드와 컴퓨팅 노드가 접근할 수 있는 빌드 호스트의 사설 IPv4 주소로 설정한다. 이 예시의 HTTP 레지스트리는 인증 없이 동작하므로, 신뢰하는 사설망에서 K3s 노드에만 TCP 5000 접근을 허용한다. 이미지는 `ngds-registry` Docker 볼륨에 저장된다. [Distribution 레지스트리](https://distribution.github.io/distribution/about/deploying/)

```sh
NGDS_REGISTRY_IP=192.168.1.20
docker run -d --name ngds-registry --restart unless-stopped \
  -p "127.0.0.1:5000:5000" -p "$NGDS_REGISTRY_IP:5000:5000" \
  -v ngds-registry:/var/lib/registry registry:3
curl -fsS http://127.0.0.1:5000/v2/
```

관리 노드와 모든 컴퓨팅 노드에서 아래 명령으로 레지스트리 응답(`{}`)을 확인한다. 이어서 K3s가 해당 주소에서 HTTP로 이미지를 받을 수 있도록 설정한다. 기존 `registries.yaml`이 있으면 같은 `mirrors` 항목에 이 주소를 추가한다. [K3s 레지스트리 설정](https://docs.k3s.io/installation/private-registry)

```sh
NGDS_REGISTRY_IP=192.168.1.20
curl -fsS "http://$NGDS_REGISTRY_IP:5000/v2/"

sudo mkdir -p /etc/rancher/k3s
sudoedit /etc/rancher/k3s/registries.yaml
```

```yaml
mirrors:
  "192.168.1.20:5000":
    endpoint:
      - "http://192.168.1.20:5000"
```

관리 노드에서는 `sudo systemctl restart k3s`, 컴퓨팅 노드에서는 `sudo systemctl restart k3s-agent`를 실행한다. 사용자 PC에서 `kubectl get nodes`로 모든 노드가 다시 `Ready`인지 확인한다.

#### 이미지 빌드와 푸시

빌드 호스트의 저장소 루트에서 실행한다. 자체 레지스트리로 올릴 때는 빌드 호스트의 루프백 주소를 쓰고, 배포 시에는 같은 이미지의 사설망 주소를 쓴다. 이미 준비된 HTTPS 레지스트리를 사용한다면 푸시와 배포에 같은 저장소 경로를 사용하고, 인증이 필요한 경우 빌드 호스트에서 `docker login`을, 각 K3s 노드에서 pull 인증 설정을 진행한다. [K3s 레지스트리 인증](https://docs.k3s.io/installation/private-registry#with-authentication)

`kubectl get nodes -L kubernetes.io/arch`로 노드 아키텍처를 확인한다. `NGDS_CONTROL_PLATFORM`에는 관리 노드의 플랫폼을 지정한다. `NGDS_CPU_PLATFORMS`에는 CPU 학습에 사용할 모든 컴퓨팅 노드의 플랫폼을 쉼표로 나열한다. GPU가 있는 노드를 CPU 학습에도 사용할 경우 해당 플랫폼을 포함한다. 여러 플랫폼을 빌드하려면 모든 대상 플랫폼을 지원하는 Buildx 빌더가 필요하다. [Docker 멀티 플랫폼 빌드](https://docs.docker.com/build/building/multi-platform/)

```sh
NGDS_PUSH_REPO='127.0.0.1:5000/ngds'
NGDS_IMAGE_TAG='initial'
NGDS_CONTROL_PLATFORM='linux/amd64'
NGDS_CPU_PLATFORMS='linux/amd64,linux/arm64'

docker buildx build --load --platform "$NGDS_CONTROL_PLATFORM" \
  --target control -t "$NGDS_PUSH_REPO/control:$NGDS_IMAGE_TAG" .
docker push "$NGDS_PUSH_REPO/control:$NGDS_IMAGE_TAG"
docker buildx build --push --platform "$NGDS_CPU_PLATFORMS" \
  --target worker-cpu -t "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG" .
```

GPU 실행을 사용할 때만 CUDA Worker 이미지도 올린다. 예시는 `linux/amd64` GPU 노드용이다.

```sh
docker buildx build --load --platform linux/amd64 \
  --target worker-gpu -t "$NGDS_PUSH_REPO/worker-cuda:$NGDS_IMAGE_TAG" .
docker push "$NGDS_PUSH_REPO/worker-cuda:$NGDS_IMAGE_TAG"
```

#### 시스템 배포

사용자 PC의 저장소 루트에서 K3s 노드들이 접근하는 레지스트리 주소와 푸시한 이미지 태그를 설정한다. GPU 이미지를 푸시한 경우에만 `GPU_WORKER_IMAGE`를 `"$NGDS_IMAGE_REPO/worker-cuda:$NGDS_IMAGE_TAG"`로 설정한다.

```sh
NGDS_IMAGE_REPO='192.168.1.20:5000/ngds'
NGDS_IMAGE_TAG='initial'
export CONTROL_IMAGE="$NGDS_IMAGE_REPO/control:$NGDS_IMAGE_TAG"
export CPU_WORKER_IMAGE="$NGDS_IMAGE_REPO/worker-cpu:$NGDS_IMAGE_TAG"
export GPU_WORKER_IMAGE=''
```

최초 배포에 사용할 Grafana 관리자 비밀번호를 입력한 뒤 설치 스크립트를 실행한다. 이 스크립트가 Trainer, JobSet, NFS, Operations, Prometheus, Grafana를 배포한다.

```sh
read -r -s GRAFANA_ADMIN_PASSWORD
printf '\n'
export GRAFANA_ADMIN_PASSWORD
./deploy/install.sh
unset GRAFANA_ADMIN_PASSWORD

kubectl -n ngds get pods,pvc -o wide
```

### 6. Grafana 접속

사용자 PC의 터미널에서 Grafana Service를 로컬 포트로 연결한다. 터미널을 열어 둔 채로 [Grafana 열기](http://127.0.0.1:3000)를 선택하고 `admin` 계정과 설치 때 설정한 비밀번호로 로그인한다. [Kubernetes 포트 포워딩 문서](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_port-forward/)

```sh
kubectl -n ngds port-forward --address 127.0.0.1 svc/grafana 3000:3000
```

터미널에서 `Ctrl+C`를 누르면 로컬 접속만 종료된다. 다음에 Grafana를 열 때는 포트 포워딩 명령만 다시 실행한다.

## 사용자 메뉴얼

1. Grafana에 로그인하고 **NGDS 학습** 페이지를 연다. 시작, 중지, 재시도에는 조직 관리자 계정을 사용한다.
2. TrainingTask와 Calculator를 목록에서 선택하고, 학습 장치, 컴퓨팅 노드, Epoch, 글로벌 배치 크기를 지정한다. 각 rank에 최소 한 샘플을 배분하므로 글로벌 배치 크기는 선택한 노드 수 이상이어야 한다. 선택한 노드의 **자원 설정**을 펼쳐 CPU 코어, 호스트 메모리(MiB), PyTorch 연산 스레드 수를 지정할 수 있다. 각 노드의 빈 항목에는 CPU 1코어, 메모리 1024MiB, PyTorch 1스레드 기본값이 적용된다. CPU와 메모리에 값을 입력하면 그 노드의 요청량과 상한에 같은 값을 적용한다. 입력값은 실행 기록에 저장되어 재시도에 사용된다. **중간 체크포인트 저장**은 기본으로 켜져 있다.
3. 시작 후 실행 기록에서 Coordinator 준비, Worker 배치, rank 등록, 학습과 결과 집계 상태를 확인한다. Worker를 배치하지 못하거나 컨테이너 시작이 지연되면 Kubernetes가 보고한 이유가 표시된다. 각 단계를 누르면 해당 시도의 첫 관측과 마지막 변경 시각, Worker 상태, 오류를 볼 수 있다. 단계 기록은 `run.json`에 보관되어 학습 완료 후에도 조회할 수 있다. 학습 중에는 완료 스텝과 최근 실제 처리 속도로 추정한 남은 학습 시간을 확인할 수 있다. **학습 지표** 대시보드에서 Run ID를 선택해 배치 크기, 스텝당 계산·동기화 시간, 처리량, Worker별 배분 대기 시간, 노드·Worker 자원 지표를 확인한다. GPU 노드는 장치 사용률과 메모리 사용량·총량을 제공한다. 실행 기록에서 각 실행을 JSON으로 내보낼 수 있고, 관리자는 종료된 실행 기록을 삭제할 수 있다.
4. 실행별 `run.json`, rank 저널, 최종 모델은 `runs` PVC에 저장된다. 중간 체크포인트도 켜 두면 같은 볼륨에 저장된다. 중지·실패 후 **재시도**하면 마지막으로 저장된 체크포인트에서 이어서 실행하고, 체크포인트를 껐으면 처음부터 학습한다. 학습이 끝나면 **벤치마크 결과**에서 Learning Prep Time, Total Learning Time, Total Computing Load, Node Load Imbalance, Node Computing Time Imbalance를 확인한다. Total Computing Load 카드는 CPU 대용 지표로 학습 반복 중 Worker 프로세스의 CPU 시간 합계(코어·초)를 표시한다. 전체 실행 시간과 처리 샘플 수는 상세 항목에 표시한다.

완료된 실행 전체는 **실행 기록 → 지표 일괄 내보내기**에서 다운로드한다. 실행 하나는 기록을 펼쳐 **지표 ZIP 내보내기**를 선택한다. ZIP에는 실행별 배치 크기·학습 시간 등 요약 지표를 담은 `summary.csv`, 설정과 Worker별 스텝 원자료를 담은 `runs/`, Prometheus 대시보드 시계열을 담은 `dashboard/`가 들어간다. 대시보드 지표는 실행 시도별 시간 범위와 참여 노드를 사용하며, 최소 15초 간격으로 조회한다. `queries.csv`의 시계열 수가 0이면 해당 구간에 보관된 값이 없는 것이고, 조회 실패는 `status.json`에서 확인할 수 있다.

파일 관리에서 Python 파일의 구문과 Calculator의 모듈 최상위 import를 검사한다. 기존 SDK import에 대응하는 현재 경로가 있으면 자동으로 고치고 변경된 경로를 표시한다. 누락된 의존 모듈, 지원하지 않는 상대 import와 알려진 Calculator SDK의 잘못된 이름은 파일을 저장하기 전에 줄 번호와 함께 표시한다.

### 테스트 패턴

Grafana의 **테스트 패턴**에서 발생 횟수와 시작 범위, 지속 길이와 CPU 부하 강도의 최솟값·최댓값을 지정해 패턴을 만든다. 이벤트별 길이, 강도와 대상 노드는 생성 시 정해지고 타임라인에 저장된다. 범위의 최소와 최대를 같게 주면 해당 항목을 고정할 수 있다.

저장된 패턴 카드에서 **패턴 내보내기**를 선택하면 JSON이 다운로드된다. **패턴 가져오기**로 그 JSON을 읽으면 기록된 노드와 구간, 강도를 그대로 사용한다. 다른 클러스터에서 가져온 패턴도 원래 노드 이름을 유지한다. 강도는 부하 프로세스의 동작 주기에서 CPU를 필요로 하는 구간의 비율이다. seed는 선택 사항이다. 같은 노드 목록과 생성 조건에 같은 seed를 주면 같은 일정이 만들어진다.

**학습 실행**에서 테스트 패턴을 고르면 적용 대상과 미선택 노드가 미리 표시된다. 선택된 노드의 Worker 컨테이너는 전체 학습 스텝 대비 지정된 구간 동안 CPU 부하 프로세스를 실행한다. 실행 기록에 패턴 사본과 실제 적용 스텝이 남아 패턴을 삭제한 뒤에도 확인할 수 있다.

## 구현체 계약

`src/calculator/api.py`의 `AllocationCalculator`와 `src/worker/tasks/training_task.py`의 `TrainingTask`를 구현한다. 최초 설치 시 Operations는 이미지에 포함된 기본 구현을 공유 `implementations` PVC에 복사한다. Grafana의 **Task·Calculator 파일** 페이지에서 UTF-8 Python 파일을 선택해 업로드한다. 시스템이 파일명에서 Python 모듈명을 정하고, 탐색한 클래스를 학습 선택 목록에 표시한다. 구현 파일은 같은 페이지에서 다운로드·삭제할 수 있다. 기본 제공 파일은 제거 후 같은 페이지에서 복원할 수 있다.

Worker와 Coordinator는 실행에 선택한 소스를 이 PVC에서 읽는다. 목록에 나타나지 않는 구현체는 **직접 입력**으로 PVC 안의 `module:Class`를 지정할 수 있다. 예를 들어 `rex_trial.py`의 `REXTrial`은 `rex_trial:REXTrial`이다. 실행 시 설치에 사용한 로컬 체크아웃 경로는 필요하지 않다. 실험에 사용한 소스와 이미지 태그 또는 digest를 함께 보관하면 같은 조건을 재현할 수 있다.

Calculator는 평가 시점, rank별 관측 요구 사항, 필요할 경우 프로파일링 및 추가 Prometheus 조회를 정의한다. Coordinator는 필요한 관측이 모인 뒤 `should_reallocate`를 호출한다. 관측을 충족하지 못한 평가에서는 기존 배치를 유지한다. Prometheus 기반 지표는 `resource_requirements`의 PromQL 및 pod/node/global 범위로 선언하고 `resource_metrics`에서 읽는다. 실시간 Worker 관측은 `metrics`에 들어간다.

## 로컬 스모크 테스트

Python 3.11 환경에 `torch==2.8.0`과 Black을 설치한 뒤 아래 명령을 실행한다. 스모크 테스트는 데이터 다운로드 없이 CPU rank 두 개, 부분 배치, 동적 재배분, 체크포인트, 모델 저장 및 OTLP 요청을 확인한다.

```sh
PYTHONPATH=src python tests/smoke_cpu.py
PYTHONPATH=src python tests/smoke_test_pattern.py
python -m black --check src tests
node --check deploy/grafana/module.js
bash -n deploy/install.sh
```

클러스터 최초 기능 확인에는 화면 기본값인 `worker.tasks.synthetic:SyntheticTask`와 `calculator.baselines.fixed_batch:FixedBatchCalculator`를 사용한다. 두 노드에 실제로 Worker가 한 개씩 배치되는지와 양쪽 노드의 NFS 접근을 확인하고, 그 다음 같은 Task로 `calculator.baselines.local_batch:LocalBatchCalculator` 및 GPU 모드를 실행한다. Calculator 비교 실험의 조건과 반복 횟수는 기능 확인과 별도로 정한다.
