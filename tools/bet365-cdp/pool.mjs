// Zdieľaný prioritný worker pool pre JS/CDP kolektory (C5).
// Súbežnosť workerov (`maxWorkers`) prekrýva RTT latenciu, ale všetky volania prechádzajú cez jeden
// zdieľaný `pace()` (napr. `AdaptiveRate.pace`), takže pool nikdy nenásobí rozpočet požiadaviek.

export function createWorkerPool({
  maxWorkers = 1,
  pace = async () => true,
  maxQueue = 4096,
  now = () => Date.now() / 1000,
} = {}) {
  if (!Number.isInteger(maxWorkers) || maxWorkers < 1) {
    throw new Error('maxWorkers musí byť celé číslo >= 1');
  }
  let workerLimit = maxWorkers;
  const queueCap = Number.isInteger(maxQueue) && maxQueue >= 0 ? maxQueue : 4096;
  let stopped = false;
  let active = 0;
  let seq = 0;
  const queue = [];
  const inflight = new Map();
  const stats = {submitted: 0, deduplicated: 0, executed: 0, cancelled: 0, expired: 0, errors: 0, by_layer: {}};

  function popNext() {
    if (!queue.length) return null;
    let best = 0;
    for (let i = 1; i < queue.length; i++) {
      const a = queue[i], b = queue[best];
      if (a.priority < b.priority || (a.priority === b.priority && a.seq < b.seq)) best = i;
    }
    return queue.splice(best, 1)[0];
  }

  function pump() {
    while (!stopped && active < workerLimit && queue.length) {
      const job = popNext();
      if (!job || job.cancelled) continue;
      if (job.deadline !== null && now() > job.deadline) {
        inflight.delete(job.key);
        stats.expired++;
        job.reject(new Error('deadline_exceeded'));
        continue;
      }
      active++;
      (async () => {
        let expiredInPool = false;
        try {
          const ok = await pace(job.deadline);
          if (!ok || job.cancelled) {
            throw new Error(job.cancelled ? 'cancelled' : 'pace_aborted');
          }
          if (job.deadline !== null && now() > job.deadline) {
            expiredInPool = true;
            stats.expired++;
            throw new Error('deadline_exceeded_after_pace');
          }
          const value = await job.fn();
          if (job.cancelled) return;
          stats.executed++;
          stats.by_layer[job.layer] = (stats.by_layer[job.layer] || 0) + 1;
          job.resolve(value);
        } catch (err) {
          if (!expiredInPool && !job.cancelled) {
            stats.errors++;
          }
          if (!job.cancelled) job.reject(err);
        } finally {
          active--;
          if (inflight.get(job.key) === job) inflight.delete(job.key);
          pump();
        }
      })();
    }
  }

  function submit(key, fn, {layer = 'detail', priority = 50, deadline = null} = {}) {
    if (stopped) {
      return {promise: Promise.reject(new Error('pool_stopped')), deduplicated: false};
    }
    const existing = inflight.get(key);
    if (existing && !existing.cancelled) {
      stats.deduplicated++;
      return {promise: existing.promise, deduplicated: true};
    }
    if (queue.length >= queueCap) {
      return {promise: Promise.reject(new Error('queue_full')), deduplicated: false};
    }
    const prio = typeof priority === 'number' && Number.isFinite(priority) ? priority : 50;
    const dl = deadline !== null && typeof deadline === 'number' && Number.isFinite(deadline) ? deadline : null;
    let resolve, reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    const job = {key, fn, layer, priority: prio, deadline: dl, seq: ++seq, cancelled: false, promise, resolve, reject};
    inflight.set(key, job);
    queue.push(job);
    stats.submitted++;
    pump();
    return {promise, deduplicated: false};
  }

  function cancel(key) {
    const job = inflight.get(key);
    if (!job || job.cancelled) return false;
    job.cancelled = true;
    inflight.delete(key);
    const idx = queue.indexOf(job);
    if (idx >= 0) queue.splice(idx, 1);
    stats.cancelled++;
    job.reject(new Error('cancelled'));
    return true;
  }

  function stop() {
    stopped = true;
    while (queue.length) {
      const job = queue.shift();
      job.cancelled = true;
      inflight.delete(job.key);
      job.reject(new Error('pool_stopped'));
    }
    for (const job of [...inflight.values()]) {
      job.cancelled = true;
      inflight.delete(job.key);
      job.reject(new Error('pool_stopped'));
    }
  }

  function setMaxWorkers(next) {
    if (!Number.isInteger(next) || next < 1) {
      throw new Error('maxWorkers musí byť celé číslo >= 1');
    }
    if (next === workerLimit) return workerLimit;
    workerLimit = next;
    pump();
    return workerLimit;
  }

  return {
    submit,
    cancel,
    stop,
    setMaxWorkers,
    status: () => ({
      active_workers: active,
      worker_limit: workerLimit,
      queued: queue.length,
      inflight: inflight.size,
      ...stats,
      by_layer: {...stats.by_layer},
    }),
  };
}
