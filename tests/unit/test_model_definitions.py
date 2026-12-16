"""Every Pydantic model in the package must be fully defined at import time.

This exists because the same bug has now been introduced five times, in
`neighborhoods.py`, `llm/router.py`, `kb/normalize.py`, `kb/extract.py` and
`retrieval/search.py`: a type used in a Pydantic field annotation is imported under
`if TYPE_CHECKING`, so the name does not exist when Pydantic resolves the annotation.

What makes it worth a dedicated test rather than a sixth comment is *when* it fails. Ruff is
happy - the import is used, in annotations. `mypy --strict` is happy - the annotation is
correct. The failure is `PydanticUserError: X is not fully defined` raised at the first
*instantiation*, which in production is the first real request, and in a test suite is
wherever that model happens to be constructed first. A reviewer reading the traceback sees a
schema error and starts looking at the schema.

So: walk every module, find every model, and assert it is complete. One test, every module,
including modules written after this one.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import TYPE_CHECKING

import pytest
from pydantic import BaseModel

import dinewise

if TYPE_CHECKING:
    from types import ModuleType

#: Modules that are deliberately not imported here.
#:
#: `kb.embed` is importable, but anything that *instantiates* its model loads onnxruntime and
#: downloads weights; nothing in it defines a Pydantic model, so there is nothing to check.
SKIP_MODULES: frozenset[str] = frozenset()


def _modules() -> list[ModuleType]:
    found = []
    for info in pkgutil.walk_packages(dinewise.__path__, prefix="dinewise."):
        if info.name in SKIP_MODULES:
            continue
        found.append(importlib.import_module(info.name))
    return found


def _models() -> list[tuple[str, type[BaseModel]]]:
    seen: dict[str, type[BaseModel]] = {}
    for module in _modules():
        for name in dir(module):
            obj = getattr(module, name, None)
            if (
                isinstance(obj, type)
                and issubclass(obj, BaseModel)
                and obj is not BaseModel
                and obj.__module__.startswith("dinewise.")
            ):
                seen[f"{obj.__module__}.{obj.__qualname__}"] = obj
    return sorted(seen.items())


MODELS = _models()


def test_the_walk_actually_found_models() -> None:
    """Guards the guard. A typo in the package walk would make every test below vacuous,
    and a suite of zero passing parametrised cases reports as success."""
    assert len(MODELS) > 30, f"only found {len(MODELS)} models; the package walk is broken"


@pytest.mark.parametrize("path,model", MODELS, ids=[p for p, _ in MODELS])
def test_model_is_fully_defined(path: str, model: type[BaseModel]) -> None:
    assert model.__pydantic_complete__, (
        f"{path} has an unresolved field annotation - most likely a type imported under "
        "`if TYPE_CHECKING` that Pydantic needs at runtime. Move it to a runtime import. "
        "This fails at first instantiation, not at import, so neither ruff nor mypy catches it."
    )
