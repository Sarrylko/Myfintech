"use client";

import { useCallback, useEffect, useState } from "react";
import {
  FinancialDocument,
  deleteFinancialDocument,
  downloadFinancialDocument,
  listPolicyDocuments,
  uploadFinancialDocument,
} from "@/lib/api";
import { DocumentIntakeControl, useDocumentIntakes } from "@/components/DocumentIntakeStatus";

/** Category under Taxes → Documents for a policy's files. */
function categoryFor(policyType: string): string {
  if (policyType.startsWith("life_")) return "life_insurance";
  if (policyType === "disability") return "disability_insurance";
  if (["health", "dental", "vision"].includes(policyType)) return "health_insurance";
  if (policyType === "umbrella") return "umbrella_policy";
  return "insurance_other";
}

/**
 * Documents for one insurance policy (declarations pages, renewals). Each upload is read by the
 * local AI, which proposes updates to the policy's premium, coverage, deductible and dates.
 */
export default function PolicyDocuments({ policyId, policyType }: { policyId: string; policyType: string }) {
  const [docs, setDocs] = useState<FinancialDocument[]>([]);
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState("");
  const intakes = useDocumentIntakes("financial");

  const load = useCallback(() => {
    listPolicyDocuments(policyId).then(setDocs).catch((e) => setErr(e instanceof Error ? e.message : String(e)));
  }, [policyId]);
  useEffect(load, [load]);

  async function upload() {
    if (!file) return;
    setBusy("upload");
    setErr("");
    try {
      const doc = await uploadFinancialDocument(file, {
        document_type: "insurance",
        category: categoryFor(policyType),
        insurance_policy_id: policyId,
        description: "Uploaded on the policy",
      });
      setDocs((d) => [doc, ...d]);
      setFile(null);
      setTimeout(intakes.reload, 1500);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Upload failed");
    } finally {
      setBusy(null);
    }
  }

  async function remove(doc: FinancialDocument) {
    if (!window.confirm(`Delete ${doc.filename}?`)) return;
    setBusy(doc.id);
    try {
      await deleteFinancialDocument(doc.id);
      setDocs((d) => d.filter((x) => x.id !== doc.id));
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Delete failed");
    } finally {
      setBusy(null);
    }
  }

  return (
    <div>
      <h4 className="text-xs font-semibold text-gray-600 dark:text-gray-400 uppercase tracking-wide mb-1">
        Documents
      </h4>
      <p className="text-xs text-gray-400 mb-2">
        Upload the declarations page or renewal; the local AI proposes updates for you to approve.
      </p>
      <div className="flex items-center gap-2 flex-wrap mb-2">
        <input
          type="file"
          onChange={(e) => setFile(e.target.files?.[0] ?? null)}
          className="text-xs text-gray-600 dark:text-gray-400 max-w-full file:mr-2 file:py-1 file:px-2 file:rounded file:border-0 file:text-xs file:bg-gray-100 dark:file:bg-gray-800"
        />
        <button
          onClick={upload}
          disabled={!file || busy === "upload"}
          className="text-xs px-3 py-1 rounded-lg bg-primary-600 text-white hover:bg-primary-700 disabled:opacity-50"
        >
          {busy === "upload" ? "Uploading…" : "Upload"}
        </button>
      </div>
      {err && <p className="text-xs text-red-600 mb-2">{err}</p>}
      {docs.length === 0 ? (
        <p className="text-xs text-gray-400 text-center py-2">No documents yet</p>
      ) : (
        <ul className="divide-y divide-gray-100 dark:divide-gray-800">
          {docs.map((doc) => (
            <li key={doc.id} className="py-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs text-gray-700 dark:text-gray-300 truncate">{doc.filename}</span>
                <span className="flex gap-1 shrink-0">
                  <button
                    onClick={() => downloadFinancialDocument(doc.id, doc.filename)}
                    className="text-xs text-primary-600 hover:underline px-1"
                  >
                    Download
                  </button>
                  <button
                    onClick={() => remove(doc)}
                    disabled={busy === doc.id}
                    className="text-xs text-red-500 hover:underline px-1 disabled:opacity-50"
                  >
                    Delete
                  </button>
                </span>
              </div>
              <div className="mt-1">
                <DocumentIntakeControl intake={intakes.byDoc[doc.id]} onRun={() => intakes.run(doc.id)} />
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
