// @vitest-environment node
import { mkdtempSync, readFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";
import { KeychainUnavailable, SecretStore } from "./secrets";

const xor = (s: Buffer) => Buffer.from(s.map((b) => b ^ 0x5a));
const crypto = {
  isEncryptionAvailable: () => true,
  encryptString: (s: string) => xor(Buffer.from(s, "utf8")),
  decryptString: (b: Buffer) => xor(b).toString("utf8"),
};

const file = () => join(mkdtempSync(join(tmpdir(), "klass-sec-")), "secrets.json");

describe("SecretStore", () => {
  it("round trips and never writes plaintext", () => {
    const path = file();
    const s = new SecretStore(path, crypto);
    s.set("openrouter", "sk-or-very-secret");
    expect(s.get("openrouter")).toBe("sk-or-very-secret");
    expect(readFileSync(path, "utf8")).not.toContain("sk-or-very-secret");
  });

  it("knows what it holds after a reload from disk", () => {
    const path = file();
    new SecretStore(path, crypto).set("lambda", "secret_abc");
    const again = new SecretStore(path, crypto);
    expect(again.has("lambda")).toBe(true);
    expect(again.get("lambda")).toBe("secret_abc");
    expect(again.names()).toEqual(["lambda"]);
  });

  it("removes a key set to null", () => {
    const s = new SecretStore(file(), crypto);
    s.set("huggingface", "hf_x");
    s.set("huggingface", null);
    expect(s.has("huggingface")).toBe(false);
  });

  it("refuses to store when the keychain is unavailable", () => {
    const s = new SecretStore(file(), { ...crypto, isEncryptionAvailable: () => false });
    expect(() => s.set("openrouter", "x")).toThrow(KeychainUnavailable);
  });
});
