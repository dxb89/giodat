// SHA-256 of a Blob/File. Web Crypto (one-shot) up to WEB_CRYPTO_MAX_BYTES;
// beyond that, incremental hashing with hash-wasm (optional dependency) so
// huge files never need to sit in memory at once. Run it in a Web Worker in
// the browser to keep the UI responsive (see apps/web/lib/hash.worker.ts).

export const WEB_CRYPTO_MAX_BYTES = 64 * 1024 * 1024;
const CHUNK = 4 * 1024 * 1024;

function toHex(buf: ArrayBuffer): string {
  return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");
}

export async function sha256Hex(blob: Blob, onProgress?: (fraction: number) => void): Promise<string> {
  if (blob.size <= WEB_CRYPTO_MAX_BYTES) {
    const digest = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
    onProgress?.(1);
    return toHex(digest);
  }
  const { createSHA256 } = await import("hash-wasm");
  const hasher = await createSHA256();
  hasher.init();
  for (let offset = 0; offset < blob.size; offset += CHUNK) {
    const slice = new Uint8Array(await blob.slice(offset, offset + CHUNK).arrayBuffer());
    hasher.update(slice);
    onProgress?.(Math.min(1, (offset + slice.length) / blob.size));
  }
  return hasher.digest("hex");
}
