"""The harness layer: the `Harness` protocol, the entry-point registry and the turn runner (arch#harness-layer).

A harness contributes a contract, a launch builder and a pure decoder; the kernel owns the
process handle, the clock, the reducer, the caps, the retries and the record.
"""
