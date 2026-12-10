"""Partition each shuffled global batch using the latest shared decision."""

from math import ceil
import torch
from calculator.batch import even_allocation


class AdaptiveBatchSampler:

    def __init__(self, dataset_size, rank, world_size, initial_batch_size):
        self.dataset_size = dataset_size
        self.rank = rank
        self.world_size = world_size
        self.sizes = [initial_batch_size] * world_size
        self.global_batch_size = sum(self.sizes)
        self.epoch = 0
        self.seed = 0
        self.start_offset = 0
        self.current_global_size = 0
        self.current_local_size = 0
        self.allow_empty_tail = False
        self.worker_batch_limits = [self.global_batch_size] * world_size
        self.total_size = ceil(dataset_size / world_size) * world_size

    def __iter__(self):
        generator = torch.Generator().manual_seed(self.seed + self.epoch)
        indices = torch.randperm(self.dataset_size, generator=generator).tolist()
        indices += [
            indices[i % self.dataset_size]
            for i in range(self.total_size - self.dataset_size)
        ]
        for start in range(self.start_offset, self.total_size, self.global_batch_size):
            count = min(self.global_batch_size, self.total_size - start)
            self.current_global_size = count
            sizes = self.sizes
            if count < self.global_batch_size:
                if self.allow_empty_tail and count < self.world_size:
                    sizes = [int(rank < count) for rank in range(self.world_size)]
                else:
                    sizes = even_allocation(count, self.worker_batch_limits)
            self.current_local_size = sizes[self.rank]
            offset = start + sum(sizes[: self.rank])
            yield indices[offset : offset + sizes[self.rank]]

    def __len__(self):
        return ceil((self.total_size - self.start_offset) / self.global_batch_size)
