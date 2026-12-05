// Len hlavné vlákno renderera a JS heap; nie CPU/RSS celého procesu ani jeho workerov.
export class TargetResources {
  reset() { this.session = null; this.previous = null; }

  async sample(session) {
    const out = {renderer_thread_cpu_pct: null, js_heap_bytes: null};
    if (!session || session.closed) { this.reset(); return out; }
    try {
      if (this.session !== session) {
        this.reset();
        this.session = session;
        await session.send('Performance.enable', {}, 1500);
      }
      const {metrics} = await session.send('Performance.getMetrics', {}, 1500);
      if (this.session !== session) return out;
      const value = name => metrics.find(m => m.name === name)?.value;
      const t = value('Timestamp'), cpu = value('ThreadTime'), heap = value('JSHeapUsedSize');
      if (Number.isFinite(heap) && heap >= 0) out.js_heap_bytes = heap;
      const prev = this.previous;
      this.previous = Number.isFinite(t) && Number.isFinite(cpu) ? {t, cpu} : null;
      if (prev && this.previous && t > prev.t && cpu >= prev.cpu)
        out.renderer_thread_cpu_pct = 100 * (cpu - prev.cpu) / (t - prev.t);
      return out;
    } catch {
      if (this.session === session) this.reset();
      return out;
    }
  }
}
