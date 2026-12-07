// Release guard: node scripts/check_version_tag.mjs <tag>
// Exits 0 when the tag is "v" + the version in package.json, otherwise 1 with both values.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const tag = process.argv[2];
if (!tag) {
  console.error("usage: node scripts/check_version_tag.mjs <tag>");
  process.exit(1);
}
const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const version = JSON.parse(readFileSync(join(root, "package.json"), "utf8")).version;
const expected = `v${version}`;
if (tag !== expected) {
  console.error(`check_version_tag: tag is "${tag}" but package.json version is "${version}" (expected "${expected}")`);
  process.exit(1);
}
console.log(`check_version_tag: ${tag} matches package.json`);
