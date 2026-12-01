"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { DocumentIntake, listDocumentIntakes, runDocumentIntake } from "@/lib/api";

type Kind = DocumentIntake["doc_kind"];

/** Latest intake run per document for one kind; polls while any run is in progress. */
export function useDocumentIntakes(kind: Kind) {
  const [byDoc, setByDoc] = useState<Record<string, DocumentIntake>>({});
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const load = useCallback(async () => {
    try {
      const rows = await listDocumentIntakes(kind);
      setByDoc(Object.fromEntries(rows.map((r) => [r.doc_id, r])));
      if (timer.current) clearTimeout(timer.current);
      if (rows.some((r) => r.status === "queued" || r.status === "running")) {
        timer.current = setTimeout(load, 4000);
      }
    } catch {
      /* status is optional; the document list still works */
    }
  }, [kind]);

  useEffect(() => {
    load();
    return () => {
      if (timer.current) clearTimeout(timer.current);
    };
  }, [load]);

  const run = useCallback(
    async (docId: string) => {
      const r = await runDocumentIntake(kind, docId);
      setByDoc((prev) => ({ ...prev, [docId]: r }));
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(load, 3000);
    },
    [kind, load],
  );

  return { byDoc, run, reload: load };
}

const LABEL: Record<DocumentIntake["status"], string> = {
  queued: "Intake queued",
  running: "Reading…",
  waiting_ai: "Waiting for local AI",
  proposed: "Changes proposed",
  no_changes: "Up to date",
  unsupported: "Not supported",
  failed: "Intake failed",
  paused: "Agents paused",
};

const COLOR: Record<DocumentIntake["status"], string> = {
  queued: "bg-gray-100 text-gray-600",
  running: "bg-blue-100 text-blue-700",
  waiting_ai: "bg-amber-100 text-amber-800",
  proposed: "bg-purple-100 text-purple-700",
  no_changes: "bg-green-100 text-green-700",
  unsupported: "bg-gray-100 text-gray-500",
  failed: "bg-red-100 text-red-700",
  paused: "bg-gray-100 text-gray-600",
};

/** Status chip plus a Run / Re-run button for a document the intake agent can read. */
export function DocumentIntakeControl({
  intake,
  onRun,
}: {
  intake: DocumentIntake | undefined;
  onRun: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const inProgress = intake && (intake.status === "queued" || intake.status === "running");

  async function run() {
    setBusy(true);
    setErr(null);
    try {
      await onRun();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Couldn't start intake");
    } finally {
      setBusy(false);
    }
  }

  return (
    <span className="inline-flex items-center gap-2 flex-wrap">
      {intake && (
        <span
          className={`text-xs px-2 py-0.5 rounded-full font-medium ${COLOR[intake.status]}`}
          title={intake.error ?? intake.summary ?? undefined}
        >
          {LABEL[intake.status]}
        </span>
      )}
      {intake?.status === "proposed" && (
        <Link href="/agents" className="text-xs text-primary-600 hover:underline">
          Review
        </Link>
      )}
      {!inProgress && (
        <button
          onClick={run}
          disabled={busy}
          className="text-xs text-primary-600 hover:text-primary-800 font-medium px-2 py-1 rounded hover:bg-primary-50 transition disabled:opacity-50"
          title="The local AI reads this document and proposes updates for you to approve"
        >
          {busy ? "…" : intake ? "Re-run intake" : "Run intake"}
        </button>
      )}
      {err && <span className="text-xs text-red-600">{err}</span>}
    </span>
  );
}
