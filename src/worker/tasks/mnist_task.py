"""MNIST classification task for the adaptive training runner."""

import torch
from torch import nn
from torch.utils.data import DataLoader
from torchvision import datasets, transforms
from worker.tasks.training_task import TrainingTask


class MNISTTask(TrainingTask):

    def __init__(self):
        self.transform = transforms.Compose(
            [transforms.ToTensor(), transforms.Normalize((0.1307,), (0.3081,))]
        )

    def prepare_data(self, data_dir):
        datasets.MNIST(data_dir, download=True)

    def training_dataset(self, data_dir):
        return datasets.MNIST(data_dir, train=True, transform=self.transform)

    def build_model(self):
        return nn.Sequential(
            nn.Conv2d(1, 16, kernel_size=3, padding=1),
            nn.ReLU(),
            nn.MaxPool2d(2),
            nn.Conv2d(16, 32, kernel_size=3, padding=1),
            nn.ReLU(),
            nn.MaxPool2d(2),
            nn.Flatten(),
            nn.Linear(32 * 7 * 7, 10),
        )

    def build_optimizer(self, model):
        return torch.optim.Adam(model.parameters(), lr=0.001)

    def compute_loss(self, model, batch):
        images, labels = batch
        return (nn.functional.cross_entropy(model(images), labels), labels.size(0))

    def evaluate(self, model, data_dir, batch_size, device):
        test_set = datasets.MNIST(data_dir, train=False, transform=self.transform)
        correct = 0
        for images, labels in DataLoader(test_set, batch_size=batch_size):
            predictions = model(images.to(device)).argmax(dim=1)
            correct += (predictions.cpu() == labels).sum().item()
        print(f"Test accuracy: {correct / len(test_set):.2%}", flush=True)
        return {"accuracy": correct / len(test_set)}
