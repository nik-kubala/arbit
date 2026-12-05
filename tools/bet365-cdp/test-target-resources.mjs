import assert from 'node:assert/strict';
import {TargetResources} from './target-resources.mjs';

const sampler = new TargetResources();
const metrics = (t, cpu, heap) => ({metrics: [
  {name: 'Timestamp', value: t}, {name: 'ThreadTime', value: cpu},
  {name: 'JSHeapUsedSize', value: heap},
]});
let response = metrics(100, 10, 2048);
const session = {send: async method => method === 'Performance.getMetrics' ? response : {}};
assert.deepEqual(await sampler.sample(session), {renderer_thread_cpu_pct: null, js_heap_bytes: 2048});
response = metrics(104, 11, 3072);
assert.deepEqual(await sampler.sample(session), {renderer_thread_cpu_pct: 25, js_heap_bytes: 3072});
sampler.reset();
response = metrics(110, 30, 4080);
assert.equal((await sampler.sample(session)).renderer_thread_cpu_pct, null);
response = {metrics: []};
assert.deepEqual(await sampler.sample(session), {renderer_thread_cpu_pct: null, js_heap_bytes: null});
console.log('Target renderer metrics: measured interval, new generation and unavailable fields OK');
