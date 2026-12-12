"""Run a training task directly or with Kubeflow Trainer's torchrun launcher."""

import argparse
import os
import math
import json
import random
from worker.observations import ObservationBuffer
from worker.journal import ObservationJournal
from worker.test_pattern import PatternLoad
from calculator.metrics import evaluation_due, CONTROL_FIELDS, MAX_WINDOW
from worker.profiling import measure
from contextlib import nullcontext
from time import monotonic, perf_counter, time, process_time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
import torch
import torch.distributed as dist
from torch.nn.parallel import DistributedDataParallel
from torch.utils.data import default_collate
from torch.utils.data import DataLoader
from worker.coordinator_client import CoordinatorClient
from worker.adaptive_batch import AdaptiveBatchSampler
from worker.tasks.training_task import TrainingTask
from observability.publisher import Publisher
from worker.checkpoint import save_checkpoint
from calculator.metrics import RUN_ID
from implementations import load_implementation


def move_batch(batch, device):
    if isinstance(batch, torch.Tensor):
        return batch.to(device)
    if isinstance(batch, dict):
        return {key: move_batch(value, device) for key, value in batch.items()}
    if isinstance(batch, (list, tuple)):
        items = [move_batch(value, device) for value in batch]
        if hasattr(batch, "_fields"):
            return type(batch)(*items)
        return type(batch)(items)
    return batch


def average_gradients(model):
    """Reduce the dense gradients together, outside the local-work timer."""
    gradients = [param.grad for param in model.parameters() if param.requires_grad]
    buffer = torch.cat([grad.reshape(-1) for grad in gradients])
    buffer.div_(dist.get_world_size())
    dist.all_reduce(buffer, op=dist.ReduceOp.SUM)
    for grad, averaged in zip(gradients, buffer.split([g.numel() for g in gradients])):
        grad.copy_(averaged.view_as(grad))


def train(args, device, local_rank, *, task: TrainingTask | None = None):
    distributed = dist.is_initialized()
    rank = dist.get_rank() if distributed else 0
    world_size = dist.get_world_size() if distributed else 1
    run_id = getattr(args, "run_id", None)
    if not run_id or not RUN_ID.fullmatch(run_id):
        raise ValueError("a common valid run_id is required")
    if not getattr(args, "prometheus_url", None):
        raise ValueError("Prometheus URL is required")
    identity = {
        "namespace": os.getenv("POD_NAMESPACE"),
        "pod_name": os.getenv("POD_NAME"),
        "pod_uid": os.getenv("POD_UID"),
        "node_name": os.getenv("NODE_NAME"),
    }
    if os.getenv("KUBERNETES_SERVICE_HOST") and (not all(identity.values())):
        raise ValueError("Kubernetes monitoring requires Downward API identity")
    worker_epoch = str(uuid4())
    client = CoordinatorClient(
        args.coordinator_url,
        run_id,
        timeout=getattr(args, "coordinator_timeout", 5),
        attempts=getattr(args, "coordinator_attempts", 3),
        retry_delay=getattr(args, "coordinator_retry_delay", 0.05),
    )
    publisher = None
    metric_file = None
    record_evaluation_wait = os.getenv("NGDS_RECORD_EVALUATION_WAIT") == "1"
    pattern_load = None
    try:
        cuda = device.type == "cuda"
        cuda_properties = torch.cuda.get_device_properties(device) if cuda else None
        if task is None:
            task = load_implementation(
                "worker.tasks.mnist_task:MNISTTask", TrainingTask
            )
        if local_rank == 0:
            task.prepare_data(args.data_dir)
        if distributed:
            dist.barrier()
        dataset = task.training_dataset(args.data_dir)
        sampler = AdaptiveBatchSampler(len(dataset), rank, world_size, args.batch_size)
        budget = getattr(args, "global_batch_size", None)
        if budget is not None:
            if budget < world_size:
                raise ValueError("global batch size must be at least world size")
            sampler.global_batch_size = budget
        collate = task.collate_fn or default_collate
        loader = DataLoader(
            dataset,
            batch_sampler=sampler,
            num_workers=0,
            collate_fn=lambda samples: collate(samples) if samples else None,
        )
        seed = getattr(task, "seed", 0)
        sampler.seed = seed
        random.seed(seed)
        torch.manual_seed(seed)
        network = task.build_model().to(device)
        if any(
            (
                isinstance(m, torch.nn.modules.batchnorm._BatchNorm)
                for m in network.modules()
            )
        ):
            raise ValueError(
                "BatchNorm is not supported with heterogeneous local batches"
            )
        model = network
        if distributed:
            model = DistributedDataParallel(
                network,
                device_ids=[local_rank] if device.type == "cuda" else None,
                broadcast_buffers=False,
            )
        optimizer = task.build_optimizer(model)
        resume_epoch = resume_offset = learning_step = 0
        resume_total = sampler.total_size
        resume_path = getattr(args, "resume_from", None)
        checkpoint_dir = getattr(args, "checkpoint_dir", None)
        checkpoint_every = getattr(args, "checkpoint_every", 10)
        if resume_path:
            state = torch.load(resume_path, map_location=device, weights_only=True)
            if (
                state["dataset_size"] != len(dataset)
                or state["global_batch_size"] != sampler.global_batch_size
                or state["task"]
                != type(task).__module__ + ":" + type(task).__qualname__
            ):
                raise ValueError("checkpoint is incompatible with this training task")
            resume_epoch, resume_offset = (state["epoch"], state["offset"])
            learning_step, resume_total = (state["next_step"], state["epoch_total"])
            if (
                not 0 <= resume_epoch < args.epochs
                or not 0 <= resume_offset < resume_total
                or resume_offset % sampler.global_batch_size
            ):
                raise ValueError(
                    "checkpoint data position cannot be partitioned by this group"
                )
            network.load_state_dict(state["model"])
            optimizer.load_state_dict(state["optimizer"])
        prep_started = perf_counter()
        descriptor = client.register(
            rank, worker_epoch, identity, world_size, sampler.global_batch_size
        )
        sampler.allow_empty_tail = True
        sampler.total_size = len(dataset)
        if not resume_path:
            resume_total = sampler.total_size
        algorithm_prep_seconds = 0.0
        publisher = Publisher(
            args.prometheus_url,
            os.getenv("NGDS_LOGICAL_RUN_ID", run_id),
            rank,
            worker_epoch,
            identity,
            port=getattr(args, "monitoring_port", 9101),
            capacity=getattr(args, "monitoring_queue_capacity", 256),
            timeout=getattr(args, "monitoring_timeout", 5),
            attempts=getattr(args, "monitoring_attempts", 3),
            **{"best_effort": True},
            **(
                {"gpu_uuid": f"GPU-{cuda_properties.uuid}"}
                if getattr(cuda_properties, "uuid", None)
                else {}
            ),
        )
        sampler.sizes = descriptor["initial_allocation"]
        sampler.worker_batch_limits = descriptor.get(
            "worker_batch_limits", sampler.worker_batch_limits
        )
        ready_descriptor = client.wait_for_workers(world_size)
        descriptor = ready_descriptor
        sampler.sizes = descriptor["initial_allocation"]
        sampler.worker_batch_limits = descriptor["worker_batch_limits"]
        if not descriptor["prepared"]:
            prep_started = perf_counter()
            probes = (
                measure(
                    descriptor["profiling_plan"],
                    task,
                    dataset,
                    network,
                    model,
                    optimizer,
                    device,
                    rank,
                    world_size,
                    move_batch,
                    average_gradients,
                )
                if descriptor.get("profiling_plan")
                else []
            )
            if cuda and descriptor.get("profiling_plan"):
                torch.cuda.empty_cache()
            sampler.sizes = client.profile_worker(probes)
            algorithm_prep_seconds = (
                perf_counter() - prep_started
                if descriptor.get("profiling_plan")
                else 0.0
            )
        if resume_path:
            rngs = state.get("rank_rngs", [])
            if len(rngs) == world_size and descriptor.get("prepared"):
                torch.set_rng_state(rngs[rank]["torch"].cpu())
                if cuda and "cuda" in rngs[rank]:
                    torch.cuda.set_rng_state(rngs[rank]["cuda"].cpu(), device)
                random.setstate(rngs[rank]["python"])
            else:
                torch.manual_seed(seed + learning_step + rank)
                random.seed(seed + learning_step + rank)
        step, version = (learning_step, 0)
        first_attempt_step = step
        history = ObservationBuffer(client.profile["requirements"])
        metric_dir = getattr(args, "metrics_dir", None)
        if metric_dir is None and checkpoint_dir:
            checkpoint_path = Path(checkpoint_dir)
            root = (
                checkpoint_path.parent.parent
                if checkpoint_path.parent.name == "checkpoints"
                else checkpoint_path.parent
            )
            metric_dir = root / "metrics" / run_id
        if metric_dir is not None:
            if rank == 0:
                metric_dir.mkdir(parents=True, exist_ok=True)
            if distributed:
                dist.barrier()
            metric_file = ObservationJournal(metric_dir / f"rank-{rank}.jsonl")

        def checkpoint(epoch, offset, total):
            local_rng = {"torch": torch.get_rng_state(), "python": random.getstate()}
            if cuda:
                local_rng["cuda"] = torch.cuda.get_rng_state(device)
            rngs = [None] * world_size
            if distributed:
                dist.all_gather_object(rngs, local_rng)
            else:
                rngs[0] = local_rng
            if rank == 0:
                save_checkpoint(
                    checkpoint_dir,
                    {
                        "run_id": run_id,
                        "task": type(task).__module__ + ":" + type(task).__qualname__,
                        "dataset_size": len(dataset),
                        "global_batch_size": sampler.global_batch_size,
                        "world_size": world_size,
                        "next_step": learning_step,
                        "epoch": epoch,
                        "offset": offset,
                        "epoch_total": total,
                        "next_allocation": sampler.sizes,
                        "model": network.state_dict(),
                        "optimizer": optimizer.state_dict(),
                        "rng": torch.get_rng_state(),
                        "rank_rngs": rngs,
                    },
                    method_state=client.checkpoint_state(),
                )
            if distributed:
                dist.barrier()

        if checkpoint_dir and (not resume_path):
            checkpoint(0, 0, resume_total)
        steps_per_epoch = math.ceil(len(dataset) / sampler.global_batch_size)
        total_steps = (
            learning_step
            + math.ceil((resume_total - resume_offset) / sampler.global_batch_size)
            + (args.epochs - resume_epoch - 1) * steps_per_epoch
        )
        if pattern := os.getenv("NGDS_TEST_PATTERN"):
            pattern_load = PatternLoad(
                json.loads(pattern), identity["node_name"], total_steps
            )
        training_started = perf_counter()
        for epoch, learning_epoch in enumerate(range(resume_epoch, args.epochs)):
            sampler.epoch = learning_epoch
            metric_epoch = learning_epoch
            sampler.start_offset = resume_offset if epoch == 0 else 0
            sampler.total_size = resume_total if epoch == 0 else len(dataset)
            data_offset = sampler.start_offset
            first_step = step
            local_sum = iteration_sum = 0.0
            samples = 0
            epoch_started = perf_counter()
            epoch_started_wall = int(time() * 1000)
            iterator = iter(loader)
            for index in range(len(loader)):
                pattern_event = (
                    pattern_load.for_step(learning_step) if pattern_load else None
                )
                if cuda:
                    torch.cuda.reset_peak_memory_stats(device)
                started = perf_counter()
                cpu_started = process_time()
                started_wall = int(time() * 1000)
                planned_local_batch_size = sampler.sizes[rank]
                batch = move_batch(next(iterator), device)
                data_seconds = perf_counter() - started
                optimizer.zero_grad()
                partial = sampler.current_global_size < sampler.global_batch_size
                loss = None
                forward_seconds = backward_seconds = 0.0
                if sampler.current_local_size:
                    with model.no_sync() if distributed else nullcontext():
                        forward_started = perf_counter()
                        loss, sample_count = task.compute_loss(model, batch)
                        if sample_count != sampler.current_local_size:
                            raise ValueError(
                                "TrainingTask sample count differs from allocation"
                            )
                        forward_seconds = perf_counter() - forward_started
                        backward_started = perf_counter()
                        weight = sample_count * world_size / sampler.current_global_size
                        (loss * weight).backward()
                        backward_seconds = perf_counter() - backward_started
                else:
                    sample_count = 0
                    for parameter in network.parameters():
                        if parameter.requires_grad:
                            parameter.grad = torch.zeros_like(parameter)
                if device.type == "cuda":
                    torch.cuda.synchronize(device)
                local_seconds = perf_counter() - started
                sync_started = perf_counter()
                if distributed:
                    average_gradients(model)
                    if device.type == "cuda":
                        torch.cuda.synchronize(device)
                sync_seconds = perf_counter() - sync_started
                update_started = perf_counter()
                optimizer.step()
                if device.type == "cuda":
                    torch.cuda.synchronize(device)
                local_seconds += perf_counter() - update_started
                finished = perf_counter()
                iteration_seconds = finished - started
                finished_wall = int(time() * 1000)
                local_sum += local_seconds
                iteration_sum += iteration_seconds
                samples += sample_count
                observation = {
                    "epoch_index": metric_epoch,
                    "step": step,
                    "allocation_version": version,
                    "local_batch_size": sample_count,
                    "planned_local_batch_size": planned_local_batch_size,
                    "local_work_seconds": local_seconds,
                    "gradient_sync_seconds": sync_seconds,
                    "iteration_seconds": iteration_seconds,
                    "iteration_started_at_unix_ms": started_wall,
                    "iteration_finished_at_unix_ms": finished_wall,
                }
                if cuda:
                    observation.update(
                        cuda_peak_allocated_bytes=torch.cuda.max_memory_allocated(
                            device
                        ),
                        cuda_peak_reserved_bytes=torch.cuda.max_memory_reserved(device),
                        cuda_total_memory_bytes=cuda_properties.total_memory,
                    )
                observation.update(
                    data_loading_seconds=data_seconds,
                    forward_seconds=forward_seconds,
                    backward_seconds=backward_seconds,
                    optimizer_seconds=finished - update_started,
                    local_throughput=sample_count / max(local_seconds, 1e-12),
                    process_cpu_seconds=process_time() - cpu_started,
                )
                if loss is not None:
                    observation["loss"] = float(loss.detach())
                if not partial:
                    history.append(observation)
                publisher.publish("iteration", observation)
                last_epoch_step = index == len(loader) - 1
                final_step = last_epoch_step and learning_epoch == args.epochs - 1
                if last_epoch_step:
                    count = index + 1
                    publisher.publish(
                        "epoch",
                        {
                            "epoch_index": metric_epoch,
                            "first_step": first_step,
                            "last_step": step,
                            "iteration_count": count,
                            "sample_count": samples,
                            "local_work_seconds_sum": local_sum,
                            "local_work_seconds_mean": local_sum / count,
                            "iteration_seconds_sum": iteration_sum,
                            "iteration_seconds_mean": iteration_sum / count,
                            "learning_elapsed_seconds": finished - epoch_started,
                            "started_at_unix_ms": epoch_started_wall,
                            "finished_at_unix_ms": finished_wall,
                        },
                    )
                policy = client.profile["evaluation_policy"]
                due = not final_step and (
                    (
                        not partial
                        or policy["kind"] in ("every_completed_epoch", "every_n_epochs")
                    )
                    and evaluation_due(policy, step, learning_epoch, last_epoch_step)
                )
                if due:
                    source_version = version
                    wait_started = monotonic()
                    deadline = wait_started + client.deadline
                    if partial:
                        rows = [
                            row
                            for row in history.rows
                            if row["epoch_index"] == metric_epoch
                        ]
                        client.submit_observations(
                            step,
                            rows,
                            True,
                            deadline,
                            history.epoch_summary() if rows else None,
                            partial_epoch=metric_epoch,
                        )
                    else:
                        client.submit_observations(
                            step,
                            list(history.rows),
                            last_epoch_step,
                            deadline,
                            history.epoch_summary(),
                        )
                    if record_evaluation_wait:
                        observations_submitted = monotonic()
                    decision = client.decision(step, version, sampler.sizes, deadline)
                    if record_evaluation_wait:
                        decision_received = monotonic()
                    sampler.sizes = decision["local_batch_sizes"]
                    version = decision["allocation_version"]
                    if decision["kind"] == "NEW_COMPOSITION":
                        client.acknowledge_and_wait(step, decision, deadline)
                    wait_finished = monotonic()
                    allocation_wait_seconds = wait_finished - wait_started
                    publisher.publish(
                        "allocation_wait",
                        {
                            "step": step,
                            "epoch_index": metric_epoch,
                            "allocation_version": source_version,
                            "allocation_wait_seconds": allocation_wait_seconds,
                        },
                    )
                    if last_epoch_step:
                        publisher.publish(
                            "epoch_wait",
                            {
                                "epoch_index": metric_epoch,
                                "evaluation_step": step,
                                "allocation_version": version,
                                "evaluated": 1,
                                "wait_seconds": perf_counter() - finished,
                            },
                        )
                elif last_epoch_step:
                    publisher.publish(
                        "epoch_wait",
                        {
                            "epoch_index": metric_epoch,
                            "evaluation_step": step,
                            "allocation_version": version,
                            "evaluated": 0,
                            "wait_seconds": 0.0,
                        },
                    )
                if metric_file:
                    wait_phases = {}
                    if due and record_evaluation_wait:
                        wait_phases = {
                            "observations_submit_seconds": observations_submitted - wait_started,
                            "decision_response_seconds": decision_received - observations_submitted,
                            "decision_apply_seconds": wait_finished - decision_received,
                        }
                    metric_file.append(
                        {
                            **observation,
                            "global_step": learning_step,
                            "total_steps": total_steps,
                            **(
                                {"test_pattern_event": pattern_event}
                                if pattern_event is not None
                                else {}
                            ),
                            "allocation_wait_seconds": (
                                allocation_wait_seconds if due else 0.0
                            ),
                            **wait_phases,
                        }
                    )
                data_offset += sampler.current_global_size
                learning_step += 1
                if (
                    checkpoint_dir
                    and (not final_step)
                    and (learning_step % checkpoint_every == 0)
                ):
                    checkpoint(
                        learning_epoch + int(last_epoch_step),
                        0 if last_epoch_step else data_offset,
                        len(dataset) if last_epoch_step else sampler.total_size,
                    )
                step += 1
        if pattern_load is not None:
            pattern_load.close()
        publisher.publish(
            "run",
            {
                "learning_elapsed_seconds": perf_counter() - training_started,
                "algorithm_prep_seconds": algorithm_prep_seconds,
                "finished_at_unix_ms": int(time() * 1000),
                "last_step": step - 1,
                "epoch_count": args.epochs - resume_epoch,
                "allocation_version": version,
            },
        )
        publisher.flush(getattr(args, "monitoring_flush_timeout", 15))
        publisher.close()
        if metric_file:
            journal_failures = metric_file.close()
            (metric_dir / f"rank-{rank}.json").write_text(
                json.dumps(
                    {
                        "prep_seconds": algorithm_prep_seconds,
                        "telemetry_failures": publisher.failures,
                        "journal_failures": journal_failures,
                        "learning_seconds": perf_counter() - training_started,
                        "completed_steps": step - first_attempt_step,
                    }
                )
            )
        if rank == 0:
            network.eval()
            with torch.inference_mode():
                evaluation = task.evaluate(
                    network, args.data_dir, args.batch_size, device
                )
            args.output.parent.mkdir(parents=True, exist_ok=True)
            torch.save(network.state_dict(), args.output)
            args.output.with_suffix(".json").write_text(
                json.dumps(evaluation or {}, allow_nan=False)
            )
        if distributed:
            dist.barrier()
        client.complete(step - 1, args.epochs - resume_epoch)
    except Exception as exc:
        if metric_file:
            metric_file.close(timeout=1)
        try:
            client.fail(exc)
        except Exception:
            pass
        if publisher is not None:
            try:
                publisher.close()
            except Exception:
                pass
        raise
    finally:
        if pattern_load is not None:
            pattern_load.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--device",
        choices=("cpu", "cuda"),
        default=os.getenv("NGDS_DEVICE", "cpu"),
        help="Training device (or set NGDS_DEVICE)",
    )
    parser.add_argument(
        "--task",
        metavar="MODULE:CLASS",
        default=os.getenv("TRAINING_TASK", "worker.tasks.mnist_task:MNISTTask"),
        help="TrainingTask class from NGDS_IMPLEMENTATIONS_DIR (or set TRAINING_TASK)",
    )
    parser.add_argument("--threads", type=int)
    parser.add_argument("--epochs", type=int, default=5)
    parser.add_argument(
        "--batch-size", type=int, default=64, help="Samples per process"
    )
    parser.add_argument(
        "--data-dir", default="/tmp/mnist", help="Pod-local MNIST cache"
    )
    parser.add_argument("--output", type=Path, default=Path("mnist.pt"))
    parser.add_argument(
        "--coordinator-url",
        default=os.getenv("COORDINATOR_URL"),
        help="Coordinator base URL (or set COORDINATOR_URL)",
    )
    parser.add_argument(
        "--run-id", default=os.getenv("RUN_ID"), help="Unique execution ID"
    )
    parser.add_argument("--prometheus-url", default=os.getenv("PROMETHEUS_URL"))
    parser.add_argument(
        "--monitoring-port",
        type=int,
        default=int(os.getenv("MONITORING_PORT", "9101")),
        help="Metrics port; 0 uses an ephemeral port",
    )
    parser.add_argument("--monitoring-flush-timeout", type=float, default=15)
    parser.add_argument("--monitoring-queue-capacity", type=int, default=256)
    parser.add_argument("--monitoring-timeout", type=float, default=5)
    parser.add_argument("--monitoring-attempts", type=int, default=3)
    parser.add_argument("--coordinator-timeout", type=float, default=5)
    parser.add_argument("--coordinator-attempts", type=int, default=3)
    parser.add_argument("--coordinator-retry-delay", type=float, default=0.05)
    parser.add_argument("--global-batch-size", type=int)
    parser.add_argument("--metrics-dir", type=Path)
    parser.add_argument("--checkpoint-dir", type=Path)
    parser.add_argument("--checkpoint-every", type=int, default=10)
    parser.add_argument("--resume-from", type=Path)
    args = parser.parse_args()
    if args.device not in ("cpu", "cuda"):
        parser.error("NGDS_DEVICE must be cpu or cuda")
    if args.checkpoint_every < 1:
        parser.error("--checkpoint-every must be positive")
    if args.epochs < 1 or args.batch_size < 1:
        parser.error("--epochs and --batch-size must be positive")
    if (
        args.monitoring_queue_capacity < 1
        or not math.isfinite(args.monitoring_timeout)
        or args.monitoring_timeout <= 0
        or (args.monitoring_attempts < 1)
        or (not math.isfinite(args.monitoring_flush_timeout))
        or (args.monitoring_flush_timeout <= 0)
        or (not 0 <= args.monitoring_port <= 65535)
    ):
        parser.error("monitoring limits must be positive and port must be valid")
    if not args.coordinator_url or not args.prometheus_url or (not args.run_id):
        parser.error("--coordinator-url, --prometheus-url and --run-id are required")
    if args.coordinator_url:
        try:
            CoordinatorClient(
                args.coordinator_url,
                args.run_id if args.run_id is not None else "generated",
                timeout=args.coordinator_timeout,
                attempts=args.coordinator_attempts,
                retry_delay=args.coordinator_retry_delay,
            )
        except ValueError as exc:
            parser.error(str(exc))
    if args.threads is not None:
        if not 1 <= args.threads <= 2**31 - 1:
            parser.error("--threads must be a positive 32-bit integer")
        torch.set_num_threads(args.threads)
    try:
        task = load_implementation(args.task, TrainingTask)
    except (ImportError, AttributeError, TypeError, ValueError, OSError) as exc:
        parser.error(f"--task {args.task}: {exc}")
    local_rank = int(os.environ.get("LOCAL_RANK", 0))
    distributed = int(os.environ.get("WORLD_SIZE", 1)) > 1
    if args.device == "cuda":
        if (
            not torch.cuda.is_available()
            or not 0 <= local_rank < torch.cuda.device_count()
        ):
            parser.error(
                f"CUDA requested but no visible CUDA device is available for LOCAL_RANK={local_rank}"
            )
        if distributed and (not dist.is_nccl_available()):
            parser.error("Distributed CUDA training requires a PyTorch build with NCCL")
        device = torch.device("cuda", local_rank)
        torch.cuda.set_device(device)
    else:
        device = torch.device("cpu")
    if distributed:
        dist.init_process_group(
            "nccl" if device.type == "cuda" else "gloo", timeout=timedelta(seconds=60)
        )
    try:
        train(args, device, local_rank, task=task)
    finally:
        if dist.is_initialized():
            dist.destroy_process_group()


if __name__ == "__main__":
    main()
