import torch
from torch import nn
from torch.utils.data import TensorDataset

from worker.tasks.training_task import TrainingTask


class SyntheticTask(TrainingTask):
    def training_dataset(self, data_dir):
        generator = torch.Generator().manual_seed(self.seed)
        features = torch.randn(257, 4, generator=generator)
        labels = (features[:, 0] + features[:, 1] > 0).long()
        return TensorDataset(features, labels)

    def build_model(self):
        return nn.Linear(4, 2)

    def build_optimizer(self, model):
        return torch.optim.SGD(model.parameters(), lr=0.05)

    def compute_loss(self, model, batch):
        features, labels = batch
        return nn.functional.cross_entropy(model(features), labels), len(labels)
