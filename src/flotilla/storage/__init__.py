"""Storage: where shared volumes live, mounted into instances and reached for file operations (design chapter 4).

A `Storage` is one configured root: the writable work storage (one directory per launch, trial volumes below it)
or a read-only input. Its `files` is a `FileRoot` keyed from the storage root; how a driver carries out a file
operation is its own business, and whether the host can reach the storage is not something a caller sees.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from flotilla.platform.base import SharedVolume
from flotilla.platform.fileroot import FileRoot


@runtime_checkable
class Storage(Protocol):
    #: The root's name in mount descriptions: `"work"`, or the name of a read-only input.
    name: str
    #: Whether instances can mount it.
    mountable: bool

    @property
    def files(self) -> FileRoot:
        """File operations, keyed from the storage root."""
        ...

    def mount(
        self, key: str, target: str, *, read_only: bool, writers: frozenset[tuple[int, int]] = frozenset()
    ) -> SharedVolume:
        """The mount description of directory `key` at `target` that `create` takes."""
        ...
