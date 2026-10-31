/// <reference lib="webworker" />
import { sha256Hex } from "@searchsvc/shared/upload";

self.onmessage = async (e: MessageEvent<Blob>) => {
  try {
    const hex = await sha256Hex(e.data, (progress) => self.postMessage({ progress }));
    self.postMessage({ hex });
  } catch (err) {
    self.postMessage({ error: (err as Error).message });
  }
};
