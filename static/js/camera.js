/**
 * Browser `getUserMedia` camera lifecycle, device enumeration, downscaled JPEG frame extraction,
 * and simulated server-stream background image painter.
 */

export async function listVideoInputDevices() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) {
    return [];
  }
  try {
    // Request brief permission if labels are blank and devices exist
    const initial = await navigator.mediaDevices.enumerateDevices();
    let videoInputs = initial.filter((d) => d.kind === 'videoinput');
    if (videoInputs.length > 0 && videoInputs.every((d) => !d.label)) {
      try {
        const temp = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
        temp.getTracks().forEach((t) => t.stop());
        const after = await navigator.mediaDevices.enumerateDevices();
        videoInputs = after.filter((d) => d.kind === 'videoinput');
      } catch {
        // Permission denied or blocked — return deviceIds without labels
      }
    }
    return videoInputs;
  } catch {
    return [];
  }
}

/**
 * Controls a single webcam capture pipeline attached to a `<video>` element,
 * encoding ~640px-wide JPEG blobs at `fps` (default 8 fps) and forwarding them to `wsClient`.
 */
export class WebcamStreamer {
  /**
   * @param {HTMLVideoElement} videoEl
   * @param {import('./ws.js').CameraWSClient} wsClient
   * @param {{ deviceId?: string, fps?: number, maxWidth?: number, onError?: Function }} opts
   */
  constructor(videoEl, wsClient, { deviceId = '', fps = 8, maxWidth = 640, onError } = {}) {
    this.videoEl = videoEl;
    this.wsClient = wsClient;
    this.deviceId = deviceId;
    this.fps = Math.max(2, Math.min(fps, 15));
    this.maxWidth = maxWidth;
    this.onError = onError || (() => {});
    this.stream = null;
    this.timer = null;
    this._scratchCanvas = document.createElement('canvas');
    this._scratchCtx = this._scratchCanvas.getContext('2d');
  }

  async start() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      this.onError('Camera API unavailable. Ensure HTTPS (Cloudflare tunnel) or localhost.');
      return false;
    }

    const constraints = {
      audio: false,
      video: this.deviceId
        ? { deviceId: { exact: this.deviceId }, width: { ideal: 1280 }, height: { ideal: 720 } }
        : { width: { ideal: 1280 }, height: { ideal: 720 } },
    };

    try {
      this.stream = await navigator.mediaDevices.getUserMedia(constraints);
      this.videoEl.srcObject = this.stream;
      await this.videoEl.play();
    } catch (err) {
      const msg =
        err.name === 'NotAllowedError'
          ? 'Camera permission denied by browser.'
          : err.name === 'NotFoundError'
          ? 'No physical camera found. Switch source to "Simulate from uploaded video".'
          : `Camera error: ${err.message}`;
      this.onError(msg);
      return false;
    }

    const intervalMs = Math.round(1000 / this.fps);
    this.timer = setInterval(() => this._captureAndSend(), intervalMs);
    return true;
  }

  _captureAndSend() {
    if (!this.videoEl || this.videoEl.readyState < 2 || !this.videoEl.videoWidth) return;
    const vw = this.videoEl.videoWidth;
    const vh = this.videoEl.videoHeight;
    const scale = Math.min(1.0, this.maxWidth / vw);
    const tw = Math.max(2, Math.round(vw * scale));
    const th = Math.max(2, Math.round(vh * scale));

    if (this._scratchCanvas.width !== tw || this._scratchCanvas.height !== th) {
      this._scratchCanvas.width = tw;
      this._scratchCanvas.height = th;
    }
    this._scratchCtx.drawImage(this.videoEl, 0, 0, tw, th);
    this._scratchCanvas.toBlob(
      (blob) => {
        if (blob) this.wsClient.sendFrameBlob(blob);
      },
      'image/jpeg',
      0.72
    );
  }

  stop() {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    if (this.stream) {
      this.stream.getTracks().forEach((t) => t.stop());
      this.stream = null;
    }
    if (this.videoEl) {
      this.videoEl.srcObject = null;
    }
  }
}
