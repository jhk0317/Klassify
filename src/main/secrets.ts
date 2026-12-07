// Keys at rest: only Electron safeStorage ciphertext (OS keychain backed), base64 in one JSON file owned by main.
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "fs";
import { dirname } from "path";

export interface Crypto {
  isEncryptionAvailable(): boolean;
  encryptString(s: string): Buffer;
  decryptString(b: Buffer): string;
}

export class KeychainUnavailable extends Error {
  constructor() {
    super("keychain_unavailable");
  }
}

export class SecretStore {
  private data: Record<string, string>;

  constructor(private filePath: string, private crypto: Crypto) {
    this.data = existsSync(filePath) ? JSON.parse(readFileSync(filePath, "utf8")) : {};
  }

  set(name: string, value: string | null): void {
    if (value) {
      if (!this.crypto.isEncryptionAvailable()) throw new KeychainUnavailable();
      this.data[name] = this.crypto.encryptString(value).toString("base64");
    } else {
      delete this.data[name];
    }
    mkdirSync(dirname(this.filePath), { recursive: true });
    const tmp = `${this.filePath}.tmp`;
    writeFileSync(tmp, JSON.stringify(this.data), { mode: 0o600 });
    renameSync(tmp, this.filePath);
  }

  get(name: string): string | undefined {
    const v = this.data[name];
    return v === undefined ? undefined : this.crypto.decryptString(Buffer.from(v, "base64"));
  }

  has(name: string): boolean {
    return name in this.data;
  }

  names(): string[] {
    return Object.keys(this.data).sort();
  }
}
