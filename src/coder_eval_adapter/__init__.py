"""The standalone adapter: standard library only.

`run.py` is the launcher, `base.py` the protocol (ADR 0021), and `spawn.py` what the host and the
adapter share to start and end a program on either OS. Nothing here imports
`coder_eval` (R16, ADR 0021#one-adapter-per-replicate), because this package runs in the agent's environment.
"""
