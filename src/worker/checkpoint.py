"""Persist the training state at a completed allocation boundary."""

import os
import json
from pathlib import Path
import torch


def save_checkpoint(directory, state, method_state=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (
        "initial.pt"
        if state["next_step"] == 0
        else f"step-{state['next_step'] - 1:012d}.pt"
    )
    pending = target.with_suffix(".pt.tmp")
    with pending.open("wb") as stream:
        torch.save(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    if method_state is not None:
        sidecar = target.with_suffix(".json")
        staged = sidecar.with_suffix(".json.tmp")
        with staged.open("w") as stream:
            json.dump(method_state, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        staged.replace(sidecar)
    pending.replace(target)
