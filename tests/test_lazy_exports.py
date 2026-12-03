from __future__ import annotations

from importlib import import_module

import pytest

import intempt

EXPECTED = {
    "Buffer": "intempt._buffer",
    "Choice": "intempt._choose",
    "ChooseContext": "intempt._choose",
    "COMMERCE_EVENTS": "intempt._client",
    "IDENTIFY_EVENT": "intempt._client",
    "Consent": "intempt._client",
    "Ecommerce": "intempt._client",
    "Intempt": "intempt._client",
    "DeliveryFailure": "intempt._delivery",
    "FlushResult": "intempt._delivery",
}


def test_the_lazy_table_maps_each_name_to_its_module() -> None:
    assert {name: f"intempt{module}" for name, module in intempt._LAZY.items()} == EXPECTED


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_a_lazy_name_resolves_from_its_module_and_is_cached(name: str) -> None:
    expected = getattr(import_module(EXPECTED[name]), name)
    vars(intempt).pop(name, None)
    assert getattr(intempt, name) is expected
    assert vars(intempt)[name] is expected


def test_an_unknown_name_raises_with_the_module_and_name() -> None:
    with pytest.raises(AttributeError) as raised:
        intempt.NoSuchName  # noqa: B018
    assert str(raised.value) == "module 'intempt' has no attribute 'NoSuchName'"


def test_dir_lists_every_lazy_name_once_and_sorted() -> None:
    vars(intempt).pop("Buffer", None)
    listed = dir(intempt)
    assert listed == sorted(set(listed))
    assert set(EXPECTED) <= set(listed)
    assert "IntemptFlags" in listed
    assert intempt.Buffer is import_module("intempt._buffer").Buffer
