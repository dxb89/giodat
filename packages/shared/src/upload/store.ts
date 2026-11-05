// Remembers in-progress uploads so they can resume after a reload or a
// dropped connection. Keyed by local file fingerprint + content hash.

export type ResumeRecord = { fileId: string; version: number; sha256: string; savedAt: number };

export interface ResumeStore {
  get(key: string): Promise<ResumeRecord | undefined>;
  put(key: string, rec: ResumeRecord): Promise<void>;
  delete(key: string): Promise<void>;
}

export class MemoryResumeStore implements ResumeStore {
  private data = new Map<string, ResumeRecord>();
  async get(key: string): Promise<ResumeRecord | undefined> {
    return this.data.get(key);
  }
  async put(key: string, rec: ResumeRecord): Promise<void> {
    this.data.set(key, rec);
  }
  async delete(key: string): Promise<void> {
    this.data.delete(key);
  }
}

const MAX_AGE_MS = 24 * 3600 * 1000; // server-side pending uploads expire after 24 h

export class IndexedDbResumeStore implements ResumeStore {
  private db: Promise<IDBDatabase>;

  constructor(name = "giodat-uploads") {  // holds browsers' resumable uploads: a new name starts empty
    this.db = new Promise((resolve, reject) => {
      const req = indexedDB.open(name, 1);
      req.onupgradeneeded = () => req.result.createObjectStore("resume");
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error ?? new Error("IndexedDB open failed"));
    });
  }

  private async tx<T>(mode: IDBTransactionMode, fn: (s: IDBObjectStore) => IDBRequest<T>): Promise<T> {
    const db = await this.db;
    return new Promise((resolve, reject) => {
      const req = fn(db.transaction("resume", mode).objectStore("resume"));
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error ?? new Error("IndexedDB request failed"));
    });
  }

  async get(key: string): Promise<ResumeRecord | undefined> {
    const rec = (await this.tx("readonly", (s) => s.get(key))) as ResumeRecord | undefined;
    if (rec && Date.now() - rec.savedAt > MAX_AGE_MS) {
      await this.delete(key);
      return undefined;
    }
    return rec;
  }

  async put(key: string, rec: ResumeRecord): Promise<void> {
    await this.tx("readwrite", (s) => s.put(rec, key));
  }

  async delete(key: string): Promise<void> {
    await this.tx("readwrite", (s) => s.delete(key));
  }
}
