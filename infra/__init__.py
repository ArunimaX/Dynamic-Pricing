"""Shared plumbing used by every service: settings, database access, audit chain.

Named `infra` (not `platform`) because a top-level `platform` package would shadow
Python's built-in `platform` module and break libraries such as pandas and uvicorn.
"""
