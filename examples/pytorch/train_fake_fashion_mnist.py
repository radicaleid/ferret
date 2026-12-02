#!/usr/bin/env python3
"""Train a small image classifier on fake FashionMNIST-like data, on CPUs.

An example payload for Ferret: no download and no input files, so it runs anywhere PyTorch is
available - the PyTorch of an ATLAS release (asetup Athena,main--dev3LCG,latest), or a site's own
(Perlmutter: module load pytorch). It is shaped like the FashionMNIST training it stands in for:
28x28 grey images in 10 classes, 60000 for training and 10000 for testing, batches of 64, so one
epoch is 938 steps.

The fake images are not noise: each class has its own pattern plus noise, so the loss falls and the
accuracy rises as on real data, and the closing check means something.

Several copies (Ferret's n_task_per_node / n_node): each finds its number in $FERRET_TASK, takes its
own random seed from it, and writes into its working directory (task_<N>/work/ with Ferret), so the
copies never overwrite each other's files.

Inputs: by default each copy makes its data in memory. To give each copy an input of its own, write
the inputs first and name them with {task}, which each copy replaces with its $FERRET_TASK:

    for t in 0 1 2 3; do FERRET_TASK=$t ./train_fake_fashion_mnist.py --write-data data_{task}.pt; done
    ./train_fake_fashion_mnist.py --data 'data_{task}.pt'        # task 2 reads data_2.pt

Writes:  model.pt      the trained weights
         metrics.json  what it ran with (task, node, input), the loss and accuracy per epoch, the time taken
"""
import argparse
import json
import os
import platform
import time

import torch
from torch import nn
from torch.utils.data import DataLoader, TensorDataset

try:                                         # progress bars when tqdm is there (it is in LCG releases)
    from tqdm import tqdm
except ImportError:
    tqdm = None

CLASSES = ("T-shirt/top", "Trouser", "Pullover", "Dress", "Coat",
           "Sandal", "Shirt", "Sneaker", "Bag", "Ankle boot")
IMAGE = (1, 28, 28)                          # channels, height, width


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--threads", type=int, default=os.cpu_count(), help="CPU threads for PyTorch")
    p.add_argument("--batch-size", type=int, default=64)
    p.add_argument("--epochs", type=int, default=1)
    p.add_argument("--train-samples", type=int, default=60000)
    p.add_argument("--test-samples", type=int, default=10000)
    p.add_argument("--lr", type=float, default=1e-3, help="learning rate (Adam)")
    p.add_argument("--noise", type=float, default=1.0, help="noise on top of each class's pattern")
    p.add_argument("--seed", type=int, default=None, help="default: 1234 + $FERRET_TASK")
    p.add_argument("--out", default=".", help="where model.pt and metrics.json go")
    p.add_argument("--data", default=None, help="train on this file written by --write-data; {task} is $FERRET_TASK")
    p.add_argument("--write-data", default=None, metavar="FILE",
                   help="only write fake data (--train-samples, --test-samples, --noise, --seed) to FILE; {task} is $FERRET_TASK")
    return p.parse_args()


def fake_fashion_mnist(n: int, patterns: torch.Tensor, noise: float, gen: torch.Generator) -> TensorDataset:
    """n images: a random class each, its pattern plus Gaussian noise; labels 0..9."""
    labels = torch.randint(len(CLASSES), (n,), generator=gen)
    images = patterns[labels] + noise * torch.randn((n, *IMAGE), generator=gen)
    return TensorDataset(images, labels)


def make_data(args, seed: int, gen: torch.Generator) -> dict:
    """The fake training and test sets, as tensors, with what they were made from."""
    # one pattern per class, the same everywhere (seed 0), so every copy learns the same problem
    patterns = torch.randn((len(CLASSES), *IMAGE), generator=torch.Generator().manual_seed(0))
    train = fake_fashion_mnist(args.train_samples, patterns, args.noise, gen)
    test = fake_fashion_mnist(args.test_samples, patterns, args.noise, gen)
    return {"train": train.tensors, "test": test.tensors, "made_with": {"seed": seed, "noise": args.noise}}


def read_data(path: str) -> dict:
    """A file written by --write-data (tensors and plain values only, so weights_only loading works)."""
    data = torch.load(path, weights_only=True)
    missing = {"train", "test", "made_with"} - set(data)
    if missing:
        raise SystemExit(f"{path}: not written by --write-data (no {', '.join(sorted(missing))})")
    return data


class SmallCNN(nn.Module):
    """Two convolutions and two dense layers: a few seconds per thousand steps on a CPU node."""

    def __init__(self):
        super().__init__()
        self.features = nn.Sequential(
            nn.Conv2d(1, 16, 3, padding=1), nn.ReLU(), nn.MaxPool2d(2),     # 16 x 14 x 14
            nn.Conv2d(16, 32, 3, padding=1), nn.ReLU(), nn.MaxPool2d(2))    # 32 x 7 x 7
        self.classify = nn.Sequential(nn.Flatten(), nn.Linear(32 * 7 * 7, 128), nn.ReLU(),
                                      nn.Linear(128, len(CLASSES)))

    def forward(self, x):
        return self.classify(self.features(x))


def train_one_epoch(model, loader, loss_fn, optimizer, epoch: int) -> float:
    model.train()
    steps = tqdm(loader, desc=f"Epoch {epoch}") if tqdm else loader
    total, count = 0.0, 0
    for step, (x, y) in enumerate(steps, 1):
        loss = loss_fn(model(x), y)
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
        total, count = total + loss.item() * len(y), count + len(y)
        if tqdm:
            steps.set_postfix(loss=f"{loss.item():.6f}")
        elif step % 100 == 0 or step == len(loader):
            print(f"Epoch {epoch}: step {step}/{len(loader)} loss={loss.item():.6f}", flush=True)
    return total / count


@torch.no_grad()
def evaluate(model, loader, loss_fn) -> tuple[float, float]:
    model.eval()
    total, right, count = 0.0, 0, 0
    for x, y in loader:
        out = model(x)
        total += loss_fn(out, y).item() * len(y)
        right += (out.argmax(1) == y).sum().item()
        count += len(y)
    return total / count, right / count


def main():
    args = parse_args()
    task = int(os.environ.get("FERRET_TASK", "0"))
    seed = args.seed if args.seed is not None else 1234 + task
    torch.set_num_threads(max(1, args.threads))
    torch.manual_seed(seed)
    gen = torch.Generator().manual_seed(seed)
    if args.write_data:                      # only make an input file
        path = args.write_data.replace("{task}", str(task))
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        torch.save(make_data(args, seed, gen), path)
        print(f"wrote {path}: {args.train_samples} training and {args.test_samples} test images, seed {seed}")
        return
    data_path = args.data.replace("{task}", str(task)) if args.data else None
    data = read_data(data_path) if data_path else make_data(args, seed, gen)

    print(f"Configuration: Threads={torch.get_num_threads()}, BatchSize={args.batch_size}, Device=cpu, "
          f"Task={task}, Seed={seed}, Host={platform.node()}, PyTorch={torch.__version__}", flush=True)
    print(f"Input: {data_path or 'made in memory'}, {len(data['train'][1])} training and "
          f"{len(data['test'][1])} test images (made with {data['made_with']})", flush=True)
    train = DataLoader(TensorDataset(*data["train"]), batch_size=args.batch_size, shuffle=True, generator=gen)
    test = DataLoader(TensorDataset(*data["test"]), batch_size=args.batch_size)

    model, loss_fn = SmallCNN(), nn.CrossEntropyLoss()
    optimizer = torch.optim.Adam(model.parameters(), lr=args.lr)
    epochs, start = [], time.time()
    for epoch in range(1, args.epochs + 1):
        t0 = time.time()
        train_loss = train_one_epoch(model, train, loss_fn, optimizer, epoch)
        test_loss, accuracy = evaluate(model, test, loss_fn)
        seconds = time.time() - t0
        epochs.append({"epoch": epoch, "train_loss": train_loss, "test_loss": test_loss,
                       "accuracy": accuracy, "seconds": round(seconds, 2)})
        print(f"Summary: Epoch {epoch} completed in {seconds:.2f} seconds: train loss {train_loss:.4f}, "
              f"test loss {test_loss:.4f}, accuracy {100 * accuracy:.1f}%", flush=True)
    print("Done!")

    x, y = test.dataset[0]                   # the closing check, as the original prints it
    with torch.no_grad():
        predicted = model(x.unsqueeze(0)).argmax(1).item()
    print(f'Inference Check -> Predicted: "{CLASSES[predicted]}", Actual: "{CLASSES[int(y)]}"')

    os.makedirs(args.out, exist_ok=True)
    torch.save(model.state_dict(), os.path.join(args.out, "model.pt"))
    with open(os.path.join(args.out, "metrics.json"), "w") as f:
        json.dump({"task": task, "node": os.environ.get("FERRET_NODE"), "local_task": os.environ.get("FERRET_LOCAL_TASK"),
                   "input": {"path": data_path, "train_samples": len(data["train"][1]),
                             "test_samples": len(data["test"][1]), "made_with": data["made_with"]},
                   "seed": seed, "threads": torch.get_num_threads(), "host": platform.node(),
                   "pytorch": torch.__version__, "args": vars(args), "epochs": epochs,
                   "seconds": round(time.time() - start, 2)}, f, indent=2)
    print(f"wrote {os.path.join(args.out, 'model.pt')} and metrics.json")


if __name__ == "__main__":
    main()
