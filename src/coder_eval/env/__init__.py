"""Where the agent's processes run: one `Environment` protocol over two drivers (arch#environment-layer).

A directory on the host (`driver: tempdir`) and a container reached through `docker exec`
(`driver: docker`) answer the same protocol, so every layer above states policy once and no
layer above spawns a process itself. The builder steps turn a resolved plan into a workspace
inside an environment; `Workspace` is what a grading criterion is then allowed to see.

The layer imports `schema` and `kernel` and nothing else from the package.
"""
