"""HTTP API for the cockpit (MVP-1: the UI reads and writes ONLY through here).

Layout:
  main.py   FastAPI app + routes (thin: parse request, call repo, return the result)
  repo.py   all SQL + the approve/reject transaction
Request bodies are validated with contracts.DecisionRequest.
"""
