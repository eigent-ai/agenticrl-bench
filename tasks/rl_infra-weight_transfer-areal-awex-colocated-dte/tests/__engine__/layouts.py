"""Trusted, fixed two-GPU topology matrix. Never infer CP or PP from TP alone."""

from dataclasses import dataclass
from itertools import product
from math import prod


@dataclass(frozen=True)
class Mesh:
    dp: int = 1
    tp: int = 1
    pp: int = 1
    cp: int = 1

    def __post_init__(self):
        if prod(self.sizes) != 2 or any(
            type(x) is not int or x < 1 for x in self.sizes
        ):
            raise ValueError("expected two GPUs per colocated role")

    @property
    def sizes(self):
        return self.dp, self.tp, self.pp, self.cp

    def coords(self):
        return tuple(product(*(range(n) for n in self.sizes)))

    def megatron(self):
        suffix = f"c{self.cp}" if self.cp > 1 else ""
        return f"megatron:d{self.dp}p{self.pp}t{self.tp}{suffix}"

    def sglang(self):
        if self.cp != 1:
            raise ValueError("reader CP is not part of this matrix")
        return f"sglang:d{self.dp}t{self.tp}p{self.pp}"


DP, TP, PP, CP = Mesh(dp=2), Mesh(tp=2), Mesh(pp=2), Mesh(cp=2)
TOPO = {
    "A": (DP, TP),
    "B": (TP, DP),
    "C": (TP, TP),
    "D": (DP, DP),
    "E": (PP, TP),
    "F": (CP, DP),
    "G": (TP, PP),
    "H": (CP, TP),
}
LAYOUTS = tuple(TOPO)
