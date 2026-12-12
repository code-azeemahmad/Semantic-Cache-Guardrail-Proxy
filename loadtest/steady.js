// Steady load (T7.7; docs/testing.md, implementation-plan.md Phase 7): 5 VUs for 5 minutes,
// 60% of requests repeat a small set of "hot" prompts (cache hits after their first miss),
// 40% are prompts not asked before in this run (cache misses that reach the model).
//
// Run with `make load-steady` (k6 in Docker, host network). Settings come from the environment:
//   API_KEY        required: a tenant key (scripts/create_key.py); never written to output
//   BASE_URL       default http://127.0.0.1:8000
//   VUS, DURATION  default 5 and 5m
//   REPEAT_RATIO   default 0.6
//   STREAM_RATIO   default 0.3 (streams feed the TTFT and tokens/s panels)
//   THINK_S        default 15: mean pause after each request, jittered ±25% (11-19 s) so the VUs
//                  do not move in lockstep and a pause never lands on uvicorn's 5 s keep-alive
//                  timeout (a reused connection closed by the server shows up as EOF). Sized for
//                  CPU Ollama with one model slot: on the reference laptop gemma2:2b decodes 9-12
//                  tokens/s and a miss costs ~5 s end to end, and with MAX_INFLIGHT=1 two misses
//                  queued ahead already approach the 10 s admission timeout. About 0.3 requests/s,
//                  ~55-60% model utilisation at 60% hits, inside the default 60 requests/minute
//                  policy. The run measures steady state, not shedding (that is overload.js,
//                  Phase 9): at THINK_S 5 it shed 12%, at 10 (no warm-up) 1.8%
//   MAX_TOKENS     default 48: room for a whole one-sentence answer (gemma2 used 18-45 tokens on
//                  the hot prompts). A truncated answer (finish_reason "length") is never cached,
//                  so a lower cap would turn hot prompts into permanent misses
//   SUMMARY_PATH   default results/steady-summary.json (k6's full end-of-test data)
//   ADMIN_TOKEN + TENANT_ID   optional: flush that tenant's cache before the run, so answers
//                  cached by an earlier run do not inflate the hit rate
//
// setup() flushes (optional), checks /v1/models, then asks each hot prompt once so the run starts
// with a warm cache; Grafana and /admin/stats include those 12 warm-up requests, k6's gw_* metrics
// do not. Ollama must already have the models loaded (runbook): a cold load through the gateway
// is cancelled by its timeouts.
//
// Every request sets temperature 0, so it is cache-eligible (an unset temperature never is).
// Results are classified by the X-Cache header; no prompt or answer text is printed.
// Fallbacks are counted by Grafana (fallback_total) and the request log (model_used), not here.

import http from 'k6/http';
import { check, fail, sleep } from 'k6';
import exec from 'k6/execution';
import { Counter, Rate, Trend } from 'k6/metrics';

const env = (name, fallback) => (__ENV[name] !== undefined && __ENV[name] !== '' ? __ENV[name] : fallback);
const BASE_URL = env('BASE_URL', 'http://127.0.0.1:8000');
const API_KEY = env('API_KEY', '');
const REPEAT_RATIO = Number(env('REPEAT_RATIO', '0.6'));
const STREAM_RATIO = Number(env('STREAM_RATIO', '0.3'));
const THINK_S = Number(env('THINK_S', '15'));
const THINK_JITTER = 0.25; // pause is uniform in THINK_S × [0.75, 1.25]
const MAX_TOKENS = Number(env('MAX_TOKENS', '48'));
const SUMMARY_PATH = env('SUMMARY_PATH', 'results/steady-summary.json');
const CACHE_VALUES = ['HIT-L1', 'HIT-L2', 'MISS', 'BYPASS', 'INELIGIBLE'];

export const options = {
  setupTimeout: '300s', // flush plus 12 sequential warm-up misses (~5 s each on CPU)
  scenarios: {
    steady: {
      executor: 'constant-vus',
      vus: Number(env('VUS', '5')),
      duration: env('DURATION', '5m'),
      gracefulStop: '130s', // longer than TOTAL_TIMEOUT_S (120 s): let the last misses finish
    },
  },
  thresholds: {
    checks: ['rate>0.99'],
    http_req_failed: ['rate<0.01'],
    gw_shed: ['rate<0.01'], // 429/503: the run is no longer steady (pacing or policy too tight)
    'gw_latency_ms{cache:HIT-L1}': ['p(95)<250'],
    'gw_latency_ms{cache:MISS}': ['p(95)<30000'],
  },
  summaryTrendStats: ['count', 'avg', 'med', 'p(95)', 'max'],
};

const latency = new Trend('gw_latency_ms', true);
const responses = new Counter('gw_responses');
const shed = new Rate('gw_shed');

// Asked over and over: the first time each is a miss, then an L1 hit.
const HOT = [
  'In one sentence, what is photosynthesis?',
  'In one sentence, why is the sky blue?',
  'In one sentence, what does a compiler do?',
  'In one sentence, what is a black hole?',
  'In one sentence, how does a vaccine work?',
  'In one sentence, what is inflation in economics?',
  'In one sentence, what causes tides?',
  'In one sentence, what is machine learning?',
  'In one sentence, what is the water cycle?',
  'In one sentence, what is an API?',
  'In one sentence, what does DNA do?',
  'In one sentence, why do leaves change colour in autumn?',
];

// Topic x angle gives 480 distinct questions; each iteration takes the next one, so within a
// run no question repeats (different topics keep them semantically apart for L2).
const TOPICS = [
  'volcanoes', 'glaciers', 'coral reefs', 'honeybees', 'the printing press', 'the Roman aqueducts',
  'lighthouses', 'submarines', 'the Silk Road', 'hot air balloons', 'penicillin', 'the telescope',
  'bamboo', 'octopuses', 'the steam engine', 'origami', 'the Great Barrier Reef', 'sundials',
  'chess openings', 'tea ceremonies', 'the Sahara desert', 'monsoons', 'fireflies', 'the abacus',
  'suspension bridges', 'paper money', 'the compass', 'mushrooms', 'penguins', 'the violin',
  'windmills', 'the Moon landing', 'salt', 'coffee', 'earthquakes', 'the Amazon river',
  'jellyfish', 'the bicycle', 'radio waves', 'tulips',
];
const ANGLES = [
  'give one surprising fact about',
  'explain in one sentence the history of',
  'name one practical use of',
  'describe in one sentence how people first learned about',
  'explain in one sentence why scientists study',
  'give one common misconception about',
  'describe in one sentence the main risk associated with',
  'explain in one sentence what makes unique',
  'name one famous example involving',
  'explain in one sentence how climate affects',
  'describe one tool used to study',
  'give one number that describes',
];

function freshPrompt() {
  const n = exec.scenario.iterationInTest; // unique across VUs within the run
  const topic = TOPICS[n % TOPICS.length];
  const angle = ANGLES[Math.floor(n / TOPICS.length) % ANGLES.length];
  return `In one short answer, ${angle} ${topic}.`;
}

export function setup() {
  if (!API_KEY) fail('API_KEY is required (a tenant key from scripts/create_key.py)');
  const admin = env('ADMIN_TOKEN', '');
  const tenant = env('TENANT_ID', '');
  if (admin && tenant) {
    const res = http.post(`${BASE_URL}/admin/tenants/${tenant}/cache/flush`, null, {
      headers: { Authorization: `Bearer ${admin}` },
      tags: { name: 'admin_flush' },
    });
    if (res.status !== 200) fail(`cache flush failed with status ${res.status}`);
  }
  const models = http.get(`${BASE_URL}/v1/models`, {
    headers: { Authorization: `Bearer ${API_KEY}` },
    tags: { name: 'models' },
  });
  if (models.status !== 200) fail(`gateway not ready or key rejected: /v1/models ${models.status}`);
  // Warm the hot set one prompt at a time, so the measured run starts in steady state: with a
  // cold cache the first minutes are nearly all misses, beyond one CPU model slot. These requests
  // are not in the gw_* metrics, but Grafana and /admin/stats count them (up to 12 extra misses).
  let warmed = 0;
  for (const prompt of HOT) {
    const res = chat(prompt, false, { name: 'warm' });
    if (res.status === 200) warmed += 1;
  }
  if (warmed < HOT.length) fail(`warm-up: only ${warmed}/${HOT.length} hot prompts answered`);
  return { startedAt: new Date().toISOString() };
}

export default function () {
  if (exec.vu.iterationInScenario === 0) {
    // Stagger the first request of each VU over one think period: started together, all VUs miss
    // the cold cache at once and the single model slot sheds the queue behind them.
    sleep(Math.random() * THINK_S);
  }
  const repeat = Math.random() < REPEAT_RATIO;
  const stream = Math.random() < STREAM_RATIO;
  const prompt = repeat ? HOT[Math.floor(Math.random() * HOT.length)] : freshPrompt();
  const res = chat(prompt, stream, { name: 'chat', kind: repeat ? 'repeat' : 'fresh' });

  const cache = CACHE_VALUES.includes(res.headers['X-Cache']) ? res.headers['X-Cache'] : 'none';
  const tags = { cache, status: String(res.status), stream: String(stream) };
  latency.add(res.timings.duration, tags);
  responses.add(1, tags);
  shed.add(res.status === 429 || res.status === 503);

  check(res, {
    'status 200': (r) => r.status === 200,
    'has X-Request-Id': (r) => Boolean(r.headers['X-Request-Id']),
    'has X-Cache': (r) => r.status !== 200 || CACHE_VALUES.includes(r.headers['X-Cache']),
    'complete answer': (r) => r.status !== 200 || (stream ? hasDone(r.body) : hasContent(r.body)),
  });
  sleep(THINK_S * (1 - THINK_JITTER + Math.random() * 2 * THINK_JITTER));
}

function chat(prompt, stream, tags) {
  const body = {
    model: 'default',
    temperature: 0,
    max_tokens: MAX_TOKENS,
    stream,
    messages: [{ role: 'user', content: prompt }],
  };
  if (stream) body.stream_options = { include_usage: true };
  return http.post(`${BASE_URL}/v1/chat/completions`, JSON.stringify(body), {
    headers: { Authorization: `Bearer ${API_KEY}`, 'Content-Type': 'application/json' },
    tags: { ...tags, stream: String(stream) },
    timeout: '130s',
  });
}

function hasDone(text) {
  return typeof text === 'string' && text.trimEnd().endsWith('data: [DONE]');
}

function hasContent(text) {
  try {
    const parsed = JSON.parse(text);
    const content = parsed.choices[0].message.content;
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
  const out = ['', 'steady.js summary (latency end to end through the gateway)'];
  for (const cache of [...CACHE_VALUES, 'none']) {
    const values = metric(data, `gw_latency_ms{cache:${cache}}`);
    if (values) out.push(line(`  ${cache}`, values));
  }
  out.push(line('  all requests', metric(data, 'gw_latency_ms')));
  const total = metric(data, 'gw_responses');
  const hits = ['HIT-L1', 'HIT-L2']
    .map((c) => metric(data, `gw_latency_ms{cache:${c}}`))
    .reduce((sum, v) => sum + (v ? v.count : 0), 0);
  if (total && total.count) out.push(`  hit rate                 ${(hits / total.count).toFixed(3)} (${hits}/${total.count})`);
  const shedRate = metric(data, 'gw_shed');
  if (shedRate) out.push(`  shed (429/503)           ${(shedRate.rate * 100).toFixed(2)}%`);
  const checks = metric(data, 'checks');
  if (checks) out.push(`  checks passed            ${(checks.rate * 100).toFixed(2)}%`);
  const failed = Object.entries(data.metrics)
    .filter(([, m]) => m.thresholds && Object.values(m.thresholds).some((t) => !t.ok))
    .map(([name]) => name);
  out.push(`  thresholds               ${failed.length ? `FAILED: ${failed.join(', ')}` : 'all passed'}`);
  out.push(`  full data                ${SUMMARY_PATH}`, '');
  return { stdout: out.join('\n'), [SUMMARY_PATH]: JSON.stringify(data, null, 2) };
}
