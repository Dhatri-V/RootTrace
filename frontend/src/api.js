import { useCallback, useEffect, useRef, useState } from "react";

let csrf = "";
export const setCsrf = (token) => {
  csrf = token || "";
};

export async function api(path, options = {}) {
  const headers = { ...options.headers, ...(csrf && { "X-CSRF-Token": csrf }) };
  const response = await fetch(`/api/v1${path}`, { ...options, headers });
  if (response.status === 401) {
    location.reload(); // the session ended; reloading shows the sign-in page
    return new Promise(() => {});
  }
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      detail = (await response.json()).detail || detail;
    } catch {
      /* keep the status line */
    }
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return response.json();
}

export const send = (path, body) =>
  api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

export async function allIncidents() {
  const items = [];
  for (;;) {
    const page = await api(`/incidents?offset=${items.length}&limit=50`);
    items.push(...page.items);
    if (!page.items.length || items.length >= page.total) return items;
  }
}

/** Loads once per key. An answer is dropped when the key changed or a newer load began. */
export function useLoad(load, key) {
  const [state, setState] = useState({ key, data: null, error: null });
  const loader = useRef(load);
  const newest = useRef(0);
  useEffect(() => {
    loader.current = load;
  });
  const refresh = useCallback(async () => {
    const mine = ++newest.current;
    const current = (old) => old.key === key && mine === newest.current;
    try {
      const data = await loader.current();
      setState((old) => (current(old) ? { key, data, error: null } : old));
    } catch (error) {
      setState((old) => (current(old) ? { ...old, error } : old));
    }
  }, [key]);
  useEffect(() => {
    setState({ key, data: null, error: null });
    if (key) refresh();
  }, [key, refresh]);
  return { ...(state.key === key ? state : { data: null, error: null }), refresh };
}
