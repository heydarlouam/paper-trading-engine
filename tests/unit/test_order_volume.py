"""Focused tests for the API's instrument lot-volume guard."""

from __future__ import annotations

import json

from fastapi import HTTPException
import pytest

from tengine.api.routers.orders import _validate_lot_size
from tengine.core.fixed import Quantity


SPECS = json.dumps({"min_size": "0.01", "max_size": "1.00", "step_size": "0.01"})


def test_accepts_minimum_volume() -> None:
    _validate_lot_size(Quantity.parse("0.01"), SPECS)


def test_accepts_maximum_volume() -> None:
    _validate_lot_size(Quantity.parse("1.00"), SPECS)


def test_accepts_volume_on_step_increment() -> None:
    _validate_lot_size(Quantity.parse("0.37"), SPECS)


def test_rejects_volume_below_minimum() -> None:
    with pytest.raises(HTTPException) as exc_info:
        _validate_lot_size(Quantity.parse("0.00"), SPECS)
    assert exc_info.value.status_code == 422


def test_rejects_volume_above_maximum() -> None:
    with pytest.raises(HTTPException) as exc_info:
        _validate_lot_size(Quantity.parse("1.01"), SPECS)
    assert exc_info.value.status_code == 422


def test_rejects_volume_off_step() -> None:
    with pytest.raises(HTTPException) as exc_info:
        _validate_lot_size(Quantity.parse("0.015"), SPECS)
    assert exc_info.value.status_code == 422
