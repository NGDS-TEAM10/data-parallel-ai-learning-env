"""Non-training probes; restore model and random state after measuring."""

from copy import deepcopy
from contextlib import nullcontext
from time import perf_counter
import random
import torch
import torch.distributed as dist
from torch.utils.data import DataLoader, Subset


def measure(
    plan,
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
):
    mode = plan.get("mode", "local")
    candidates = plan["batch_candidates"]
    repeats, warmups = (plan.get("repetitions", 3), plan.get("warmup_iterations", 1))
    if (
        mode not in ("local", "distributed")
        or not isinstance(candidates, list)
        or (not candidates)
        or (len(candidates) > 32)
        or any((type(b) is not int or not 1 <= b <= len(dataset) for b in candidates))
        or (type(repeats) is not int)
        or (not 1 <= repeats <= 32)
        or (type(warmups) is not int)
        or (not 0 <= warmups <= 32)
    ):
        raise ValueError("invalid profiling plan")
    state, opt = (deepcopy(network.state_dict()), deepcopy(optimizer.state_dict()))
    rng, py_rng = (torch.get_rng_state(), random.getstate())
    cuda = device.type == "cuda"
    cuda_rng = torch.cuda.get_rng_state(device) if cuda else None
    cuda_total_memory = (
        torch.cuda.get_device_properties(device).total_memory if cuda else None
    )
    observations = []
    try:
        for size in candidates:
            for i in range(repeats + warmups):
                batch = next(
                    iter(
                        DataLoader(
                            Subset(dataset, list(range(size))),
                            batch_size=size,
                            collate_fn=task.collate_fn,
                        )
                    )
                )
                optimizer.zero_grad(set_to_none=True)
                if cuda:
                    torch.cuda.synchronize(device)
                    torch.cuda.reset_peak_memory_stats(device)
                start = perf_counter()
                batch = move_batch(batch, device)
                target = model if mode == "distributed" else network
                with (
                    target.no_sync()
                    if mode == "distributed" and dist.is_initialized()
                    else nullcontext()
                ):
                    loss, n = task.compute_loss(target, batch)
                    loss.backward()
                if cuda:
                    torch.cuda.synchronize(device)
                local = perf_counter() - start
                sync = perf_counter()
                if mode == "distributed" and dist.is_initialized():
                    average_gradients(target)
                    if cuda:
                        torch.cuda.synchronize(device)
                sync = perf_counter() - sync
                update_started = perf_counter()
                optimizer.step()
                if cuda:
                    torch.cuda.synchronize(device)
                    local += perf_counter() - update_started
                if i >= warmups:
                    observation = {
                        "batch_size": size,
                        "local_work_seconds": local,
                        "iteration_seconds": perf_counter() - start,
                        "gradient_sync_seconds": sync,
                        "repetition": i - warmups,
                    }
                    if cuda:
                        observation.update(
                            cuda_peak_allocated_bytes=torch.cuda.max_memory_allocated(
                                device
                            ),
                            cuda_peak_reserved_bytes=torch.cuda.max_memory_reserved(
                                device
                            ),
                            cuda_total_memory_bytes=cuda_total_memory,
                        )
                    observations.append(observation)
    except torch.cuda.OutOfMemoryError:
        if not cuda or mode != "local" or plan.get("stop_on_cuda_oom") is not True:
            raise
        observations = [row for row in observations if row["batch_size"] != size]
        batch = loss = None
    finally:
        optimizer.zero_grad(set_to_none=True)
        network.load_state_dict(state)
        optimizer.load_state_dict(opt)
        torch.set_rng_state(rng)
        if cuda:
            torch.cuda.set_rng_state(cuda_rng, device)
        random.setstate(py_rng)
    return observations
