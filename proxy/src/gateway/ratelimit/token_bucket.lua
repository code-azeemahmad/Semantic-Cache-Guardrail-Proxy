-- Token bucket + daily token budget in one atomic call (docs/design.md section 8).
-- KEYS[1] rl:{tenant}                hash {tokens, ts (ms)}, PEXPIRE 2x full-refill time
-- KEYS[2] budget:{tenant}:{yyyymmdd} integer tokens reserved today, EXPIRE ARGV[7]
-- ARGV: capacity, refill per ms, now (ms), cost, budget limit, reserve, budget TTL (s),
--       budget retry (ms until the UTC day resets)
-- Returns {allowed, remaining, retry_after_ms, reason}; reason 0 ok, 1 rate, 2 budget.
-- A rejection changes nothing: no token taken, nothing reserved, ts not moved.
local capacity = tonumber(ARGV[1])
local refill_per_ms = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local budget_limit = tonumber(ARGV[5])
local reserve = tonumber(ARGV[6])
local budget_ttl_s = tonumber(ARGV[7])
local budget_retry_ms = tonumber(ARGV[8])

local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = capacity -- a new (or expired) bucket starts full
  ts = now
end
-- A clock that steps back adds nothing; the stored ts never moves backwards.
tokens = math.min(capacity, tokens + math.max(0, now - ts) * refill_per_ms)
ts = math.max(ts, now)

if tokens < cost then
  return {0, math.floor(tokens), math.ceil((cost - tokens) / refill_per_ms), 1}
end

local used = tonumber(redis.call('GET', KEYS[2]) or '0')
if used + reserve > budget_limit then
  return {0, math.floor(tokens), budget_retry_ms, 2}
end

tokens = tokens - cost
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', string.format('%d', ts))
redis.call('PEXPIRE', KEYS[1], 2 * math.ceil(capacity / refill_per_ms))
redis.call('INCRBY', KEYS[2], reserve)
redis.call('EXPIRE', KEYS[2], budget_ttl_s)
return {1, math.floor(tokens), 0, 0}
