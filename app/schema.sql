CREATE TABLE IF NOT EXISTS ruleset_versions (
  version    INT PRIMARY KEY,
  rules      JSONB NOT NULL,
  note       TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS active_ruleset (
  id         INT PRIMARY KEY CHECK (id = 1),
  version    INT NOT NULL REFERENCES ruleset_versions(version),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS quotes (
  id              TEXT PRIMARY KEY,
  customer_id     TEXT,
  version         INT NOT NULL REFERENCES ruleset_versions(version),
  cart            JSONB NOT NULL,
  blocked         JSONB NOT NULL DEFAULT '{}',
  result          JSONB NOT NULL,
  parent_quote_id TEXT,
  redeem_result   JSONB,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS offer_claims (
  id             BIGSERIAL PRIMARY KEY,
  customer_id    TEXT NOT NULL,
  rule_id        TEXT NOT NULL,
  quote_id       TEXT NOT NULL,
  window_days    INT  NOT NULL,
  status         TEXT NOT NULL CHECK (status IN ('reserved','committed','released')),
  reserved_until TIMESTAMPTZ NOT NULL,
  claimed_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS offer_claims_lookup ON offer_claims (customer_id, rule_id);
CREATE INDEX IF NOT EXISTS offer_claims_quote ON offer_claims (quote_id)
