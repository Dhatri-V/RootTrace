import { StrictMode, useCallback, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { allIncidents, api, setCsrf, useLoad } from "./api.js";
import { incidentRows } from "./model.js";
import Analyze from "./pages/Analyze.jsx";
import History from "./pages/History.jsx";
import Incident from "./pages/Incident.jsx";
import Overview from "./pages/Overview.jsx";
import "./styles.css";

const PAGES = [
  ["", "Overview"],
  ["history", "Incidents"],
  ["analyze", "Run an analysis"],
];
const read = () => location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);

function useRoute() {
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const change = () => {
      setRoute(read());
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", change);
    return () => window.removeEventListener("hashchange", change);
  }, []);
  return route;
}

function Theme() {
  const [theme, setTheme] = useState(document.documentElement.dataset.theme || "dark");
  const next = theme === "dark" ? "light" : "dark";
  return (
    <button
      type="button"
      className="quiet"
      onClick={() => {
        document.documentElement.dataset.theme = next;
        try {
          localStorage.setItem("cloudrca-theme", next);
        } catch {
          /* the choice lasts until the page closes */
        }
        setTheme(next);
      }}
    >
      {next === "dark" ? "Dark" : "Light"} mode
    </button>
  );
}

const ICONS = {
  "": "M4 13h6V4H4zM14 20h6v-9h-6zM4 20h6v-3H4zM14 7h6V4h-6z",
  history: "M4 6h16M4 12h16M4 18h10",
  analyze: "M12 16V5M7.5 9.5L12 5l4.5 4.5M4 16v4h16v-4",
};
const Mark = () => (
  <svg width="24" height="24" viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <path d="M4 5h6v7h5v7" stroke="currentColor" strokeWidth="2" />
    <circle cx="4" cy="5" r="2.5" fill="currentColor" />
    <circle cx="15" cy="19" r="4" fill="var(--bad)" />
  </svg>
);

function Console({ login }) {
  const [page, id] = useRoute();
  const [run, setRun] = useState(null);
  const [online, setOnline] = useState(null);
  const data = useLoad(async () => {
    const [artifacts, history] = await Promise.all([allIncidents(), api("/history").catch(() => null)]);
    return {
      artifacts,
      history,
      rows: incidentRows(artifacts, history).filter((row) => !row.healthy),
      total: artifacts.length,
      loadedAt: Date.now(),
    };
  }, "incidents");
  const { refresh } = data;
  const total = data.data?.total;
  useEffect(() => {
    const check = async () => {
      try {
        const now = await api("/incidents?limit=1");
        setOnline(true);
        if (total !== undefined && now.total !== total) refresh(); // the alarm started a new analysis
      } catch {
        setOnline(false);
      }
    };
    check();
    const timer = setInterval(check, 8000);
    return () => clearInterval(timer);
  }, [total, refresh]);
  // Another page may have approved a rollback, so the numbers are read again when the overview opens.
  const changed = useCallback(() => {
    refresh();
  }, [refresh]);
  useEffect(() => {
    if (!id) changed();
  }, [page, id, changed]);
  const current = page === "incidents" ? "history" : page;
  const where = PAGES.find(([path]) => path === current)?.[1] || "Overview";
  return (
    <>
      <a
        className="skip"
        href="#main"
        onClick={(e) => {
          e.preventDefault();
          document.getElementById("main").focus();
        }}
      >
        Skip to content
      </a>
      <aside className="side">
        <a className="logo" href="#/">
          <Mark />
          RootTrace
        </a>
        <nav aria-label="Main">
          {PAGES.map(([path, name]) => (
            <a key={path} href={`#/${path}`} aria-current={current === path ? "page" : undefined}>
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d={ICONS[path]} />
              </svg>
              {name}
            </a>
          ))}
        </nav>
        <a className="classic" href="/ui/">
          Classic console
        </a>
      </aside>
      <div className="page">
        <header className="bar">
          <nav className="crumbs" aria-label="Breadcrumb">
            <a href="#/">RootTrace</a>
            {page === "incidents" && id && <a href="#/history">Incidents</a>}
            <span aria-current="page">{page === "incidents" && id ? "Incident" : where}</span>
          </nav>
          <div className="bar-end">
            <span className={`live ${online === false ? "off" : ""}`}>
              <i />
              {online === null ? "Connecting" : online ? "Live" : "Offline"}
            </span>
            <Theme />
            {login && (
              <button
                type="button"
                className="quiet"
                title={`Signed in as ${login.user.login}`}
                onClick={async () => {
                  await fetch("/auth/logout", { method: "POST", headers: { "X-CSRF-Token": login.csrf_token } }).catch(
                    () => {},
                  );
                  location.reload();
                }}
              >
                Sign out
              </button>
            )}
          </div>
        </header>
        <main id="main" tabIndex={-1}>
          {page === "incidents" && id ? (
            <Incident key={id} id={id} overview={data} />
          ) : page === "analyze" ? (
            <Analyze run={run} setRun={setRun} onFinished={changed} />
          ) : page === "history" || page === "incidents" ? (
            <History data={data} />
          ) : (
            <Overview data={data} />
          )}
        </main>
      </div>
    </>
  );
}

function App() {
  const [login, setLogin] = useState(undefined);
  useEffect(() => {
    fetch("/auth/me")
      .then(async (response) => {
        if (response.status === 401)
          return setLogin({ blocked: "Use your GitHub account to see the team's incidents.", button: true });
        const me = response.ok ? await response.json() : null;
        if (!me?.login_required) return setLogin(null);
        setCsrf(me.csrf_token);
        return setLogin(
          me.user.role === "pending"
            ? { blocked: `You are signed in as ${me.user.login}. An admin has to let you in first.` }
            : me,
        );
      })
      .catch(() => setLogin(null)); // the pages show that the API is unreachable
  }, []);
  if (login === undefined) return null;
  if (login?.blocked)
    return (
      <main className="sign-in">
        <Mark />
        <h1>Sign in to RootTrace</h1>
        <p>{login.blocked}</p>
        {login.button && (
          <a className="button primary" href="/auth/github">
            Sign in with GitHub
          </a>
        )}
      </main>
    );
  return <Console login={login} />;
}

createRoot(document.getElementById("root")).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
