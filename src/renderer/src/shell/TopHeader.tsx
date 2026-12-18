import ko from "../copy/ko";
import type { Route } from "../routes";
import { BillingPill } from "./BillingPill";
import { PublicTab, SettingsLink } from "./headerParts";

/** Top level: app name, the two tabs, settings. */
export function TopHeader({ route }: { route: Route }) {
  const onList = route.name === "experiments";
  return (
    <header className="hd">
      <span className="hd-name">{ko.app.name}</span>
      <nav className="hd-pill" aria-label={ko.nav.topTabs}>
        <a href="#/experiments" className={onList ? "hd-item hd-cur" : "hd-item"} aria-current={onList ? "page" : undefined}>
          {ko.nav.tabs.experiments}
        </a>
        <PublicTab pill />
      </nav>
      <span className="hd-right"><BillingPill /><SettingsLink current={route.name === "settings"} /></span>
    </header>
  );
}
