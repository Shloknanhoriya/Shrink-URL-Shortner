import http from 'k6/http';
import { Counter, Trend, Rate } from 'k6/metrics';
import { SharedArray } from 'k6/data';
import exec from 'k6/execution';
const codes = new SharedArray('c', () => open(__ENV.CODES).split('\n'));
const RATE = Number(__ENV.RATE), BASE = 'http://127.0.0.1:8765';
const rd = new Trend('redirect_ms', true), cr = new Trend('create_ms', true);
const ok = new Rate('success'), created = new Counter('created'), s500 = new Counter('status_5xx'), net = new Counter('net_error');
export const options = {
  discardResponseBodies: false,
  summaryTrendStats: ['avg','med','p(95)','p(99)','max'],
  scenarios: { m: { executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s', duration: __ENV.DUR, preAllocatedVUs: 200, maxVUs: 1000, gracefulStop: '30s' } },
};
export default function () {
  let good;
  if (exec.scenario.iterationInTest % 11 === 10) {
    const r = http.post(BASE + '/api/links', JSON.stringify({ url: 'https://example.com/new/' + exec.scenario.iterationInTest }), { headers: { 'Content-Type': 'application/json' }, timeout: '10s' });
    good = r.status === 201; if (good) created.add(1); cr.add(r.timings.duration); note(r);
  } else {
    // skewed popularity: low indexes are requested far more often
    const i = Math.floor(codes.length * Math.pow(Math.random(), 3));
    const r = http.get(BASE + '/' + codes[i], { redirects: 0, timeout: '10s', tags: { name: 'redirect' } });
    good = r.status === 307 && r.headers['Location'] === 'https://example.com/p/' + i; rd.add(r.timings.duration); note(r);
  }
  ok.add(good);
}
function note(r) { if (r.status >= 500) s500.add(1); if (r.status === 0) net.add(1); }
export function handleSummary(d) { return { [__ENV.OUT]: JSON.stringify(d) }; }
