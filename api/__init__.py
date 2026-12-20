"""HTTP API for the cockpit (MVP-1: the UI reads and writes ONLY through here).

Layout:
  main.py     FastAPI app + routes (thin: parse request, call repo, shape response)
  repo.py     all SQL + the approve/reject transaction
  schemas.py  request/response shapes (Pydantic)
"""
