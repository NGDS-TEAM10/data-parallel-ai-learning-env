import json
import os
import ssl
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class Kubernetes:
    def __init__(self):
        credentials = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        self.namespace = (credentials / "namespace").read_text().strip()
        self.token = credentials / "token"
        self.context = ssl.create_default_context(cafile=credentials / "ca.crt")
        self.host = "https://kubernetes.default.svc"
        self.core = f"/api/v1/namespaces/{self.namespace}"
        self.deployments = f"/apis/apps/v1/namespaces/{self.namespace}/deployments"
        self.trainjobs = (
            f"/apis/trainer.kubeflow.org/v1alpha1/namespaces/{self.namespace}/trainjobs"
        )

    def request(self, path, method="GET", body=None):
        payload = json.dumps(body).encode() if body is not None else None
        request = Request(
            self.host + path,
            payload,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token.read_text().strip(),
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(request, context=self.context, timeout=8) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code == 404 and method in {"GET", "DELETE"}:
                return None
            if error.code == 409 and method == "POST":
                actual = self.request(f"{path}/{body['metadata']['name']}")
                if (
                    actual
                    and actual["metadata"].get("labels", {}).get("ngds/run")
                    == body["metadata"]["labels"]["ngds/run"]
                ):
                    return actual
            raise RuntimeError(
                f"Kubernetes {method} {path}: HTTP {error.code}: {error.read(4096).decode(errors='replace')}"
            ) from error

    def nodes(self):
        nodes = []
        for node in self.request("/api/v1/nodes")["items"]:
            metadata, spec, status = node["metadata"], node["spec"], node["status"]
            labels = metadata.get("labels", {})
            ready = any(
                c["type"] == "Ready" and c["status"] == "True"
                for c in status.get("conditions", [])
            )
            if (
                labels.get("ngds/role") != "compute"
                or spec.get("unschedulable")
                or not ready
            ):
                continue
            gpu = int(status.get("allocatable", {}).get("nvidia.com/gpu", "0"))
            group = labels.get("ngds/gpu-group")
            nodes.append(
                {
                    "name": metadata["name"],
                    "gpus": gpu,
                    "gpu_group": group if gpu else None,
                }
            )
        return sorted(nodes, key=lambda node: node["name"])

    def ensure_coordinator(self, run):
        attempt = run["attempt_id"]
        labels = {"ngds/run": attempt, "app": "coordinator"}
        settings = {
            "RUN_ID": attempt,
            "WORLD_SIZE": str(len(run["nodes"])),
            "GLOBAL_BATCH_SIZE": str(run["global_batch_size"]),
            "ALLOCATION_CALCULATOR": run["calculator"],
            "PROMETHEUS_URL": os.environ["PROMETHEUS_URL"],
            "NGDS_IMPLEMENTATIONS_DIR": "/implementations",
        }
        if run.get("resume_from"):
            settings["NGDS_CALCULATOR_STATE"] = (
                run["resume_from"].removesuffix(".pt") + ".json"
            )
        service = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": coordinator_service(attempt), "labels": labels},
            "spec": {"selector": labels, "ports": [{"name": "http", "port": 8080}]},
        }
        deploy = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": attempt, "labels": labels},
            "spec": {
                "replicas": 1,
                "strategy": {"type": "Recreate"},
                "selector": {"matchLabels": labels},
                "template": {
                    "metadata": {
                        "labels": labels,
                        "annotations": {"prometheus.io/scrape": "true"},
                    },
                    "spec": {
                        "nodeSelector": {"ngds/role": "management"},
                        "automountServiceAccountToken": False,
                        "containers": [
                            {
                                "name": "coordinator",
                                "image": os.environ["CONTROL_IMAGE"],
                                "command": ["python", "-m", "coordinator.server"],
                                "ports": [{"name": "metrics", "containerPort": 8080}],
                                "env": environment(settings),
                                "readinessProbe": {
                                    "httpGet": {"path": "/readyz", "port": 8080}
                                },
                                "volumeMounts": mounts(read_only=True),
                            }
                        ],
                        "volumes": volumes(),
                    },
                },
            },
        }
        self.request(self.core + "/services", "POST", service)
        self.request(self.deployments, "POST", deploy)

    def coordinator_status(self, attempt):
        url = f"http://{coordinator_service(attempt)}:8080/internal/runs/{attempt}"
        try:
            with urlopen(url, timeout=2) as response:
                return json.load(response)
        except (URLError, TimeoutError):
            return None

    def ensure_trainjob(self, run):
        self.request(self.trainjobs, "POST", build_trainjob(run))

    def trainjob(self, attempt):
        return self.request(f"{self.trainjobs}/{attempt}")

    def cleanup(self, attempt):
        job = f"{self.trainjobs}/{attempt}"
        self.request(job, "DELETE", {"propagationPolicy": "Foreground"})
        if self.request(job) is not None:
            return False
        self.request(f"{self.deployments}/{attempt}", "DELETE")
        self.request(f"{self.core}/services/{coordinator_service(attempt)}", "DELETE")
        return True


def coordinator_service(attempt):
    return f"{attempt}-coordinator"


def environment(settings):
    return [{"name": name, "value": value} for name, value in settings.items()]


def volumes():
    return [
        {"name": "runs", "persistentVolumeClaim": {"claimName": "runs"}},
        {
            "name": "implementations",
            "persistentVolumeClaim": {"claimName": "implementations", "readOnly": True},
        },
    ]


def mounts(read_only=False):
    return [
        {"name": "runs", "mountPath": "/runs", "readOnly": read_only},
        {"name": "implementations", "mountPath": "/implementations", "readOnly": True},
    ]


def worker_resources(settings, *, gpu=False):
    requests = {"cpu": "1", "memory": "1Gi"}
    limits = {}

    cpu_cores = settings.get("worker_cpu_cores")
    if cpu_cores is not None:
        if type(cpu_cores) not in (int, float):
            raise ValueError("Worker CPU cores must be a positive number")
        cores = Decimal(str(cpu_cores))
        if not cores.is_finite() or cores <= 0:
            raise ValueError("Worker CPU cores must be a positive number")
        millicores = cores * 1000
        if millicores != millicores.to_integral_value():
            raise ValueError("Worker CPU cores must use increments of 0.001")
        requests["cpu"] = limits["cpu"] = f"{int(millicores)}m"

    memory_mib = settings.get("worker_memory_mib")
    if memory_mib is not None:
        if type(memory_mib) is not int or memory_mib < 1:
            raise ValueError("Worker memory must be a positive integer in MiB")
        requests["memory"] = limits["memory"] = f"{memory_mib}Mi"

    if gpu:
        requests["nvidia.com/gpu"] = limits["nvidia.com/gpu"] = "1"
    return {"requests": requests, **({"limits": limits} if limits else {})}


def build_trainjob(run):
    attempt = run["attempt_id"]
    output = f"/runs/{run['id']}"
    run_settings = run.get("settings", {})
    threads = str(run_settings.get("worker_threads", 1))
    settings = {
        "RUN_ID": attempt,
        "NGDS_LOGICAL_RUN_ID": run["id"],
        "TRAINING_TASK": run["task"],
        "COORDINATOR_URL": f"http://{coordinator_service(attempt)}:8080",
        "PROMETHEUS_URL": os.environ["PROMETHEUS_URL"],
        "NGDS_IMPLEMENTATIONS_DIR": "/implementations",
        "OMP_NUM_THREADS": threads,
        "MKL_NUM_THREADS": threads,
    }
    downward = {
        "POD_NAMESPACE": "metadata.namespace",
        "POD_NAME": "metadata.name",
        "POD_UID": "metadata.uid",
        "NODE_NAME": "spec.nodeName",
    }
    env = environment(settings) + [
        {"name": name, "valueFrom": {"fieldRef": {"fieldPath": field}}}
        for name, field in downward.items()
    ]
    args = [
        "--module",
        "worker.train",
        "--device",
        run["device"],
        "--threads",
        threads,
        "--epochs",
        str(run["epochs"]),
        "--global-batch-size",
        str(run["global_batch_size"]),
        "--output",
        f"{output}/attempts/{attempt}/model.pt",
        "--checkpoint-dir",
        f"{output}/checkpoints/{attempt}",
    ]
    if run.get("resume_from"):
        args.extend(["--resume-from", run["resume_from"]])
    gpu = run["device"] == "cuda"
    resources = worker_resources(run_settings, gpu=gpu)
    labels = {"ngds/run": attempt, "app": "worker"}
    pod = {
        "metadata": {"labels": labels, "annotations": {"prometheus.io/scrape": "true"}},
        "spec": {
            "serviceAccountName": "worker",
            "nodeSelector": {"ngds/role": "compute"},
            "affinity": {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {
                                "matchFields": [
                                    {
                                        "key": "metadata.name",
                                        "operator": "In",
                                        "values": [node],
                                    }
                                ]
                            }
                            for node in run["nodes"]
                        ]
                    }
                },
                "podAntiAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": [
                        {
                            "labelSelector": {"matchLabels": labels},
                            "topologyKey": "kubernetes.io/hostname",
                        },
                    ]
                },
            },
            "volumes": volumes(),
            "containers": [{"name": "node", "volumeMounts": mounts()}],
        },
    }
    patch = {
        "manager": "ngds/trainer",
        "trainingRuntimeSpec": {
            "template": {
                "spec": {
                    "replicatedJobs": [
                        {"name": "node", "template": {"spec": {"template": pod}}}
                    ],
                }
            }
        },
    }
    return {
        "apiVersion": "trainer.kubeflow.org/v1alpha1",
        "kind": "TrainJob",
        "metadata": {"name": attempt, "labels": {"ngds/run": attempt}},
        "spec": {
            "runtimeRef": {"name": "torch-distributed"},
            "trainer": {
                "image": os.environ["GPU_WORKER_IMAGE" if gpu else "CPU_WORKER_IMAGE"],
                "numNodes": len(run["nodes"]),
                "numProcPerNode": 1,
                "command": ["torchrun"],
                "args": args,
                "env": env,
                "resourcesPerNode": resources,
            },
            "runtimePatches": [patch],
        },
    }
