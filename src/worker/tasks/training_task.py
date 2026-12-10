"""Interface for sample-based tasks run by the adaptive DDP training loop."""

from abc import ABC, abstractmethod
from collections.abc import Callable
import torch
from torch import nn
from torch.utils.data import Dataset


class TrainingTask(ABC):
    """One dataset index is one sample; collate_fn must preserve all samples.

    Batches may contain tensors in dictionaries, lists or tuples. The runner
    moves them to the training device before calling compute_loss. Every
    trainable parameter must receive a dense gradient on every nonempty local
    batch. Model computation must avoid cross-rank collectives: a rank with no
    samples in a partial batch skips compute_loss and contributes zero gradients.
    """

    seed: int = 0
    collate_fn: Callable | None = None

    def prepare_data(self, data_dir: str) -> None:
        """Optional download or setup, called once per node."""

    @abstractmethod
    def training_dataset(self, data_dir: str) -> Dataset: ...

    @abstractmethod
    def build_model(self) -> nn.Module: ...

    @abstractmethod
    def build_optimizer(self, model: nn.Module) -> torch.optim.Optimizer: ...

    @abstractmethod
    def compute_loss(self, model: nn.Module, batch) -> tuple[torch.Tensor, int]:
        """Return the differentiable sample-mean loss and the actual local sample count."""

    def evaluate(
        self, model: nn.Module, data_dir: str, batch_size: int, device: torch.device
    ) -> dict[str, float] | None:
        """Optional rank-zero evaluation, with inference mode enabled."""
