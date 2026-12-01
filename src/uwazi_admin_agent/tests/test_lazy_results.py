"""Pure tests for the lazy bulk-result view (no I/O, no mocks: a real callable)."""

from __future__ import annotations

from uwazi_admin_agent.use_cases.lazy_results import LazyResults, maybe_lazy


class _Fetcher:
    """A real, in-memory fetcher that records which keys it was asked for."""

    def __init__(self, values: dict[str, str | None]) -> None:
        self.values = values
        self.calls: list[list[str]] = []

    def __call__(self, keys: list[str]) -> dict[str, str | None]:
        self.calls.append(list(keys))
        return {key: self.values[key] for key in keys}


def _keys(count: int) -> list[str]:
    return [f"id{index}" for index in range(count)]


def test_small_result_is_a_plain_dict() -> None:
    fetcher = _Fetcher({key: key for key in _keys(3)})
    result = maybe_lazy(_keys(3), fetcher, name="test", threshold=10)
    assert isinstance(result, dict)
    assert result == {"id0": "id0", "id1": "id1", "id2": "id2"}
    assert fetcher.calls == [_keys(3)]


def test_large_result_is_lazy_and_fetches_only_the_accessed_chunk() -> None:
    fetcher = _Fetcher({key: key for key in _keys(10)})
    result = maybe_lazy(_keys(10), fetcher, name="test", chunk_size=2, threshold=5, cache_size=4)

    assert isinstance(result, LazyResults)
    assert len(result) == 10
    assert "id9" in result
    assert "nope" not in result
    assert fetcher.calls == []  # constructing the view fetches nothing

    assert result["id0"] == "id0"
    assert fetcher.calls == [["id0", "id1"]]  # exactly one chunk

    assert result["id9"] == "id9"
    assert fetcher.calls[-1] == ["id8", "id9"]


def test_iteration_is_lazy_in_key_order() -> None:
    fetcher = _Fetcher({key: key for key in _keys(6)})
    result = maybe_lazy(_keys(6), fetcher, name="test", chunk_size=2, threshold=5, cache_size=2)

    seen = [(key, result[key]) for key in result]
    assert seen == [(key, key) for key in _keys(6)]
    assert [len(call) for call in fetcher.calls] == [2, 2, 2]


def test_items_and_values_follow_the_mapping_protocol() -> None:
    fetcher = _Fetcher({key: key.upper() for key in _keys(6)})
    result = maybe_lazy(_keys(6), fetcher, name="test", chunk_size=3, threshold=5, cache_size=3)

    assert list(result.items()) == [(key, key.upper()) for key in _keys(6)]
    assert list(result.values()) == [key.upper() for key in _keys(6)]
    assert result.get("id0") == "ID0"
    assert result.get("missing", "fallback") == "fallback"


def test_none_values_are_cached_not_refetched() -> None:
    """A missing segmentation/file is a legitimate None, not a cache miss."""
    fetcher = _Fetcher({key: None for key in _keys(6)})
    result = maybe_lazy(_keys(6), fetcher, name="test", chunk_size=3, threshold=5, cache_size=3)

    assert result["id0"] is None
    assert result["id0"] is None
    assert fetcher.calls == [_keys(6)[:3]]


def test_evicted_value_is_refetched_alone() -> None:
    fetcher = _Fetcher({key: key for key in _keys(6)})
    result = maybe_lazy(_keys(6), fetcher, name="test", chunk_size=2, threshold=5, cache_size=2)

    for key in _keys(6):  # walk the whole set; the LRU drops the early chunks
        assert result[key] == key
    fetcher.calls.clear()

    assert result["id0"] == "id0"  # evicted: re-fetch only this key
    assert fetcher.calls == [["id0"]]


def test_to_dict_materialises_everything() -> None:
    fetcher = _Fetcher({key: key for key in _keys(6)})
    result = maybe_lazy(_keys(6), fetcher, name="test", chunk_size=2, threshold=5, cache_size=2)
    assert result.to_dict() == {key: key for key in _keys(6)}  # type: ignore[attr-defined]


def test_unknown_key_raises_key_error() -> None:
    fetcher = _Fetcher({key: key for key in _keys(6)})
    result = maybe_lazy(_keys(6), fetcher, name="test", chunk_size=2, threshold=5, cache_size=2)
    try:
        result["missing"]
    except KeyError as exc:
        assert exc.args == ("missing",)
    else:  # pragma: no cover - the assertion below is the real check
        raise AssertionError("expected KeyError")


def test_repr_names_the_helper_and_the_window() -> None:
    fetcher = _Fetcher({key: key for key in _keys(6)})
    result = maybe_lazy(_keys(6), fetcher, name="get_segmentation_parallel", chunk_size=2, threshold=5, cache_size=2)
    assert "get_segmentation_parallel" in repr(result)
    assert "6 ids" in repr(result)
