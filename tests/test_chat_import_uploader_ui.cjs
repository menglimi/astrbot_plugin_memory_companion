"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const UPLOADER_PATH = path.join(PANEL_DIR, "chat-import-uploader.js");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const APP_CSS_PATH = path.join(PANEL_DIR, "app.css");

const uploader = require(UPLOADER_PATH);

function nodeSha256Hex(buf) {
  return crypto.createHash("sha256").update(buf).digest("hex");
}

function makeFakeFile(name, buffer) {
  const bytes = buffer instanceof Uint8Array ? buffer : Buffer.from(buffer);
  return {
    name,
    size: bytes.byteLength,
    slice(start, end) {
      const sub = bytes.subarray(start, end);
      return {
        async arrayBuffer() {
          return sub.buffer.slice(sub.byteOffset, sub.byteOffset + sub.byteLength);
        },
      };
    },
    async arrayBuffer() {
      return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
    },
  };
}

test("pure-JS SHA-256 matches Node crypto.createHash('sha256') byte-for-byte across edge lengths and streaming chunks", () => {
  const vectors = [
    Buffer.alloc(0),
    Buffer.from("a", "utf8"),
    Buffer.from("abc", "utf8"),
    Buffer.from("我会牢牢记住你 · Telegram Desktop result.json 🌌✨", "utf8"),
    crypto.randomBytes(55),
    crypto.randomBytes(56),
    crypto.randomBytes(57),
    crypto.randomBytes(63),
    crypto.randomBytes(64),
    crypto.randomBytes(65),
    crypto.randomBytes(119),
    crypto.randomBytes(120),
    crypto.randomBytes(128),
    crypto.randomBytes(1024 * 137 + 19),
  ];

  for (const buf of vectors) {
    const expected = nodeSha256Hex(buf);
    // Single-shot pure JS
    assert.equal(uploader.sha256PureHex(new Uint8Array(buf)), expected);

    // Multi-slice incremental streaming pure JS
    const hasher = uploader.createSha256();
    let offset = 0;
    const step = 37;
    while (offset < buf.length) {
      hasher.update(new Uint8Array(buf.subarray(offset, Math.min(buf.length, offset + step))));
      offset += step;
    }
    assert.equal(hasher.digestHex(), expected);
  }
});

test("sha256Hex transparently falls back to pure-JS SHA-256 when crypto.subtle is unavailable (non-HTTPS LAN)", async () => {
  const payload = crypto.randomBytes(4096 + 13);
  const expected = nodeSha256Hex(payload);

  // Simulate LAN HTTP http://192.168.1.10:6185 where window.crypto.subtle is undefined
  assert.equal(uploader.hasWebCryptoSha256({}), false);
  assert.equal(uploader.hasWebCryptoSha256({ subtle: undefined }), false);
  const lanHash = await uploader.sha256Hex(new Uint8Array(payload), { cryptoObj: {} });
  assert.equal(lanHash, expected);

  // Also test when crypto.subtle.digest throws in restricted WebViews
  const throwingCrypto = {
    subtle: {
      async digest() {
        throw new Error("Operation is not supported in insecure context");
      },
    },
  };
  const fallbackHash = await uploader.sha256Hex(new Uint8Array(payload), { cryptoObj: throwingCrypto });
  assert.equal(fallbackHash, expected);
});

test("files <= 4 MiB use lightweight direct upload; > 4 MiB automatically switch to chunked upload", async () => {
  const exact4MiB = Buffer.alloc(4 * 1024 * 1024, 0x61);
  let directCalls = 0;
  let initCalls = 0;

  const directRes = await uploader.uploadChatFile({
    file: makeFakeFile("small.txt", exact4MiB),
    baseYear: 2025,
    config: {
      max_upload_bytes: 32 * 1024 * 1024,
      chunk_threshold_bytes: 4 * 1024 * 1024,
      default_chunk_bytes: 3 * 1024 * 1024,
    },
    transport: {
      async directUpload(body) {
        directCalls += 1;
        assert.equal(body.filename, "small.txt");
        assert.equal(body.base_year, 2025);
        assert.equal(Buffer.from(body.content_base64, "base64").length, exact4MiB.length);
        return { upload_id: "chatup_direct" };
      },
      async initUpload() {
        initCalls += 1;
        throw new Error("should not chunk <= 4 MiB");
      },
      async uploadChunk() {
        throw new Error("should not chunk <= 4 MiB");
      },
      async completeUpload() {
        throw new Error("should not chunk <= 4 MiB");
      },
      async abortUpload() {},
    },
  });

  assert.equal(directCalls, 1);
  assert.equal(initCalls, 0);
  assert.equal(directRes.upload_id, "chatup_direct");
});

test("24 MiB file chunked upload passes simulated 16 MiB HTTP 413 host in LAN mode (crypto.subtle undefined) with exact SHA-256", async () => {
  const totalBytes = 24 * 1024 * 1024;
  // Deterministic non-trivial 24 MiB buffer
  const block = crypto.randomBytes(65536);
  const bigBuf = Buffer.allocUnsafe(totalBytes);
  for (let off = 0; off < totalBytes; off += block.length) {
    block.copy(bigBuf, off);
  }
  const expectedFullSha = nodeSha256Hex(bigBuf);

  const receivedChunks = new Map();
  const progressEvents = [];
  let maxRequestBytes = 0;
  const HOST_16_MIB = 16 * 1024 * 1024;

  const assertUnderHostLimit = (body) => {
    const wireLen = Buffer.byteLength(JSON.stringify(body), "utf8");
    if (wireLen > maxRequestBytes) maxRequestBytes = wireLen;
    if (wireLen > HOST_16_MIB) {
      const err = new Error("HTTP 413 Payload Too Large");
      err.status = 413;
      throw err;
    }
  };

  const result = await uploader.uploadChatFile({
    file: makeFakeFile("result.json", bigBuf),
    cryptoObj: {}, // Force pure-JS SHA-256 LAN fallback!
    config: {
      max_upload_bytes: 32 * 1024 * 1024,
      chunk_threshold_bytes: 4 * 1024 * 1024,
      default_chunk_bytes: 3 * 1024 * 1024,
    },
    onProgress(info) {
      progressEvents.push(info);
    },
    transport: {
      async directUpload() {
        throw new Error("24 MiB must never call directUpload");
      },
      async initUpload(body) {
        assertUnderHostLimit(body);
        return {
          session_id: "chunkup_" + "a".repeat(24),
          chunk_size: body.chunk_size,
          total_chunks: Math.ceil(body.total_bytes / body.chunk_size),
        };
      },
      async uploadChunk(body) {
        assertUnderHostLimit(body);
        const raw = Buffer.from(body.chunk_base64, "base64");
        assert.ok(raw.length <= 4 * 1024 * 1024, "every raw chunk must be <= 4 MiB");
        assert.equal(body.chunk_sha256, nodeSha256Hex(raw), "chunk SHA-256 must match Node crypto");
        receivedChunks.set(body.chunk_index, raw);
        return { ok: true };
      },
      async completeUpload(body) {
        assertUnderHostLimit(body);
        assert.equal(body.file_sha256, expectedFullSha, "full-file SHA-256 must match Node crypto");
        const ordered = [];
        for (let i = 0; i < receivedChunks.size; i += 1) {
          ordered.push(receivedChunks.get(i));
        }
        const reassembled = Buffer.concat(ordered);
        assert.equal(reassembled.length, totalBytes);
        assert.equal(nodeSha256Hex(reassembled), expectedFullSha);
        return { upload_id: "chatup_24mib_ok", bytes: reassembled.length };
      },
      async abortUpload() {
        throw new Error("abort must not be called on success");
      },
    },
  });

  assert.equal(result.upload_id, "chatup_24mib_ok");
  assert.equal(receivedChunks.size, 8);
  assert.ok(maxRequestBytes < 4.2 * 1024 * 1024, `expected < 4.2 MiB wire body, got ${maxRequestBytes}`);
  assert.ok(progressEvents.some((e) => e.phase === "uploading" && e.usedPureJsFallback === true));
  assert.equal(progressEvents[progressEvents.length - 1].percent, 100);
});

test("aborting chunked upload mid-flight invokes abortUpload and rejects with AbortError", async () => {
  const buf = Buffer.alloc(6 * 1024 * 1024, 0x42);
  const controller = new AbortController();
  let abortedSid = "";
  let chunksUploaded = 0;

  await assert.rejects(
    async () => {
      await uploader.uploadChatFile({
        file: makeFakeFile("result.json", buf),
        signal: controller.signal,
        cryptoObj: {},
        config: {
          max_upload_bytes: 32 * 1024 * 1024,
          chunk_threshold_bytes: 4 * 1024 * 1024,
          default_chunk_bytes: 2 * 1024 * 1024,
        },
        transport: {
          async directUpload() {
            throw new Error("unexpected");
          },
          async initUpload() {
            return { session_id: "chunkup_" + "b".repeat(24), chunk_size: 2 * 1024 * 1024, total_chunks: 3 };
          },
          async uploadChunk() {
            chunksUploaded += 1;
            if (chunksUploaded === 1) controller.abort();
            return { ok: true };
          },
          async completeUpload() {
            throw new Error("complete must not run after abort");
          },
          async abortUpload(body) {
            abortedSid = body.session_id;
            return { aborted: true };
          },
        },
      });
    },
    (err) => uploader.isAbortError(err)
  );

  assert.equal(chunksUploaded, 1);
  assert.equal(abortedSid, "chunkup_" + "b".repeat(24));
});

test("transient 502 chunk error retries automatically while oversized file fails before upload", async () => {
  const tooBig = makeFakeFile("huge.json", Buffer.alloc(10));
  tooBig.size = 40 * 1024 * 1024;
  await assert.rejects(
    () =>
      uploader.uploadChatFile({
        file: tooBig,
        config: { max_upload_bytes: 32 * 1024 * 1024 },
        transport: {},
      }),
    /超过当前上限 32 MiB/
  );

  const buf = Buffer.alloc(5 * 1024 * 1024, 0x43);
  let attempts = 0;
  const res = await uploader.uploadChatFile({
    file: makeFakeFile("retry.json", buf),
    retryDelays: [0, 5],
    cryptoObj: {},
    config: {
      max_upload_bytes: 32 * 1024 * 1024,
      chunk_threshold_bytes: 4 * 1024 * 1024,
      default_chunk_bytes: 3 * 1024 * 1024,
    },
    transport: {
      async initUpload() {
        return { session_id: "chunkup_" + "c".repeat(24), chunk_size: 3 * 1024 * 1024, total_chunks: 2 };
      },
      async uploadChunk(body) {
        if (body.chunk_index === 0 && attempts === 0) {
          attempts += 1;
          const err = new Error("Bad Gateway");
          err.status = 502;
          throw err;
        }
        return { ok: true };
      },
      async completeUpload() {
        return { upload_id: "chatup_retried" };
      },
      async abortUpload() {},
    },
  });
  assert.equal(attempts, 1);
  assert.equal(res.upload_id, "chatup_retried");
});

test("legacy.html loads chat-import-uploader.js before app.js and new CSS uses only design tokens", () => {
  const html = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
  const uploaderSrc = fs.readFileSync(UPLOADER_PATH, "utf8");
  const appSrc = fs.readFileSync(APP_JS_PATH, "utf8");
  const cssSrc = fs.readFileSync(APP_CSS_PATH, "utf8");

  const upIdx = html.indexOf('src="./chat-import-uploader.js?v=2.6.16-r309"');
  const appIdx = html.indexOf('src="./app.js?v=2.6.16-r309"');
  assert.ok(upIdx > 0 && appIdx > upIdx, "chat-import-uploader.js 必须在 app.js 之前按版本号加载");
  assert.equal(/\b(?:alert|confirm|prompt)\s*\(/.test(uploaderSrc), false, "严禁使用原生弹窗");
  assert.ok(appSrc.includes("window.MemoryChatImportUploader"));
  assert.ok(appSrc.includes('apiPost("/conversation-import/local/preview"'));
  assert.ok(appSrc.includes('apiPost("/conversation-import/telegram/select"'));

  const cssStart = cssSrc.indexOf(".import-progress-card {");
  const cssEnd = cssSrc.indexOf(".tool-block {", cssStart);
  assert.ok(cssStart > 0 && cssEnd > cssStart);
  const addedCss = cssSrc.slice(cssStart, cssEnd);
  assert.deepEqual(addedCss.match(/#[0-9a-fA-F]{3,8}\b/g) || [], [], "新增样式不得硬编码十六进制色值");
  assert.deepEqual(addedCss.match(/\brgba?\s*\(/gi) || [], [], "新增样式不得硬编码 rgb/rgba 字面量");
});
