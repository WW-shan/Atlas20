import type { ReactNode } from "react";

export function AppShell(props: {
  actions?: ReactNode;
  modeSwitch?: ReactNode;
  hideSearch?: boolean;
  children: ReactNode;
}) {
  return (
    <div className="app-shell">
      <header className="topnav" style={{ height: "var(--topnav-h)" }}>
        <div className="topnav-left">
          <span className="topnav-wordmark">ATLAS20</span>
          {props.modeSwitch ?? <span className="topnav-tag muted">Research Console</span>}
        </div>
        {props.actions ? <div className="topnav-center">{props.actions}</div> : null}
        {!props.hideSearch ? (
          <div className="topnav-right">
            <div
              className="topnav-search"
              role="search"
              aria-label="Search"
            >
              <input
                type="search"
                placeholder="Search strategies, metrics, runs…"
                className="topnav-search__input"
                aria-label="Search strategies, metrics, runs"
              />
            </div>
          </div>
        ) : null}
      </header>
      <div className="app-shell-main">{props.children}</div>
    </div>
  );
}
