"""The mock retail world (MVP-5: we mock only the EXTERNAL inputs).

Generates products, stores, competitors, prices, sales and stock with a fixed seed.
Core packages (contracts, engines, agents, api) must never import this package —
they only see the data after it has been loaded into PostgreSQL.
"""
