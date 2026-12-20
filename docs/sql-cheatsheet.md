# SQL cheat sheet (v1 database)

Connect: `docker exec -it uc4-postgres psql -U uc4 -d uc4`
(or DBeaver: host `localhost`, port `5433`, db `uc4`, user `uc4`, password from `.env`).

Inside psql: `\dn` lists schemas, `\dt core.*` lists tables in `core`, `\d core.product` shows columns, `\q` quits.

```sql
-- 1. Look at the products (SELECT = read rows)
SELECT sku, name, category, pack_size, unit, cost, is_kvi FROM core.product ORDER BY sku;

-- 2. Our price vs every competitor for one SKU on one day (JOIN = combine tables on a key)
SELECT o.sku, o.price AS our_price, c.competitor_id, c.price AS their_price, c.pack_size AS their_pack
FROM facts.our_price o
JOIN facts.competitor_price c ON c.sku = o.sku AND c.price_date = o.price_date
WHERE o.sku = 'OIL-001' AND o.price_date = '2026-11-29';

-- 3. Units sold per category over the last 7 days (GROUP BY = aggregate)
SELECT p.category, SUM(s.units) AS units
FROM facts.sales_daily s JOIN core.product p ON p.sku = s.sku
WHERE s.sales_date > DATE '2026-11-29' - 7
GROUP BY p.category;

-- 4. Pending recommendations with their ESTIMATE margin (what the cockpit inbox shows)
SELECT r.id, r.scope->>'sku' AS sku, r.proposal->>'recommended_option' AS option, i.p50 AS margin_p50
FROM recs.recommendation r
JOIN recs.impact i ON i.recommendation_id = r.id
 AND i.option_name = r.proposal->>'recommended_option' AND i.metric = 'gross_margin'
WHERE r.status = 'PENDING';

-- 5. The audit trail, newest first (each row points at the previous row's hash)
SELECT seq, actor, action, subject, left(prev_hash, 10) AS prev, left(hash, 10) AS hash, ts
FROM audit.log ORDER BY seq DESC LIMIT 10;
```
