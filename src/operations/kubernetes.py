import json
import os
import ssl
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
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
        self.jobsets = (
            f"/apis/jobset.x-k8s.io/v1alpha2/namespaces/{self.namespace}/jobsets"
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
        trace_enabled = run.get("settings", {}).get("record_decision_trace", False)
        if trace_enabled:
            settings["NGDS_DECISION_TRACE_PATH"] = (
                f"/runs/{run['id']}/metrics/{attempt}/coordinator-decisions.jsonl"
            )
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
                                "volumeMounts": mounts(read_only=not trace_enabled),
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

    def ensure_workload(self, run):
        if run["settings"].get("node_resources"):
            self.request(self.jobsets, "POST", build_worker_jobset(run))
        else:
            self.request(self.trainjobs, "POST", build_trainjob(run))

    def workload(self, run):
        collection = (
            self.jobsets if run["settings"].get("node_resources") else self.trainjobs
        )
        return self.request(f"{collection}/{run['attempt_id']}")

    def observe_run(self, attempt, *, job_created):
        selector = urlencode({"labelSelector": f"ngds/run={attempt}"})
        pods = self.request(f"{self.core}/pods?{selector}")["items"]
        pending = {
            ("Pod", pod["metadata"]["name"])
            for pod in pods
            if pod.get("status", {}).get("phase", "Pending") in {"Pending", "Failed"}
        }
        if job_created and not any(
            pod["metadata"].get("labels", {}).get("app") == "worker" for pod in pods
        ):
            pending.add(("JobSet", attempt))
        warnings = {}
        if pending:
            events = self.request(f"{self.core}/events?fieldSelector=type%3DWarning")[
                "items"
            ]
            for event in sorted(
                events,
                key=lambda event: (
                    event.get("series", {}).get("lastObservedTime")
                    or event.get("lastTimestamp")
                    or event.get("eventTime")
                    or event["metadata"].get("creationTimestamp", "")
                ),
            ):
                ref = event.get("involvedObject", {})
                key = (ref.get("kind"), ref.get("name"))
                if key in pending:
                    warnings[key] = event
        return pods, warnings

    def cleanup(self, run):
        attempt = run["attempt_id"]
        trainjob = f"{self.trainjobs}/{attempt}"
        deletion = {"propagationPolicy": "Background"}
        self.request(trainjob, "DELETE", deletion)
        if self.request(trainjob) is not None:
            return False

        jobset = f"{self.jobsets}/{attempt}"
        if run["settings"].get("node_resources"):
            self.request(jobset, "DELETE", deletion)
        if self.request(jobset) is not None:
            return False
        job_selector = urlencode(
            {"labelSelector": f"jobset.sigs.k8s.io/jobset-name={attempt}"}
        )
        jobs = f"/apis/batch/v1/namespaces/{self.namespace}/jobs?{job_selector}"
        if self.request(jobs)["items"]:
            return False

        self.request(f"{self.deployments}/{attempt}", "DELETE")
        self.request(f"{self.core}/services/{coordinator_service(attempt)}", "DELETE")
        pod_selector = urlencode({"labelSelector": f"ngds/run={attempt}"})
        return not self.request(f"{self.core}/pods?{pod_selector}")["items"]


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


def worker_launch(run, run_settings):
    attempt = run["attempt_id"]
    output = f"/runs/{run['id']}"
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
    if run.get("settings", {}).get("record_decision_trace", False):
        settings["NGDS_RECORD_EVALUATION_WAIT"] = "1"
    if pattern := run.get("test_pattern"):
        settings["NGDS_TEST_PATTERN"] = json.dumps(
            {
                "events": [
                    {
                        **event,
                        "load_percent": event.get(
                            "load_percent", pattern.get("load_percent")
                        ),
                    }
                    for event in pattern["events"]
                    if event["node"] in run["nodes"]
                ],
                "cpu_cores": run_settings.get("worker_cpu_cores") or int(threads),
            }
        )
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
        "--metrics-dir",
        f"{output}/metrics/{attempt}",
    ]
    if run_settings.get("checkpoint_enabled", True):
        args.extend(["--checkpoint-dir", f"{output}/checkpoints/{attempt}"])
    if run.get("resume_from"):
        args.extend(["--resume-from", run["resume_from"]])
    gpu = run["device"] == "cuda"
    return {
        "image": os.environ["GPU_WORKER_IMAGE" if gpu else "CPU_WORKER_IMAGE"],
        "command": ["torchrun"],
        "args": args,
        "env": env,
        "resources": worker_resources(run_settings, gpu=gpu),
    }


def worker_pod(attempt, nodes):
    labels = {"ngds/run": attempt, "app": "worker"}
    return {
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
                            for node in nodes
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


def build_trainjob(run):
    attempt = run["attempt_id"]
    launch = worker_launch(run, run["settings"])
    pod = worker_pod(attempt, run["nodes"])
    labels = pod["metadata"]["labels"]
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
                "image": launch["image"],
                "numNodes": len(run["nodes"]),
                "numProcPerNode": 1,
                "command": launch["command"],
                "args": launch["args"],
                "env": launch["env"],
                "resourcesPerNode": launch["resources"],
            },
            "runtimePatches": [patch],
        },
    }


def build_worker_jobset(run):
    attempt = run["attempt_id"]
    settings = run["settings"]
    overrides = settings["node_resources"]
    jobs = []
    for rank, node in enumerate(run["nodes"]):
        pod = worker_pod(attempt, [node])
        pod["metadata"]["labels"]["ngds/rank"] = str(rank)
        pod["spec"]["restartPolicy"] = "Never"

        launch = worker_launch(run, {**settings, **overrides.get(node, {})})
        launch["args"] = [
            "--nnodes",
            str(len(run["nodes"])),
            "--nproc-per-node",
            "1",
            "--node-rank",
            str(rank),
            "--master-addr",
            f"{attempt}-rank-0-0-0.{attempt}",
            "--master-port",
            "29500",
            *launch["args"],
        ]
        container = pod["spec"]["containers"][0]
        container.update(launch)
        container["ports"] = [{"containerPort": 29500, "protocol": "TCP"}]

        jobs.append(
            {
                "name": f"rank-{rank}",
                "groupName": "default",
                "replicas": 1,
                "template": {
                    "spec": {
                        "parallelism": 1,
                        "completions": 1,
                        "completionMode": "Indexed",
                        "backoffLimit": 0,
                        "template": pod,
                    },
                },
            }
        )
    return {
        "apiVersion": "jobset.x-k8s.io/v1alpha2",
        "kind": "JobSet",
        "metadata": {"name": attempt, "labels": {"ngds/run": attempt}},
        "spec": {
            "network": {"enableDNSHostnames": True, "publishNotReadyAddresses": True},
            "successPolicy": {"operator": "All"},
            "replicatedJobs": jobs,
        },
    }
