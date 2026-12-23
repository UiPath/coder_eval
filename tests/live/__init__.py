"""Tests that call a real model or a real CLI. Every module here carries `pytest.mark.live`.

`tests/unit/live/test_marker_gates.py` is what checks that, and what pins that `make test-docker`
selects none of it: a fixture-param mark reaches an item only at collection, so the marker a
target really applies is a question only pytest can answer.
"""
