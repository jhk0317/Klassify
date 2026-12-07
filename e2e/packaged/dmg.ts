import { execFileSync } from "child_process";
import { existsSync } from "fs";
import { resolve } from "path";

export interface MountedDmg {
  mount: string;
  app: string;
  exe: string;
  resources: string;
  detach: () => void;
}

/** Mounts the dmg read-only at its default /Volumes mount point and returns paths inside the app. */
export function mountDmg(dmgPath: string): MountedDmg {
  const dmg = resolve(dmgPath);
  if (!existsSync(dmg)) throw new Error(`dmg not found: ${dmg}`);
  const plist = execFileSync("/usr/bin/hdiutil", ["attach", "-nobrowse", "-readonly", "-plist", dmg], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
  const json = JSON.parse(execFileSync("/usr/bin/plutil", ["-convert", "json", "-o", "-", "-"], { input: plist, encoding: "utf8" })) as {
    "system-entities": { "mount-point"?: string; "dev-entry"?: string }[];
  };
  const mount = json["system-entities"].map((e) => e["mount-point"]).find((m): m is string => !!m);
  if (!mount) {
    const dev = json["system-entities"].map((e) => e["dev-entry"]).find((d): d is string => !!d);
    if (dev) execFileSync("/usr/bin/hdiutil", ["detach", dev], { stdio: "ignore" });
    throw new Error("hdiutil attach reported no mount point");
  }
  const app = `${mount}/Klassify.app`;
  return {
    mount,
    app,
    exe: `${app}/Contents/MacOS/Klassify`,
    resources: `${app}/Contents/Resources`,
    detach: () => {
      try {
        execFileSync("/usr/bin/hdiutil", ["detach", mount], { stdio: "ignore" });
      } catch {
        execFileSync("/usr/bin/hdiutil", ["detach", "-force", mount], { stdio: "ignore" });
      }
    },
  };
}
