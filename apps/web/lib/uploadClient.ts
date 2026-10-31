// Browser-side UploadApi backed by server actions (tokens stay on the server).
import {
  batchStatus, cancelUpload, completeUpload, initUpload, newVersion, uploadStatus,
} from "@/app/actions";
import { unwrap, type UploadApi } from "@searchsvc/shared/upload";

export const uploadApi: UploadApi = {
  init: async (meta, key) => unwrap(await initUpload(meta, key)),
  newVersion: async (fileId, meta, key, ifMatch) => unwrap(await newVersion(fileId, meta, key, ifMatch)),
  status: async (fileId) => unwrap(await uploadStatus(fileId)),
  batchStatus: async (ids) => unwrap(await batchStatus(ids)),
  complete: async (fileId) => unwrap(await completeUpload(fileId)),
  cancel: async (fileId) => unwrap(await cancelUpload(fileId)),
};

/** SHA-256 in a Web Worker so hashing big files never freezes the page. */
export function hashInWorker(file: Blob, onProgress: (fraction: number) => void): Promise<string> {
  if (typeof Worker === "undefined") {
    return import("@searchsvc/shared/upload").then((m) => m.sha256Hex(file, onProgress));
  }
  return new Promise((resolve, reject) => {
    const worker = new Worker(new URL("./hash.worker.ts", import.meta.url), { type: "module" });
    worker.onmessage = (e: MessageEvent<{ progress?: number; hex?: string; error?: string }>) => {
      if (e.data.progress !== undefined) onProgress(e.data.progress);
      if (e.data.hex) {
        resolve(e.data.hex);
        worker.terminate();
      }
      if (e.data.error) {
        reject(new Error(e.data.error));
        worker.terminate();
      }
    };
    worker.onerror = (e) => {
      reject(new Error(e.message));
      worker.terminate();
    };
    worker.postMessage(file);
  });
}
