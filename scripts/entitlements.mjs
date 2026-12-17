// The ad hoc variant of a release entitlements plist: the same keys plus disable-library-validation, which an
// ad hoc signature forces (library validation would reject the bundled Python's dylibs, signed by "another team").
// A plist that already carries the key (the release inherit plist does) comes back unchanged.
const KEY = "com.apple.security.cs.disable-library-validation";

export function adhocEntitlements(xml) {
  if (xml.includes(KEY)) return xml;
  if (!xml.includes("</dict>")) throw new Error("entitlements plist has no closing dict");
  const extra = [
    "  <!-- Ad hoc builds only: library validation would reject the bundled Python's dylibs, which an ad hoc signature cannot vouch for. Release builds carry this key on nested binaries only. -->",
    `  <key>${KEY}</key>`,
    "  <true/>",
    "</dict>",
  ].join("\n");
  return xml.replace("</dict>", extra);
}
