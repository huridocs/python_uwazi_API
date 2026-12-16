"""Sandbox namespace module split out of ``script_exec_namespace`` (behavior preserved)."""

from __future__ import annotations

import builtins as _builtins
import collections
import datetime as _datetime
import difflib
import itertools
import json
import math
import random
import re
import time as _time
from types import SimpleNamespace
from typing import Any

from uwazi_admin_agent.domain.date_parse import find as date_find
from uwazi_admin_agent.domain.date_parse import is_date as date_is_date
from uwazi_admin_agent.domain.date_parse import parse as date_parse
from uwazi_admin_agent.domain.html_extract import html_meta, html_tables, html_text, html_title, is_html_ref
from uwazi_admin_agent.domain.text_match import Scorer as TextMatchScorer
from uwazi_admin_agent.domain.text_match import best as text_match_best
from uwazi_admin_agent.domain.text_match import partial_ratio as text_match_partial_ratio
from uwazi_admin_agent.domain.text_match import rank as text_match_rank
from uwazi_admin_agent.domain.text_match import ratio as text_match_ratio
from uwazi_admin_agent.domain.text_match import token_set_ratio as text_match_token_set_ratio
from uwazi_admin_agent.domain.text_match import token_sort_ratio as text_match_token_sort_ratio
from uwazi_admin_agent.domain.text_match import wratio as text_match_wratio


class NamedNamespace(SimpleNamespace):
    """A facade SimpleNamespace whose missing-attribute error self-diagnoses.

    Generated scripts are model-written, and a typo like ``res.S`` (meant
    ``res.summary``) used to surface as a bare ``'types.SimpleNamespace' object
    has no attribute 'S'`` — a dead end for both the operator and the prompt-fix
    pass. The facades the script touches are the ONE place the failure can name
    the real surface, so a missing attribute lists what exists and suggests the
    closest name. Normal success-path lookups never reach ``__getattr__``.
    """

    def __getattr__(self, name: str) -> Any:
        known = sorted(key for key in self.__dict__ if not key.startswith("_"))
        lowered = name.lower()
        suggestions: list[str] = [key for key in known if lowered and key.lower().startswith(lowered)]
        if not suggestions:
            suggestions = difflib.get_close_matches(name, known, n=3)
        hint = ""
        if suggestions:
            quoted = ", ".join(f"'{key}'" for key in suggestions[:3])
            hint = f" Did you mean {quoted}?"
        available = f" Available: {', '.join(known)}." if known else ""
        raise AttributeError(f"'{name}' does not exist on this result.{hint}{available}")


_HTMLEXTRACT: Any = NamedNamespace(
    text=html_text,
    title=html_title,
    tables=html_tables,
    meta=html_meta,
    is_html=is_html_ref,
)


_TEXTMATCH: Any = NamedNamespace(
    ratio=text_match_ratio,
    partial_ratio=text_match_partial_ratio,
    token_sort_ratio=text_match_token_sort_ratio,
    token_set_ratio=text_match_token_set_ratio,
    wratio=text_match_wratio,
    rank=text_match_rank,
    best=text_match_best,
    Scorer=TextMatchScorer,
)


_DATEPARSE: Any = NamedNamespace(
    parse=date_parse,
    find=date_find,
    is_date=date_is_date,
)


def _build_internal_import_facades() -> dict[str, Any]:
    """Curated modules CPython's C helpers lazily import when called from a script.

    ``datetime.date``/``datetime.datetime`` ``.strftime()`` and f-string date
    formatting call C ``time.strftime``; ``datetime.datetime.strptime()`` calls
    ``_strptime._strptime_datetime``. Both imports resolve ``__import__`` from
    the calling script frame's ``__builtins__``, so without a controlled
    ``__import__`` they raise ``KeyError: '__import__'``.
    """
    facades: dict[str, Any] = {
        "time": NamedNamespace(strftime=_time.strftime),
    }
    try:
        import _strptime
    except ImportError:  # pragma: no cover - CPython always ships it
        pass
    else:
        # CPython 3.12 exposes `_strptime_datetime`; 3.14 split it per result
        # type (`_strptime_datetime_date`, `_strptime_datetime_datetime`, ...).
        strptime_attrs: dict[str, Any] = {}
        for attr_name in (
            "_strptime_datetime",
            "_strptime_datetime_date",
            "_strptime_datetime_datetime",
            "_strptime_datetime_time",
        ):
            attr = getattr(_strptime, attr_name, None)
            if callable(attr):
                strptime_attrs[attr_name] = attr
        if strptime_attrs:
            facades["_strptime"] = NamedNamespace(**strptime_attrs)
    return facades


_INTERNAL_IMPORT_FACADES: dict[str, Any] = _build_internal_import_facades()


def _sandbox_import(
    name: str,
    globals: dict[str, Any] | None = None,
    locals: dict[str, Any] | None = None,
    fromlist: tuple[str, ...] | None = (),
    level: int = 0,
) -> Any:
    """Guarded ``__import__`` for CPython-internal lazy imports.

    The C helpers above look up ``__import__`` in the current frame's builtins
    and inspect the returned object's attributes. Returning a facade keeps that
    working without exposing real modules; anything outside the explicit
    allowlist fails with a clear ``ModuleNotFoundError``. Script source still
    cannot reach this path: ``validate_script_source`` rejects every ``import``
    statement, call to ``__import__`` and dunder name before ``exec``.
    """
    del globals, locals, fromlist
    if level:
        raise ModuleNotFoundError(
            f"relative import {name!r} is not available in the script sandbox",
            name=name,
        )
    facade = _INTERNAL_IMPORT_FACADES.get(name)
    if facade is None:
        raise ModuleNotFoundError(
            f"module {name!r} is not available in the script sandbox",
            name=name,
        )
    return facade


_STDLIB: dict[str, Any] = {
    # Curated facades, not raw module objects. A module object exposes
    # ``__dict__``/``__builtins__`` and its functions expose ``__globals__``;
    # binding specific members (and the AST gate in ``script_safety``) keeps the
    # documented surface while shrinking the introspection handles.
    "json": NamedNamespace(dumps=json.dumps, loads=json.loads),
    "re": NamedNamespace(
        sub=re.sub,
        findall=re.findall,
        finditer=re.finditer,
        search=re.search,
        match=re.match,
        split=re.split,
        compile=re.compile,
        escape=re.escape,
        IGNORECASE=re.IGNORECASE,
        DOTALL=re.DOTALL,
        MULTILINE=re.MULTILINE,
        VERBOSE=re.VERBOSE,
        # The SHORT spellings ``re`` itself exposes. A script written against
        # the standard module uses ``re.I``; without these the facade raised
        # "'I' does not exist on this result" and the whole entity was recorded
        # as a skip whose detail read like a broken suggestion.
        I=re.I,
        S=re.S,
        M=re.M,
        X=re.X,
    ),
    "collections": NamedNamespace(
        Counter=collections.Counter,
        defaultdict=collections.defaultdict,
        OrderedDict=collections.OrderedDict,
        deque=collections.deque,
    ),
    "itertools": NamedNamespace(
        chain=itertools.chain,
        groupby=itertools.groupby,
        islice=itertools.islice,
        product=itertools.product,
    ),
    "datetime": NamedNamespace(
        datetime=_datetime.datetime,
        date=_datetime.date,
        time=_datetime.time,
        timedelta=_datetime.timedelta,
        timezone=_datetime.timezone,
    ),
    "math": NamedNamespace(
        sqrt=math.sqrt,
        floor=math.floor,
        ceil=math.ceil,
        fabs=math.fabs,
        isnan=math.isnan,
        isinf=math.isinf,
        log=math.log,
        pi=math.pi,
        inf=math.inf,
    ),
    "random": NamedNamespace(
        randint=random.randint,
        choice=random.choice,
        random=random.random,
        shuffle=random.shuffle,
        sample=random.sample,
        seed=random.seed,
    ),
    "htmlextract": _HTMLEXTRACT,
    "textmatch": _TEXTMATCH,
    "dateparse": _DATEPARSE,
}


_SAFE_BUILTIN_NAMES: tuple[str, ...] = (
    "None",
    "True",
    "False",
    "Ellipsis",
    "NotImplemented",
    "bool",
    "bytes",
    "bytearray",
    "complex",
    "dict",
    "float",
    "frozenset",
    "int",
    "list",
    "set",
    "str",
    "tuple",
    "range",
    "enumerate",
    "zip",
    "map",
    "filter",
    "sorted",
    "reversed",
    "iter",
    "next",
    "slice",
    "divmod",
    "pow",
    "abs",
    "round",
    "sum",
    "min",
    "max",
    "any",
    "all",
    "bin",
    "hex",
    "oct",
    "chr",
    "ord",
    "ascii",
    "format",
    "repr",
    "len",
    "hash",
    "isinstance",
    "issubclass",
    "callable",
    "print",
    "Exception",
    "StopIteration",
    "StopAsyncIteration",
    "ArithmeticError",
    "ZeroDivisionError",
    "OverflowError",
    "FloatingPointError",
    "AssertionError",
    "AttributeError",
    "BufferError",
    "EOFError",
    "ImportError",
    "ModuleNotFoundError",
    "IndexError",
    "KeyError",
    "LookupError",
    "MemoryError",
    "NameError",
    "NotImplementedError",
    "OSError",
    "RecursionError",
    "ReferenceError",
    "RuntimeError",
    "SystemError",
    "TypeError",
    "UnboundLocalError",
    "UnicodeError",
    "UnicodeDecodeError",
    "UnicodeEncodeError",
    "ValueError",
    "Warning",
    "DeprecationWarning",
    "UserWarning",
)


SAFE_BUILTINS: dict[str, Any] = {name: getattr(_builtins, name) for name in _SAFE_BUILTIN_NAMES}

#: Builtins used by every script sandbox: the curated allowlist plus the
#: guarded ``__import__`` CPython C helpers look up for internal lazy imports.
#: It is not an escape hatch — scripts cannot reference dunder names and the
#: static gate rejects every import before ``exec``.
SANDBOX_BUILTINS: dict[str, Any] = {
    **SAFE_BUILTINS,
    "__import__": _sandbox_import,
}


_SEARCH_MODES: tuple[str, ...] = ("by_text", "by_filter", "by_template")


_BY_IDS_CHUNK: int = 50
