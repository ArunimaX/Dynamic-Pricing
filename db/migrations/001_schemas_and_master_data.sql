-- 001: schemas + master data (core) + time series facts
-- Rules (handbook 2.8): money is NUMERIC (never float), timestamps are UTC timestamptz,
-- every mock record is labelled with its source and world version (MVP-5).

CREATE SCHEMA IF NOT EXISTS core;       -- master data: products, stores, competitors
CREATE SCHEMA IF NOT EXISTS facts;      -- time series: prices, sales, stock
CREATE SCHEMA IF NOT EXISTS recs;       -- agent recommendations + impact values
CREATE SCHEMA IF NOT EXISTS decisions;  -- human approvals
CREATE SCHEMA IF NOT EXISTS audit;      -- append-only, hash-chained audit log
CREATE SCHEMA IF NOT EXISTS llm;        -- LLM call log

CREATE TABLE core.product (
    sku            text PRIMARY KEY,
    name           text NOT NULL,
    category       text NOT NULL,
    brand_tier     text NOT NULL CHECK (brand_tier IN ('NATIONAL', 'PREMIUM', 'PRIVATE_LABEL')),
    pack_size      numeric(10,3) NOT NULL CHECK (pack_size > 0),
    unit           text NOT NULL CHECK (unit IN ('l', 'kg')),
    cost           numeric(12,4) NOT NULL CHECK (cost > 0),
    currency       char(3) NOT NULL DEFAULT 'GBP',
    is_kvi         boolean NOT NULL DEFAULT false,   -- key value item
    source         text NOT NULL,
    world_version  text NOT NULL
);

CREATE TABLE core.store (
    store_id       text PRIMARY KEY,
    name           text NOT NULL,
    region         text NOT NULL,
    format         text NOT NULL,
    source         text NOT NULL,
    world_version  text NOT NULL
);

CREATE TABLE core.competitor (
    competitor_id  text PRIMARY KEY,
    name           text NOT NULL,
    type           text NOT NULL CHECK (type IN ('DISCOUNTER', 'MAINSTREAM', 'HI_LO')),
    source         text NOT NULL,
    world_version  text NOT NULL
);

-- Our shelf price (national pricing in v1)
CREATE TABLE facts.our_price (
    sku            text NOT NULL REFERENCES core.product(sku),
    price_date     date NOT NULL,
    price          numeric(12,2) NOT NULL CHECK (price > 0),
    source         text NOT NULL,
    world_version  text NOT NULL,
    PRIMARY KEY (sku, price_date)
);

-- Competitor price for their product matched to our SKU. Their pack size can differ,
-- which is why the engine compares UNIT prices (price per l / kg).
CREATE TABLE facts.competitor_price (
    competitor_id  text NOT NULL REFERENCES core.competitor(competitor_id),
    sku            text NOT NULL REFERENCES core.product(sku),
    price_date     date NOT NULL,
    price          numeric(12,2) NOT NULL CHECK (price > 0),
    pack_size      numeric(10,3) NOT NULL CHECK (pack_size > 0),
    on_promo       boolean NOT NULL DEFAULT false,
    source         text NOT NULL,
    world_version  text NOT NULL,
    PRIMARY KEY (competitor_id, sku, price_date)
);

CREATE TABLE facts.sales_daily (
    sku            text NOT NULL REFERENCES core.product(sku),
    store_id       text NOT NULL REFERENCES core.store(store_id),
    sales_date     date NOT NULL,
    units          integer NOT NULL CHECK (units >= 0),
    price          numeric(12,2) NOT NULL,
    source         text NOT NULL,
    world_version  text NOT NULL,
    PRIMARY KEY (sku, store_id, sales_date)
);

CREATE TABLE facts.stock_snapshot (
    sku            text NOT NULL REFERENCES core.product(sku),
    store_id       text NOT NULL REFERENCES core.store(store_id),
    snapshot_date  date NOT NULL,
    on_hand        integer NOT NULL CHECK (on_hand >= 0),
    source         text NOT NULL,
    world_version  text NOT NULL,
    PRIMARY KEY (sku, store_id, snapshot_date)
);

CREATE INDEX ix_comp_price_date ON facts.competitor_price (price_date);
CREATE INDEX ix_sales_date ON facts.sales_daily (sales_date);
