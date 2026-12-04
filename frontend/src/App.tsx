import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactNode } from "react";
import { HashRouter, NavLink, Route, Routes } from "react-router-dom";
import { Empty, Field, Problem } from "./components/ui";
import { api, DEMO, session } from "./lib/api";
import { SessionContext, useAction, useResource, useSession } from "./lib/hooks";
import type { Me } from "./lib/types";
import { Dashboard } from "./pages/Dashboard";
import { PullRequests, Reviews } from "./pages/Overviews";
import { Repositories, RepositoryView } from "./pages/Repositories";
import { Settings } from "./pages/Settings";
import { NewTask, Tasks } from "./pages/Tasks";
import { TaskView } from "./pages/TaskView";

const ORG_KEY = "devpilot-org";
const SOURCE_URL = "https://github.com/Saipavanavsp/devpilot";
const PAGES: [string, string][] = [
  ["/", "Overview"],
  ["/tasks", "Tasks"],
  ["/repositories", "Repositories"],
  ["/reviews", "Reviews"],
  ["/pull-requests", "Pull requests"],
  ["/settings", "Settings"],
];

interface Setup {
  needs_setup: boolean;
  setup_token_required: boolean;
  registration_open: boolean;
}

export function SignIn({ onSignedIn }: { onSignedIn: () => void }) {
  const setup = useResource<Setup>("/auth/setup");
  const [wantsAccount, setWantsAccount] = useState(false);
  const creating = setup.data?.needs_setup || wantsAccount;
  const submit = useAction(async (form: FormData) => {
    const values = Object.fromEntries(form);
    if (creating) await api("POST", "/auth/register", values);
    const { token } = await api<{ token: string }>("POST", "/auth/login", {
      email: values.email,
      password: values.password,
    });
    session.token = token;
    onSignedIn();
  });
  return (
    <main className="mx-auto mt-[12vh] max-w-md px-4">
      <p className="mb-4 text-2xl font-bold">DevPilot</p>
      <form
        className="strip space-y-4 border-l-8 border-l-route p-6"
        onSubmit={(event: FormEvent<HTMLFormElement>) => {
          event.preventDefault();
          void submit.run(new FormData(event.currentTarget));
        }}
      >
        <h1>{setup.data?.needs_setup ? "Set up this server" : creating ? "Create an account" : "Sign in"}</h1>
        {setup.data?.needs_setup && <p>The first account becomes the owner of this server&apos;s organisation.</p>}
        {creating && (
          <Field name="Name">
            <input className="field" name="name" required autoComplete="name" />
          </Field>
        )}
        <Field name="E-mail address">
          <input className="field" name="email" type="email" required autoComplete="username" />
        </Field>
        <Field name="Password" hint={creating ? "At least 12 characters." : undefined}>
          <input
            className="field"
            name="password"
            type="password"
            required
            minLength={creating ? 12 : undefined}
            autoComplete={creating ? "new-password" : "current-password"}
          />
        </Field>
        {setup.data?.needs_setup && setup.data.setup_token_required && (
          <Field name="Server token" hint="The value of DEVPILOT_WEB_TOKEN.">
            <input className="field" name="setup_token" type="password" required autoComplete="off" />
          </Field>
        )}
        <Problem>{submit.error ?? setup.error}</Problem>
        <div className="flex items-center gap-4">
          <button className="btn btn-main" disabled={submit.pending}>
            {creating ? "Create account" : "Sign in"}
          </button>
          {setup.data?.registration_open && !setup.data.needs_setup && (
            <button type="button" className="underline" onClick={() => setWantsAccount(!wantsAccount)}>
              {wantsAccount ? "I have an account" : "Create an account"}
            </button>
          )}
        </div>
      </form>
    </main>
  );
}

function Shell({ children }: { children: ReactNode }) {
  const { me, org, selectOrg, signOut } = useSession();
  return (
    <div className="lg:grid lg:min-h-screen lg:grid-cols-[13rem_1fr]">
      <header className="strip border-0 border-b border-rule p-3 lg:border-r lg:border-b-0 lg:p-4">
        <div className="flex items-baseline justify-between lg:mb-5 lg:block">
          <span className="text-xl font-bold">DevPilot</span>
          {!DEMO && (
            <button className="text-sm underline lg:hidden" onClick={signOut}>
              Sign out
            </button>
          )}
        </div>
        <nav aria-label="Main" className="flex gap-1 overflow-x-auto lg:flex-col">
          {PAGES.map(([path, name]) => (
            <NavLink
              key={path}
              to={path}
              end={path === "/"}
              className={({ isActive }) =>
                `px-3 py-1.5 whitespace-nowrap text-ink no-underline ${
                  isActive
                    ? "border-b-4 border-route font-bold lg:border-b-0 lg:border-l-4 lg:bg-inset"
                    : "border-b-4 border-transparent hover:bg-inset lg:border-b-0 lg:border-l-4"
                }`
              }
            >
              {name}
            </NavLink>
          ))}
        </nav>
        <div className="mt-6 hidden space-y-2 text-sm lg:block">
          {me.organisations.length > 1 && (
            <select
              className="field"
              aria-label="Organisation"
              value={org.id}
              onChange={(event) => selectOrg(event.target.value)}
            >
              {me.organisations.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                </option>
              ))}
            </select>
          )}
          {!DEMO && (
            <>
              <p className="truncate text-soft">{me.user.email}</p>
              <button className="underline" onClick={signOut}>
                Sign out
              </button>
            </>
          )}
        </div>
      </header>
      <div className="min-w-0">
        {DEMO && (
          <p className="bg-ink px-4 py-2 text-strip sm:px-6">
            This is a recording of 11 real benchmark runs with a small local model (qwen3:8b). Open a task and press
            Replay. Hidden tests later confirmed 3 of the 5 finished ones (
            <a className="text-strip" href={`${SOURCE_URL}/blob/main/docs/BENCHMARKS.md`}>
              results
            </a>
            ).{" "}
            <a className="text-strip" href={SOURCE_URL}>
              Source code and setup
            </a>
          </p>
        )}
        <main className="mx-auto max-w-7xl p-4 sm:p-6">{children}</main>
      </div>
    </div>
  );
}

export function App() {
  const [signedIn, setSignedIn] = useState(DEMO || session.token !== null);
  const me = useResource<Me>(signedIn ? "/auth/me" : null);
  const [orgId, setOrgId] = useState(() => localStorage.getItem(ORG_KEY));

  useEffect(() => {
    const leave = () => setSignedIn(false);
    window.addEventListener("devpilot-signed-out", leave);
    return () => window.removeEventListener("devpilot-signed-out", leave);
  }, []);

  const signOut = useCallback(() => {
    void api("POST", "/auth/logout", {})
      .catch(() => undefined)
      .finally(() => {
        session.token = null;
        setSignedIn(false);
      });
  }, []);
  const { data, reload } = me;
  const value = useMemo(() => {
    const org = data?.organisations.find((item) => item.id === orgId) ?? data?.organisations[0];
    if (!data || !org) return null;
    const selectOrg = (id: string) => {
      localStorage.setItem(ORG_KEY, id);
      setOrgId(id);
    };
    return { me: data, org, selectOrg, signOut, reload };
  }, [data, orgId, signOut, reload]);

  if (!signedIn) return <SignIn onSignedIn={() => setSignedIn(true)} />;
  if (!value) {
    return (
      <main className="p-6">
        {me.error ? <Problem>{me.error}</Problem> : data ? "You are not in an organisation." : "Loading…"}
      </main>
    );
  }
  return (
    <SessionContext.Provider value={value}>
      <HashRouter>
        <Shell>
          <Routes key={value.org.id}>
            <Route path="/" element={<Dashboard />} />
            <Route path="/tasks" element={<Tasks />} />
            <Route path="/tasks/new" element={<NewTask />} />
            <Route path="/tasks/:id" element={<TaskView />} />
            <Route path="/repositories" element={<Repositories />} />
            <Route path="/repositories/:id" element={<RepositoryView />} />
            <Route path="/reviews" element={<Reviews />} />
            <Route path="/pull-requests" element={<PullRequests />} />
            <Route path="/settings" element={<Settings />} />
            <Route path="*" element={<Empty>There is no such page.</Empty>} />
          </Routes>
        </Shell>
      </HashRouter>
    </SessionContext.Provider>
  );
}
