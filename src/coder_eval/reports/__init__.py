"""The renderings of a run: `run.md`, `junit.xml`, `run.html` and one `task.html` per replicate.

A renderer returns text; `RunStore` writes it. A view builder turns the records into frozen
dataclasses of display strings, and a Jinja2 template lays them out.
"""
