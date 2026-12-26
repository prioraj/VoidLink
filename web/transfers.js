/* Chunked, SHA-256 verified, resumable transfer manager for MyPC Remote.
 * Uses IndexedDB staging for downloads so large files never fill tab RAM.
 * Developed by PRxVoidBorn.
 */
(function () {
  "use strict";

  const CHUNK_SIZE = 1024 * 1024; // 1 MiB
  const MAX_CONCURRENT = 2;
  const DB_NAME = "mypc_remote_agy_staging";
  const STORE_NAME = "chunks";

  async function sha256Hex(buffer) {
    const hash = await crypto.subtle.digest("SHA-256", buffer);
    return Array.from(new Uint8Array(hash))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
  }

  function makeUploadId(fileName, fileSize, lastModified) {
    const raw = `${fileName}|${fileSize}|${lastModified}`;
    let h1 = 0x811c9dc5;
    let h2 = 0xdeadbeef;
    for (let i = 0; i < raw.length; i++) {
      const c = raw.charCodeAt(i);
      h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0;
      h2 = Math.imul(h2 ^ c, 0x85ebca6b) >>> 0;
    }
    return (h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0")).repeat(2);
  }

  function formatBytes(n) {
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function openStagingDb() {
    return new Promise((resolve, reject) => {
      if (!window.indexedDB) {
        reject(new Error("IndexedDB unavailable"));
        return;
      }
      const req = indexedDB.open(DB_NAME, 1);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME);
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function idbPut(db, key, value) {
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put(value, key);
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  }

  async function idbGet(db, key) {
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).get(key);
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function idbDeletePrefix(db, prefix) {
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      const store = tx.objectStore(STORE_NAME);
      const req = store.openCursor();
      req.onsuccess = () => {
        const cursor = req.result;
        if (!cursor) return;
        if (String(cursor.key).startsWith(prefix)) cursor.delete();
        cursor.continue();
      };
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  }

  function bufferToBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    return btoa(binary);
  }

  function promptNativeSave(filename, mime) {
    return new Promise((resolve) => {
      if (!window.MyPCNative || typeof window.MyPCNative.beginNativeSave !== "function") {
        resolve(false);
        return;
      }
      window.__mypcNativeSaveReady = (ok) => {
        window.__mypcNativeSaveReady = null;
        resolve(!!ok);
      };
      window.MyPCNative.beginNativeSave(filename, mime || "application/octet-stream");
    });
  }

  class TransferManager {
    constructor(onUpdate, onComplete) {
      this.jobs = [];
      this.active = 0;
      this.onUpdate = onUpdate || (() => {});
      this.onComplete = onComplete || (() => {});
    }

    enqueueUpload(file, folderPath) {
      const relPath = folderPath ? `${folderPath}/${file.name}` : file.name;
      const uploadId = makeUploadId(relPath, file.size, file.lastModified);
      const job = {
        id: uploadId,
        direction: "upload",
        name: file.name,
        relPath,
        file,
        size: file.size,
        done: 0,
        status: "pending",
        speedBps: 0,
        etaSec: null,
        error: "",
        paused: false,
        cancelled: false,
      };
      this.jobs.unshift(job);
      this.onUpdate(this.jobs);
      this._pump();
      return job;
    }

    enqueueDownload(entry) {
      const job = {
        id: `dl-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
        direction: "download",
        name: entry.name,
        relPath: entry.path,
        size: entry.size,
        done: 0,
        status: "pending",
        speedBps: 0,
        etaSec: null,
        error: "",
        paused: false,
        cancelled: false,
      };
      this.jobs.unshift(job);
      this.onUpdate(this.jobs);
      this._pump();
      return job;
    }

    togglePause(jobId) {
      const job = this.jobs.find((j) => j.id === jobId);
      if (!job || job.status === "completed") return;
      job.paused = !job.paused;
      if (!job.paused && job.status === "paused") {
        job.status = "pending";
        this._pump();
      } else if (job.paused) {
        job.status = "paused";
      }
      this.onUpdate(this.jobs);
    }

    retry(jobId) {
      const job = this.jobs.find((j) => j.id === jobId);
      if (!job || job.status === "completed") return;
      job.error = "";
      job.cancelled = false;
      job.paused = false;
      job.status = "pending";
      this.onUpdate(this.jobs);
      this._pump();
    }

    async cancel(jobId) {
      const job = this.jobs.find((j) => j.id === jobId);
      if (!job) return;
      job.cancelled = true;
      job.status = "cancelled";
      if (job.direction === "upload") {
        fetch(`/v2/file?op=cancel&upload_id=${encodeURIComponent(job.id)}`, { method: "POST" }).catch(() => {});
      }
      this.onUpdate(this.jobs);
    }

    _pump() {
      while (this.active < MAX_CONCURRENT) {
        const next = this.jobs.find((j) => j.status === "pending" && !j.paused && !j.cancelled);
        if (!next) break;
        next.status = "active";
        this.active++;
        this.onUpdate(this.jobs);
        const runner = next.direction === "upload" ? this._runUpload(next) : this._runDownload(next);
        runner
          .catch((err) => {
            if (!next.cancelled && !next.paused) {
              next.status = "failed";
              next.error = err.message || String(err);
            }
          })
          .finally(() => {
            this.active--;
            this.onUpdate(this.jobs);
            this._pump();
          });
      }
    }

    async _runUpload(job) {
      const initRes = await fetch(
        `/v2/file?op=init&upload_id=${encodeURIComponent(job.id)}&path=${encodeURIComponent(job.relPath)}&size=${job.size}`,
        { method: "POST" }
      );
      const initData = await initRes.json();
      if (!initRes.ok) throw new Error(initData.error || "Upload init failed");

      let offset = initData.offset || 0;
      job.done = offset;
      const started = performance.now();
      const startOffset = offset;

      while (offset < job.size) {
        if (job.cancelled) return;
        if (job.paused) {
          job.status = "paused";
          return;
        }
        const slice = job.file.slice(offset, offset + CHUNK_SIZE);
        const buf = await slice.arrayBuffer();
        const chunkHash = await sha256Hex(buf);
        const res = await fetch(
          `/v2/file?op=put&upload_id=${encodeURIComponent(job.id)}&offset=${offset}`,
          {
            method: "POST",
            headers: { "X-Chunk-SHA256": chunkHash },
            body: buf,
          }
        );
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "Chunk upload failed");
        offset = data.offset;
        job.done = offset;
        const elapsed = Math.max(0.05, (performance.now() - started) / 1000);
        job.speedBps = (offset - startOffset) / elapsed;
        job.etaSec = job.speedBps > 0 ? Math.ceil((job.size - offset) / job.speedBps) : null;
        this.onUpdate(this.jobs);
      }

      const finRes = await fetch(`/v2/file?op=finish&upload_id=${encodeURIComponent(job.id)}`, { method: "POST" });
      const finData = await finRes.json();
      if (!finRes.ok) throw new Error(finData.error || "Upload finalize failed");
      job.status = "completed";
      job.etaSec = 0;
      this.onComplete(job);
    }

    async _runDownload(job) {
      const useNative = !!(window.MyPCNative && typeof window.MyPCNative.beginNativeSave === "function");
      if (useNative) {
        const picked = await promptNativeSave(job.name, "application/octet-stream");
        if (!picked) {
          job.status = "cancelled";
          this.onUpdate(this.jobs);
          return;
        }
      }

      let db = null;
      const prefix = `${job.id}:`;
      if (!useNative) {
        try { db = await openStagingDb(); } catch (_) { db = null; }
      }
      const chunks = [];
      let offset = 0;
      let idx = 0;
      const started = performance.now();

      try {
        while (offset < job.size || (job.size === 0 && idx === 0)) {
          if (job.cancelled) {
            if (db) await idbDeletePrefix(db, prefix).catch(() => {});
            return;
          }
          if (job.paused) {
            job.status = "paused";
            return;
          }
          const res = await fetch(
            `/v2/file?op=read&path=${encodeURIComponent(job.relPath)}&offset=${offset}&length=${CHUNK_SIZE}`,
            { method: "POST" }
          );
          if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.error || "Download chunk failed");
          }
          const buf = await res.arrayBuffer();
          const expected = res.headers.get("X-Chunk-SHA256") || "";
          const actual = await sha256Hex(buf);
          if (expected && actual.toLowerCase() !== expected.toLowerCase()) {
            throw new Error("Chunk integrity check failed");
          }
          if (useNative) {
            const wrote = window.MyPCNative.writeNativeSaveChunk(bufferToBase64(buf));
            if (!wrote) throw new Error("Could not write to selected phone folder");
          } else if (db) {
            await idbPut(db, `${prefix}${idx}`, buf);
          } else {
            chunks.push(buf);
          }
          offset += buf.byteLength;
          idx++;
          job.done = offset;
          const elapsed = Math.max(0.05, (performance.now() - started) / 1000);
          job.speedBps = offset / elapsed;
          job.etaSec = job.speedBps > 0 ? Math.ceil((job.size - offset) / job.speedBps) : null;
          this.onUpdate(this.jobs);
          if (buf.byteLength === 0) break;
        }
      } finally {
        if (useNative) {
          try { window.MyPCNative.finishNativeSave(); } catch (_) {}
        }
      }

      if (!useNative) {
        const assembled = [];
        if (db) {
          for (let i = 0; i < idx; i++) {
            const part = await idbGet(db, `${prefix}${i}`);
            if (part) assembled.push(part);
          }
          await idbDeletePrefix(db, prefix).catch(() => {});
        } else {
          assembled.push(...chunks);
        }
        const blob = new Blob(assembled, { type: "application/octet-stream" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = job.name;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
      }

      job.status = "completed";
      job.etaSec = 0;
      this.onComplete(job);
    }
  }

  window.MyPCTransfers = { TransferManager, formatBytes };
})();
