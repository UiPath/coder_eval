"""``FiniteFloat``: a float that refuses NaN and Inf, named once."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
"""A float that must be finite. A field adds its own range constraints beside it."""
