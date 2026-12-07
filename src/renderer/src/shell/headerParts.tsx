import ko from "../copy/ko";

const PUBLIC_NOTE_ID = "public-later-note";

/** "공개 결과" opens in a later version: shown, not focusable, and says so. */
export function PublicTab({ pill = false }: { pill?: boolean }) {
  return (
    <>
      <span
        className={pill ? "hd-item hd-off" : "hd-link hd-off"}
        aria-disabled="true"
        title={ko.nav.publicLater}
        aria-describedby={PUBLIC_NOTE_ID}
      >
        {ko.nav.tabs.public}
      </span>
      <span id={PUBLIC_NOTE_ID} className="sr-only">{ko.nav.publicLater}</span>
    </>
  );
}

export function SettingsLink({ current }: { current?: boolean }) {
  return (
    <a href="#/settings" className={current ? "hd-link hd-on" : "hd-link"} aria-current={current ? "page" : undefined}>
      {ko.nav.settings}
    </a>
  );
}
