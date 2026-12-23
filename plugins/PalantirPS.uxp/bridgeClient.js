/**
 * Loopback long-polling HTTP client for PalantirPS.uxp <-> ps_bridge_server (127.0.0.1:8770).
 */

"use strict";

const DEFAULT_PS_PORT_POOL = [8770, 8771, 8772, 8773, 8774, 8775, 8776, 8777, 8778, 8779];

class PSBridgePollClient {
  constructor({
    baseUrl = "http://127.0.0.1:8770",
    portPool = null,
    instanceId = null,
    meta = {},
    dispatch,
    fetchImpl = globalThis.fetch,
    onStatus = () => {},
    onEvent = () => {},
    waitMs = 3000,
  }) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    if (!/^http:\/\/(127\.0\.0\.1|localhost):\d{1,5}$/.test(this.baseUrl)) {
      throw new Error(`Refusing non-loopback bridge URL: ${this.baseUrl}`);
    }
    this.portPool = Array.isArray(portPool)
      ? portPool.filter((p) => Number.isInteger(p) && p >= 1 && p <= 65535)
      : this.baseUrl === "http://127.0.0.1:8770"
        ? DEFAULT_PS_PORT_POOL.slice()
        : [];
    this.instanceId =
      instanceId || `ps-uxp-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    this.meta = meta;
    this.dispatch = dispatch;
    this.fetchImpl = fetchImpl;
    this.onStatus = onStatus;
    this.onEvent = onEvent;
    this.waitMs = waitMs;
    this._running = false;
    this._loopPromise = null;
    this._backoffMs = 500;
  }

  get running() {
    return this._running;
  }

  start() {
    if (this._running) return;
    this._running = true;
    this._backoffMs = 500;
    this.onStatus({ connected: false, state: "connecting", baseUrl: this.baseUrl });
    this._loopPromise = this._loop();
  }

  async stop() {
    this._running = false;
    if (this._loopPromise) {
      try {
        await this._loopPromise;
      } catch (_ignore) {
        // Loop already stopped.
      }
      this._loopPromise = null;
    }
    this.onStatus({ connected: false, state: "stopped", baseUrl: this.baseUrl });
  }

  async pollOnce() {
    const resp = await this.fetchImpl(`${this.baseUrl}/bridge/worker/poll`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Palantir-Client": "photoshop-uxp",
      },
      body: JSON.stringify({
        protocol: 1,
        instance_id: this.instanceId,
        ready: true,
        wait_ms: this.waitMs,
        meta: this.meta,
      }),
    });
    if (!resp.ok) {
      throw new Error(`poll HTTP ${resp.status}`);
    }
    const payload = await resp.json();
    this._backoffMs = 500;
    this.onStatus({
      connected: true,
      state: "online",
      baseUrl: this.baseUrl,
      serverEpoch: payload.server_epoch,
    });

    const job = payload.job;
    if (!job) return null;

    this.onEvent({ type: "claimed", request_id: job.request_id, action: job.action });
    const result = await this.dispatch(job);

    const ackResp = await this.fetchImpl(`${this.baseUrl}/bridge/worker/ack`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Palantir-Client": "photoshop-uxp",
      },
      body: JSON.stringify({
        protocol: 1,
        server_epoch: payload.server_epoch,
        instance_id: this.instanceId,
        request_id: job.request_id,
        result,
      }),
    });
    if (!ackResp.ok) {
      this.onEvent({
        type: "ack_error",
        request_id: job.request_id,
        action: job.action,
        status: ackResp.status,
      });
    } else {
      this.onEvent({
        type: "completed",
        request_id: job.request_id,
        action: job.action,
        ok: Boolean(result.ok),
        code: result.code || null,
      });
    }
    return { job, result };
  }

  async _discoverBridgeUrl() {
    if (!this.portPool.length) return false;
    for (const port of this.portPool) {
      if (!this._running) return false;
      const candidate = `http://127.0.0.1:${port}`;
      try {
        const resp = await this.fetchImpl(`${candidate}/bridge/health`, {
          method: "GET",
          headers: { "X-Palantir-Client": "photoshop-uxp" },
        });
        if (!resp || !resp.ok) continue;
        const payload = await resp.json();
        if (payload && payload.ok === true && payload.host === "photoshop") {
          const changed = candidate !== this.baseUrl;
          this.baseUrl = candidate;
          if (changed) {
            this._backoffMs = 500;
          }
          return true;
        }
      } catch (_ignore) {
        // Probe next candidate port in pool.
      }
    }
    return false;
  }

  async _loop() {
    while (this._running) {
      try {
        await this.pollOnce();
      } catch (err) {
        if (!this._running) break;
        const switched = await this._discoverBridgeUrl();
        if (switched) continue;
        this.onStatus({
          connected: false,
          state: "offline",
          baseUrl: this.baseUrl,
          error: err && err.message ? err.message : String(err),
        });
        await new Promise((resolve) => setTimeout(resolve, this._backoffMs));
        this._backoffMs = Math.min(4000, this._backoffMs * 2);
      }
    }
  }
}

module.exports = { PSBridgePollClient };
