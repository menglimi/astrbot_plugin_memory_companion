/* ============================================================
   记忆面板 · 历史聊天大文件分片上传与纯 JS SHA-256 兜底（零依赖 UMD）
   - <= 4 MiB 文件走轻量直传
   - > 4 MiB 文件自动切换 init / chunk (<= 3 MiB raw) / complete / abort
   - Secure Context 优先走 Web Crypto SHA-256，局域网非 HTTPS 自动无感回退纯 JS SHA-256
   ============================================================ */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.MemoryChatImportUploader = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : this, function (globalRoot) {
  "use strict";

  const CHUNK_THRESHOLD_BYTES = 4 * 1024 * 1024;
  const DEFAULT_CHUNK_BYTES = 3 * 1024 * 1024;
  const MAX_CHUNK_BYTES = 4 * 1024 * 1024;
  const DEFAULT_MAX_UPLOAD_MB = 32;
  const SUPPORTED_EXTENSIONS = [".txt", ".log", ".md", ".json"];
  const DEFAULT_RETRY_DELAYS = [0, 800, 2000];

  // FIPS 180-4 SHA-256 round constants (first 32 bits of fractional parts of cube roots of first 64 primes)
  const SHA256_K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);

  const HEX_CHARS = "0123456789abcdef";
  const BASE64_TABLE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

  function toUint8Array(input) {
    if (input instanceof Uint8Array) return input;
    if (input instanceof ArrayBuffer) return new Uint8Array(input);
    if (ArrayBuffer.isView(input)) {
      return new Uint8Array(input.buffer, input.byteOffset, input.byteLength);
    }
    if (typeof input === "string") {
      if (typeof TextEncoder === "function") {
        return new TextEncoder().encode(input);
      }
      const utf8 = unescape(encodeURIComponent(input));
      const out = new Uint8Array(utf8.length);
      for (let i = 0; i < utf8.length; i += 1) out[i] = utf8.charCodeAt(i);
      return out;
    }
    throw new TypeError("Unsupported input type for SHA-256");
  }

  function bytesToHex(bytes) {
    let out = "";
    for (let i = 0; i < bytes.length; i += 1) {
      const b = bytes[i];
      out += HEX_CHARS[(b >>> 4) & 0x0f] + HEX_CHARS[b & 0x0f];
    }
    return out;
  }

  /**
   * Incremental FIPS 180-4 SHA-256 hasher in pure JavaScript.
   * Safe for multi-hundred-MiB streaming inputs without holding the full buffer in RAM.
   */
  function createSha256() {
    let h0 = 0x6a09e667;
    let h1 = 0xbb67ae85;
    let h2 = 0x3c6ef372;
    let h3 = 0xa54ff53a;
    let h4 = 0x510e527f;
    let h5 = 0x9b05688c;
    let h6 = 0x1f83d9ab;
    let h7 = 0x5be0cd19;

    const block = new Uint8Array(64);
    const w = new Uint32Array(64);
    let blockLen = 0;
    let totalBytes = 0;
    let finalized = false;

    function compress(buf, offset) {
      for (let i = 0; i < 16; i += 1) {
        const j = offset + i * 4;
        w[i] =
          ((buf[j] << 24) |
            (buf[j + 1] << 16) |
            (buf[j + 2] << 8) |
            buf[j + 3]) >>>
          0;
      }
      for (let i = 16; i < 64; i += 1) {
        const w15 = w[i - 15];
        const w2 = w[i - 2];
        const s0 = ((w15 >>> 7) | (w15 << 25)) ^ ((w15 >>> 18) | (w15 << 14)) ^ (w15 >>> 3);
        const s1 = ((w2 >>> 17) | (w2 << 15)) ^ ((w2 >>> 19) | (w2 << 13)) ^ (w2 >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }

      let a = h0;
      let b = h1;
      let c = h2;
      let d = h3;
      let e = h4;
      let f = h5;
      let g = h6;
      let h = h7;

      for (let i = 0; i < 64; i += 1) {
        const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
        const ch = (e & f) ^ (~e & g);
        const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
        const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const temp2 = (S0 + maj) >>> 0;

        h = g;
        g = f;
        f = e;
        e = (d + temp1) >>> 0;
        d = c;
        c = b;
        b = a;
        a = (temp1 + temp2) >>> 0;
      }

      h0 = (h0 + a) >>> 0;
      h1 = (h1 + b) >>> 0;
      h2 = (h2 + c) >>> 0;
      h3 = (h3 + d) >>> 0;
      h4 = (h4 + e) >>> 0;
      h5 = (h5 + f) >>> 0;
      h6 = (h6 + g) >>> 0;
      h7 = (h7 + h) >>> 0;
    }

    function update(input) {
      if (finalized) throw new Error("SHA-256 hasher already finalized");
      const bytes = toUint8Array(input);
      const len = bytes.length;
      if (len === 0) return api;
      totalBytes += len;
      let offset = 0;

      if (blockLen > 0) {
        const take = Math.min(64 - blockLen, len);
        block.set(bytes.subarray(0, take), blockLen);
        blockLen += take;
        offset += take;
        if (blockLen === 64) {
          compress(block, 0);
          blockLen = 0;
        }
      }

      while (offset + 64 <= len) {
        compress(bytes, offset);
        offset += 64;
      }

      if (offset < len) {
        block.set(bytes.subarray(offset), 0);
        blockLen = len - offset;
      }
      return api;
    }

    function digestBytes() {
      if (!finalized) {
        finalized = true;
        block[blockLen++] = 0x80;
        if (blockLen > 56) {
          block.fill(0, blockLen, 64);
          compress(block, 0);
          blockLen = 0;
        }
        block.fill(0, blockLen, 56);

        const bitLenHi = Math.floor(totalBytes / 0x20000000) >>> 0;
        const bitLenLo = (totalBytes << 3) >>> 0;
        block[56] = (bitLenHi >>> 24) & 0xff;
        block[57] = (bitLenHi >>> 16) & 0xff;
        block[58] = (bitLenHi >>> 8) & 0xff;
        block[59] = bitLenHi & 0xff;
        block[60] = (bitLenLo >>> 24) & 0xff;
        block[61] = (bitLenLo >>> 16) & 0xff;
        block[62] = (bitLenLo >>> 8) & 0xff;
        block[63] = bitLenLo & 0xff;
        compress(block, 0);
      }

      const out = new Uint8Array(32);
      const words = [h0, h1, h2, h3, h4, h5, h6, h7];
      for (let i = 0; i < 8; i += 1) {
        const v = words[i];
        out[i * 4] = (v >>> 24) & 0xff;
        out[i * 4 + 1] = (v >>> 16) & 0xff;
        out[i * 4 + 2] = (v >>> 8) & 0xff;
        out[i * 4 + 3] = v & 0xff;
      }
      return out;
    }

    function digestHex() {
      return bytesToHex(digestBytes());
    }

    const api = { update, digestBytes, digestHex };
    return api;
  }

  function sha256PureHex(input) {
    return createSha256().update(input).digestHex();
  }

  function hasWebCryptoSha256(cryptoObj) {
    const c = cryptoObj !== undefined ? cryptoObj : (globalRoot && globalRoot.crypto);
    return Boolean(c && c.subtle && typeof c.subtle.digest === "function");
  }

  async function sha256Hex(input, options) {
    const opts = options && typeof options === "object" ? options : {};
    const bytes = toUint8Array(input);
    const cryptoObj = opts.cryptoObj !== undefined ? opts.cryptoObj : (globalRoot && globalRoot.crypto);
    if (!opts.forcePureJs && hasWebCryptoSha256(cryptoObj)) {
      try {
        const view =
          bytes.byteOffset === 0 && bytes.byteLength === bytes.buffer.byteLength
            ? bytes.buffer
            : bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
        const digest = await cryptoObj.subtle.digest("SHA-256", view);
        return bytesToHex(new Uint8Array(digest));
      } catch (_err) {
        // Fall through to pure-JS implementation when Web Crypto is blocked in insecure LAN contexts.
      }
    }
    return sha256PureHex(bytes);
  }

  function bytesToBase64(input) {
    const bytes = toUint8Array(input);
    if (bytes.length === 0) return "";
    if (typeof btoa === "function") {
      const sliceSize = 0x8000;
      const chunks = [];
      for (let i = 0; i < bytes.length; i += sliceSize) {
        const sub = bytes.subarray(i, Math.min(i + sliceSize, bytes.length));
        chunks.push(String.fromCharCode.apply(null, sub));
      }
      return btoa(chunks.join(""));
    }
    let out = "";
    let i = 0;
    for (; i + 2 < bytes.length; i += 3) {
      const triplet = (bytes[i] << 16) | (bytes[i + 1] << 8) | bytes[i + 2];
      out +=
        BASE64_TABLE[(triplet >>> 18) & 63] +
        BASE64_TABLE[(triplet >>> 12) & 63] +
        BASE64_TABLE[(triplet >>> 6) & 63] +
        BASE64_TABLE[triplet & 63];
    }
    const rem = bytes.length - i;
    if (rem === 1) {
      const a = bytes[i];
      out += BASE64_TABLE[(a >>> 2) & 63] + BASE64_TABLE[(a << 4) & 63] + "==";
    } else if (rem === 2) {
      const a = bytes[i];
      const b = bytes[i + 1];
      out +=
        BASE64_TABLE[(a >>> 2) & 63] +
        BASE64_TABLE[((a << 4) | (b >>> 4)) & 63] +
        BASE64_TABLE[(b << 2) & 63] +
        "=";
    }
    return out;
  }

  function createAbortError(message) {
    const err = new Error(message || "上传已取消");
    err.name = "AbortError";
    err.aborted = true;
    return err;
  }

  function isAbortError(error) {
    return Boolean(error && (error.name === "AbortError" || error.aborted === true));
  }

  function getExtension(filename) {
    const clean = String(filename || "").trim();
    const dot = clean.lastIndexOf(".");
    return dot >= 0 ? clean.slice(dot).toLowerCase() : "";
  }

  function validateChatFile(file, maxUploadBytes) {
    if (!file || typeof file !== "object") {
      return { ok: false, error: "请先选择聊天记录文件" };
    }
    const size = Number(file.size || 0);
    if (!Number.isFinite(size) || size <= 0) {
      return { ok: false, error: "所选文件为空，请重新选择" };
    }
    const ext = getExtension(file.name);
    if (!SUPPORTED_EXTENSIONS.includes(ext)) {
      return {
        ok: false,
        error: "仅支持 TXT、LOG、Markdown、QQChatExporter JSON 或 Telegram Desktop result.json 文件",
      };
    }
    const limit = Number(maxUploadBytes) > 0 ? Number(maxUploadBytes) : DEFAULT_MAX_UPLOAD_MB * 1024 * 1024;
    if (size > limit) {
      const limitMb = Math.max(1, Math.round(limit / (1024 * 1024)));
      const fileMb = (size / (1024 * 1024)).toFixed(2);
      return {
        ok: false,
        error:
          "文件体积（" +
          fileMb +
          " MiB）超过当前上限 " +
          limitMb +
          " MiB；可在「设置 → 历史聊天导入」中调大单文件上限（最大 128 MiB），或使用下方本地白名单直读",
      };
    }
    return { ok: true, error: "" };
  }

  async function readSliceBytes(file, start, end) {
    const slice = typeof file.slice === "function" ? file.slice(start, end) : file;
    if (slice && typeof slice.arrayBuffer === "function") {
      return new Uint8Array(await slice.arrayBuffer());
    }
    if (slice instanceof Uint8Array) return slice;
    if (slice instanceof ArrayBuffer) return new Uint8Array(slice);
    throw new Error("当前环境不支持读取文件分片");
  }

  function delayWithAbort(ms, signal) {
    if (ms <= 0) return Promise.resolve();
    return new Promise((resolve, reject) => {
      if (signal && signal.aborted) {
        reject(createAbortError());
        return;
      }
      const timer = setTimeout(() => {
        if (signal && onAbort) signal.removeEventListener("abort", onAbort);
        resolve();
      }, ms);
      function onAbort() {
        clearTimeout(timer);
        reject(createAbortError());
      }
      if (signal) signal.addEventListener("abort", onAbort, { once: true });
    });
  }

  function isNonRetryableClientError(error) {
    const status = error && Number(error.status);
    if (!Number.isFinite(status)) return false;
    return status >= 400 && status < 500 && status !== 408 && status !== 429;
  }

  function formatMiB(bytes) {
    const value = Number(bytes || 0);
    if (!Number.isFinite(value) || value <= 0) return "0.00";
    return (value / (1024 * 1024)).toFixed(2);
  }

  /**
   * Automatically routes <= 4 MiB files to direct upload and > 4 MiB files to
   * chunked upload (init -> chunk <= 3 MiB raw -> complete / abort) with
   * streaming SHA-256 verification and AbortSignal cancellation.
   */
  async function uploadChatFile(options) {
    const opts = options && typeof options === "object" ? options : {};
    const file = opts.file;
    const config = opts.config && typeof opts.config === "object" ? opts.config : {};
    const transport = opts.transport && typeof opts.transport === "object" ? opts.transport : {};
    const onProgress = typeof opts.onProgress === "function" ? opts.onProgress : function () {};
    const signal = opts.signal || null;
    const baseYear = Number(opts.baseYear || 0) || 0;
    const chatId = String(opts.chatId || "").trim();
    const retryDelays = Array.isArray(opts.retryDelays) ? opts.retryDelays : DEFAULT_RETRY_DELAYS;
    const cryptoObj = opts.cryptoObj;

    const maxUploadBytes = Number(config.max_upload_bytes) > 0
      ? Number(config.max_upload_bytes)
      : DEFAULT_MAX_UPLOAD_MB * 1024 * 1024;
    const chunkThresholdBytes = Number(config.chunk_threshold_bytes) > 0
      ? Number(config.chunk_threshold_bytes)
      : CHUNK_THRESHOLD_BYTES;
    const requestedChunkBytes = Math.min(
      MAX_CHUNK_BYTES,
      Number(config.default_chunk_bytes) > 0 ? Number(config.default_chunk_bytes) : DEFAULT_CHUNK_BYTES
    );

    const check = validateChatFile(file, maxUploadBytes);
    if (!check.ok) throw new Error(check.error);
    if (signal && signal.aborted) throw createAbortError();

    const totalBytes = Number(file.size);

    // Lightweight direct upload for files <= 4 MiB
    if (totalBytes <= chunkThresholdBytes) {
      onProgress({
        mode: "direct",
        phase: "uploading",
        percent: 25,
        uploadedBytes: 0,
        totalBytes,
        chunkIndex: 0,
        totalChunks: 1,
      });
      const rawBytes = await readSliceBytes(file, 0, totalBytes);
      if (signal && signal.aborted) throw createAbortError();
      const result = await transport.directUpload({
        filename: file.name,
        content_base64: bytesToBase64(rawBytes),
        base_year: baseYear,
        chat_id: chatId,
      });
      onProgress({
        mode: "direct",
        phase: "done",
        percent: 100,
        uploadedBytes: totalBytes,
        totalBytes,
        chunkIndex: 1,
        totalChunks: 1,
      });
      return result;
    }

    // Chunked streaming upload for files > 4 MiB
    let sessionId = "";
    let completed = false;
    const usedPureJsFallback = !hasWebCryptoSha256(cryptoObj);

    try {
      onProgress({
        mode: "chunked",
        phase: "init",
        percent: 0,
        uploadedBytes: 0,
        totalBytes,
        chunkIndex: 0,
        totalChunks: Math.ceil(totalBytes / requestedChunkBytes),
        usedPureJsFallback,
      });

      const initRes = await transport.initUpload({
        filename: file.name,
        total_bytes: totalBytes,
        chunk_size: requestedChunkBytes,
        base_year: baseYear,
        chat_id: chatId,
      });
      sessionId = String((initRes && initRes.session_id) || "").trim();
      if (!sessionId) throw new Error("服务端未返回有效的分片上传会话 ID");

      const chunkSize = Math.min(
        MAX_CHUNK_BYTES,
        Number(initRes.chunk_size) > 0 ? Number(initRes.chunk_size) : requestedChunkBytes
      );
      const totalChunks = Math.max(1, Number(initRes.total_chunks) || Math.ceil(totalBytes / chunkSize));
      const fullHasher = createSha256();

      for (let index = 0; index < totalChunks; index += 1) {
        if (signal && signal.aborted) throw createAbortError();
        const start = index * chunkSize;
        const end = Math.min(totalBytes, start + chunkSize);
        const chunkBytes = await readSliceBytes(file, start, end);
        if (signal && signal.aborted) throw createAbortError();

        fullHasher.update(chunkBytes);
        const chunkSha = await sha256Hex(chunkBytes, { cryptoObj });
        const chunkBase64 = bytesToBase64(chunkBytes);

        let lastError = null;
        for (let attempt = 0; attempt <= retryDelays.length; attempt += 1) {
          if (signal && signal.aborted) throw createAbortError();
          try {
            await transport.uploadChunk({
              session_id: sessionId,
              chunk_index: index,
              chunk_base64: chunkBase64,
              chunk_sha256: chunkSha,
            });
            lastError = null;
            break;
          } catch (error) {
            lastError = error;
            if (isAbortError(error) || isNonRetryableClientError(error) || attempt >= retryDelays.length) {
              throw error;
            }
            await delayWithAbort(retryDelays[attempt], signal);
          }
        }
        if (lastError) throw lastError;

        const uploadedBytes = end;
        const percent = Math.min(99, Math.max(1, Math.round((uploadedBytes / totalBytes) * 100)));
        onProgress({
          mode: "chunked",
          phase: "uploading",
          percent,
          uploadedBytes,
          totalBytes,
          chunkIndex: index + 1,
          totalChunks,
          usedPureJsFallback,
        });
      }

      if (signal && signal.aborted) throw createAbortError();
      const fileSha256 = fullHasher.digestHex();
      onProgress({
        mode: "chunked",
        phase: "completing",
        percent: 99,
        uploadedBytes: totalBytes,
        totalBytes,
        chunkIndex: totalChunks,
        totalChunks,
        usedPureJsFallback,
      });

      const result = await transport.completeUpload({
        session_id: sessionId,
        file_sha256: fileSha256,
        base_year: baseYear,
        chat_id: chatId,
      });
      completed = true;
      onProgress({
        mode: "chunked",
        phase: "done",
        percent: 100,
        uploadedBytes: totalBytes,
        totalBytes,
        chunkIndex: totalChunks,
        totalChunks,
        usedPureJsFallback,
      });
      return result;
    } catch (error) {
      if (sessionId && !completed && typeof transport.abortUpload === "function") {
        try {
          await transport.abortUpload({ session_id: sessionId });
        } catch (_abortErr) {
          // Best-effort cleanup of temp chunk directory on server.
        }
      }
      throw error;
    }
  }

  return {
    CHUNK_THRESHOLD_BYTES,
    DEFAULT_CHUNK_BYTES,
    MAX_CHUNK_BYTES,
    DEFAULT_MAX_UPLOAD_MB,
    SUPPORTED_EXTENSIONS,
    createSha256,
    sha256PureHex,
    sha256Hex,
    hasWebCryptoSha256,
    bytesToBase64,
    validateChatFile,
    formatMiB,
    isAbortError,
    uploadChatFile,
  };
});
