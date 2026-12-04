import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { api, DEMO } from "./api";
import { ROLES, type Me, type Org, type Role } from "./types";

export interface Session {
  me: Me;
  org: Org;
  selectOrg: (id: string) => void;
  signOut: () => void;
  reload: () => void;
}

export const SessionContext = createContext<Session | null>(null);

export function useSession(): Session {
  const value = useContext(SessionContext);
  if (!value) throw new Error("useSession needs a SessionContext");
  return value;
}

/** Hides controls the server would refuse. The server checks every request itself. */
export function useCan(needed: Role): boolean {
  const { role } = useSession().org;
  return !DEMO && ROLES.indexOf(role) >= ROLES.indexOf(needed);
}

/** Load a path and optionally keep it fresh. A failed refresh keeps the last good data. */
export function useResource<T>(path: string | null, refreshMs?: number) {
  const [state, setState] = useState<{ path: string | null; data: T | null; error: string | null }>({
    path: null,
    data: null,
    error: null,
  });
  const [version, setVersion] = useState(0);

  useEffect(() => {
    if (path === null) return;
    let active = true;
    const load = () =>
      api<T>("GET", path).then(
        (data) => {
          if (active) setState({ path, data, error: null });
        },
        (error: Error) => {
          if (!active) return;
          setState((old) => ({
            path,
            data: old.path === path ? old.data : null,
            error: error.message,
          }));
        },
      );
    void load();
    const timer = refreshMs ? setInterval(() => !document.hidden && void load(), refreshMs) : null;
    return () => {
      active = false;
      if (timer) clearInterval(timer);
    };
  }, [path, refreshMs, version]);

  const reload = useCallback(() => setVersion((value) => value + 1), []);
  const current = state.path === path;
  return { data: current ? state.data : null, error: current ? state.error : null, reload };
}

/** An action with its pending state and error message. */
export function useAction<Args extends unknown[]>(action: (...args: Args) => Promise<unknown>) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async (...args: Args): Promise<boolean> => {
    setPending(true);
    setError(null);
    try {
      await action(...args);
      return true;
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem));
      return false;
    } finally {
      setPending(false);
    }
  };
  return { run, pending, error };
}
