/**
 * WebSocket clients for live camera frame telemetry and company-scoped alert push.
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

function wsOrigin() {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${window.location.host}`;
}

export class CameraWSClient {
  /**
   * @param {string} cameraId
   * @param {{ streamSimulated?: boolean, onTelemetry: Function, onStatus?: Function }} opts
   */
  constructor(cameraId, { streamSimulated = true, onTelemetry, onStatus } = {}) {
    this.cameraId = cameraId;
    this.streamSimulated = streamSimulated;
    this.onTelemetry = onTelemetry;
    this.onStatus = onStatus || (() => {});
    this.ws = null;
    this.closedIntentionally = false;
    this.inFlight = false;
    this.lastSendMs = 0; // timestamp of most recent pushed JPEG frame for RTT measurement
    this.lastLatencyMs = null;
  }

  connect() {
    this.closedIntentionally = false;
    const tok = encodeURIComponent(getToken());
    const streamFlag = this.streamSimulated ? '1' : '0';
    const url = `${wsOrigin()}/ws/camera/${encodeURIComponent(this.cameraId)}?token=${tok}&stream=${streamFlag}`;

    this.onStatus('connecting');
    const ws = new WebSocket(url);
    ws.binaryType = 'arraybuffer';
    this.ws = ws;

    ws.onopen = () => {
      this.inFlight = false;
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
      } catch (err) {
        console.warn('Invalid telemetry JSON:', err);
      }
    };

    ws.onerror = () => {
      this.inFlight = false;
      this.onStatus('error', 'WebSocket transport error');
    };

    ws.onclose = () => {
      this.inFlight = false;
      if (!this.closedIntentionally) {
        this.onStatus('disconnected');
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
    if (this.ws) {
      try { this.ws.close(); } catch {}
      this.ws = null;
    }
  }
}

export class AlertsWSClient {
  constructor({ onMessage, onStateChange } = {}) {
    this.onMessage = onMessage || (() => {});
    this.onStateChange = onStateChange || (() => {});
    this.ws = null;
    this.closed = false;
    this.retryTimer = null;
  }

  connect() {
    this.closed = false;
    const tok = getToken();
    if (!tok) return;
    const url = `${wsOrigin()}/ws/alerts?token=${encodeURIComponent(tok)}`;
    const ws = new WebSocket(url);
    this.ws = ws;

    ws.onopen = () => this.onStateChange('online');
    ws.onmessage = (evt) => {
      try {
        this.onMessage(JSON.parse(evt.data));
      } catch (e) {
        console.warn('Alerts WS parse error:', e);
      }
    };
    ws.onclose = () => {
      this.onStateChange('offline');
      if (!this.closed) {
        this.retryTimer = setTimeout(() => this.connect(), 3000);
      }
    };
    ws.onerror = () => this.onStateChange('offline');
  }

  close() {
    this.closed = true;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    if (this.ws) {
      try { this.ws.close(); } catch {}
      this.ws = null;
    }
  }
}
