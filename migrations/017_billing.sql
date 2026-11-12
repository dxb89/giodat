-- Billing (DESIGN_LOG 53): each tenant's meters frozen per billing period (a calendar month, 'YYYY-MM'), the seat
-- list kept for disputes, adjustments recorded apart, the tenant's customer at the billing provider.
-- Frozen means frozen: the services' role may insert these rows but never change a period's numbers; it may only mark
-- a period pushed and rewrite a purged user's seat entry (the placeholder). Kept 10 years (BILLING_RETENTION_S).
ALTER TABLE tenants ADD COLUMN IF NOT EXISTS billing_customer_id text;

CREATE TABLE IF NOT EXISTS billing_periods (
    tenant_id         text             NOT NULL,
    period            text             NOT NULL,
    closed_at         double precision NOT NULL,
    seats             integer          NOT NULL,
    storage_gb_months numeric(16, 3)   NOT NULL,
    pushed_at         double precision,            -- set once the billing provider took it (the push step)
    PRIMARY KEY (tenant_id, period)
);
CREATE TABLE IF NOT EXISTS billing_period_tokens (
    tenant_id     text   NOT NULL,
    period        text   NOT NULL,
    model         text   NOT NULL,
    input_tokens  bigint NOT NULL,
    output_tokens bigint NOT NULL,
    PRIMARY KEY (tenant_id, period, model)
);
CREATE TABLE IF NOT EXISTS billing_period_seats (
    id        bigserial PRIMARY KEY,
    tenant_id text NOT NULL,
    period    text NOT NULL,
    user_id   text,          -- NULL once the user was purged: then erased_on says when (the list keeps its length)
    erased_on date
);
CREATE INDEX IF NOT EXISTS billing_period_seats_period ON billing_period_seats (tenant_id, period);
CREATE INDEX IF NOT EXISTS billing_period_seats_user ON billing_period_seats (user_id) WHERE user_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS billing_adjustments (
    id         bigserial PRIMARY KEY,
    tenant_id  text             NOT NULL,
    period     text             NOT NULL,
    meter      text             NOT NULL,
    amount     numeric(20, 3)   NOT NULL,
    reason     text             NOT NULL,
    actor_id   text             NOT NULL,
    created_at double precision NOT NULL
);
CREATE INDEX IF NOT EXISTS billing_adjustments_period ON billing_adjustments (tenant_id, period);

DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    REVOKE UPDATE ON billing_periods, billing_period_tokens, billing_period_seats, billing_adjustments
      FROM giodat_app;
    GRANT UPDATE (pushed_at) ON billing_periods TO giodat_app;
    GRANT UPDATE (user_id, erased_on) ON billing_period_seats TO giodat_app;
  END IF;
END $$;
