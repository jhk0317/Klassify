// Fetch the bundled D2Coding font and the license texts (both SIL OFL 1.1), and check every bundled font against pinned hashes.
// Interlude's Hangul and Latin subset is committed, not downloaded: see src/renderer/src/assets/fonts/README.md.
// The app ships these files; it never loads fonts from the network. Usage: node scripts/fetch_fonts.mjs
import { createHash } from "node:crypto";
import { mkdirSync, writeFileSync, existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const OUT = join(dirname(fileURLToPath(import.meta.url)), "..", "src", "renderer", "src", "assets", "fonts");
export const FILES = [
  { name: "Interlude-KoLatin.woff2", url: null, sha256: "6ed5dd3e7558e13b02f62d5d39907db1ed268fae628d9433e952eff84b63871d" },
  { name: "OFL-Interlude.txt", url: "https://raw.githubusercontent.com/avanturation/interlude/1.3.1/LICENSE.txt", sha256: "32d284c1b7b907a40d628bd04fdf5dd45bc34c0974f11bd1907254c57a6b94a7" },
  { name: "D2Coding.woff2", url: "https://cdn.jsdelivr.net/gh/joungkyun/font-d2coding/D2Coding.woff2", sha256: "5066dd00cb1d53cb5aed7880d5b8c513412359085d6d0c67d032347d0471ca8b" },
  { name: "OFL-D2Coding.txt", url: "https://cdn.jsdelivr.net/gh/joungkyun/font-d2coding/License", sha256: "5755b8a0eefddc5e728b1d1090a08fbfef9656baed3104644cca7f86d112530e" },
];

async function main() {
  mkdirSync(OUT, { recursive: true });
  let bad = 0;
  for (const f of FILES) {
    const path = join(OUT, f.name);
    let data = existsSync(path) ? readFileSync(path) : null;
    if (!data) {
      if (!f.url) {
        console.error(`${f.name} is committed, not downloaded: see src/renderer/src/assets/fonts/README.md`);
        process.exit(1);
      }
      const res = await fetch(f.url);
      if (!res.ok) throw new Error(`${f.url}: HTTP ${res.status}`);
      data = Buffer.from(await res.arrayBuffer());
    }
    const got = createHash("sha256").update(data).digest("hex");
    if (f.sha256 && got !== f.sha256) {
      console.error(`hash mismatch for ${f.name}: expected ${f.sha256}, got ${got}`);
      bad++;
      continue;
    }
    writeFileSync(path, data);
    console.log(`${f.name} ${got}`);
  }
  process.exit(bad ? 1 : 0);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
