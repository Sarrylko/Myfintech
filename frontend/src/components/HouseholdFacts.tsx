"use client";

import { useEffect, useState } from "react";
import { Card } from "@/components/ui/Card";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import {
  createFact,
  deleteFact,
  FactInput,
  FactOptions,
  getFactOptions,
  HouseholdFact,
  listFacts,
  listProperties,
  Property,
  updateFact,
} from "@/lib/api";

const input =
  "rounded-lg border border-border bg-card text-content-primary px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-primary-500";

const TOPIC_LABEL: Record<string, string> = {
  general: "General",
  rentals: "Rentals",
  tax: "Tax",
  income: "Income",
  categories: "Categories",
  insurance: "Insurance",
};

interface Draft {
  text: string;
  topic: string;
  property_id: string;
  agents: string[];
  check_kind: string;
}

const EMPTY: Draft = { text: "", topic: "general", property_id: "", agents: [], check_kind: "" };

function FactForm({
  initial,
  options,
  properties,
  saving,
  submitLabel,
  onSubmit,
  onCancel,
}: {
  initial: Draft;
  options: FactOptions;
  properties: Property[];
  saving: boolean;
  submitLabel: string;
  onSubmit: (d: Draft) => void;
  onCancel?: () => void;
}) {
  const [d, setD] = useState<Draft>(initial);
  const toggle = (a: string) =>
    setD((x) => ({ ...x, agents: x.agents.includes(a) ? x.agents.filter((y) => y !== a) : [...x.agents, a] }));

  return (
    <form
      className="space-y-3"
      onSubmit={(e) => {
        e.preventDefault();
        if (d.text.trim().length >= 3) onSubmit(d);
      }}
    >
      <textarea
        className={`${input} w-full min-h-[64px]`}
        placeholder='e.g. "Rent is recorded gross from the manager statements; their expenses are itemized."'
        value={d.text}
        maxLength={1000}
        onChange={(e) => setD({ ...d, text: e.target.value })}
      />
      <div className="flex flex-wrap gap-3 items-end">
        <label className="text-xs text-content-muted">
          Topic
          <select className={`${input} block mt-1`} value={d.topic} onChange={(e) => setD({ ...d, topic: e.target.value })}>
            {options.topics.map((t) => (
              <option key={t} value={t}>
                {TOPIC_LABEL[t] ?? t}
              </option>
            ))}
          </select>
        </label>
        <label className="text-xs text-content-muted">
          Applies to
          <select
            className={`${input} block mt-1 max-w-[16rem]`}
            value={d.property_id}
            onChange={(e) => setD({ ...d, property_id: e.target.value })}
          >
            <option value="">The whole household</option>
            {properties.map((p) => (
              <option key={p.id} value={p.id}>
                {p.address}
              </option>
            ))}
          </select>
        </label>
        {Object.keys(options.checks).length > 0 && (
          <label className="text-xs text-content-muted">
            Also enforce in code
            <select
              className={`${input} block mt-1 max-w-[22rem]`}
              value={d.check_kind}
              onChange={(e) => setD({ ...d, check_kind: e.target.value })}
            >
              <option value="">No, instructions only</option>
              {Object.entries(options.checks).map(([k, desc]) => (
                <option key={k} value={k}>
                  {desc}
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      <div className="text-xs text-content-muted">
        Agents <span className="ml-1">(none ticked = all agents)</span>
        <div className="flex flex-wrap gap-x-4 gap-y-1 mt-1">
          {options.agents.map((a) => (
            <label key={a} className="flex items-center gap-1.5 text-content-secondary">
              <input type="checkbox" checked={d.agents.includes(a)} onChange={() => toggle(a)} />
              {a}
            </label>
          ))}
        </div>
      </div>
      <div className="flex gap-2">
        <Button type="submit" size="sm" loading={saving} disabled={d.text.trim().length < 3}>
          {submitLabel}
        </Button>
        {onCancel && (
          <Button type="button" size="sm" variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
        )}
      </div>
    </form>
  );
}

function toInput(d: Draft, editing?: HouseholdFact): FactInput {
  const body: FactInput = { text: d.text.trim(), topic: d.topic, agents: d.agents };
  if (d.property_id) body.property_id = d.property_id;
  else if (editing?.property_id) body.clear_property = true;
  if (d.check_kind) body.check_kind = d.check_kind;
  else if (editing?.check_kind) body.clear_check = true;
  return body;
}

export default function HouseholdFacts() {
  const [facts, setFacts] = useState<HouseholdFact[] | null>(null);
  const [options, setOptions] = useState<FactOptions | null>(null);
  const [properties, setProperties] = useState<Property[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [showArchived, setShowArchived] = useState(false);

  const load = () => listFacts().then(setFacts).catch((e) => setError(e.message));
  useEffect(() => {
    load();
    getFactOptions().then(setOptions).catch((e) => setError(e.message));
    listProperties().then(setProperties).catch(() => setProperties([]));
  }, []);

  const run = async (fn: () => Promise<unknown>) => {
    setSaving(true);
    setError(null);
    try {
      await fn();
      await load();
      return true;
    } catch (e) {
      setError((e as Error).message);
      return false;
    } finally {
      setSaving(false);
    }
  };

  const active = (facts ?? []).filter((f) => f.status === "active");
  const archived = (facts ?? []).filter((f) => f.status === "archived");

  const row = (f: HouseholdFact) =>
    editing === f.id && options ? (
      <li key={f.id} className="px-4 py-3">
        <FactForm
          initial={{
            text: f.text,
            topic: f.topic,
            property_id: f.property_id ?? "",
            agents: f.agents,
            check_kind: f.check_kind ?? "",
          }}
          options={options}
          properties={properties}
          saving={saving}
          submitLabel="Save"
          onSubmit={async (d) => {
            if (await run(() => updateFact(f.id, toInput(d, f)))) setEditing(null);
          }}
          onCancel={() => setEditing(null)}
        />
      </li>
    ) : (
      <li key={f.id} className="px-4 py-3 flex gap-3 items-start">
        <div className="flex-1 min-w-0">
          <p className={`text-sm ${f.status === "archived" ? "text-content-muted line-through" : "text-content-primary"}`}>
            {f.text}
          </p>
          <div className="mt-1 flex flex-wrap gap-1.5 items-center text-xs text-content-muted">
            <Badge variant="neutral">{TOPIC_LABEL[f.topic] ?? f.topic}</Badge>
            {f.property && <Badge variant="info">{f.property}</Badge>}
            <span>{f.agents.length ? f.agents.join(", ") : "All agents"}</span>
            {f.check_kind && (
              <Badge variant="warning">{options?.checks[f.check_kind] ?? "Also checked in code"}</Badge>
            )}
            {f.source && <span>· added by {f.source}</span>}
          </div>
        </div>
        <div className="flex gap-1 shrink-0">
          {f.status === "active" ? (
            <>
              <Button size="sm" variant="ghost" onClick={() => setEditing(f.id)}>
                Edit
              </Button>
              <Button size="sm" variant="ghost" onClick={() => run(() => updateFact(f.id, { status: "archived" }))}>
                Archive
              </Button>
            </>
          ) : (
            <>
              <Button size="sm" variant="ghost" onClick={() => run(() => updateFact(f.id, { status: "active" }))}>
                Restore
              </Button>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  if (confirm("Delete this fact for good?")) run(() => deleteFact(f.id));
                }}
              >
                Delete
              </Button>
            </>
          )}
        </div>
      </li>
    );

  return (
    <div className="space-y-4">
      <Card>
        <div className="flex items-start justify-between gap-4">
          <p className="text-sm text-content-secondary">
            Rules and decisions every agent follows, like a memory for the household. They go into the local
            model&apos;s instructions. Agents can suggest new facts; those wait in Approvals.
          </p>
          {!adding && (
            <Button size="sm" onClick={() => setAdding(true)} disabled={!options}>
              Add fact
            </Button>
          )}
        </div>
        {adding && options && (
          <div className="mt-4">
            <FactForm
              initial={EMPTY}
              options={options}
              properties={properties}
              saving={saving}
              submitLabel="Add fact"
              onSubmit={async (d) => {
                if (await run(() => createFact(toInput(d)))) setAdding(false);
              }}
              onCancel={() => setAdding(false)}
            />
          </div>
        )}
        {error && <p className="mt-3 text-sm text-red-600">{error}</p>}
      </Card>

      <Card padding="none">
        {facts && active.length === 0 && <p className="p-4 text-sm text-content-muted">No facts yet.</p>}
        <ul className="divide-y divide-border-subtle">{active.map(row)}</ul>
      </Card>

      {archived.length > 0 && (
        <div>
          <button
            type="button"
            className="text-xs text-content-muted hover:text-content-primary"
            onClick={() => setShowArchived((x) => !x)}
          >
            {showArchived ? "Hide" : "Show"} {archived.length} archived fact(s)
          </button>
          {showArchived && (
            <Card padding="none" className="mt-2">
              <ul className="divide-y divide-border-subtle">{archived.map(row)}</ul>
            </Card>
          )}
        </div>
      )}
    </div>
  );
}
