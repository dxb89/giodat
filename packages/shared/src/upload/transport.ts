// Moves bytes to object storage on presigned URLs. XMLHttpRequest because it
// reports upload progress (fetch doesn't, reliably). Injected into the queue,
// so tests use a fake.

export class TransportError extends Error {
  constructor(
    public readonly status: number, // 0 = network error / aborted
    message: string,
    public readonly aborted = false,
  ) {
    super(message);
    this.name = "TransportError";
  }

  /** Worth retrying: network errors, throttling, server errors. */
  get retryable(): boolean {
    return !this.aborted && (this.status === 0 || this.status === 429 || this.status >= 500);
  }

  /** Presigned URL expired or signature no longer valid: re-sign and retry. */
  get expired(): boolean {
    return this.status === 403;
  }
}

export type SendOptions = { onProgress?: (loaded: number) => void; signal?: AbortSignal };

export interface Transport {
  /** multipart/form-data POST (S3 POST policy): fields first, file last. */
  postForm(url: string, fields: Record<string, string>, body: Blob, opts?: SendOptions): Promise<void>;
  /** Raw PUT (presigned PUT or multipart part). */
  put(url: string, body: Blob, headers?: Record<string, string>, opts?: SendOptions): Promise<void>;
}

function send(method: string, url: string, body: Blob | FormData, headers: Record<string, string>,
  opts: SendOptions = {}): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(method, url);
    for (const [k, v] of Object.entries(headers)) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => opts.onProgress?.(e.loaded);
    xhr.onload = () =>
      xhr.status >= 200 && xhr.status < 300
        ? resolve()
        : reject(new TransportError(xhr.status, `storage responded ${xhr.status}`));
    xhr.onerror = () => reject(new TransportError(0, "network error"));
    xhr.ontimeout = () => reject(new TransportError(0, "timed out"));
    xhr.onabort = () => reject(new TransportError(0, "aborted", true));
    if (opts.signal) {
      if (opts.signal.aborted) return xhr.abort();
      opts.signal.addEventListener("abort", () => xhr.abort(), { once: true });
    }
    xhr.send(body);
  });
}

export const xhrTransport: Transport = {
  postForm(url, fields, body, opts) {
    const form = new FormData();
    for (const [k, v] of Object.entries(fields)) form.append(k, v);
    form.append("file", body); // must be the last field
    return send("POST", url, form, {}, opts);
  },
  put(url, body, headers = {}, opts) {
    return send("PUT", url, body, headers, opts);
  },
};
