"use client";

import { useCallback, useEffect, useState } from "react";
import { Badge, button, Card, Empty, PageHeader, Spinner } from "@/components/ui";
import { failureMessage, formatWhen, getJson, postJson } from "@/lib/rflow";

type Draft = {
  id: string;
  to_email: string;
  subject: string;
  body: string;
  status: string;
  kind?: string;
  send_at?: string;
  context?: {
    company?: string;
    authorization?: { approval_problem?: string | null };
  };
};

type Queue = {
  pending: Draft[];
  approved: Draft[];
  sent: Draft[];
  footer?: string;
  compliance_notice?: string;
  error?: string;
};

export default function OutboxPage() {
  const [queue, setQueue] = useState<Queue | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState("");

  const load = useCallback(async () => {
    const data = await getJson<Queue>("outbox");
    if (!data || !Array.isArray(data.pending) || !Array.isArray(data.approved)) {
      setQueue(null);
      setMessage(data?.error || "Odchozí poštu se nepodařilo načíst.");
    } else {
      setQueue(data);
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const data = await getJson<Queue>("outbox");
      if (cancelled) return;
      if (!data || !Array.isArray(data.pending) || !Array.isArray(data.approved)) {
        setMessage(data?.error || "Odchozí poštu se nepodařilo načíst.");
      } else {
        setQueue(data);
      }
      setLoading(false);
    })();
    return () => { cancelled = true; };
  }, []);

  async function approve(draft: Draft) {
    setBusy(draft.id);
    setMessage("");
    const result = await postJson<{ success?: boolean; message?: string }>(
      `outbox/${encodeURIComponent(draft.id)}/approve`,
      { expected_review: { to_email: draft.to_email, subject: draft.subject, body: draft.body } },
    );
    setMessage(
      result.ok && result.data?.success
        ? "E-mail je schválený. Odeslání stále podléhá dalším kontrolám."
        : failureMessage(result.data, "E-mail se nepodařilo schválit."),
    );
    await load();
    setBusy("");
  }

  if (loading) return <Spinner />;

  return (
    <div className="space-y-6">
      <PageHeader
        title="Odchozí pošta"
        description="Každý e-mail si před schválením jednotlivě přečtěte. Schválení samo o sobě nepotvrzuje odeslání."
        actions={<button className={button.secondary} onClick={() => void load()}>Obnovit</button>}
      />
      {message && <p role="status" className="rounded-md border border-edge bg-panel px-4 py-3 text-sm">{message}</p>}
      {queue && (
        <>
          <section className="space-y-3">
            <h2 className="text-lg font-semibold">Ke schválení ({queue.pending.length})</h2>
            {queue.pending.length === 0 && <Card><Empty title="Žádné e-maily ke schválení" copy="Nové návrhy se zobrazí zde." /></Card>}
            {queue.pending.map((draft) => (
              <Card key={draft.id} className="space-y-3 p-5">
                <p className="text-sm text-ink-2">{draft.context?.company || "Firma neuvedena"} · {draft.to_email}</p>
                <h3 className="font-semibold">{draft.subject || "(bez předmětu)"}</h3>
                <p className="whitespace-pre-wrap text-sm">{draft.body}</p>
                {queue.footer && (draft.kind === "sequence" || draft.kind === "followup")
                  && !draft.body.trimEnd().endsWith(queue.footer) && (
                  <p className="whitespace-pre-wrap text-sm text-ink-2">{queue.footer}</p>
                )}
                {queue.compliance_notice && <p className="text-sm text-wait">{queue.compliance_notice}</p>}
                {draft.context?.authorization?.approval_problem && (
                  <p className="text-sm text-bad">{draft.context.authorization.approval_problem}</p>
                )}
                <button
                  className={button.primary}
                  disabled={!!busy || !!draft.context?.authorization?.approval_problem}
                  onClick={() => void approve(draft)}
                >
                  {busy === draft.id ? "Schvaluji…" : "Schválit tento e-mail"}
                </button>
              </Card>
            ))}
          </section>
          <section className="space-y-3">
            <h2 className="text-lg font-semibold">Schválené ({queue.approved.length})</h2>
            {queue.approved.length === 0 && <p className="text-sm text-ink-2">Žádné schválené e-maily nečekají.</p>}
            {queue.approved.map((draft) => (
              <Card key={draft.id} className="flex flex-wrap items-center justify-between gap-3 p-4">
                <div><p>{draft.subject || "(bez předmětu)"}</p><p className="text-sm text-ink-2">{draft.to_email} · {formatWhen(draft.send_at)}</p></div>
                <Badge status={draft.status} />
              </Card>
            ))}
          </section>
        </>
      )}
    </div>
  );
}
