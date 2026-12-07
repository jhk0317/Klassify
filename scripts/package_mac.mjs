// Build the macOS dmg: node scripts/package_mac.mjs --arch arm64|x64 [--sign]
// Without --sign the app is signed ad hoc (identity "-"), with the hardened runtime kept and one extra
// entitlement (disable-library-validation) that ad hoc signing forces, because library validation would reject
// the bundled Python's dylibs signed by "another team". With --sign the Developer ID certificate and
// notarization credentials come from the environment; the release entitlements carry no such key.
import { execFileSync, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SIGN_ENV = ["CSC_LINK", "CSC_KEY_PASSWORD", "APPLE_API_KEY", "APPLE_API_KEY_ID", "APPLE_API_ISSUER"];

function fail(msg) {
  console.error(`package_mac: ${msg}`);
  process.exit(1);
}

const argv = process.argv.slice(2);
const archAt = argv.indexOf("--arch");
const arch = archAt >= 0 ? argv[archAt + 1] : undefined;
const sign = argv.includes("--sign");
if (arch !== "arm64" && arch !== "x64") fail("usage: node scripts/package_mac.mjs --arch arm64|x64 [--sign]");

if (sign) {
  // Names only: the values are secrets and are never printed.
  const missing = SIGN_ENV.filter((name) => !process.env[name]);
  if (missing.length) fail(`--sign needs these environment variables: ${missing.join(", ")}`);
  if (!existsSync(process.env.APPLE_API_KEY)) fail("APPLE_API_KEY does not point to an existing file");
}

function run(cmd, args, opts = {}) {
  console.log(`\n> ${[cmd, ...args].join(" ")}`);
  execFileSync(cmd, args, { cwd: ROOT, stdio: "inherit", ...opts });
}

// 1. actool 26 or newer (Icon Composer .icon)
let actool = "";
try {
  actool = execFileSync("actool", ["--version"], { encoding: "utf8" });
} catch {
  /* handled below */
}
const major = Number(/<key>short-bundle-version<\/key>\s*<string>(\d+)/.exec(actool)?.[1] ?? /(\d+)\.\d+/.exec(actool)?.[1]);
if (!(major >= 26)) fail("actool 26 or newer is needed for the app icon: install Xcode 26 or newer and select it with xcode-select");

// 2-4. inputs
run("node", ["scripts/fetch_python.mjs", "--arch", arch]);
run("npm", ["run", "engine:seed"]);
run("npm", ["run", "engine:seed:pack"]);
run("python3", ["scripts/stage_engine.py", "--out", ".stage/engine", "--seed-zip", "engine/data/bench-4.3.1.db.zip"]);

// 5. byte-code that stays valid whatever the file times in the bundle; nothing is written at run time.
// The standard library is compiled too: electron-builder's copy resets the .py times, which would make the
// timestamp-based .pyc stale, and Python would then rewrite them inside the signed app.
const stagedRoot = join(ROOT, ".stage", "python", arch);
const stagedPython = join(stagedRoot, "bin", "python3");
const viaRosetta = arch === "x64" && process.arch === "arm64";
for (const dir of [".stage/engine", `.stage/python/${arch}/lib/python3.12`]) {
  const args = ["-m", "compileall", "-q", "--invalidation-mode", "unchecked-hash", dir];
  if (viaRosetta) run("arch", ["-x86_64", stagedPython, ...args]);
  else run(stagedPython, args);
}

// 6. app code
run("npx", ["electron-vite", "build"]);

// 7. package
const builderArgs = ["electron-builder", "--mac", "dmg", `--${arch}`, "--publish", "never"];
// Apple's tools first: another codesign or hdiutil earlier on PATH (conda, homebrew) breaks signing.
const env = { ...process.env, PATH: `/usr/bin:${process.env.PATH ?? ""}` };
if (sign) {
  // notarize and staple the .app; sign the dmg with the same identity (the dmg is notarized below)
  builderArgs.push("-c.mac.notarize=true", "-c.dmg.sign=true", "-c.forceCodeSigning=true");
} else {
  env.CSC_IDENTITY_AUTO_DISCOVERY = "false";
  for (const k of SIGN_ENV) delete env[k];
  // ad hoc variant of the release entitlements: the same keys plus disable-library-validation
  const stage = join(ROOT, ".stage");
  mkdirSync(stage, { recursive: true });
  const extra = [
    "  <!-- Ad hoc builds only: library validation would reject the bundled Python's dylibs, which an ad hoc signature cannot vouch for. Release builds do not carry this key. -->",
    "  <key>com.apple.security.cs.disable-library-validation</key>",
    "  <true/>",
    "</dict>",
  ].join("\n");
  for (const [src, dst] of [["entitlements.mac.plist", "entitlements.adhoc.plist"], ["entitlements.mac.inherit.plist", "entitlements.adhoc.inherit.plist"]]) {
    const text = readFileSync(join(ROOT, "build", src), "utf8");
    if (!text.includes("</dict>")) fail(`${src} has no closing dict`);
    writeFileSync(join(stage, dst), text.replace("</dict>", extra));
  }
  builderArgs.push("-c.mac.identity=-", "-c.mac.entitlements=.stage/entitlements.adhoc.plist", "-c.mac.entitlementsInherit=.stage/entitlements.adhoc.inherit.plist");
}
run("npx", builderArgs, { env });

// 8. the built app must hold no set plaintext
const app = join(ROOT, "dist", arch === "arm64" ? "mac-arm64" : "mac", "Klassify.app");
if (!existsSync(app)) fail(`built app not found: ${app}`);
run("python3", ["scripts/check_bundle.py", app]);
const dmg = join(ROOT, "dist", `Klassify-${JSON.parse(readFileSync(join(ROOT, "package.json"), "utf8")).version}-${arch}.dmg`);

// 9. signed builds: the dmg itself is notarized and stapled too (electron-builder only does the .app)
if (sign) {
  run("/usr/bin/codesign", ["--verify", "--strict", dmg]);
  // electron-builder signs the dmg without --timestamp: without a secure timestamp the signature is not accepted for long
  const detail = spawnSync("/usr/bin/codesign", ["-dvv", dmg], { encoding: "utf8" });
  if (!/^Timestamp=/m.test(detail.stderr ?? "")) fail(`the dmg signature has no secure timestamp:\n${detail.stderr}`);
  const credentials = ["--key", process.env.APPLE_API_KEY, "--key-id", process.env.APPLE_API_KEY_ID, "--issuer", process.env.APPLE_API_ISSUER];
  console.log("\n> xcrun notarytool submit <dmg> --wait (credentials from the environment, not shown)");
  const printLog = (id) => {
    const log = spawnSync("/usr/bin/xcrun", ["notarytool", "log", id, ...credentials], { cwd: ROOT, encoding: "utf8" });
    console.error(`notarytool log ${id}:\n${log.stdout ?? ""}${log.stderr ?? ""}`);
  };
  let out = "";
  try {
    out = execFileSync("/usr/bin/xcrun", ["notarytool", "submit", dmg, ...credentials, "--wait", "--output-format", "json"], {
      cwd: ROOT,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
    });
  } catch (e) {
    // the key file is deleted at the end of the job, so the reason has to be printed here (never the credentials)
    const stdout = String(e.stdout ?? "");
    const stderr = String(e.stderr ?? "");
    let parsed = {};
    try {
      parsed = JSON.parse(stdout);
    } catch {
      /* not JSON: printed raw below */
    }
    console.error(`notarytool failed: status=${parsed.status ?? "?"} message=${parsed.message ?? "?"}`);
    if (stdout.trim()) console.error(`notarytool stdout:\n${stdout}`);
    if (stderr.trim()) console.error(`notarytool stderr:\n${stderr}`);
    const id = parsed.id ?? /"id"\s*:\s*"([^"]+)"/.exec(stdout)?.[1];
    if (id) printLog(id);
    fail(`notarytool failed for the dmg${id ? `; submission id ${id}` : ""}`);
  }
  const result = JSON.parse(out);
  console.log(`notarytool: ${result.status}, submission id ${result.id}`);
  if (result.status !== "Accepted") {
    if (result.id) printLog(result.id);
    fail(`the dmg was not accepted (${result.status}); submission id ${result.id}`);
  }
  run("/usr/bin/xcrun", ["stapler", "staple", dmg]);
  run("/usr/bin/xcrun", ["stapler", "validate", dmg]);
}
console.log(`\npackage_mac: ${dmg}`);
