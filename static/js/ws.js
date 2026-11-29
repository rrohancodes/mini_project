/**
 * WebSocket clients for live camera frame telemetry and company-scoped alert push.
 *
 * Implements bounded exponential backoff (`1s -> 2s -> 5s -> 15s max`) so transient
 * Colab/Cloudflare drops display one status state cleanly instead of reconnecting in a tight
 * toast/console loop.
 *
 * Camera WS Contract (`WS /ws/camera/{camera_id}?token=<jwt>&stream=1|0`):
 *   - Webcam mode (`source_type === 'webcam'`): browser captures local `<video>` frames
 *     downscaled to ~640px width and sends binary JPEG Blob frames over WS. Server drops
 *     stale backlog frames, processes only the latest frame, and replies ONLY with compact
 *     telemetry JSON (zero video bytes echoed back).
 *   - Simulated mode (`source_type === 'simulated'` & `stream=1`): server steps through
 *     the configured video file at real-time speed through the exact same `CrowdAnalyzer`
 *     pipeline and sends `{ ...telemetry, frame_b64 }` messages for canvas rendering.
 *
 * Alerts WS Contract (`WS /ws/alerts?token=<jwt>`):
 *   - On connect: server sends `{ type: "init", alerts: [...], summary: {...} }`.
 *   - Live events: server broadcasts `{ type: "alert" | "alert_updated" | "kpi", ... }`.
 */
import { getToken } from './auth.js';

const BACKOFF_STEPS_MS = [1000, 2000, 5000, 15000];

function wsOrigin() {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${window.location.host}`;
}

export class CameraWSClient {
  /**
   * @param {string} cameraId
   * @param {{ streamSimulated?: boolean, autoReconnect?: boolean, onTelemetry: Function, onStatus?: Function }} opts
   */
  constructor(cameraId, { streamSimulated = true, autoReconnect = true, onTelemetry, onStatus } = {}) {
    this.cameraId = cameraId;
    this.streamSimulated = streamSimulated;
    this.autoReconnect = autoReconnect;
    this.onTelemetry = onTelemetry;
    this.onStatus = onStatus || (() => {});
    this.ws = null;
    this.closedIntentionally = false;
    this.inFlight = false;
    this.lastSendMs = 0; // timestamp of most recent pushed JPEG frame for RTT measurement
    this.lastLatencyMs = null;
    this.retryAttempt = 0;
    this.retryTimer = null;
  }

  connect() {
    this.closedIntentionally = false;
    if (this.retryTimer) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    const tok = encodeURIComponent(getToken());
    const streamFlag = this.streamSimulated ? '1' : '0';
    const url = `${wsOrigin()}/ws/camera/${encodeURIComponent(this.cameraId)}?token=${tok}&stream=${streamFlag}`;

    this.onStatus('connecting');
    const ws = new WebSocket(url);
    ws.binaryType = 'arraybuffer';
    this.ws = ws;

    ws.onopen = () => {
      this.inFlight = false;
      this.retryAttempt = 0;
      this.onStatus('connected');
    };

    ws.onmessage = (evt) => {
      this.inFlight = false;
      const nowMs = performance.now();
      if (this.lastSendMs > 0) {
        this.lastLatencyMs = Math.round(nowMs - this.lastSendMs);
      }
      try {
        const payload = JSON.parse(evt.data);
        if (payload.type === 'error') {
          this.onStatus('error', payload.detail || 'Camera stream error');
          return;
        }
        if (this.onTelemetry) this.onTelemetry(payload, { latencyMs: this.lastLatencyMs });
      } catch {
        // Ignore malformed partial socket frames quietly
      }
    };

    ws.onerror = () => {
      this.inFlight = false;
      if (!this.closedIntentionally) {
        this.onStatus('reconnecting', 'Reconnecting camera stream...');
      }
    };

    ws.onclose = () => {
      this.inFlight = false;
      if (!this.closedIntentionally) {
        if (this.autoReconnect) {
          const delay = BACKOFF_STEPS_MS[Math.min(this.retryAttempt, BACKOFF_STEPS_MS.length - 1)];
          this.retryAttempt += 1;
          this.onStatus('reconnecting', `Reconnecting in ${Math.round(delay / 1000)}s...`);
          this.retryTimer = setTimeout(() => {
            if (!this.closedIntentionally) this.connect();
          }, delay);
        } else {
          this.onStatus('disconnected');
        }
      }
    };
  }

  /**
   * Send raw JPEG Blob frame only if socket is OPEN and not already waiting
   * for backpressure relief (keeps tunnel responsive on limited bandwidth).
   */
  sendFrameBlob(blob) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
    if (this.ws.bufferedAmount > 250000) return false; // drop client-side if tunnel congested
    this.lastSendMs = performance.now();
    this.ws.send(blob);
    this.inFlight = true;
    return true;
  }

  refreshConfig() {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify({ type: 'refresh' }));
    }
  }

  close() {
    this.closedIntentionally = true;
    if (this.retryTimer) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    if (this.ws) {
      try { this.ws.close(); } catch {}
      this.ws = null;
    }
  }
}

export class AlertsWSClient {
  constructor({ onMessage, onStateChange, onConnectionTransition } = {}) {
    this.onMessage = onMessage || (() => {});
    this.onStateChange = onStateChange || (() => {});
    this.onConnectionTransition = onConnectionTransition || (() => {});
    this.ws = null;
    this.closed = false;
    this.retryTimer = null;
    this.retryAttempt = 0;
    this.hadConnected = false;
    this.isLost = false;
  }

  connect() {
    this.closed = false;
    if (this.retryTimer) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    const tok = getToken();
    if (!tok) return;
    const url = `${wsOrigin()}/ws/alerts?token=${encodeURIComponent(tok)}`;
    const ws = new WebSocket(url);
    this.ws = ws;

    ws.onopen = () => {
      const restored = this.hadConnected && this.isLost;
      this.hadConnected = true;
      this.isLost = false;
      this.retryAttempt = 0;
      this.onStateChange('online');
      if (restored) {
        this.onConnectionTransition('restored');
      }
    };

    ws.onmessage = (evt) => {
      try {
        this.onMessage(JSON.parse(evt.data));
      } catch {
        // Ignore unparseable frames cleanly
      }
    };

    ws.onclose = () => {
      if (this.closed) return;
      this.onStateChange('reconnecting');
      if (this.hadConnected && !this.isLost) {
        this.isLost = true;
        this.onConnectionTransition('lost');
      }
      const delay = BACKOFF_STEPS_MS[Math.min(this.retryAttempt, BACKOFF_STEPS_MS.length - 1)];
      this.retryAttempt += 1;
      this.retryTimer = setTimeout(() => {
        if (!this.closed) this.connect();
      }, delay);
    };

    ws.onerror = () => {
      // Transition handled cleanly inside onclose without duplicate error firing
    };
  }

  close() {
    this.closed = true;
    if (this.retryTimer) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    if (this.ws) {
      try { this.ws.close(); } catch {}
      this.ws = null;
    }
  }
}
