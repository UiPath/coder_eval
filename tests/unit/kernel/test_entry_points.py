"""`load_group`: the one loop three registries share."""

from __future__ import annotations

import importlib.metadata
import logging
import os
from collections.abc import Iterable

import pytest

from coder_eval.kernel.entry_points import (
    LEGACY_PLUGIN_GROUP,
    EntryPointError,
    check_spi_version,
    load_group,
    package_names,
    warn_legacy_plugin_group,
)


GROUP = "coder_eval.demo"


def entry_point(name: str, value: str) -> importlib.metadata.EntryPoint:
    return importlib.metadata.EntryPoint(name=name, value=value, group=GROUP)


def points(*entries: importlib.metadata.EntryPoint) -> object:
    def discover(*, group: str) -> Iterable[importlib.metadata.EntryPoint]:
        return list(entries) if group == GROUP else []

    return discover


def test_it_returns_the_object_each_entry_point_names() -> None:
    loaded = load_group(GROUP, entry_points=points(entry_point("sep", "os.path:sep")))  # type: ignore[arg-type]
    assert loaded == {"sep": os.sep}


def test_an_empty_group_loads_nothing() -> None:
    assert load_group(GROUP, entry_points=points()) == {}  # type: ignore[arg-type]


def test_a_name_claimed_twice_names_the_group_and_both_values() -> None:
    first, second = entry_point("sep", "os.path:sep"), entry_point("sep", "os.path:altsep")
    with pytest.raises(EntryPointError) as caught:
        load_group(GROUP, entry_points=points(first, second))  # type: ignore[arg-type]
    message = str(caught.value)
    assert "claimed by two entry points" in message
    assert GROUP in message
    assert all(point.value in message for point in (first, second))


def test_an_entry_that_will_not_import_names_it_and_keeps_the_cause() -> None:
    with pytest.raises(EntryPointError) as caught:
        load_group(GROUP, entry_points=points(entry_point("gone", "coder_eval.nonesuch:thing")))  # type: ignore[arg-type]
    assert "could not be loaded" in str(caught.value)
    assert "coder_eval.nonesuch:thing" in str(caught.value)
    assert isinstance(caught.value.__cause__, ModuleNotFoundError)


def test_a_caller_may_name_the_error_class_its_own_refusals_carry() -> None:
    class DemoRegistryError(EntryPointError):
        pass

    with pytest.raises(DemoRegistryError):
        load_group(
            GROUP,
            entry_points=points(entry_point("gone", "coder_eval.nonesuch:thing")),  # type: ignore[arg-type]
            error=DemoRegistryError,
        )


def test_true_is_not_spi_version_one() -> None:
    """``True == 1``, so a ``bool`` would pass an equality check as the SPI it does not name."""
    with pytest.raises(EntryPointError, match="written against coder_eval SPI True"):
        check_spi_version(True, subject="X", package="harness", error=EntryPointError)


def test_package_names_are_the_top_level_modules_of_every_group_and_load_nothing() -> None:
    by_group = {
        "group.one": [importlib.metadata.EntryPoint(name="a", value="pkg_a.sub:Obj", group="group.one")],
        "group.two": [
            importlib.metadata.EntryPoint(name="b", value="pkg_b:Obj", group="group.two"),
            importlib.metadata.EntryPoint(name="c", value="pkg_a.other:Obj", group="group.two"),
        ],
    }

    def discover(*, group: str) -> Iterable[importlib.metadata.EntryPoint]:
        return by_group.get(group, [])

    assert package_names(("group.one", "group.two", "group.none"), entry_points=discover) == {"pkg_a", "pkg_b"}


class _Unloadable(importlib.metadata.EntryPoint):
    def load(self) -> object:
        raise AssertionError("the legacy warning must not import a 0.12 plugin")


def _legacy(*entries: importlib.metadata.EntryPoint) -> object:
    def discover(*, group: str) -> Iterable[importlib.metadata.EntryPoint]:
        return list(entries) if group == LEGACY_PLUGIN_GROUP else []

    return discover


def test_a_legacy_plugin_is_named_in_one_warning_and_not_imported(caplog: pytest.LogCaptureFixture) -> None:
    old = _Unloadable(name="uipath", value="coder_eval_uipath.plugin:register", group=LEGACY_PLUGIN_GROUP)
    with caplog.at_level(logging.WARNING):
        warn_legacy_plugin_group(entry_points=_legacy(old))  # type: ignore[arg-type]
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    message = caplog.records[0].getMessage()
    assert "uipath = coder_eval_uipath.plugin:register" in message
    assert all(group in message for group in ("coder_eval.harnesses", "coder_eval.criteria", "coder_eval.workspace"))


def test_no_legacy_plugin_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        warn_legacy_plugin_group(entry_points=_legacy())  # type: ignore[arg-type]
    assert caplog.records == []
