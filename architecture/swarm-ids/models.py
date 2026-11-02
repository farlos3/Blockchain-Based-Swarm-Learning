"""The four IDS backbones of the comparison, all taking a tabular row of F z-scored features.

mlp          F -> 128 -> 64 -> classes. The plain baseline.
cnn          BFLIDS's CNN (Sensors 2024, Fig. 3): two Conv1D layers, adaptive max pooling to a
             fixed length, one dropout layer, three fully connected layers. A row is a
             one-channel signal of F positions.
bilstm       BFLIDS's BiLSTM with attention and a residual connection (Eq. 9 to 14): the row is a
             sequence of F one-feature steps, a bidirectional LSTM reads it, additive attention
             pools the steps into a context vector c, the last hidden state h gets a residual
             h + f(h), and one dense layer classifies [c; h + f(h)].
transformer  Bilal et al.'s encoder as in centric/models.py: the row is cut into four equal
             segments that act as pseudo-positions, 2 blocks, 4 heads, hidden size 64.

BFLIDS gives these only as figures, without layer sizes, so the widths below are this project's
choice, kept under ~100k parameters each: a run is 30 rounds of 5 nodes, repeated for every
aggregation and imbalance mode.

Weights are handled as one flat float32 vector so the aggregation code never needs to know which
model it holds, and so a model's identity can be pinned on the ledger by hashing those bytes.
Everything here is deterministic on a GPU (no op that torch.use_deterministic_algorithms
rejects): adaptive max pooling is written out as per-bin amax because torch's own
adaptive_max_pool backward is non-deterministic on CUDA.
"""

from __future__ import annotations

import os

# cuBLAS reads this when it starts, so before torch is imported anywhere
os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")

import hashlib
import math

import numpy as np
import torch
from torch import nn

MLP_WIDTHS = (128, 64)

CNN_CHANNELS = (32, 64)
CNN_BINS = 8              # fixed length the adaptive max pooling reduces every row to
CNN_HIDDEN = (128, 64)
CNN_DROPOUT = 0.3

LSTM_HIDDEN = 64          # per direction
ATTENTION = 64

SEGMENTS = 4              # pseudo-positions for the Transformer
D_MODEL = 64
HEADS = 4
BLOCKS = 2
FFN = 128                 # as in centric: 2 x d_model


class MLPNet(nn.Module):
    def __init__(self, n_features: int, n_classes: int) -> None:
        super().__init__()
        a, b = MLP_WIDTHS
        self.net = nn.Sequential(nn.Linear(n_features, a), nn.ReLU(), nn.Linear(a, b), nn.ReLU(),
                                 nn.Linear(b, n_classes))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


def _bin_edges(length: int, bins: int) -> list[tuple[int, int]]:
    """The windows adaptive max pooling uses: bin i covers [floor(i*L/bins), ceil((i+1)*L/bins))."""
    return [((i * length) // bins, -((-(i + 1) * length) // bins)) for i in range(bins)]


class CNN1D(nn.Module):
    def __init__(self, n_features: int, n_classes: int) -> None:
        super().__init__()
        c1, c2 = CNN_CHANNELS
        h1, h2 = CNN_HIDDEN
        self.conv1 = nn.Conv1d(1, c1, kernel_size=3, padding=1)
        self.conv2 = nn.Conv1d(c1, c2, kernel_size=3, padding=1)
        self.edges = _bin_edges(n_features, CNN_BINS)
        self.drop = nn.Dropout(CNN_DROPOUT)
        self.fc1 = nn.Linear(c2 * CNN_BINS, h1)
        self.fc2 = nn.Linear(h1, h2)
        self.out = nn.Linear(h2, n_classes)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = torch.relu(self.conv2(torch.relu(self.conv1(x.unsqueeze(1)))))     # (B, C, F)
        h = torch.stack([h[:, :, a:b].amax(dim=2) for a, b in self.edges], dim=2).flatten(1)
        h = self.drop(torch.relu(self.fc1(h)))
        return self.out(torch.relu(self.fc2(h)))


class BiLSTMNet(nn.Module):
    def __init__(self, n_features: int, n_classes: int) -> None:
        super().__init__()
        d = 2 * LSTM_HIDDEN
        self.lstm = nn.LSTM(1, LSTM_HIDDEN, batch_first=True, bidirectional=True)
        self.attend = nn.Linear(d, ATTENTION)           # e_t = v^T tanh(W h_t + b)        (Eq. 10)
        self.score = nn.Linear(ATTENTION, 1, bias=False)
        self.residual = nn.Linear(d, d)                 # f(h) in h + f(h)                 (Eq. 13)
        self.out = nn.Linear(2 * d, n_classes)          # W_y [c; h_res] + b_y             (Eq. 14)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        steps, _ = self.lstm(x.unsqueeze(2))                                    # (B, F, 2H)
        a = torch.softmax(self.score(torch.tanh(self.attend(steps))), dim=1)    # (B, F, 1)
        context = (a * steps).sum(dim=1)                                        # Eq. 11
        # the final state of both directions: forward at the last step, backward at the first
        last = torch.cat([steps[:, -1, :LSTM_HIDDEN], steps[:, 0, LSTM_HIDDEN:]], dim=1)
        return self.out(torch.cat([context, last + self.residual(last)], dim=1))


class TransformerNet(nn.Module):
    def __init__(self, n_features: int, n_classes: int) -> None:
        super().__init__()
        # four equal segments need a width divisible by four: pad with zero features
        self.padded = math.ceil(n_features / SEGMENTS) * SEGMENTS
        self.pad = self.padded - n_features
        self.embed = nn.Linear(self.padded // SEGMENTS, D_MODEL)
        self.register_buffer("positions", _sinusoidal(SEGMENTS, D_MODEL), persistent=False)
        layer = nn.TransformerEncoderLayer(D_MODEL, HEADS, FFN, batch_first=True)
        self.encoder = nn.TransformerEncoder(layer, BLOCKS, enable_nested_tensor=False)
        self.out = nn.Linear(D_MODEL, n_classes)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if self.pad:
            x = nn.functional.pad(x, (0, self.pad))
        tokens = self.embed(x.view(len(x), SEGMENTS, -1)) + self.positions
        return self.out(self.encoder(tokens).mean(dim=1))


def _sinusoidal(length: int, dim: int) -> torch.Tensor:
    position = torch.arange(length).unsqueeze(1)
    freq = torch.exp(torch.arange(0, dim, 2) * (-math.log(10000.0) / dim))
    table = torch.zeros(length, dim)
    table[:, 0::2] = torch.sin(position * freq)
    table[:, 1::2] = torch.cos(position * freq)
    return table


ARCHITECTURES = {"mlp": MLPNet, "cnn": CNN1D, "bilstm": BiLSTMNet, "transformer": TransformerNet}

# Adam learning rates: 1e-3 as in the papers' tables for the dense/conv/recurrent nets, 5e-4 for
# the Transformer (Bilal et al., Table 4)
LEARNING_RATES = {"mlp": 1e-3, "cnn": 1e-3, "bilstm": 1e-3, "transformer": 5e-4}


def build(name: str, n_features: int, n_classes: int, seed: int) -> nn.Module:
    """Random initialisation at round 0, identical for every node given the seed."""
    torch.manual_seed(seed)
    return ARCHITECTURES[name](n_features, n_classes)


def get_params(model: nn.Module) -> np.ndarray:
    return torch.cat([p.detach().reshape(-1) for p in model.parameters()]).cpu().numpy().copy()


def set_params(model: nn.Module, flat: np.ndarray) -> None:
    """copy_ moves the values to whichever device the model lives on."""
    offset = 0
    with torch.no_grad():
        for p in model.parameters():
            n = p.numel()
            p.copy_(torch.from_numpy(flat[offset:offset + n]).view_as(p))
            offset += n


def hash_params(flat: np.ndarray) -> str:
    """sha256 of the float32 bytes: what a node commits to on the ledger."""
    return hashlib.sha256(np.ascontiguousarray(flat, dtype=np.float32).tobytes()).hexdigest()


def size_bytes(flat: np.ndarray) -> int:
    return flat.size * 4
