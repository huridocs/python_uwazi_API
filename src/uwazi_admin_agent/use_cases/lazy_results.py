"""Lazy, dict-like results for the bulk read helpers.

The bulk read helpers used to return ``dict(zip(ids, values))`` — the WHOLE
scope in RAM. A script that passed 10 000 ids to ``get_segmentation_parallel``
held ~750 MB of paragraph dicts (and file bytes are ~1 MB per entity), which is
how a production pass reached ~4.9 GiB and the host OOM killer took the server.

:class:`LazyResults` is the fix: above a threshold the helper returns a mapping
that knows the KEYS and a fetcher, not the values. Access fetches one bounded
chunk (through the existing on-disk cache, so a re-access is a disk read), keeps
a small LRU window in RAM, and drops the rest. The script's documented idiom —
``results[sid]`` and ``for sid in results`` / ``results.items()`` — therefore
runs unchanged while peak memory is one chunk, not the scope.

``dict(results)`` / ``results.to_dict()`` still materialise everything (the
escape hatch a script may take); the pass memory ceiling in
:mod:`uwazi_admin_agent.use_cases.pass_memory` is the backstop for that.

Pure Python, stdlib only, no I/O of its own: every fetch goes through the
callable the caller passes.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from typing import Any, TypeVar

from uwazi_admin_agent.configuration import BATCHED_READ_CHUNK_SIZE, LAZY_RESULTS_CACHE_SIZE, LAZY_RESULTS_THRESHOLD

T = TypeVar("T")


class LazyResults(Mapping[str, T]):
    """A dict-like view that fetches its values in chunks on access.

    Keys are known up front (the caller's id list); values are fetched by
    ``fetch_many(keys)``, which must return a dict containing EVERY requested
    key (the helpers already build ``dict(zip(ids, values))``).

    The mapping is read-only and single-threaded in practice; the lock only
    guards the cache against a fetcher that happens to run on a worker thread.
    """

    def __init__(
        self,
        keys: list[str],
        fetch_many: Callable[[list[str]], dict[str, T]],
        *,
        chunk_size: int,
        cache_size: int = LAZY_RESULTS_CACHE_SIZE,
        name: str = "results",
    ) -> None:
        self._keys: list[str] = list(keys)
        self._index: dict[str, int] = {key: position for position, key in enumerate(self._keys)}
        self._fetch_many: Callable[[list[str]], dict[str, T]] = fetch_many
        self._chunk_size: int = max(1, int(chunk_size))
        # A chunk must fit whole, or iterating it would re-fetch every value it
        # evicted on the way in.
        self._cache_size: int = max(self._chunk_size, int(cache_size))
        self._name: str = name
        self._cache: OrderedDict[str, T] = OrderedDict()
        self._loaded: set[int] = set()
        self._lock: threading.Lock = threading.Lock()

    # --- Mapping protocol -----------------------------------------------------

    def __len__(self) -> int:
        return len(self._keys)

    def __iter__(self) -> Iterator[str]:
        return iter(self._keys)

    def __contains__(self, key: object) -> bool:
        return key in self._index

    def __getitem__(self, key: str) -> T:
        try:
            position = self._index[key]
        except KeyError:
            raise KeyError(key) from None
        with self._lock:
            # ``key in`` — NOT ``.get()``: a legitimate value may be None (a
            # missing segmentation/file), and None must not read as a miss.
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            chunk = position // self._chunk_size
            if chunk not in self._loaded:
                self._load_chunk(chunk)
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            # The chunk was loaded before and this value was evicted since:
            # re-fetch just this one instead of the whole chunk.
            self._store({key: self._fetch_many([key])[key]})
            return self._cache[key]

    def __repr__(self) -> str:
        return f"<LazyResults {self._name}: {len(self._keys)} ids, {len(self._cache)} in RAM>"

    # --- explicit materialisation --------------------------------------------

    def to_dict(self) -> dict[str, T]:
        """Materialise every value into a plain dict (defeats the memory bound)."""
        return {key: self[key] for key in self._keys}

    # --- internals ------------------------------------------------------------

    def _load_chunk(self, chunk: int) -> None:
        start = chunk * self._chunk_size
        keys = self._keys[start : start + self._chunk_size]
        self._loaded.add(chunk)
        self._store(self._fetch_many(keys))

    def _store(self, values: dict[str, T]) -> None:
        for key, value in values.items():
            self._cache[key] = value
            self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)


def maybe_lazy(
    keys: list[str],
    fetch_many: Callable[[list[str]], dict[str, Any]],
    *,
    name: str,
    chunk_size: int | None = None,
    threshold: int | None = None,
    cache_size: int = LAZY_RESULTS_CACHE_SIZE,
) -> Mapping[str, Any]:
    """Return a plain dict for a small result, else a :class:`LazyResults`.

    Small runs keep today's exact behaviour (a real ``dict``), so short tasks,
    the e2e drivers and the tests are unaffected; a scope above the threshold
    gets the bounded view. ``chunk_size`` defaults to the configured batched-read
    chunk (100 ids): one access fetches a normal page of work, not the scope, and
    the cache keeps two such pages resident.
    """
    limit = LAZY_RESULTS_THRESHOLD if threshold is None else threshold
    if len(keys) <= limit:
        return fetch_many(list(keys))
    return LazyResults(
        list(keys),
        fetch_many,
        chunk_size=chunk_size or max(1, BATCHED_READ_CHUNK_SIZE),
        cache_size=cache_size,
        name=name,
    )


__all__ = ["LazyResults", "maybe_lazy"]
