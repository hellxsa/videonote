"""Pipeline engine for the VideoNote site.

Ported from VideoNote-MCP (MIT). Rules live in docs/CONTRACTS.md:
importing anything here must not mutate global state, and every per-job
setting flows in through engine.config.JobConfig, never os.environ.
"""
