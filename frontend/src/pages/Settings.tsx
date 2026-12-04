import { useState, type FormEvent } from "react";
import { Field, Panel, Problem } from "../components/ui";
import { api } from "../lib/api";
import { label } from "../lib/format";
import { useAction, useCan, useResource, useSession } from "../lib/hooks";
import { ROLES, type OrgSettings, type Role, type SettingValue, type User } from "../lib/types";

const NUMBERS: [string, string, string][] = [
  ["max_cost_usd", "Most a task may cost (USD)", "0.01"],
  ["max_steps", "Steps of the coding agent", "1"],
  ["max_tokens", "Tokens per task", "1"],
  ["max_repair_iterations", "Repair rounds", "1"],
  ["command_timeout", "Seconds per command", "1"],
];
const SWITCHES: [string, string][] = [
  ["require_plan_approval", "Ask before coding starts"],
  ["generate_tests", "Let the tester write new tests"],
  ["sandbox_install_deps", "Install the project's dependencies in the sandbox"],
];
const KEY_NAMES: Record<string, string> = {
  anthropic: "Anthropic API key",
  gemini: "Google AI API key",
  github: "GitHub token",
};

function Models({ settings, path, onSaved }: { settings: OrgSettings; path: string; onSaved: () => void }) {
  const canEdit = useCan("admin");
  const { effective, overrides, limits } = settings;
  const [provider, setProvider] = useState(String(overrides.provider ?? ""));
  const shownProvider = provider || String(effective.provider);
  const save = useAction(async (form: FormData) => {
    const body: Record<string, SettingValue> = {};
    for (const name of ["provider", "model", "effort", "embedding_provider"]) {
      const value = String(form.get(name) ?? "").trim();
      if (value) body[name] = value;
    }
    for (const [name] of NUMBERS) {
      const value = String(form.get(name) ?? "");
      if (value) body[name] = Number(value);
    }
    for (const [name] of SWITCHES) body[name] = form.get(name) === "on";
    await api("PUT", `${path}/settings`, body);
    onSaved();
  });
  return (
    <Panel title="Models and limits">
      <form
        className="space-y-4"
        onSubmit={(event: FormEvent<HTMLFormElement>) => {
          event.preventDefault();
          void save.run(new FormData(event.currentTarget));
        }}
      >
        <fieldset disabled={!canEdit} className="space-y-4">
          <div className="grid gap-4 sm:grid-cols-2">
            <Field name="Provider" hint="Ollama keeps the code on the server. The others send it to their API.">
              <select className="field" name="provider" value={provider} onChange={(e) => setProvider(e.target.value)}>
                <option value="">Server default ({String(effective.provider)})</option>
                {settings.providers.map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </select>
            </Field>
            <Field name="Model" hint={`Empty means ${settings.default_models[shownProvider] ?? "the default"}.`}>
              <input className="field" name="model" list="models" defaultValue={String(overrides.model ?? "")} />
              <datalist id="models">
                {settings.known_models.map((name) => (
                  <option key={name} value={name} />
                ))}
              </datalist>
            </Field>
            <Field name="Reasoning effort">
              <select className="field" name="effort" defaultValue={String(effective.effort)}>
                {["low", "medium", "high", "xhigh", "max"].map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </select>
            </Field>
            <Field name="Embeddings" hint="hash needs no model and finds shared words only.">
              <select className="field" name="embedding_provider" defaultValue={String(effective.embedding_provider)}>
                {settings.embedding_providers.map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </select>
            </Field>
            {NUMBERS.map(([name, title, step]) => (
              <Field key={name} name={title} hint={`The server allows up to ${limits[name]}.`}>
                <input
                  className="field"
                  name={name}
                  type="number"
                  step={step}
                  min={name === "max_repair_iterations" ? 0 : step}
                  max={limits[name]}
                  defaultValue={String(effective[name])}
                />
              </Field>
            ))}
          </div>
          {SWITCHES.map(([name, title]) => (
            <label key={name} className="flex items-center gap-2">
              <input type="checkbox" name={name} defaultChecked={Boolean(effective[name])} />
              {title}
            </label>
          ))}
          <Problem>{save.error}</Problem>
          {canEdit && (
            <button className="btn btn-main" disabled={save.pending}>
              Save settings
            </button>
          )}
        </fieldset>
      </form>
    </Panel>
  );
}

function Keys({ settings, path, onSaved }: { settings: OrgSettings; path: string; onSaved: () => void }) {
  const canEdit = useCan("admin");
  const store = useAction(async (name: string, form: HTMLFormElement) => {
    await api("PUT", `${path}/credentials/${name}`, { value: new FormData(form).get("value") });
    form.reset();
    onSaved();
  });
  const remove = useAction(async (name: string) => {
    await api("DELETE", `${path}/credentials/${name}`);
    onSaved();
  });
  const origin = { organisation: "Stored for this organisation", server: "From the server's environment" };
  return (
    <Panel title="Keys">
      <p className="mb-3 max-w-2xl text-soft">
        Keys are encrypted and can be replaced but never shown. Agents and sandboxes don&apos;t get them.
        {!settings.credential_storage && " Storing keys needs DEVPILOT_SECRET_KEY on the server."}
      </p>
      {Object.entries(settings.credentials).map(([name, source]) => (
        <div key={name} className="border-t border-rule py-3">
          <p>
            <strong>{KEY_NAMES[name] ?? name}</strong>{" "}
            <span className="text-soft">{source ? origin[source] : "Not set"}</span>
          </p>
          {canEdit && settings.credential_storage && (
            <form
              className="mt-2 flex flex-wrap gap-2"
              onSubmit={(event: FormEvent<HTMLFormElement>) => {
                event.preventDefault();
                void store.run(name, event.currentTarget);
              }}
            >
              <input
                className="field max-w-sm"
                type="password"
                name="value"
                required
                minLength={8}
                autoComplete="off"
                aria-label={`New ${KEY_NAMES[name] ?? name}`}
              />
              <button className="btn" disabled={store.pending}>
                Save key
              </button>
              {source === "organisation" && (
                <button type="button" className="btn btn-danger" onClick={() => void remove.run(name)}>
                  Delete key
                </button>
              )}
            </form>
          )}
        </div>
      ))}
      <Problem>{store.error ?? remove.error}</Problem>
    </Panel>
  );
}

function Members({ path }: { path: string }) {
  const { me } = useSession();
  const canEdit = useCan("admin");
  const members = useResource<{ user: User; role: Role }[]>(`${path}/members`);
  const change = useAction(async (method: string, suffix: string, body?: unknown) => {
    await api(method, `${path}/members${suffix}`, body);
    members.reload();
  });
  return (
    <Panel title="Members">
      <table className="data">
        <tbody>
          {members.data?.map(({ user, role }) => (
            <tr key={user.id}>
              <td>
                {user.name} <span className="block text-sm text-soft">{user.email}</span>
              </td>
              <td>
                {canEdit && user.id !== me.user.id ? (
                  <select
                    className="field w-auto"
                    aria-label={`Role of ${user.name}`}
                    value={role}
                    onChange={(event) => void change.run("PUT", `/${user.id}`, { role: event.target.value })}
                  >
                    {ROLES.map((name) => (
                      <option key={name}>{name}</option>
                    ))}
                  </select>
                ) : (
                  label(role)
                )}
              </td>
              <td className="text-right">
                {canEdit && user.id !== me.user.id && (
                  <button className="btn btn-danger" onClick={() => void change.run("DELETE", `/${user.id}`)}>
                    Remove
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="mt-3 text-sm text-soft">
        Viewers read. Developers also submit tasks. Administrators also approve, and change settings and members.
      </p>
      {canEdit && (
        <form
          className="mt-3 flex flex-wrap items-end gap-3"
          onSubmit={(event: FormEvent<HTMLFormElement>) => {
            event.preventDefault();
            const form = event.currentTarget;
            const values = Object.fromEntries([...new FormData(form)].filter(([, value]) => value !== ""));
            void change.run("POST", "", values).then((done) => done && form.reset());
          }}
        >
          <Field name="E-mail address">
            <input className="field" name="email" type="email" required />
          </Field>
          <Field name="Role">
            <select className="field" name="role" defaultValue="developer">
              {ROLES.map((name) => (
                <option key={name}>{name}</option>
              ))}
            </select>
          </Field>
          <Field name="Initial password">
            <input className="field" name="password" type="password" minLength={12} autoComplete="new-password" />
          </Field>
          <button className="btn" disabled={change.pending}>
            Add member
          </button>
        </form>
      )}
      <Problem>{members.error ?? change.error}</Problem>
    </Panel>
  );
}

export function Settings() {
  const { org } = useSession();
  const path = `/orgs/${org.id}`;
  const settings = useResource<OrgSettings>(`${path}/settings`);
  const data = settings.data;
  if (!data) return settings.error ? <Problem>{settings.error}</Problem> : <p>Loading…</p>;
  return (
    <div className="space-y-5">
      <h1>Settings of {org.name}</h1>
      <Models key={JSON.stringify(data.overrides)} settings={data} path={path} onSaved={settings.reload} />
      <Keys settings={data} path={path} onSaved={settings.reload} />
      <Members path={path} />
      <Panel title="Sandbox">
        <p className="mb-2 text-soft">Set by whoever runs the server, and the same for every organisation.</p>
        <table className="data">
          <tbody>
            {Object.entries(data.sandbox).map(([name, value]) => (
              <tr key={name}>
                <td>{label(name)}</td>
                <td className="break-all">{typeof value === "boolean" ? (value ? "On" : "Off") : value}</td>
              </tr>
            ))}
            <tr>
              <td>Findings that block a change</td>
              <td>{label(data.block_severity)} and above</td>
            </tr>
          </tbody>
        </table>
      </Panel>
    </div>
  );
}
