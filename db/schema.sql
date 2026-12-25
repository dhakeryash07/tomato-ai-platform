CREATE TABLE IF NOT EXISTS teams (
  id SERIAL PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  budget_inr DOUBLE PRECISION NOT NULL,          -- per calendar month (UTC)
  budget_tokens BIGINT NOT NULL,
  blocked_topics JSONB NOT NULL DEFAULT '[]',
  policies JSONB NOT NULL DEFAULT '{"default":"cheapest"}',
  cache_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.95,
  cache_ttl INT NOT NULL DEFAULT 3600,
  experiments JSONB NOT NULL DEFAULT '{}'        -- {"shadow":{model,percent},"ab":{route:{a,b,split}}}
);
CREATE TABLE IF NOT EXISTS api_keys (
  key_hash TEXT PRIMARY KEY,
  team_id INT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  rpm INT NOT NULL,
  revoked BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS prompts (
  name TEXT NOT NULL,
  version INT NOT NULL,
  template TEXT NOT NULL,
  active BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS traces (
  id TEXT PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  team_id INT, route TEXT, provider TEXT, model TEXT, status INT,
  prompt_tokens INT DEFAULT 0, completion_tokens INT DEFAULT 0, cost_inr DOUBLE PRECISION DEFAULT 0,
  latency_ms DOUBLE PRECISION, overhead_ms DOUBLE PRECISION,
  cache_hit BOOLEAN DEFAULT FALSE, fallback BOOLEAN DEFAULT FALSE, estimated BOOLEAN DEFAULT FALSE,
  variant TEXT, detail JSONB
);
CREATE INDEX IF NOT EXISTS traces_team_ts ON traces(team_id, ts);
CREATE TABLE IF NOT EXISTS eval_runs (
  id SERIAL PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'queued',
  spec JSONB NOT NULL,
  results JSONB,
  error TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS shadow_results (
  id SERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  team_id INT, primary_model TEXT, shadow_model TEXT,
  primary_latency_ms DOUBLE PRECISION, shadow_latency_ms DOUBLE PRECISION,
  primary_cost_inr DOUBLE PRECISION, shadow_cost_inr DOUBLE PRECISION,
  similarity DOUBLE PRECISION, shadow_ok BOOLEAN
);
