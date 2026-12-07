// Fetch the CPython 3.12 (python-build-standalone, install_only_stripped) the macOS app bundles, plus certifi.
// Output, all under .stage/ (git-ignored):
//   python/<arch>/            the tarball's python/ folder (bin/python3, lib/python3.12/...), certifi in site-packages
//   licenses/PYTHON-LICENSE.txt, licenses/CERTIFI-LICENSE.txt
// Every download is sha256-checked against PINS before use; a mismatch stops the script.
// Idempotent: a stage whose recorded pins match and whose files exist is kept.
// Usage: node scripts/fetch_python.mjs --arch arm64|x64
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const STAGE = join(ROOT, ".stage");
const PBS = "https://github.com/astral-sh/python-build-standalone/releases/download/20261201/";

export const PINS = {
  pbsRelease: "20261201",
  python: "3.12.16",
  arch: {
    arm64: {
      url: PBS + "cpython-3.12.16%2B20261201-aarch64-apple-darwin-install_only_stripped.tar.gz",
      sha256: "36a3944fac60849b70a557f7b3ae6bbe71ffd8776a903b836e9517067de83f65",
    },
    x64: {
      url: PBS + "cpython-3.12.16%2B20261201-x86_64-apple-darwin-install_only_stripped.tar.gz",
      sha256: "67787e702e1deee0e5b718668371b122ae3df669298890c47a5a1b03874b1607",
    },
  },
  certifi: {
    version: "2026.11.20",
    url: "https://files.pythonhosted.org/packages/6d/39/5eec3296860b94ac20bb8ed807725b88f6adfab3f343df592afd975f5f86/certifi-2026.11.20-py3-none-any.whl",
    sha256: "7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f",
  },
};

const sha256 = (data) => createHash("sha256").update(data).digest("hex");

async function download(url, want) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`${url}: HTTP ${res.status}`);
  const data = Buffer.from(await res.arrayBuffer());
  const got = sha256(data);
  if (got !== want) throw new Error(`hash mismatch for ${url}: expected ${want}, got ${got}`);
  return data;
}

function expectLicense(path, marker) {
  if (!existsSync(path)) throw new Error(`licence file missing: ${path}`);
  if (!readFileSync(path, "utf8").includes(marker)) throw new Error(`${path} does not contain "${marker}"`);
}

function stamp(arch) {
  return JSON.stringify({ python: PINS.arch[arch].sha256, certifi: PINS.certifi.sha256 });
}

function isStaged(arch, dest) {
  const sitePackages = join(dest, "lib", "python3.12", "site-packages");
  const needed = [
    join(dest, "bin", "python3"),
    join(sitePackages, "certifi", "cacert.pem"),
    join(STAGE, "licenses", "PYTHON-LICENSE.txt"),
    join(STAGE, "licenses", "CERTIFI-LICENSE.txt"),
  ];
  try {
    return needed.every(existsSync) && readFileSync(`${dest}.pins`, "utf8") === stamp(arch);
  } catch {
    return false;
  }
}

export async function fetchPython(arch) {
  const pin = PINS.arch[arch];
  if (!pin) throw new Error(`unknown --arch ${arch}; use arm64 or x64`);
  const dest = join(STAGE, "python", arch);
  if (isStaged(arch, dest)) {
    console.log(`python ${PINS.python} (${arch}) already staged`);
    return;
  }
  mkdirSync(STAGE, { recursive: true });
  const work = mkdtempSync(join(STAGE, `fetch-${arch}-`));
  try {
    const tarball = join(work, "python.tar.gz");
    writeFileSync(tarball, await download(pin.url, pin.sha256));
    const wheel = join(work, "certifi.whl");
    writeFileSync(wheel, await download(PINS.certifi.url, PINS.certifi.sha256));

    const pyDir = join(work, "py");
    const whlDir = join(work, "whl");
    mkdirSync(pyDir);
    mkdirSync(whlDir);
    execFileSync("tar", ["-xzf", tarball, "-C", pyDir]);
    execFileSync("unzip", ["-q", wheel, "-d", whlDir]);

    const root = join(pyDir, "python");
    if (!existsSync(join(root, "bin", "python3"))) throw new Error("tarball has no python/bin/python3");
    const sitePackages = join(root, "lib", "python3.12", "site-packages");
    cpSync(join(whlDir, "certifi"), join(sitePackages, "certifi"), { recursive: true });

    const pyLicense = join(root, "lib", "python3.12", "LICENSE.txt");
    const certifiLicense = join(whlDir, `certifi-${PINS.certifi.version}.dist-info`, "licenses", "LICENSE");
    expectLicense(pyLicense, "PYTHON SOFTWARE FOUNDATION LICENSE");
    expectLicense(certifiLicense, "Mozilla Public License");
    mkdirSync(join(STAGE, "licenses"), { recursive: true });
    cpSync(pyLicense, join(STAGE, "licenses", "PYTHON-LICENSE.txt"));
    cpSync(certifiLicense, join(STAGE, "licenses", "CERTIFI-LICENSE.txt"));

    mkdirSync(dirname(dest), { recursive: true });
    rmSync(dest, { recursive: true, force: true });
    rmSync(`${dest}.pins`, { force: true });
    renameSync(root, dest);
    // the stamp lives beside the folder: the folder itself is copied into the app
    writeFileSync(`${dest}.pins`, stamp(arch));
    console.log(`python ${PINS.python} (${arch}) staged at ${dest}`);
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
}

async function main() {
  const i = process.argv.indexOf("--arch");
  const arch = i > 0 ? process.argv[i + 1] : undefined;
  try {
    await fetchPython(arch);
  } catch (e) {
    console.error(`fetch_python: ${e.message}`);
    process.exit(1);
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
