-- The usage billing reads (DESIGN_LOG 53), rolled up from the audit log like tenant_usage_daily, so the close never
-- needs the audit log (it's pruned after ~13 months). Both recounted by the daily rollup: idempotent.
-- AI tokens per tenant, day and model, input and output apart (they cost differently; models differ).
CREATE TABLE IF NOT EXISTS tenant_usage_tokens (
    tenant_id     text   NOT NULL,
    day           date   NOT NULL,
    model         text   NOT NULL,
    input_tokens  bigint NOT NULL DEFAULT 0,
    output_tokens bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, day, model)
);
-- Seats: the tenant's users who acted in a billing period (a calendar month, 'YYYY-MM'): distinct users can't be
-- summed from daily counts, so the set is kept. Personal data: a user's purge rewrites their id (DESIGN_LOG 53).
CREATE TABLE IF NOT EXISTS tenant_seats (
    tenant_id text NOT NULL,
    period    text NOT NULL,
    user_id   text NOT NULL,
    PRIMARY KEY (tenant_id, period, user_id)
);
