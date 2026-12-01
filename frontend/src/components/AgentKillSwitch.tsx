"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { getAgentPause, setAgentPause } from "@/lib/api";

/** One switch that pauses every agent: keys are refused and built-in agents skip their runs. */
export default function AgentKillSwitch() {
  const [paused, setPaused] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    getAgentPause().then((r) => setPaused(r.paused)).catch(() => setPaused(null));
  }, []);

  async function toggle() {
    if (paused === null) return;
    const next = !paused;
    if (next && !window.confirm("Pause all agents? Agent keys will be refused and scheduled agents will skip their runs until you resume.")) return;
    setBusy(true);
    setErr(null);
    try {
      setPaused((await setAgentPause(next)).paused);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  if (paused === null) return null;
  return (
    <div
      className={`mb-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border px-4 py-2.5 text-sm ${
        paused
          ? "border-red-300 bg-red-50 text-red-800 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300"
          : "border-border-subtle text-content-muted"
      }`}
    >
      <span>
        {paused
          ? "All agents are paused: agent keys are refused, and scheduled agents and uploads won't run them."
          : "Agents are running. Pause them all at once if anything looks wrong."}
        {err && <span className="block text-red-600">{err}</span>}
      </span>
      <Button size="sm" variant={paused ? "primary" : "secondary"} loading={busy} onClick={toggle}>
        {paused ? "Resume agents" : "Pause all agents"}
      </Button>
    </div>
  );
}
