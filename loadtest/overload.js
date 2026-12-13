// Overload (T9.2; AT-6 in docs/testing.md): ramp to 50 VUs with almost no think time, far more
// than one CPU model slot can serve, and check that the gateway sheds instead of queueing forever.
//
// Pass criteria (AT-6, as read for T9.2):
//   - every response is 200, 429 or 503; a 429 or 503 carries Retry-After; no other status and no
//     connection error
//   - a refusal that does not wait (rate limit 429, queue-full 503) arrives within 1 s
//   - a request that got a queue place and waited it out is refused after QUEUE_TIMEOUT_S (503,
//     FM-7): allowed and counted, but like every request it ends within 12 s
//   - the queue-full path was exercised at least once (a run shed only by the rate limiter tests
//     the wrong layer: give the tenant rpm/burst above the offered load)
//   - gateway memory is flat while the load holds (needs METRICS_TOKEN; skipped without it)
//
// Run with `make load-overload` (k6 in Docker, host network). Settings come from the environment:
//   API_KEY        required: a tenant key (scripts/create_key.py); never written to output
//   BASE_URL       default http://127.0.0.1:8000
//   PEAK_VUS       default 50
//   RAMP_S, HOLD_S, DOWN_S   default 60, 180, 30: ramp up, hold at the peak, ramp down
//   THINK_S        default 1: mean pause after each response, jittered ±25%
//   STREAM_RATIO   default 0.3
//   MAX_TOKENS     default 8: a served request must finish soon after it leaves the queue, or a
//                  request admitted near the end of its 6 s wait (QUEUE_TIMEOUT_S) could pass 12 s
//   MAX_LATENCY_MS default 12000; FAST_MS default 1000
//   METRICS_TOKEN  optional: scrape /metrics for process_resident_memory_bytes every MEM_EVERY_S
//                  (default 10) and fail if RSS during the hold grows more than MEM_GROWTH_MB
//                  (default 64) above its first sample at the peak
//   SUMMARY_PATH   default results/overload-summary.json
//
// Requests bypass the cache (`cache: "bypass"`), so every admitted one reaches the model and no
// embedding call competes with it; each prompt is distinct anyway. Load the models in Ollama
// before the run (runbook): a cold load through the gateway is cancelled by its timeouts (FM-16).
// No prompt, answer or key is printed.

import http from 'k6/http';
import { check, fail, sleep } from 'k6';
import exec from 'k6/execution';
import { Counter, Gauge, Rate, Trend } from 'k6/metrics';

const env = (name, fallback) => (__ENV[name] !== undefined && __ENV[name] !== '' ? __ENV[name] : fallback);
const num = (name, fallback) => Number(env(name, fallback));
const BASE_URL = env('BASE_URL', 'http://127.0.0.1:8000');
const API_KEY = env('API_KEY', '');
const METRICS_TOKEN = env('METRICS_TOKEN', '');
const PEAK_VUS = num('PEAK_VUS', '50');
const RAMP_S = num('RAMP_S', '60');
const HOLD_S = num('HOLD_S', '180');
const DOWN_S = num('DOWN_S', '30');
const THINK_S = num('THINK_S', '1');
const THINK_JITTER = 0.25;
const STREAM_RATIO = num('STREAM_RATIO', '0.3');
const MAX_TOKENS = num('MAX_TOKENS', '8');
const MAX_LATENCY_MS = num('MAX_LATENCY_MS', '12000');
const FAST_MS = num('FAST_MS', '1000');
const MEM_EVERY_S = num('MEM_EVERY_S', '10');
const MEM_GROWTH_MB = num('MEM_GROWTH_MB', '64');
const SUMMARY_PATH = env('SUMMARY_PATH', 'results/overload-summary.json');
const EXPECTED = [200, 429, 503];

const scenarios = {
  overload: {
    executor: 'ramping-vus',
    exec: 'overload',
    startVUs: 0,
    stages: [
      { duration: `${RAMP_S}s`, target: PEAK_VUS },
      { duration: `${HOLD_S}s`, target: PEAK_VUS },
      { duration: `${DOWN_S}s`, target: 0 },
    ],
    gracefulRampDown: '30s', // longer than MAX_LATENCY_MS: let the last requests finish
  },
};
const thresholds = {
  gw_unexpected: ['count<1'], // a status outside 200/429/503, or a connection error
  gw_missing_retry_after: ['count<1'],
  gw_latency_ms: [`max<${MAX_LATENCY_MS}`],
  'gw_latency_ms{outcome:rate_limited}': [`max<${FAST_MS}`],
  // Declared so k6 keeps each outcome's latency for the summary (always true).
  'gw_latency_ms{outcome:served}': ['max>=0'],
  'gw_latency_ms{outcome:queue_full}': ['max>=0'],
  'gw_latency_ms{outcome:queue_timeout}': ['max>=0'],
  gw_queue_full: ['count>0'], // positive control: the admission queue really overflowed
  checks: ['rate>0.99'],
};
if (METRICS_TOKEN) {
  scenarios.memory = {
    executor: 'constant-vus',
    exec: 'memory',
    vus: 1,
    duration: `${RAMP_S + HOLD_S + DOWN_S}s`,
  };
  thresholds.gw_rss_growth_mb = [`max<${MEM_GROWTH_MB}`];
}

export const options = {
  scenarios,
  thresholds,
  summaryTrendStats: ['count', 'med', 'p(95)', 'p(99)', 'max'],
};

const latency = new Trend('gw_latency_ms', true);
const responses = new Counter('gw_responses');
const unexpected = new Counter('gw_unexpected');
const missingRetryAfter = new Counter('gw_missing_retry_after');
const queueFull = new Counter('gw_queue_full'); // 503 within FAST_MS
const queueTimeout = new Counter('gw_queue_timeout'); // 503 after waiting
const shed = new Rate('gw_shed');
const rssMb = new Gauge('gw_rss_mb');
const rssGrowthMb = new Trend('gw_rss_growth_mb');

// Distinct short questions (topic x ask), so no two requests in a run send the same prompt.
const TOPICS = [
  'volcanoes', 'glaciers', 'coral reefs', 'honeybees', 'the printing press', 'lighthouses',
  'submarines', 'the Silk Road', 'penicillin', 'the telescope', 'bamboo', 'octopuses',
  'the steam engine', 'origami', 'sundials', 'monsoons', 'fireflies', 'the abacus', 'windmills',
  'salt', 'coffee', 'earthquakes', 'jellyfish', 'the bicycle', 'radio waves', 'tulips',
];
const ASKS = ['Name one fact about', 'Name one use of', 'Name one risk of', 'Name one place with'];

function prompt() {
  const n = exec.scenario.iterationInTest;
  const topic = TOPICS[n % TOPICS.length];
  const ask = ASKS[Math.floor(n / TOPICS.length) % ASKS.length];
  return `${ask} ${topic} (request ${n}), in three words.`;
}

export function setup() {
  if (!API_KEY) fail('API_KEY is required (a tenant key from scripts/create_key.py)');
  const models = http.get(`${BASE_URL}/v1/models`, {
    headers: { Authorization: `Bearer ${API_KEY}` },
    tags: { name: 'models' },
  });
  if (models.status !== 200) fail(`gateway not ready or key rejected: /v1/models ${models.status}`);
  return { idleRssMb: METRICS_TOKEN ? residentMb() : null };
}

export function overload() {
  const stream = Math.random() < STREAM_RATIO;
  const body = {
    model: 'default',
    temperature: 0,
    max_tokens: MAX_TOKENS,
    cache: 'bypass',
    stream,
    messages: [{ role: 'user', content: prompt() }],
  };
  const res = http.post(`${BASE_URL}/v1/chat/completions`, JSON.stringify(body), {
    headers: { Authorization: `Bearer ${API_KEY}`, 'Content-Type': 'application/json' },
    tags: { name: 'chat', stream: String(stream) },
    timeout: '30s', // well above MAX_LATENCY_MS: a hang shows up as a long request, not a stuck VU
  });

  const ms = res.timings.duration;
  const outcome = classify(res.status, ms);
  latency.add(ms, { outcome, stream: String(stream) });
  responses.add(1, { outcome });
  shed.add(res.status === 429 || res.status === 503);
  if (!EXPECTED.includes(res.status)) unexpected.add(1, { status: String(res.status) });
  if ((res.status === 429 || res.status === 503) && !retryAfterOk(res)) missingRetryAfter.add(1);
  if (outcome === 'queue_full') queueFull.add(1);
  if (outcome === 'queue_timeout') queueTimeout.add(1);

  check(res, {
    'status 200, 429 or 503': (r) => EXPECTED.includes(r.status),
    'has X-Request-Id': (r) => r.status === 0 || Boolean(r.headers['X-Request-Id']),
    'complete answer': (r) => r.status !== 200 || (stream ? hasDone(r.body) : hasContent(r.body)),
  });
  sleep(THINK_S * (1 - THINK_JITTER + Math.random() * 2 * THINK_JITTER));
}

export function memory(data) {
  const elapsed = exec.instance.currentTestRunDuration / 1000;
  const mb = residentMb();
  if (mb !== null) {
    rssMb.add(mb);
    // The hold starts once the ramp is done; growth is measured from the first sample there.
    if (elapsed >= RAMP_S && elapsed <= RAMP_S + HOLD_S) {
      if (memory.baseline === undefined) memory.baseline = mb;
      rssGrowthMb.add(mb - memory.baseline);
    }
  }
  sleep(MEM_EVERY_S);
}

function classify(status, ms) {
  if (status === 200) return 'served';
  if (status === 429) return 'rate_limited';
  if (status === 503) return ms <= FAST_MS ? 'queue_full' : 'queue_timeout';
  return 'unexpected';
}

function retryAfterOk(res) {
  const value = Number(res.headers['Retry-After']);
  return Number.isInteger(value) && value >= 1;
}

function residentMb() {
  const res = http.get(`${BASE_URL}/metrics`, {
    headers: { Authorization: `Bearer ${METRICS_TOKEN}` },
    tags: { name: 'metrics' },
  });
  if (res.status !== 200) return null;
  const match = /^process_resident_memory_bytes\s+(\S+)$/m.exec(res.body);
  return match ? Number(match[1]) / (1024 * 1024) : null;
}

function hasDone(text) {
  return typeof text === 'string' && text.trimEnd().endsWith('data: [DONE]');
}

function hasContent(text) {
  try {
    const content = JSON.parse(text).choices[0].message.content;
    return typeof content === 'string' && content.length > 0;
  } catch (_) {
    return false;
  }
}

function metric(data, name) {
  return data.metrics[name] ? data.metrics[name].values : null;
}

function line(label, values) {
  if (!values) return `${label.padEnd(26)} -`;
  const f = (v) => (v === undefined ? '-' : `${Math.round(v)}`);
  return `${label.padEnd(26)} n=${f(values.count).padStart(5)}  med=${f(values.med).padStart(6)} ms  p95=${f(values['p(95)']).padStart(6)} ms  max=${f(values.max).padStart(6)} ms`;
}

export function handleSummary(data) {
  const out = ['', `overload.js summary (peak ${PEAK_VUS} VUs, hold ${HOLD_S} s; latency end to end)`];
  for (const outcome of ['served', 'rate_limited', 'queue_full', 'queue_timeout', 'unexpected']) {
    const values = metric(data, `gw_latency_ms{outcome:${outcome}}`);
    if (values) out.push(line(`  ${outcome}`, values));
  }
  out.push(line('  all requests', metric(data, 'gw_latency_ms')));
  const shedRate = metric(data, 'gw_shed');
  if (shedRate) out.push(`  shed (429/503)           ${(shedRate.rate * 100).toFixed(1)}%`);
  const count = (name) => (metric(data, name) ? metric(data, name).count : 0);
  out.push(`  unexpected / no Retry-After  ${count('gw_unexpected')} / ${count('gw_missing_retry_after')}`);
  const rss = metric(data, 'gw_rss_mb');
  const growth = metric(data, 'gw_rss_growth_mb');
  if (rss && growth) {
    const idle = data.setup_data && data.setup_data.idleRssMb;
    const idleText = idle ? `idle ${Math.round(idle)} MB, ` : '';
    out.push(`  gateway RSS              ${idleText}min ${Math.round(rss.min)} / max ${Math.round(rss.max)} / end ${Math.round(rss.value)} MB; growth in hold max ${growth.max.toFixed(1)} MB`);
  } else {
    out.push('  gateway RSS              not measured (set METRICS_TOKEN)');
  }
  const checks = metric(data, 'checks');
  if (checks) out.push(`  checks passed            ${(checks.rate * 100).toFixed(2)}%`);
  const failed = Object.entries(data.metrics)
    .filter(([, m]) => m.thresholds && Object.values(m.thresholds).some((t) => !t.ok))
    .map(([name]) => name);
  out.push(`  thresholds               ${failed.length ? `FAILED: ${failed.join(', ')}` : 'all passed'}`);
  out.push(`  full data                ${SUMMARY_PATH}`, '');
  return { stdout: out.join('\n'), [SUMMARY_PATH]: JSON.stringify(data, null, 2) };
}
