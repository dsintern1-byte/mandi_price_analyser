import { useEffect, useState } from "react";

const BASE = (import.meta.env.VITE_API_BASE_URL ?? import.meta.env.VITE_API_BASE ?? "").replace(/\/$/, "");
export class ApiError extends Error {}
function qs(params = {}) {
  const p = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") p.append(k, v); });
  const s = p.toString(); return s ? `?${s}` : "";
}
async function request(method, path, params, signal) {
  let res;
  try { res = await fetch(BASE + path + qs(params), { method, signal, headers: { Accept: "application/json" } }); }
  catch (e) { if (e.name === "AbortError") throw e; throw new ApiError("Cannot reach the FastAPI service. Check that the backend is running."); }
  if (!res.ok) {
    let detail = ""; try { const body = await res.json(); detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail); } catch { /* non-JSON response */ }
    const err = new ApiError(detail || `API error ${res.status}`); err.status = res.status; throw err;
  }
  const type = res.headers.get("content-type") || "";
  return type.includes("application/json") ? res.json() : res;
}
export const get = (path, params, signal) => request("GET", path, params, signal);
export const post = (path, params) => request("POST", path, params);
export const exportUrl = (params) => BASE + "/api/export/csv" + qs(params);
export function useApi(path, params = {}, extraDeps = []) {
  const [state, setState] = useState({ data: null, error: "", loading: true });
  const [tick, setTick] = useState(0); const key = JSON.stringify(params);
  useEffect(() => {
    const ctrl = new AbortController(); setState((s) => ({ ...s, loading: true, error: "" }));
    get(path, params, ctrl.signal).then((data) => setState({ data, error: "", loading: false })).catch((err) => { if (err.name !== "AbortError") setState((s) => ({ data: s.data, error: err.message, loading: false })); });
    return () => ctrl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, key, tick, ...extraDeps]);
  return { ...state, reload: () => setTick((t) => t + 1) };
}
