"use client";

import { useCallback, useEffect, useState } from "react";
import { PageHeader } from "@/components/ui/PageHeader";
import { Card } from "@/components/ui/Card";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import DataHealth from "@/components/DataHealth";
import AgentKillSwitch from "@/components/AgentKillSwitch";
import HouseholdFacts from "@/components/HouseholdFacts";
import {
  AgentAction,
  AgentKey,
  AgentKeyCreated,
  AgentProposal,
  AgentProposalStatus,
  AiStatus,
  approveAgentProposal,
  createAgentKey,
  getAiStatus,
  runReconciliation,
  runCategorizer,
  runTaxWatch,
  runPropertyWatch,
  runWeeklyBrief,
  listAgentActions,
  listAgentEvents,
  AgentEvent,
  AgentEventStatus,
  listAgentKeys,
  listAgentProposals,
  rejectAgentProposal,
  revertAgentProposal,
  revokeAgentKey,
} from "@/lib/api";

type Tab = "approvals" | "health" | "facts" | "events" | "keys" | "activity";

const STATUS_VARIANT: Record<AgentProposalStatus, "warning" | "success" | "neutral" | "error" | "info"> = {
  pending: "warning",
  applied: "success",
  rejected: "neutral",
  failed: "error",
  reverted: "info",
};

const ACTION_LABEL: Record<string, string> = {
  "transaction.categorize": "Categorize transactions",
  "property.expense.add": "Add property expense",
  "lease.payment.add": "Record rent payment",
  "salary.withholding.upsert": "Update W-2 figures",
  "document.intake": "From a document",
  "document.crosscheck": "Tax form check",
  "lease.update": "Update lease",
  "lease.create": "New lease",
  "insurance.policy.update": "Update insurance policy",
  "reconciliation.report": "Reconciliation",
  "merchant.categorize": "Categorize merchant",
  "tax.watch": "Tax watch",
  "property.watch": "Property watch",
  "property.land_value.set": "Set land value",
  "weekly.brief": "Weekly brief",
  "rule.create": "New rule",
};

type Finding = { label: string; document_value: string | null; app_value: string | null; difference: string | null; note: string | null };

type ReconFinding = {
  key: string; section: "payouts" | "rent" | "fees"; label: string;
  expected: string | null; actual: string | null; difference: string | null; note: string | null;
};
const RECON_SECTION: Record<ReconFinding["section"], string> = {
  payouts: "Statement payouts vs bank",
  rent: "Rent vs leases",
  fees: "Manager fees",
};

function ReconciliationDetails({ preview }: { preview: Record<string, unknown> }) {
  const findings = (preview.findings as ReconFinding[] | undefined) ?? [];
  const matched = (preview.matched as string[] | undefined) ?? [];
  const sections = (["payouts", "rent", "fees"] as const).filter((s) => findings.some((f) => f.section === s));
  return (
    <div className="space-y-4">
      {sections.map((s) => (
        <div key={s}>
          <h4 className="text-xs font-semibold uppercase tracking-wide text-content-muted mb-1">{RECON_SECTION[s]}</h4>
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead className="text-content-muted">
                <tr>
                  <th className="text-left py-1 pr-3 font-medium">Item</th>
                  <th className="text-right py-1 pr-3 font-medium">Expected</th>
                  <th className="text-right py-1 pr-3 font-medium">Found</th>
                  <th className="text-right py-1 font-medium">Difference</th>
                </tr>
              </thead>
              <tbody>
                {findings.filter((f) => f.section === s).map((f) => (
                  <tr key={f.key} className="border-t border-border-subtle align-top">
                    <td className="py-1.5 pr-3">
                      <span className="font-medium text-content-primary">{f.label}</span>
                      {f.note && <span className="block text-content-muted">{f.note}</span>}
                    </td>
                    <td className="py-1.5 pr-3 text-right tabular-nums">{f.expected ?? "—"}</td>
                    <td className="py-1.5 pr-3 text-right tabular-nums text-content-muted">{f.actual ?? "—"}</td>
                    <td className="py-1.5 text-right tabular-nums font-medium">{f.difference ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ))}
      {matched.length > 0 && <p className="text-xs text-content-muted">✓ {matched.join(" · ")}</p>}
    </div>
  );
}

type TaxWatchItem = {
  key: string; kind: "moved" | "estimate" | "driver"; label: string;
  before: string | null; after: string | null; difference: string | null; note: string | null;
};

type PropWatchItem = {
  key: string; kind: "spend" | "renewal" | "vacancy"; property: string; label: string;
  amount: string | null; when: string | null; note: string | null;
};
type EmailDraft = { property: string; topic: string; subject: string; body: string };
const PROP_KIND: Record<PropWatchItem["kind"], string> = {
  spend: "Spending over the limit",
  renewal: "Leases ending",
  vacancy: "Vacant units",
};

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <Button
      size="sm"
      variant="secondary"
      onClick={() => {
        navigator.clipboard.writeText(text).then(() => {
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        });
      }}
    >
      {copied ? "Copied" : "Copy"}
    </Button>
  );
}

function PropertyWatchDetails({ preview }: { preview: Record<string, unknown> }) {
  const items = (preview.items as PropWatchItem[] | undefined) ?? [];
  const emails = (preview.emails as EmailDraft[] | undefined) ?? [];
  const kinds = (["spend", "renewal", "vacancy"] as const).filter((k) => items.some((i) => i.kind === k));
  return (
    <div className="space-y-4">
      {kinds.map((k) => (
        <div key={k}>
          <h4 className="text-xs font-semibold uppercase tracking-wide text-content-muted mb-1">{PROP_KIND[k]}</h4>
          <table className="w-full text-xs">
            <tbody>
              {items.filter((i) => i.kind === k).map((i) => (
                <tr key={i.key} className="border-t border-border-subtle align-top">
                  <td className="py-1.5 pr-3">
                    <span className="font-medium text-content-primary">{i.property}</span>
                    <span className="block text-content-secondary">{i.label}</span>
                    {i.note && <span className="block text-content-muted">{i.note}</span>}
                  </td>
                  <td className="py-1.5 pr-3 text-right whitespace-nowrap text-content-muted">{i.when}</td>
                  <td className="py-1.5 text-right tabular-nums font-medium">{i.amount}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ))}
      {emails.length > 0 && (
        <div className="space-y-2">
          <h4 className="text-xs font-semibold uppercase tracking-wide text-content-muted">Email drafts for the manager</h4>
          {emails.map((e, n) => (
            <details key={n} className="rounded-lg border border-border-subtle p-3">
              <summary className="cursor-pointer text-sm text-content-primary">
                {e.property}: {e.subject}
              </summary>
              <pre className="mt-2 whitespace-pre-wrap font-sans text-sm text-content-secondary">{e.body}</pre>
              <div className="mt-2">
                <CopyButton text={`Subject: ${e.subject}\n\n${e.body}`} />
              </div>
            </details>
          ))}
        </div>
      )}
    </div>
  );
}

function BriefDetails({ preview }: { preview: Record<string, unknown> }) {
  const brief = preview.brief as string | null | undefined;
  const sections = (preview.sections as { title: string; lines: string[] }[] | undefined) ?? [];
  return (
    <div className="space-y-3">
      {brief && <p className="text-sm text-content-primary">{brief}</p>}
      <div className="grid gap-3 sm:grid-cols-2">
        {sections.map((s) => (
          <div key={s.title} className="rounded-lg border border-border-subtle p-3">
            <h4 className="text-xs font-semibold uppercase tracking-wide text-content-muted mb-1">{s.title}</h4>
            <ul className="space-y-0.5">
              {s.lines.map((l, i) => (
                <li key={i} className="text-xs text-content-secondary">
                  {l}
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
    </div>
  );
}

function TaxWatchDetails({ preview }: { preview: Record<string, unknown> }) {
  const items = (preview.items as TaxWatchItem[] | undefined) ?? [];
  const heads = items.filter((i) => i.kind !== "driver");
  const drivers = items.filter((i) => i.kind === "driver");
  return (
    <div className="space-y-3">
      {heads.map((i) => (
        <div key={i.key} className="rounded-lg border border-border-subtle p-3">
          <p className="text-sm font-medium text-content-primary">{i.label}</p>
          {i.note && <p className="text-xs text-content-muted mt-1">{i.note}</p>}
        </div>
      ))}
      {drivers.length > 0 && (
        <table className="w-full text-xs">
          <thead className="text-content-muted">
            <tr>
              <th className="text-left py-1 pr-3 font-medium">What changed</th>
              <th className="text-right py-1 pr-3 font-medium">Before</th>
              <th className="text-right py-1 pr-3 font-medium">Now</th>
              <th className="text-right py-1 font-medium">Change</th>
            </tr>
          </thead>
          <tbody>
            {drivers.map((d) => (
              <tr key={d.key} className="border-t border-border-subtle">
                <td className="py-1 pr-3">{d.label}</td>
                <td className="py-1 pr-3 text-right tabular-nums text-content-muted">{d.before}</td>
                <td className="py-1 pr-3 text-right tabular-nums">{d.after}</td>
                <td className="py-1 text-right tabular-nums font-medium">{d.difference}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function CrossCheckDetails({ preview }: { preview: Record<string, unknown> }) {
  const findings = (preview.findings as Finding[] | undefined) ?? [];
  const matched = (preview.matched as string[] | undefined) ?? [];
  return (
    <div className="space-y-3">
      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="text-content-muted">
            <tr>
              <th className="text-left py-1 pr-3 font-medium">Item</th>
              <th className="text-right py-1 pr-3 font-medium">Form</th>
              <th className="text-right py-1 pr-3 font-medium">App</th>
              <th className="text-right py-1 font-medium">Difference</th>
            </tr>
          </thead>
          <tbody>
            {findings.map((f, i) => (
              <tr key={i} className="border-t border-border-subtle align-top">
                <td className="py-1.5 pr-3">
                  <span className="font-medium text-content-primary">{f.label}</span>
                  {f.note && <span className="block text-content-muted">{f.note}</span>}
                </td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{f.document_value ?? "—"}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums text-content-muted">{f.app_value ?? "—"}</td>
                <td className="py-1.5 text-right tabular-nums font-medium">{f.difference ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {matched.length > 0 && <p className="text-xs text-content-muted">✓ Matches the app: {matched.join(" · ")}</p>}
    </div>
  );
}

// Items that change nothing: one "Mark reviewed" button, no undo
const REVIEW_ONLY = ["document.crosscheck", "reconciliation.report", "tax.watch", "property.watch", "weekly.brief"];

type Change = { field: string; from: string | null; to: string | null };
type IntakeItem = { label: string; action_type: string; summary?: string; changes?: Change[] | null; warnings?: string[] };

function ChangesTable({ changes }: { changes: Change[] }) {
  return (
    <table className="w-full text-xs">
      <thead className="text-content-muted">
        <tr>
          <th className="text-left py-1 pr-3 font-medium">Field</th>
          <th className="text-right py-1 pr-3 font-medium">Now</th>
          <th className="text-right py-1 font-medium">Proposed</th>
        </tr>
      </thead>
      <tbody>
        {changes.map((c) => (
          <tr key={c.field} className="border-t border-border-subtle">
            <td className="py-1 pr-3">{c.field.replace(/_/g, " ")}</td>
            <td className="py-1 pr-3 text-right tabular-nums text-content-muted">{c.from ?? "—"}</td>
            <td className="py-1 text-right tabular-nums font-medium">{c.to ?? "—"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function IntakeDetails({ preview }: { preview: Record<string, unknown> }) {
  const items = (preview.items as IntakeItem[] | undefined) ?? [];
  const skipped = (preview.skipped as { line: string; reason: string }[] | undefined) ?? [];
  const checks = (preview.checks as { check: string; ok: boolean; message: string }[] | undefined) ?? [];
  return (
    <div className="space-y-3">
      <ol className="space-y-2">
        {items.map((it, i) => (
          <li key={i} className="rounded-lg border border-border-subtle p-3">
            <p className="text-sm font-medium text-content-primary">{it.label}</p>
            {it.summary && <p className="text-xs text-content-muted">{it.summary}</p>}
            {it.changes && it.changes.length > 0 && (
              <div className="mt-2">
                <ChangesTable changes={it.changes} />
              </div>
            )}
          </li>
        ))}
      </ol>
      {checks.length > 0 && (
        <ul className="text-xs space-y-0.5">
          {checks.map((c, i) => (
            <li key={i} className={c.ok ? "text-content-muted" : "text-orange-700 dark:text-orange-400"}>
              {c.ok ? "✓" : "⚠"} {c.message}
            </li>
          ))}
        </ul>
      )}
      {skipped.length > 0 && (
        <details className="text-xs">
          <summary className="cursor-pointer text-content-muted">Not included ({skipped.length})</summary>
          <ul className="mt-2 space-y-1">
            {skipped.map((s, i) => (
              <li key={i}>
                <span className="text-content-secondary">{s.line}</span>
                <span className="text-content-muted"> · {s.reason}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function when(ts: string | null): string {
  if (!ts) return "—";
  return new Date(ts).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

// ─── Approvals ───────────────────────────────────────────────────────────────

function PreviewDetails({ p }: { p: AgentProposal }) {
  const preview = p.preview ?? {};
  const txns = Array.isArray(preview.transactions)
    ? (preview.transactions as { id: string; date: string; name: string; amount: string; current_category: string | null }[])
    : null;
  const changes = Array.isArray(preview.changes) ? (preview.changes as Change[]) : null;
  const isIntake = p.action_type === "document.intake" || p.action_type === "merchant.categorize";
  const isCheck = p.action_type === "document.crosscheck";
  const isRecon = p.action_type === "reconciliation.report";
  const isTax = p.action_type === "tax.watch";
  const isProp = p.action_type === "property.watch";
  const isBrief = p.action_type === "weekly.brief";

  return (
    <div className="space-y-3">
      {preview.summary && <p className="text-sm font-medium text-content-primary">{preview.summary}</p>}
      {preview.warnings && preview.warnings.length > 0 && (
        <ul className="text-sm text-orange-700 dark:text-orange-400 space-y-1">
          {preview.warnings.map((w, i) => (
            <li key={i}>⚠ {w}</li>
          ))}
        </ul>
      )}
      {txns && (
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead className="text-content-muted">
              <tr>
                <th className="text-left py-1 pr-3 font-medium">Date</th>
                <th className="text-left py-1 pr-3 font-medium">Transaction</th>
                <th className="text-right py-1 pr-3 font-medium">Amount</th>
                <th className="text-left py-1 font-medium">Current category</th>
              </tr>
            </thead>
            <tbody>
              {txns.slice(0, 50).map((t) => (
                <tr key={t.id} className="border-t border-border-subtle">
                  <td className="py-1 pr-3 whitespace-nowrap">{t.date}</td>
                  <td className="py-1 pr-3">{t.name}</td>
                  <td className="py-1 pr-3 text-right tabular-nums">{t.amount}</td>
                  <td className="py-1">{t.current_category ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {txns.length > 50 && <p className="text-xs text-content-muted mt-1">…and {txns.length - 50} more</p>}
        </div>
      )}
      {changes && changes.length > 0 && <ChangesTable changes={changes} />}
      {isIntake && <IntakeDetails preview={preview} />}
      {isCheck && <CrossCheckDetails preview={preview} />}
      {isRecon && <ReconciliationDetails preview={preview} />}
      {isTax && <TaxWatchDetails preview={preview} />}
      {isProp && <PropertyWatchDetails preview={preview} />}
      {isBrief && <BriefDetails preview={preview} />}
      <details className="text-xs">
        <summary className="cursor-pointer text-content-muted">Exact change (payload)</summary>
        <pre className="mt-2 p-3 bg-subtle rounded-lg overflow-x-auto">{JSON.stringify(p.payload, null, 2)}</pre>
      </details>
    </div>
  );
}

function ProposalCard({ p, onChanged }: { p: AgentProposal; onChanged: () => void }) {
  const [busy, setBusy] = useState<"approve" | "reject" | "revert" | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function run(kind: "approve" | "reject" | "revert") {
    setError(null);
    let reason: string | undefined;
    if (kind === "reject") {
      const r = window.prompt("Reason for rejecting (optional; the agent can see it):", "");
      if (r === null) return;
      reason = r;
    }
    if (kind === "revert" && !window.confirm("Undo this change?")) return;
    setBusy(kind);
    try {
      if (kind === "approve") await approveAgentProposal(p.id);
      if (kind === "reject") await rejectAgentProposal(p.id, reason);
      if (kind === "revert") await revertAgentProposal(p.id);
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }

  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3 mb-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2 mb-1">
            <Badge variant={STATUS_VARIANT[p.status]}>
              {REVIEW_ONLY.includes(p.action_type) && p.status === "applied" ? "reviewed" : p.status}
            </Badge>
            <Badge variant="purple">{ACTION_LABEL[p.action_type] ?? p.action_type}</Badge>
          </div>
          <h3 className="font-semibold text-content-primary">{p.title}</h3>
          <p className="text-xs text-content-muted">
            {p.agent_name ? `Proposed by ${p.agent_name}` : "Proposed in the app"} · {when(p.created_at)}
            {p.decided_at && ` · decided ${when(p.decided_at)}`}
            {p.reverted_at && ` · reverted ${when(p.reverted_at)}`}
          </p>
        </div>
        <div className="flex gap-2 shrink-0">
          {p.status === "pending" && REVIEW_ONLY.includes(p.action_type) && (
            <Button size="sm" loading={busy === "approve"} disabled={!!busy} onClick={() => run("approve")}>
              Mark reviewed
            </Button>
          )}
          {p.status === "pending" && !REVIEW_ONLY.includes(p.action_type) && (
            <>
              <Button size="sm" loading={busy === "approve"} disabled={!!busy} onClick={() => run("approve")}>
                Approve
              </Button>
              <Button size="sm" variant="secondary" loading={busy === "reject"} disabled={!!busy} onClick={() => run("reject")}>
                Reject
              </Button>
            </>
          )}
          {p.status === "applied" && !REVIEW_ONLY.includes(p.action_type) && (
            <Button size="sm" variant="secondary" loading={busy === "revert"} disabled={!!busy} onClick={() => run("revert")}>
              Undo
            </Button>
          )}
        </div>
      </div>
      {p.rationale && <p className="text-sm text-content-secondary mb-3 whitespace-pre-line">{p.rationale}</p>}
      <PreviewDetails p={p} />
      {p.error && (
        <p className="mt-3 text-sm text-red-600 dark:text-red-400">
          {p.status === "rejected" ? "Reason: " : "Error: "}
          {p.error}
        </p>
      )}
      {error && <p className="mt-3 text-sm text-red-600 dark:text-red-400">{error}</p>}
    </Card>
  );
}

function ApprovalsTab({ onCount }: { onCount: (n: number) => void }) {
  const [filter, setFilter] = useState<AgentProposalStatus | "all">("pending");
  const [items, setItems] = useState<AgentProposal[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reconBusy, setReconBusy] = useState(false);
  const [reconMsg, setReconMsg] = useState<string | null>(null);
  const [catBusy, setCatBusy] = useState(false);
  const [taxBusy, setTaxBusy] = useState(false);
  const [propBusy, setPropBusy] = useState(false);
  const [briefBusy, setBriefBusy] = useState(false);

  const load = useCallback(() => {
    setError(null);
    listAgentProposals(filter === "all" ? undefined : filter)
      .then((rows) => {
        // The weekly brief goes first
        setItems([...rows].sort((a, b) => Number(b.action_type === "weekly.brief") - Number(a.action_type === "weekly.brief")));
        if (filter === "pending") onCount(rows.length);
      })
      .catch((e) => setError(e.message));
    if (filter !== "pending") listAgentProposals("pending").then((r) => onCount(r.length)).catch(() => {});
  }, [filter, onCount]);

  useEffect(load, [load]);

  async function reconcile() {
    setReconBusy(true);
    setReconMsg(null);
    try {
      const r = await runReconciliation();
      setReconMsg(
        r.new_findings
          ? `${r.new_findings} new item(s) to look at, through ${r.period.end}.`
          : `Everything reconciles through ${r.period.end}` +
              (r.already_reviewed ? ` (${r.already_reviewed} item(s) you've already reviewed).` : "."),
      );
      load();
    } catch (e) {
      setReconMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setReconBusy(false);
    }
  }

  async function weeklyBrief() {
    setBriefBusy(true);
    setReconMsg(null);
    try {
      await runWeeklyBrief();
      setReconMsg("This week's brief is at the top of the list.");
      load();
    } catch (e) {
      setReconMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setBriefBusy(false);
    }
  }

  async function propertyWatch() {
    setPropBusy(true);
    setReconMsg(null);
    try {
      const r = await runPropertyWatch();
      setReconMsg(
        r.new_items
          ? `${r.new_items} property item(s) and ${r.emails} email draft(s) are waiting below.` +
              (r.problem ? ` ${r.problem}` : "")
          : "Nothing new on the properties" + (r.already_reviewed ? ` (${r.already_reviewed} already reviewed).` : "."),
      );
      load();
    } catch (e) {
      setReconMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setPropBusy(false);
    }
  }

  async function taxWatch() {
    setTaxBusy(true);
    setReconMsg(null);
    try {
      const r = await runTaxWatch();
      const fmt = (v: number) => Math.abs(v).toLocaleString(undefined, { maximumFractionDigits: 0 });
      const where = r.balance.total < 0 ? `refund of about $${fmt(r.balance.total)}` : `about $${fmt(r.balance.total)} owed`;
      setReconMsg(
        `${r.year} projection: ${where}; safe harbor ${r.safe_harbor.met ? "met" : "not met"}. ` +
          (r.new_items ? "A tax watch report is waiting below." : "Nothing new to report."),
      );
      load();
    } catch (e) {
      setReconMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setTaxBusy(false);
    }
  }

  async function categorize() {
    setCatBusy(true);
    setReconMsg(null);
    try {
      const r = await runCategorizer();
      setReconMsg(
        `Categorizer started for transactions since ${r.since}. Suggestions appear here over the next few ` +
          "minutes (it needs the local AI on the GPU PC).",
      );
    } catch (e) {
      setReconMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setCatBusy(false);
    }
  }

  const filters: (AgentProposalStatus | "all")[] = ["pending", "applied", "rejected", "failed", "reverted", "all"];
  return (
    <div>
      <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
        <p className="text-xs text-content-muted">
          Agents run on their own: categorizer daily; property watchdog and weekly brief on Mondays; tax
          watcher on the 5th; reconciliation on the 20th.
          {reconMsg && <span className="block text-content-secondary">{reconMsg}</span>}
        </p>
        <span className="flex flex-wrap gap-2">
          <Button size="sm" loading={briefBusy} onClick={weeklyBrief}>
            Weekly brief
          </Button>
          <Button size="sm" variant="secondary" loading={propBusy} onClick={propertyWatch}>
            Run property watchdog
          </Button>
          <Button size="sm" variant="secondary" loading={taxBusy} onClick={taxWatch}>
            Run tax watcher
          </Button>
          <Button size="sm" variant="secondary" loading={catBusy} onClick={categorize}>
            Run categorizer
          </Button>
          <Button size="sm" variant="secondary" loading={reconBusy} onClick={reconcile}>
            Run reconciliation
          </Button>
        </span>
      </div>
      <div className="flex flex-wrap gap-2 mb-4">
        {filters.map((f) => (
          <button
            key={f}
            type="button"
            onClick={() => setFilter(f)}
            className={`text-xs px-2.5 py-1 rounded-lg border font-medium capitalize ${
              filter === f
                ? "bg-primary-700 border-primary-700 text-white"
                : "border-border text-content-secondary hover:bg-subtle"
            }`}
          >
            {f}
          </button>
        ))}
      </div>
      {error && <p className="text-sm text-red-600">{error}</p>}
      {items === null && !error && <p className="text-sm text-content-muted">Loading…</p>}
      {items?.length === 0 && (
        <Card>
          <p className="text-sm text-content-muted">
            {filter === "pending"
              ? "Nothing waiting for review. When an agent proposes a change, it shows up here."
              : "No proposals."}
          </p>
        </Card>
      )}
      <div className="space-y-4">
        {items?.map((p) => (
          <ProposalCard key={p.id} p={p} onChanged={load} />
        ))}
      </div>
    </div>
  );
}

// ─── Keys ────────────────────────────────────────────────────────────────────

function NewKeyBox({ created, onDone }: { created: AgentKeyCreated; onDone: () => void }) {
  const mcpUrl = typeof window !== "undefined" ? `${window.location.origin}/mcp` : "/mcp";
  const claudeCmd = `claude mcp add --transport http myfintech ${mcpUrl} --header "Authorization: Bearer ${created.key}"`;
  const [copied, setCopied] = useState<string | null>(null);
  function copy(label: string, text: string) {
    navigator.clipboard?.writeText(text).then(() => {
      setCopied(label);
      setTimeout(() => setCopied(null), 2000);
    });
  }
  return (
    <Card className="border-green-300 dark:border-green-800">
      <h3 className="font-semibold text-content-primary mb-1">Key created: {created.name}</h3>
      <p className="text-sm text-content-muted mb-3">Copy it now. It won&apos;t be shown again.</p>
      <div className="space-y-3 text-sm">
        <div>
          <div className="flex items-center justify-between mb-1">
            <span className="text-xs font-medium text-content-muted">Key</span>
            <button className="text-xs text-primary-600" onClick={() => copy("key", created.key)}>
              {copied === "key" ? "Copied" : "Copy"}
            </button>
          </div>
          <code className="block p-2 bg-subtle rounded break-all">{created.key}</code>
        </div>
        <div>
          <div className="flex items-center justify-between mb-1">
            <span className="text-xs font-medium text-content-muted">MCP server URL (home network only)</span>
            <button className="text-xs text-primary-600" onClick={() => copy("url", mcpUrl)}>
              {copied === "url" ? "Copied" : "Copy"}
            </button>
          </div>
          <code className="block p-2 bg-subtle rounded break-all">{mcpUrl}</code>
        </div>
        <div>
          <div className="flex items-center justify-between mb-1">
            <span className="text-xs font-medium text-content-muted">Claude Code</span>
            <button className="text-xs text-primary-600" onClick={() => copy("cmd", claudeCmd)}>
              {copied === "cmd" ? "Copied" : "Copy"}
            </button>
          </div>
          <code className="block p-2 bg-subtle rounded break-all">{claudeCmd}</code>
        </div>
        <p className="text-xs text-content-muted">
          Other MCP clients (Claude Desktop, OpenWebUI…): use the URL with the header{" "}
          <code>Authorization: Bearer &lt;key&gt;</code>. The same key also works on the REST API for GET requests.
        </p>
      </div>
      <div className="mt-4">
        <Button size="sm" variant="secondary" onClick={onDone}>
          Done
        </Button>
      </div>
    </Card>
  );
}

function AiStatusLine({ status }: { status: AiStatus }) {
  const dot = (ok: boolean) => (
    <span className={`inline-block h-2 w-2 rounded-full ${ok ? "bg-green-500" : "bg-red-500"}`} />
  );
  const llmOk = !!status.local_llm?.online;
  const ragOk = !!status.rag?.online;
  return (
    <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-content-muted">
      <span className="flex items-center gap-1.5">
        {dot(llmOk)} Local model ({status.local_model}): {llmOk ? "online" : "offline, is the GPU PC on?"}
      </span>
      <span className="flex items-center gap-1.5">
        {dot(ragOk)} Document search: {ragOk ? "online" : "offline"}
      </span>
      <span>Cloud AI for receipts: {status.cloud_ai_enabled ? "allowed" : "off"}</span>
    </div>
  );
}

function KeysTab() {
  const [keys, setKeys] = useState<AgentKey[] | null>(null);
  const [name, setName] = useState("");
  const [canPropose, setCanPropose] = useState(true);
  const [canOpenDocs, setCanOpenDocs] = useState(false);
  const [aiStatus, setAiStatus] = useState<AiStatus | null>(null);
  const [days, setDays] = useState("");
  const [created, setCreated] = useState<AgentKeyCreated | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    listAgentKeys().then(setKeys).catch((e) => setError(e.message));
  }, []);
  useEffect(load, [load]);
  useEffect(() => {
    getAiStatus().then(setAiStatus).catch(() => setAiStatus(null));
  }, []);

  async function create() {
    setError(null);
    setBusy(true);
    try {
      const k = await createAgentKey({
        name: name.trim(),
        scopes: ["read", ...(canPropose ? ["propose"] : []), ...(canOpenDocs ? ["documents"] : [])],
        expires_in_days: days ? Number(days) : null,
      });
      setCreated(k);
      setName("");
      setDays("");
      setCanOpenDocs(false);
      load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function revoke(k: AgentKey) {
    if (!window.confirm(`Revoke "${k.name}"? Agents using it stop working immediately.`)) return;
    try {
      await revokeAgentKey(k.id);
      load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  const input =
    "rounded-lg border border-border bg-card text-content-primary px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-primary-500";

  return (
    <div className="space-y-4">
      {created && <NewKeyBox created={created} onDone={() => setCreated(null)} />}
      {aiStatus && <AiStatusLine status={aiStatus} />}
      <Card>
        <h3 className="font-semibold text-content-primary mb-1">New agent key</h3>
        <p className="text-sm text-content-muted mb-4">
          A key acts as you. Agents can read your household&apos;s data and, with &quot;Can propose changes&quot;, suggest
          changes that wait here for your approval. They can never change anything directly. Raw documents
          (paystubs, statements, leases) stay home: agents ask questions about them and your local model answers.
        </p>
        <div className="flex flex-wrap items-end gap-3">
          <label className="text-xs font-medium text-content-muted">
            Name
            <input
              className={`${input} block mt-1 w-56`}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g. Claude Code on desktop"
            />
          </label>
          <label className="text-xs font-medium text-content-muted">
            Expires after (days)
            <input
              className={`${input} block mt-1 w-32`}
              type="number"
              min={1}
              value={days}
              onChange={(e) => setDays(e.target.value)}
              placeholder="never"
            />
          </label>
          <label className="flex items-center gap-2 text-sm text-content-secondary pb-2">
            <input type="checkbox" checked={canPropose} onChange={(e) => setCanPropose(e.target.checked)} />
            Can propose changes
          </label>
          <label
            className="flex items-center gap-2 text-sm text-content-secondary pb-2"
            title="Lets the agent download the original files. Only for agents whose model runs on your home network."
          >
            <input type="checkbox" checked={canOpenDocs} onChange={(e) => setCanOpenDocs(e.target.checked)} />
            Can open raw documents (local agents only)
          </label>
          <Button size="sm" loading={busy} disabled={!name.trim()} onClick={create}>
            Create key
          </Button>
        </div>
        {error && <p className="mt-3 text-sm text-red-600">{error}</p>}
      </Card>
      <Card padding="none">
        <table className="w-full text-sm">
          <thead className="text-xs text-content-muted">
            <tr className="border-b border-border-subtle">
              <th className="text-left font-medium px-4 py-2">Name</th>
              <th className="text-left font-medium px-4 py-2">Key</th>
              <th className="text-left font-medium px-4 py-2">Access</th>
              <th className="text-left font-medium px-4 py-2">Last used</th>
              <th className="px-4 py-2" />
            </tr>
          </thead>
          <tbody>
            {keys?.length === 0 && (
              <tr>
                <td colSpan={5} className="px-4 py-4 text-content-muted">
                  No keys yet.
                </td>
              </tr>
            )}
            {keys?.map((k) => (
              <tr key={k.id} className="border-b border-border-subtle last:border-0">
                <td className="px-4 py-2 text-content-primary">{k.name}</td>
                <td className="px-4 py-2 font-mono text-xs">{k.key_prefix}…</td>
                <td className="px-4 py-2">
                  {k.revoked_at ? (
                    <Badge variant="neutral">revoked</Badge>
                  ) : k.expires_at && new Date(k.expires_at) < new Date() ? (
                    <Badge variant="neutral">expired</Badge>
                  ) : (
                    <span className="text-xs text-content-secondary">
                      {k.scopes.includes("propose") ? "Read + propose" : "Read only"}
                      {k.scopes.includes("documents") && " + documents"}
                      {k.expires_at && ` · until ${new Date(k.expires_at).toLocaleDateString()}`}
                    </span>
                  )}
                </td>
                <td className="px-4 py-2 text-xs text-content-muted">{when(k.last_used_at)}</td>
                <td className="px-4 py-2 text-right">
                  {!k.revoked_at && (
                    <Button size="sm" variant="ghost" onClick={() => revoke(k)}>
                      Revoke
                    </Button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </Card>
    </div>
  );
}

// ─── Activity ────────────────────────────────────────────────────────────────

function ActivityTab() {
  const [rows, setRows] = useState<AgentAction[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    listAgentActions(300).then(setRows).catch((e) => setError(e.message));
  }, []);

  return (
    <Card padding="none">
      {error && <p className="p-4 text-sm text-red-600">{error}</p>}
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="text-xs text-content-muted">
            <tr className="border-b border-border-subtle">
              <th className="text-left font-medium px-4 py-2">When</th>
              <th className="text-left font-medium px-4 py-2">Agent</th>
              <th className="text-left font-medium px-4 py-2">What</th>
              <th className="text-right font-medium px-4 py-2">Result</th>
            </tr>
          </thead>
          <tbody>
            {rows?.length === 0 && (
              <tr>
                <td colSpan={4} className="px-4 py-4 text-content-muted">
                  No agent activity yet.
                </td>
              </tr>
            )}
            {rows?.map((a) => (
              <tr key={a.id} className="border-b border-border-subtle last:border-0 align-top">
                <td className="px-4 py-2 text-xs text-content-muted whitespace-nowrap">{when(a.created_at)}</td>
                <td className="px-4 py-2 text-xs">{a.agent_name ?? "—"}</td>
                <td className="px-4 py-2 text-xs">
                  {a.kind === "request" ? (
                    <span className="font-mono">
                      {a.method} {a.path}
                      {a.query ? `?${a.query}` : ""}
                    </span>
                  ) : (
                    <span>
                      You {a.kind === "approve" ? "approved" : a.kind === "reject" ? "rejected" : a.kind === "revert" ? "undid" : "tried to apply"} a proposal
                      {a.detail ? ` (${a.detail})` : ""}
                    </span>
                  )}
                </td>
                <td className="px-4 py-2 text-xs text-right whitespace-nowrap">
                  {a.status_code != null && (
                    <Badge variant={a.status_code < 300 ? "success" : a.status_code < 500 ? "warning" : "error"}>
                      {a.status_code}
                    </Badge>
                  )}
                  {a.duration_ms != null && <span className="ml-2 text-content-muted">{a.duration_ms} ms</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

// ─── Events ──────────────────────────────────────────────────────────────────

function eventDetail(e: AgentEvent): string {
  const p = e.payload as Record<string, unknown>;
  const list = (v: unknown) => (Array.isArray(v) ? (v as string[]).filter(Boolean) : []);
  switch (e.type) {
    case "sync.completed": {
      const accts = list(p.accounts);
      return `${p.transactions_added ?? 0} new transaction(s)${accts.length ? ` from ${accts.join(", ")}` : ""}`;
    }
    case "statement.received": {
      const docs = list(p.documents);
      return docs.length ? docs.join(", ") : "";
    }
    case "document.uploaded":
      return (p.filename as string) || `${p.doc_kind ?? ""} document`;
    case "proposal.approved":
      return (p.title as string) || "";
    default:
      return "";
  }
}

const EVENT_BADGE: Record<AgentEventStatus, "success" | "warning" | "error" | "info"> = {
  done: "success",
  pending: "info",
  skipped: "warning",
  failed: "error",
};

function EventsTab() {
  const [rows, setRows] = useState<AgentEvent[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = () => listAgentEvents(150).then(setRows).catch((e) => setError(e.message));
  useEffect(() => {
    load();
    const t = setInterval(load, 30000);
    return () => clearInterval(t);
  }, []);

  return (
    <Card padding="none">
      <p className="px-4 pt-4 pb-2 text-xs text-content-muted">
        What happened in the app and which agents it started. Bursts (several accounts syncing at once) are
        merged into one event so each agent runs once.
      </p>
      {error && <p className="p-4 text-sm text-red-600">{error}</p>}
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="text-xs text-content-muted">
            <tr className="border-b border-border-subtle">
              <th className="text-left font-medium px-4 py-2">When</th>
              <th className="text-left font-medium px-4 py-2">Event</th>
              <th className="text-left font-medium px-4 py-2">Agents started</th>
              <th className="text-right font-medium px-4 py-2">Status</th>
            </tr>
          </thead>
          <tbody>
            {rows?.length === 0 && (
              <tr>
                <td colSpan={4} className="px-4 py-4 text-content-muted">
                  No events yet. They appear when accounts sync, documents are uploaded, statements are read, or you
                  approve a rule or lease change.
                </td>
              </tr>
            )}
            {rows?.map((e) => (
              <tr key={e.id} className="border-b border-border-subtle last:border-0 align-top">
                <td className="px-4 py-2 text-xs text-content-muted whitespace-nowrap">{when(e.created_at)}</td>
                <td className="px-4 py-2 text-xs">
                  <div className="font-medium text-content-primary">{e.label}</div>
                  <div className="text-content-muted">
                    {eventDetail(e)}
                    {e.source ? ` · ${e.source}` : ""}
                    {e.merged > 0 ? ` · ${e.merged + 1} merged` : ""}
                  </div>
                </td>
                <td className="px-4 py-2 text-xs">
                  {e.result && e.result.length > 0 ? (
                    <ul className="space-y-0.5">
                      {e.result.map((r, i) => (
                        <li key={i} className={r.ok ? "" : "text-red-600"}>
                          <span className="font-medium">{r.agent}</span>: {r.note}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <span className="text-content-muted">{e.error ?? (e.status === "pending" ? "Waiting…" : "—")}</span>
                  )}
                </td>
                <td className="px-4 py-2 text-xs text-right whitespace-nowrap">
                  <Badge variant={EVENT_BADGE[e.status]}>{e.status}</Badge>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

// ─── Page ────────────────────────────────────────────────────────────────────

export default function AgentsPage() {
  const [tab, setTab] = useState<Tab>("approvals");
  const [pending, setPending] = useState<number | null>(null);
  const tabs: { id: Tab; label: string }[] = [
    { id: "approvals", label: pending ? `Approvals (${pending})` : "Approvals" },
    { id: "health", label: "Data health" },
    { id: "facts", label: "Facts" },
    { id: "events", label: "Events" },
    { id: "keys", label: "Agent keys" },
    { id: "activity", label: "Activity" },
  ];
  return (
    <div>
      <PageHeader
        title="AI Agents"
        subtitle="Agents read your data through keys you control. Every change they suggest waits here for approval."
      />
      <AgentKillSwitch />
      <div className="flex gap-1 border-b border-border-subtle mb-6">
        {tabs.map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => setTab(t.id)}
            className={`px-4 py-2 text-sm font-medium border-b-2 -mb-px transition-colors ${
              tab === t.id
                ? "border-primary-600 text-primary-600 dark:text-primary-400 dark:border-primary-400"
                : "border-transparent text-content-muted hover:text-content-primary"
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>
      {tab === "approvals" && <ApprovalsTab onCount={setPending} />}
      {tab === "health" && <DataHealth />}
      {tab === "facts" && <HouseholdFacts />}
      {tab === "events" && <EventsTab />}
      {tab === "keys" && <KeysTab />}
      {tab === "activity" && <ActivityTab />}
    </div>
  );
}
