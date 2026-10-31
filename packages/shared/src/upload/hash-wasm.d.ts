// Minimal typing for the optional `hash-wasm` dependency (used only for files > 64 MB).
declare module "hash-wasm" {
  interface IHasher {
    init(): IHasher;
    update(data: Uint8Array | string): IHasher;
    digest(outputType?: "hex"): string;
  }
  export function createSHA256(): Promise<IHasher>;
}
