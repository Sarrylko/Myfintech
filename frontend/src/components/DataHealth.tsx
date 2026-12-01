"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Card } from "@/components/ui/Card";
import { Button } from "@/components/ui/Button";
import { DataHealthIssue, listDataHealth, suggestDataFixes } from "@/lib/api";

const AREA: Record<DataHealthIssue["area"], string> = {
  properties: "Properties",
  leases: "Leases",
  tax: "Tax inputs",
};

const SEVERITY: Record<DataHealthIssue["severity"], string> = {
  high: "bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-300",
  medium: "bg-amber-100 text-amber-800 dark:bg-amber-900/30 dark:text-amber-300",
  low: "bg-gray-100 text-gray-600 dark:bg-gray-800 dark:text-gray-300",
};

/** The data quality agent's live list: issues disappear as soon as they're fixed. */
export default function DataHealth() {
  const [items, setItems] = useState<DataHealthIssue[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    listDataHealth().then(setItems).catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, []);
  useEffect(load, [load]);

  async function fixes() {
    setBusy(true);
    setMsg(null);
    try {
      const r = await suggestDataFixes();
      const parts = [];
      if (r.proposed.length) parts.push(`${r.proposed.length} fix(es) added to Approvals: ${r.proposed.join("; ")}.`);
      if (r.skipped.length) parts.push(`Couldn't suggest: ${r.skipped.join("; ")}.`);
      setMsg(parts.join(" ") || "No new fixes to suggest from your documents.");
    } catch (e) {
      setMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const areas = (["properties", "leases", "tax"] as const).filter((a) => items?.some((i) => i.area === a));
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-content-muted">
          What&apos;s missing or inconsistent right now. Fix it in the app and it drops off this list.
          {msg && <span className="block text-content-secondary">{msg}</span>}
        </p>
        <span className="flex gap-2">
          <Button size="sm" variant="secondary" onClick={load}>
            Refresh
          </Button>
          <Button size="sm" variant="secondary" loading={busy} onClick={fixes}>
            Suggest fixes
          </Button>
        </span>
      </div>
      {error && <p className="text-sm text-red-600">{error}</p>}
      {items === null && !error && <p className="text-sm text-content-muted">Checking…</p>}
      {items?.length === 0 && (
        <Card>
          <p className="text-sm text-content-muted">No data problems found.</p>
        </Card>
      )}
      {areas.map((a) => (
        <Card key={a} padding="none">
          <h3 className="px-4 pt-3 pb-1 text-xs font-semibold uppercase tracking-wide text-content-muted">{AREA[a]}</h3>
          <ul className="divide-y divide-border-subtle">
            {items!
              .filter((i) => i.area === a)
              .map((i) => (
                <li key={i.key} className="px-4 py-3 flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <p className="text-sm text-content-primary">
                      <span className={`mr-2 text-[11px] px-1.5 py-0.5 rounded font-medium ${SEVERITY[i.severity]}`}>
                        {i.severity}
                      </span>
                      {i.title}
                    </p>
                    <p className="text-xs text-content-muted mt-1">{i.detail}</p>
                  </div>
                  <Link href={i.link} className="text-xs text-primary-600 hover:underline shrink-0">
                    Fix
                  </Link>
                </li>
              ))}
          </ul>
        </Card>
      ))}
    </div>
  );
}
