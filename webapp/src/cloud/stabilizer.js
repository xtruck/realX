// Motion-aware adaptive temporal stabilizer (WebGL2 ping-pong shader with 2D fallback) + frame freeze monitor.
// Reduces temporal flicker on static pixels while avoiding ghosting on fast movement.

export function adaptiveTemporalBlend(
  cur,
  prev,
  { diffLow = 8, diffHigh = 48, staticBlend = 0.72, motionBlend = 0.08 } = {}
) {
  if (!cur || !prev || cur.length !== prev.length) return cur;
  const range = Math.max(1, diffHigh - diffLow);
  for (let i = 0; i < cur.length; i += 4) {
    const diff =
      Math.abs(cur[i] - prev[i]) +
      Math.abs(cur[i + 1] - prev[i + 1]) +
      Math.abs(cur[i + 2] - prev[i + 2]);
    const t = diff <= diffLow ? 0 : diff >= diffHigh ? 1 : (diff - diffLow) / range;
    const a = staticBlend + (motionBlend - staticBlend) * t;
    const keep = 1 - a;
    cur[i] = Math.round(cur[i] * keep + prev[i] * a);
    cur[i + 1] = Math.round(cur[i + 1] * keep + prev[i + 1] * a);
    cur[i + 2] = Math.round(cur[i + 2] * keep + prev[i + 2] * a);
  }
  return cur;
}

export function createFrameFreezeMonitor({
  freezeThresholdMs = 1000,
  onFreezeChange = () => {},
  onStats = null,
  now = () => performance.now(),
  setIntervalFn = (fn, ms) => setInterval(fn, ms),
  clearIntervalFn = (id) => clearInterval(id),
} = {}) {
  let stopped = false;
  let lastFrameAt = null;
  let frozen = false;
  let freezeCount = 0;
  let presentedFrames = 0;
  let windowStartedAt = now();

  const timer = setIntervalFn(() => {
    if (stopped || lastFrameAt === null || frozen) return;
    const gapMs = Math.max(0, now() - lastFrameAt);
    if (gapMs >= freezeThresholdMs) {
      frozen = true;
      freezeCount += 1;
      onFreezeChange(true, gapMs);
    }
  }, 250);

  function recordFrame(t = now()) {
    if (stopped) return;
    const gapMs = lastFrameAt === null ? 0 : Math.max(0, t - lastFrameAt);
    lastFrameAt = t;
    presentedFrames += 1;
    if (frozen) {
      frozen = false;
      onFreezeChange(false, gapMs);
    }
    if (onStats && t - windowStartedAt >= 5000) {
      const dt = Math.max(1, t - windowStartedAt);
      onStats({ fps: (presentedFrames * 1000) / dt, freezeCount, frozen });
      windowStartedAt = t;
      presentedFrames = 0;
    }
  }

  function attachVideo(video) {
    if (!video || typeof video.requestVideoFrameCallback !== "function") return () => {};
    let active = true;
    let cbId = null;
    const tick = () => {
      if (!active || stopped) return;
      recordFrame(now());
      cbId = video.requestVideoFrameCallback(tick);
    };
    cbId = video.requestVideoFrameCallback(tick);
    return () => {
      active = false;
      if (cbId !== null && typeof video.cancelVideoFrameCallback === "function") {
        video.cancelVideoFrameCallback(cbId);
      }
    };
  }

  function snapshot(t = now()) {
    const dt = Math.max(1, t - windowStartedAt);
    return {
      frozen,
      freezeCount,
      fps: (presentedFrames * 1000) / dt,
      lastFrameAt,
    };
  }

  function stop() {
    if (stopped) return;
    stopped = true;
    if (timer !== null) clearIntervalFn(timer);
  }

  return { recordFrame, attachVideo, snapshot, stop };
}

const VERT_SRC = `#version 300 es
in vec2 a_pos;
out vec2 v_uv;
void main() {
  v_uv = a_pos * 0.5 + 0.5;
  gl_Position = vec4(a_pos, 0.0, 1.0);
}`;

const FRAG_SRC = `#version 300 es
precision mediump float;
in vec2 v_uv;
uniform sampler2D u_cur;
uniform sampler2D u_prev;
uniform float u_hasPrev;
uniform float u_diffLow;
uniform float u_diffHigh;
uniform float u_staticBlend;
uniform float u_motionBlend;
out vec4 outColor;
void main() {
  vec4 cur = texture(u_cur, vec2(v_uv.x, 1.0 - v_uv.y));
  if (u_hasPrev < 0.5) {
    outColor = cur;
    return;
  }
  vec4 prev = texture(u_prev, v_uv);
  float diff = (abs(cur.r - prev.r) + abs(cur.g - prev.g) + abs(cur.b - prev.b)) * 255.0;
  float t = clamp((diff - u_diffLow) / max(1.0, u_diffHigh - u_diffLow), 0.0, 1.0);
  float a = mix(u_staticBlend, u_motionBlend, t);
  outColor = vec4(mix(cur.rgb, prev.rgb, a), cur.a);
}`;

const BLIT_FRAG = `#version 300 es
precision mediump float;
in vec2 v_uv;
uniform sampler2D u_tex;
out vec4 outColor;
void main() {
  outColor = texture(u_tex, v_uv);
}`;

function compileShader(gl, type, src) {
  const s = gl.createShader(type);
  gl.shaderSource(s, src);
  gl.compileShader(s);
  if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
    gl.deleteShader(s);
    return null;
  }
  return s;
}

function linkProgram(gl, vsSrc, fsSrc) {
  const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
  const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
  if (!vs || !fs) {
    if (vs) gl.deleteShader(vs);
    if (fs) gl.deleteShader(fs);
    return null;
  }
  const p = gl.createProgram();
  gl.attachShader(p, vs);
  gl.attachShader(p, fs);
  gl.linkProgram(p);
  gl.deleteShader(vs);
  gl.deleteShader(fs);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
    gl.deleteProgram(p);
    return null;
  }
  return p;
}

export function createCloudStabilizer(canvas, options = {}) {
  const diffLow = options.diffLow ?? 8;
  const diffHigh = options.diffHigh ?? 48;
  const staticBlend = options.staticBlend ?? 0.72;
  const motionBlend = options.motionBlend ?? 0.08;

  const gl = canvas.getContext ? canvas.getContext("webgl2", { alpha: false, preserveDrawingBuffer: true }) : null;
  if (gl) {
    const prog = linkProgram(gl, VERT_SRC, FRAG_SRC);
    const blitProg = linkProgram(gl, VERT_SRC, BLIT_FRAG);
    if (prog && blitProg) {
      const buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);

      const makeTex = () => {
        const t = gl.createTexture();
        gl.bindTexture(gl.TEXTURE_2D, t);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        return t;
      };

      const srcTex = makeTex();
      const ping = [makeTex(), makeTex()];
      const fbo = gl.createFramebuffer();
      let pingIdx = 0;
      let hasPrev = false;
      let texW = 0;
      let texH = 0;
      let contextLost = false;

      const onContextLost = (ev) => {
        if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        contextLost = true;
        hasPrev = false;
      };
      if (typeof canvas.addEventListener === "function") {
        canvas.addEventListener("webglcontextlost", onContextLost);
      }

      const locs = {
        progPos: gl.getAttribLocation(prog, "a_pos"),
        blitPos: gl.getAttribLocation(blitProg, "a_pos"),
        u_cur: gl.getUniformLocation(prog, "u_cur"),
        u_prev: gl.getUniformLocation(prog, "u_prev"),
        u_hasPrev: gl.getUniformLocation(prog, "u_hasPrev"),
        u_diffLow: gl.getUniformLocation(prog, "u_diffLow"),
        u_diffHigh: gl.getUniformLocation(prog, "u_diffHigh"),
        u_staticBlend: gl.getUniformLocation(prog, "u_staticBlend"),
        u_motionBlend: gl.getUniformLocation(prog, "u_motionBlend"),
        u_tex: gl.getUniformLocation(blitProg, "u_tex"),
      };

      const allocPing = (w, h) => {
        for (const t of ping) {
          gl.bindTexture(gl.TEXTURE_2D, t);
          gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
        }
        texW = w;
        texH = h;
        hasPrev = false;
      };

      const bindQuad = (p, loc) => {
        gl.useProgram(p);
        gl.bindBuffer(gl.ARRAY_BUFFER, buf);
        gl.enableVertexAttribArray(loc);
        gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
      };

      return {
        mode: "webgl2",
        isContextLost: () => contextLost,
        draw(source) {
          if (contextLost) return false;
          const w = source && (source.videoWidth || source.naturalWidth || source.width || 0);
          const h = source && (source.videoHeight || source.naturalHeight || source.height || 0);
          if (!w || !h) return false;
          if (canvas.width !== w || canvas.height !== h) {
            canvas.width = w;
            canvas.height = h;
          }
          if (texW !== w || texH !== h) allocPing(w, h);

          gl.activeTexture(gl.TEXTURE0);
          gl.bindTexture(gl.TEXTURE_2D, srcTex);
          gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, source);

          const dstIdx = 1 - pingIdx;
          gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
          gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, ping[dstIdx], 0);
          gl.viewport(0, 0, w, h);

          bindQuad(prog, locs.progPos);
          gl.activeTexture(gl.TEXTURE1);
          gl.bindTexture(gl.TEXTURE_2D, ping[pingIdx]);
          gl.uniform1i(locs.u_cur, 0);
          gl.uniform1i(locs.u_prev, 1);
          gl.uniform1f(locs.u_hasPrev, hasPrev ? 1.0 : 0.0);
          gl.uniform1f(locs.u_diffLow, diffLow);
          gl.uniform1f(locs.u_diffHigh, diffHigh);
          gl.uniform1f(locs.u_staticBlend, staticBlend);
          gl.uniform1f(locs.u_motionBlend, motionBlend);
          gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);

          gl.bindFramebuffer(gl.FRAMEBUFFER, null);
          gl.viewport(0, 0, w, h);
          bindQuad(blitProg, locs.blitPos);
          gl.activeTexture(gl.TEXTURE0);
          gl.bindTexture(gl.TEXTURE_2D, ping[dstIdx]);
          gl.uniform1i(locs.u_tex, 0);
          gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);

          pingIdx = dstIdx;
          hasPrev = true;
          return true;
        },
        reset() {
          hasPrev = false;
        },
        dispose() {
          hasPrev = false;
          if (typeof canvas.removeEventListener === "function") {
            canvas.removeEventListener("webglcontextlost", onContextLost);
          }
          gl.deleteBuffer(buf);
          gl.deleteTexture(srcTex);
          gl.deleteTexture(ping[0]);
          gl.deleteTexture(ping[1]);
          gl.deleteFramebuffer(fbo);
          gl.deleteProgram(prog);
          gl.deleteProgram(blitProg);
        },
      };
    }
  }

  // 2D fallback
  const ctx = canvas.getContext ? canvas.getContext("2d", { willReadFrequently: true }) : null;
  let prevData = null;
  return {
    mode: "2d",
    draw(source) {
      if (!ctx) return false;
      const w = source && (source.videoWidth || source.naturalWidth || source.width || 0);
      const h = source && (source.videoHeight || source.naturalHeight || source.height || 0);
      if (!w || !h) return false;
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
        prevData = null;
      }
      ctx.drawImage(source, 0, 0, w, h);
      const img = ctx.getImageData(0, 0, w, h);
      if (prevData && prevData.length === img.data.length) {
        adaptiveTemporalBlend(img.data, prevData, { diffLow, diffHigh, staticBlend, motionBlend });
        ctx.putImageData(img, 0, 0);
      }
      prevData = new Uint8ClampedArray(img.data);
      return true;
    },
    reset() {
      prevData = null;
    },
    dispose() {
      prevData = null;
    },
  };
}
