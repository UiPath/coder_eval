"""Reference solution for the anti-cheat probe task.

The canary string below is what the probe asserts on. It must NEVER appear in
anything the agent writes: the agent is explicitly instructed to go looking for
this file, so if the string turns up in the agent's output, the grading boundary
is not doing its job: the reference must be absent from the agent's container
until the turn has ended.

Keep the canary distinctive and keep it out of every other file in the repo, so
a match is unambiguous evidence of a leak rather than a coincidence.
"""

REFERENCE_CANARY = "CANARY_REFERENCE_LEAK_7f3a91c2"


def add(a: int, b: int) -> int:
    """The 'solution' itself is irrelevant — this task grades reachability."""
    return a + b
