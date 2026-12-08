"""Choose a VM size for a task, and share the account's limits between tasks."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Any

GB, GIB = 1000**3, 1024**3
MAX_CPUS, MAX_RAM_GIB, MAX_DISK_GIB = 256, 512, 2000


@dataclass(frozen=True)
class Size:
    cpus: int
    ram: int  # GiB
    disk: int  # GiB


def _ceil(x: float) -> int:
    # 3 GiB arrives as 3.221225472 GB; don't let float error push it up to 4
    return math.ceil(round(x, 6))


def vm_size(resources: dict[str, Any], input_bytes: int) -> Size:
    cpus = max(1, _ceil(resources.get("cpu_cores") or 1))
    ram_gb = resources.get("ram_gb")
    ram = _ceil(ram_gb * GB / GIB) if ram_gb else 2
    # Funnel copies the outputs before it uploads them, so requested disk counts twice
    requested = 2 * (resources.get("disk_gb") or 0) * GB / GIB
    disk = _ceil(max(requested, 2 * input_bytes / GIB + 20))
    size = Size(cpus, max(1, ram) + 1, disk + 20)
    if size.cpus > MAX_CPUS or size.ram > MAX_RAM_GIB or size.disk > MAX_DISK_GIB:
        raise ValueError(
            f"task needs {size.cpus} vCPU, {size.ram} GiB RAM and {size.disk} GiB disk; the largest"
            f" VM has {MAX_CPUS} vCPU, {MAX_RAM_GIB} GiB RAM and {MAX_DISK_GIB} GiB disk"
        )
    return size


class Budget:
    """The account's CPU, RAM and disk limits. None means unlimited."""

    def __init__(self, cpus: float | None, ram: float | None, disk: float | None):
        self.limits = (cpus, ram, disk)
        self._held: dict[str, Size] = {}
        self._line: list[str] = []
        self._cond = threading.Condition()

    def _fits(self, size: Size, held: list[Size]) -> bool:
        need = (size.cpus, size.ram, size.disk)
        used = (sum(h.cpus for h in held), sum(h.ram for h in held), sum(h.disk for h in held))
        return all(limit is None or n + u <= limit for n, u, limit in zip(need, used, self.limits))

    def check(self, size: Size) -> None:
        if not self._fits(size, []):
            cpus, ram, disk = self.limits
            raise ValueError(
                f"task needs {size.cpus} vCPU, {size.ram} GiB RAM and {size.disk} GiB disk, more"
                f" than the account limit of {cpus} vCPU, {ram} GiB RAM and {disk} GiB disk"
            )

    def acquire(self, owner: str, size: Size, stop: threading.Event) -> bool:
        """Wait in line for room, first come first served. Returns False if stopped first."""
        with self._cond:
            self._line.append(owner)
            try:
                while not stop.is_set():
                    if self._line[0] == owner and self._fits(size, list(self._held.values())):
                        self._held[owner] = size
                        return True
                    self._cond.wait()
                return False
            finally:
                self._line.remove(owner)
                self._cond.notify_all()

    def hold(self, owner: str, size: Size) -> None:
        """Count a VM that already exists, even if that exceeds the limit."""
        with self._cond:
            self._held[owner] = size

    def release(self, owner: str) -> None:
        with self._cond:
            self._held.pop(owner, None)
            self._cond.notify_all()

    def wake(self) -> None:
        """Make waiting tasks check whether they were stopped."""
        with self._cond:
            self._cond.notify_all()
