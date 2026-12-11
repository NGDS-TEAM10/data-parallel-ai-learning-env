# 시스템 설치 및 운영 매뉴얼

[프로젝트 소개](../README.md) · [사용자 매뉴얼](user-manual.md)

문서를 열었던 브랜치 또는 태그를 설치에 사용한다. 아래 절차는 그 버전의 [설치 스크립트](../deploy/install.sh)와 [컨테이너 빌드 정의](../Dockerfile)를 사용한다.

```sh
printf '설치할 브랜치 또는 태그: '
read -r NGDS_REF
git clone --branch "$NGDS_REF" https://github.com/NGDS-TEAM10/data-parallel-ai-learning-env.git
cd data-parallel-ai-learning-env
```

## 설치 완료 구성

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
    settings -->|배포 설정| operations
    settings -->|계정 · 플러그인| grafana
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
    operations -. 지표 ZIP 조회 .-> prometheus
    coordinator -->|구현체 · 복구 상태 읽기| claims
    workerA --> claims
    workerB --> claims
    claims --> nfsSvc
    nfsSvc --> nfs
    nfs --> nfsDisk
```

Coordinator와 Worker는 학습을 제출할 때 생성되며, 각 Worker는 선택한 컴퓨팅 노드에 하나씩 배치된다. 노드별 자원을 지정한 실행에서는 JobSet이 rank마다 별도의 Worker 템플릿을 사용한다.

## 1. 관리 노드와 컴퓨팅 노드 준비

**관리 노드와 컴퓨팅 노드는 Linux 실행 환경이 필요하다.** 사용자 PC는 `kubectl`과 Helm으로 클러스터를 설치·관리하고 Grafana에 접속한다. [K3s 운영체제 요구 사항](https://docs.k3s.io/installation/requirements#operating-systems)

관리 노드 1대와 컴퓨팅 노드 2대 이상을 같은 사설망에 연결한다. 아래 노드 설치 명령은 `apt`를 사용하는 Linux 환경을 기준으로 한다. 모든 노드에서 NFSv4 클라이언트를 설치한다.

```sh
sudo apt-get update
sudo apt-get install -y ca-certificates curl nfs-common
```

컴퓨팅 노드와 사용자 PC에서 관리 노드의 Kubernetes API 포트 TCP 6443에 접근할 수 있어야 한다. 기본 Flannel VXLAN을 쓰는 노드끼리는 UDP 8472와 TCP 10250을 허용하고, 노드에서 NFS Service의 TCP 2049에 도달할 수 있게 한다. 관리 노드의 로컬 디스크에는 NFS 데이터, Grafana, Prometheus가 저장된다. 설치 매니페스트의 PVC 요청치는 NFS 데이터 50Gi, Grafana 2Gi, Prometheus 5Gi다. 실제 필요한 여유 공간은 모델·체크포인트와 시계열 보관량에 따라 달라진다. [K3s 네트워크 요구 사항](https://docs.k3s.io/installation/requirements#networking)

Kubeflow 런타임 설치 Pod는 Alpine 패키지 저장소(`dl-cdn.alpinelinux.org`)에 HTTPS로 접근한다. Pod가 외부 이름을 해석하지 못하면 K3s의 `resolv-conf`에 Pod에서 도달할 수 있는 DNS 서버를 지정한 파일을 사용한다. [K3s DNS 설정](https://docs.k3s.io/advanced#configuring-dns-resolution)

## 2. K3s 서버 설치와 Agent 가입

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
printf '관리 노드의 K3s 버전: '
read -r NGDS_K3S_VERSION
printf 'K3s 가입 토큰: '
read -r -s NGDS_AGENT_TOKEN
printf '\n'
curl -fsSL https://get.k3s.io |
  INSTALL_K3S_VERSION="$NGDS_K3S_VERSION" \
  K3S_URL="https://$NGDS_SERVER_ADDR:6443" \
  K3S_TOKEN="$NGDS_AGENT_TOKEN" sh -s - agent
unset NGDS_AGENT_TOKEN
```

## 3. 사용자 PC에 kubectl과 Helm 설치

사용자 PC에서 서버의 Kubernetes 버전에 맞춰 `kubectl`을 설치한다. `NGDS_K3S_VERSION`에는 앞에서 확인한 서버 버전을 넣는다. [kubectl 설치 문서](https://kubernetes.io/docs/tasks/tools/)

```sh
printf '관리 노드의 K3s 버전: '
read -r NGDS_K3S_VERSION
NGDS_CLIENT_OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
case "$(uname -m)" in
  x86_64) NGDS_CLIENT_ARCH=amd64 ;;
  aarch64|arm64) NGDS_CLIENT_ARCH=arm64 ;;
  *) printf 'amd64 또는 arm64 사용자 환경이 필요합니다.\n' >&2; exit 1 ;;
esac

NGDS_TOOLS_DIR="$(mktemp -d)"
NGDS_KUBECTL_URL="https://dl.k8s.io/release/${NGDS_K3S_VERSION%%+*}/bin/$NGDS_CLIENT_OS/$NGDS_CLIENT_ARCH/kubectl"

(
  cd "$NGDS_TOOLS_DIR" &&
  curl -fsSLo kubectl "$NGDS_KUBECTL_URL" &&
  curl -fsSLo kubectl.sha256 "$NGDS_KUBECTL_URL.sha256" &&
  if command -v sha256sum >/dev/null 2>&1; then
    printf '%s  kubectl\n' "$(cat kubectl.sha256)" | sha256sum -c -
  else
    printf '%s  kubectl\n' "$(cat kubectl.sha256)" | shasum -a 256 -c -
  fi &&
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

## 4. GPU 컴퓨팅 노드 준비

CPU 학습만 사용하면 이 단계를 건너뛴다. GPU를 사용할 컴퓨팅 노드에 NVIDIA 드라이버와 NVIDIA Container Toolkit을 설치한다. 각 노드에서 `nvidia-smi`가 GPU를 표시하는지 확인하고, K3s가 NVIDIA 런타임을 기본으로 사용하도록 설정한다. [NVIDIA Toolkit 설치](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) · [K3s GPU 런타임 설정](https://docs.k3s.io/advanced#nvidia-container-runtime-support)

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

## 5. 이미지 빌드와 시스템 배포

### Docker와 Buildx 설치

이미지를 빌드할 호스트에 Docker와 Buildx를 설치한다. 자체 레지스트리를 사용할 때는 같은 호스트에서 레지스트리 컨테이너도 실행한다. K3s 노드는 내장 containerd로 이미지를 받는다.

**macOS**에서는 Docker Desktop을 설치하고 실행한 뒤 최초 설정을 마친다. [Homebrew Docker Desktop](https://formulae.brew.sh/cask/docker-desktop) · [Docker Desktop 설치](https://docs.docker.com/desktop/setup/install/mac-install/)

```sh
brew install --cask docker-desktop
open -a Docker
docker version
docker buildx version
```

**Ubuntu 24.04**에서는 Docker Engine과 Buildx를 설치한다. 이 호스트에서 Docker 소켓에 접근할 권한이 필요하다. 관리자 권한을 쓰는 경우 아래 명령의 `docker`를 `sudo docker`로 실행한다. [Ubuntu의 Docker 패키지](https://packages.ubuntu.com/noble/docker.io) · [지원되는 다른 Linux 배포판](https://docs.docker.com/engine/install/)

```sh
sudo apt-get update
sudo apt-get install -y docker.io docker-buildx
sudo systemctl enable --now docker
sudo docker version
sudo docker buildx version
```

`docker version` 출력에 `Server`가 표시되면 엔진에 연결된 상태다.

### Docker로 자체 레지스트리 실행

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

### 이미지 빌드와 푸시

빌드 호스트에서 배포할 커밋을 체크아웃한 뒤 저장소 루트에서 실행한다. 설치 명령도 같은 커밋에서 실행한다. 자체 레지스트리로 올릴 때는 빌드 호스트의 루프백 주소를 쓰고, 배포 시에는 같은 이미지의 사설망 주소를 쓴다. 이미 준비된 HTTPS 레지스트리를 사용한다면 푸시와 배포에 같은 저장소 경로를 사용하고, 인증이 필요한 경우 빌드 호스트에서 `docker login`을, 각 K3s 노드에서 pull 인증 설정을 진행한다. [K3s 레지스트리 인증](https://docs.k3s.io/installation/private-registry#with-authentication)

`kubectl get nodes -L ngds/role,kubernetes.io/arch`로 관리 노드와 학습 대상 노드의 아키텍처를 확인한다. 예시는 관리 노드와 CPU 학습 노드가 모두 `amd64`인 경우다. CPU 학습에 GPU 노드도 선택할 예정이면 해당 노드의 아키텍처도 포함한다.

```sh
NGDS_PUSH_REPO='127.0.0.1:5000/ngds'
NGDS_IMAGE_TAG="$(git rev-parse --short HEAD)"
NGDS_CONTROL_PLATFORM='linux/amd64'
NGDS_CPU_PLATFORM='linux/amd64'

docker buildx build --load --provenance=false --platform "$NGDS_CONTROL_PLATFORM" \
  --target control -t "$NGDS_PUSH_REPO/control:$NGDS_IMAGE_TAG" .
docker push "$NGDS_PUSH_REPO/control:$NGDS_IMAGE_TAG"
docker buildx build --load --provenance=false --platform "$NGDS_CPU_PLATFORM" \
  --target worker-cpu -t "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG" .
docker push "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG"
```

CPU 학습 노드가 `amd64`와 `arm64`로 섞여 있으면, 위의 CPU Worker 빌드·푸시 두 줄 대신 다음 블록을 쓴다. 각 플랫폼을 실행할 수 있는 Buildx 빌더가 필요하다. 자체 HTTP 레지스트리 예시이므로 HTTPS 레지스트리에서는 `--insecure` 옵션을 뺀다. [Docker 멀티 플랫폼 빌드](https://docs.docker.com/build/building/multi-platform/) · [Docker manifest](https://docs.docker.com/reference/cli/docker/manifest/)

```sh
for arch in amd64 arm64; do
  docker buildx build --load --provenance=false --platform "linux/$arch" \
    --target worker-cpu -t "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG-$arch" . &&
  docker push "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG-$arch" || exit 1
done
docker manifest create --insecure "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG" \
  "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG-amd64" \
  "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG-arm64"
docker manifest push --insecure "$NGDS_PUSH_REPO/worker-cpu:$NGDS_IMAGE_TAG"
```

GPU 실행을 사용할 때만 CUDA Worker 이미지도 올린다. 예시는 `linux/amd64` GPU 노드용이다.

```sh
docker buildx build --load --provenance=false --platform linux/amd64 \
  --target worker-gpu -t "$NGDS_PUSH_REPO/worker-cuda:$NGDS_IMAGE_TAG" .
docker push "$NGDS_PUSH_REPO/worker-cuda:$NGDS_IMAGE_TAG"
```

### 시스템 배포

사용자 PC의 저장소 루트에서 K3s 노드들이 접근하는 레지스트리 주소와 푸시한 이미지 태그를 설정한다. GPU 이미지를 푸시한 경우에만 `GPU_WORKER_IMAGE`를 `"$NGDS_IMAGE_REPO/worker-cuda:$NGDS_IMAGE_TAG"`로 설정한다.

```sh
NGDS_IMAGE_REPO='192.168.1.20:5000/ngds'
NGDS_IMAGE_TAG="$(git rev-parse --short HEAD)"
export CONTROL_IMAGE="$NGDS_IMAGE_REPO/control:$NGDS_IMAGE_TAG"
export CPU_WORKER_IMAGE="$NGDS_IMAGE_REPO/worker-cpu:$NGDS_IMAGE_TAG"
export GPU_WORKER_IMAGE=''
```

최초 배포에 사용할 Grafana 관리자 비밀번호를 입력한 뒤 설치 스크립트를 실행한다. 설치 스크립트는 Trainer와 JobSet 컨트롤러, NFS, Operations, Prometheus, Grafana를 배포한다. 앞에서 지정한 `MANAGEMENT_NODE`와 `KUBECONFIG`가 이 터미널에 설정돼 있어야 한다.

```sh
read -r -s GRAFANA_ADMIN_PASSWORD
printf '\n'
export GRAFANA_ADMIN_PASSWORD
./deploy/install.sh
unset GRAFANA_ADMIN_PASSWORD

kubectl get clustertrainingruntime torch-distributed
kubectl -n kubeflow-system get deploy
kubectl -n ngds get deploy,daemonset,pod,pvc -o wide
```

Operations·Grafana·Prometheus는 각 Deployment가 `1/1`로 준비돼 있어야 한다. `runs`, `implementations`, `grafana`, `prometheus` PVC와 NFS 서버의 데이터 PVC 상태는 `Bound`여야 한다.

## 6. Grafana 접속

사용자 PC의 터미널에서 Grafana Service를 로컬 포트로 연결한다. 터미널을 열어 둔 채로 [Grafana 열기](http://127.0.0.1:3000)를 선택하고 `admin` 계정과 설치 때 설정한 비밀번호로 로그인한다. [Kubernetes 포트 포워딩 문서](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_port-forward/)

```sh
kubectl -n ngds port-forward --address 127.0.0.1 svc/grafana 3000:3000
```

터미널에서 `Ctrl+C`를 누르면 로컬 접속만 종료된다. 다음에 Grafana를 열 때는 포트 포워딩 명령만 다시 실행한다.

## 7. 설치 확인

[첫 학습 실행](user-manual.md#첫-학습-실행)을 따라 SyntheticTask와 FixedBatchCalculator를 CPU, 두 노드, 1 Epoch, 배치 32로 실행한다. 실행 과정에서 Worker가 두 노드에 하나씩 배치되고 rank 2개가 등록되는지 확인한다. 완료 후 벤치마크에 257개 샘플과 9스텝이 기록되는지, 지표 ZIP을 받을 수 있는지 확인한다. 이 Task는 외부 데이터 다운로드가 필요 없다.

GPU도 설치했다면 준비된 NVIDIA 노드 하나로 같은 학습을 확인한다. 여러 노드로 실행할 때는 함께 사용할 노드에 `nvidia.com/gpu` 할당 가능량이 있고 동일한 호환 그룹으로 표시되는지 확인한다. 같은 설정으로 GPU 노드 두 대를 선택해 실행을 완료하면 NCCL 경로까지 확인할 수 있다.

## 운영

### 배포 업데이트

1. Grafana의 진행 중인 학습과 리소스 정리가 끝난 뒤 아래 명령으로 실행 리소스를 확인한다.
2. 이미지가 변경되면 새 태그 또는 digest로 빌드·푸시한다. 배포에 사용할 커밋에서 이미지 참조와 `MANAGEMENT_NODE`, `KUBECONFIG`를 맞춘 뒤 `./deploy/install.sh`를 다시 실행한다. Grafana의 기존 관리자 계정과 저장소는 그대로 사용한다.
3. 다시 접속해 [설치 확인](#7-설치-확인)의 짧은 학습을 실행한다. 이전 배포로 돌아갈 때는 이전 커밋과 당시 사용한 이미지 참조로 설치 스크립트를 실행한다.

```sh
kubectl -n ngds get trainjob,jobset,job
kubectl -n ngds get cm platform-settings -o yaml
```

업데이트 후에도 `implementations` PVC에 저장된 구현체를 사용한다. 이미지에 포함된 기본 구현체는 최초 설치 시 복사되므로, 특정 구현체를 교체하려면 Grafana의 파일 관리에서 해당 파일을 확인한다.

### 데이터 보관

| 저장소 | 내용 |
| --- | --- |
| `runs` 공유 PVC | 실행 설정·기록, 워커 원자료, 모델, 체크포인트 |
| `implementations` 공유 PVC | 기본 제공·업로드 구현 파일 |
| `grafana` 로컬 PVC | Grafana 설정·계정 데이터 |
| `prometheus` 로컬 PVC | 대시보드 시계열. 기본 보존 기간은 7일 |

실험을 보존할 때는 Grafana에서 지표 ZIP과 사용한 구현 파일을 함께 내보낸다. 모델·체크포인트까지 보관하려면 학습과 파일 관리 작업이 끝난 뒤 두 공유 볼륨을 백업한다. Grafana 계정과 Prometheus 데이터까지 복구해야 하는 경우에는 해당 로컬 PVC도 별도로 백업한다.

```sh
kubectl -n ngds exec deploy/operations -- tar -cz -C / runs implementations > ngds-shared.tar.gz
tar -tzf ngds-shared.tar.gz | head
```

실행 기록에서 **실행 기록 삭제**를 누르면 해당 실행의 모델과 체크포인트도 함께 지워진다. 저장소나 네임스페이스를 정리하기 전에 필요한 자료를 먼저 보관한다.

## 구현체 계약 및 개발 확인

[Calculator API](../src/calculator/api.py)와 [TrainingTask API](../src/worker/tasks/training_task.py)를 구현한다. Calculator는 평가 시점과 rank별 관측 요구 사항을 정의하고, 필요하면 프로파일링과 Prometheus 조회를 추가한다. Coordinator는 필요한 관측이 모인 뒤 `should_reallocate`를 호출한다. 작업 관측은 `metrics`에 들어간다. `resource_requirements`에 선언한 PromQL 지표는 `resource_metrics`의 pod·node·global 범위에서 읽는다.

아래 Python 검증은 Python 3.11에서 실행한다. CPU 학습 스모크에는 PyTorch 2.8.0이 필요하다. JavaScript 구문 검증에는 Node.js가 필요하다.

```sh
PYTHONPATH=src python tests/smoke_cpu.py
PYTHONPATH=src python tests/smoke_test_pattern.py
PYTHONPATH=src python tests/smoke_implementation_imports.py
node --check deploy/grafana/module.js
bash -n deploy/install.sh
```
