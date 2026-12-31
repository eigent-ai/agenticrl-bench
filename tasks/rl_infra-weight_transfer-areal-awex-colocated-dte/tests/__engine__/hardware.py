"""Only the verifier supervisor takes the device inventory."""

from dataclasses import dataclass
import re
import socket
import subprocess
from uuid import UUID


@dataclass(frozen=True)
class Allocation:
    host: str
    device: str
    uuids: frozenset[str]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def valid_uuid(value):
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return str(parsed) == value and parsed.int != 0


def inventory():
    text = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,uuid", "--format=csv,noheader"],
        text=True,
        timeout=15,
    )
    rows = [line.rsplit(",", 1) for line in text.splitlines() if line.strip()]
    (device,) = set(name.strip() for name, _ in rows)
    ids = frozenset(uid.strip().lower().removeprefix("gpu-") for _, uid in rows)
    require(
        len(rows) == len(ids) == 2 and all(valid_uuid(x) for x in ids),
        "two distinct GPUs required",
    )
    require(re.search(r"\b(?:H100|B300)\b", device), "uncalibrated accelerator")
    return Allocation(socket.gethostname(), device, ids)
