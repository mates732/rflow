"use client";

import { useCallback, useEffect, useState } from "react";
import {
  Badge,
  button,
  Card,
  Empty,
  input,
  PageHeader,
  Spinner,
} from "@/components/ui";
import {
  failureMessage,
  formatDate,
  getJson,
  type Campaign,
  type Outbox,
  type OutboxItem,
  plural,
  postJson,
} from "@/lib/rflow";

export default function CampaignsPage() {
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [outbox, setOutbox] = useState<Outbox | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [editId, setEditId] = useState<string | null>(null);
  const [edit, setEdit] = useState({ to_email: "", subject: "", body: "" });

  const load = useCallback(async () => {
    const [list, queue] = await Promise.all([
      getJson<Campaign[]>("campaigns"),
      getJson<Outbox>("outbox"),
    ]);
    setCampaigns(list || []);
    setOutbox(queue);
    setLoading(false);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const [list, queue] = await Promise.all([
        getJson<Campaign[]>("campaigns"),
        getJson<Outbox>("outbox"),
      ]);
      if (cancelled) return;
      setCampaigns(list || []);
      setOutbox(queue);
      setLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const paused = !!outbox?.paused;
  const drafts = (outbox?.pending || []).filter((item) => item.kind !== "reply");
  const preview = drafts.slice(0, 5);

  async function sending(action: "pause" | "resume") {
    setBusy(true);
    const result = await postJson(`sending/${action}`);
    setMessage(
      result.ok
        ? action === "pause"
          ? "Odesílání je pozastavené."
          : "Odesílání je spuštěné."
        : failureMessage(result.data, "Změnu se nepodařilo uložit."),
    );
    await load();
    setBusy(false);
  }

  function startEdit(item: OutboxItem) {
    setEditId(item.id);
    setEdit({
      to_email: item.to_email || "",
      subject: item.subject || "",
      body: item.body || "",
    });
    setMessage("");
  }

  async function saveEdit(id: string) {
    setBusy(true);
    const result = await postJson(`outbox/${encodeURIComponent(id)}/edit`, edit);
    setMessage(
      result.ok
        ? "Úpravy jsou uložené. E-mail odejde v této podobě."
        : failureMessage(result.data, "Úpravy se nepodařilo uložit."),
    );
    if (result.ok) setEditId(null);
    await load();
    setBusy(false);
  }

  async function approve(id: string) {
    setBusy(true);
    const result = await postJson(`outbox/${encodeURIComponent(id)}/approve`);
    setMessage(
      result.ok
        ? "E-mail je schválený a zařazený k odeslání."
        : failureMessage(result.data, "E-mail se nepodařilo schválit."),
    );
    await load();
    setBusy(false);
  }

  async function endCampaign(campaign: Campaign) {
    const pending = drafts.filter((item) => item.campaign_id === campaign.id);
    if (!pending.length) {
      setMessage("Tato kampaň nemá žádné e-maily čekající na odeslání.");
      return;
    }
    if (!window.confirm(`Ukončit kampaň? Zruší se ${pending.length} konceptů čekajících na schválení.`)) {
      return;
    }
    setBusy(true);
    for (const item of pending) {
      await postJson(`outbox/${encodeURIComponent(item.id)}/reject`);
    }
    setMessage("Kampaň je ukončená, čekající koncepty jsou zrušené.");
    await load();
    setBusy(false);
  }

  return (
    <div>
      <PageHeader
        title="E-mailové kampaně"
        description="Kampaně a e-maily, které pro vás AI napsala. Než něco odejde, zkontrolujte příjemce, předmět i obsah."
        actions={
          paused ? (
            <button className={button.primary} disabled={busy} onClick={() => sending("resume")}>
              Spustit odesílání
            </button>
          ) : (
            <button className={button.secondary} disabled={busy} onClick={() => sending("pause")}>
              Pozastavit odesílání
            </button>
          )
        }
      />

      {message ? (
        <div className="mb-4 rounded-md border border-edge bg-panel px-4 py-3 text-sm text-ink-2">
          {message}
        </div>
      ) : null}

      {loading ? <Spinner /> : null}

      {!loading ? (
        <>
          <h2 className="mb-2 text-sm font-semibold">Náhled prvních pěti e-mailů</h2>
          <p className="mb-3 max-w-2xl text-sm text-ink-2">
            Než e-mail odejde, můžete upravit příjemce, předmět i obsah. Uložené změny
            se použijí při odesílání.
          </p>

          {!preview.length ? (
            <Card className="mb-6 px-5 py-5 text-sm text-ink-2">
              Momentálně není co kontrolovat. Nové e-maily se tu objeví, jak je rFlow napíše.
            </Card>
          ) : (
            <div className="mb-6 space-y-3">
              {preview.map((item) => {
                const editing = editId === item.id;
                return (
                  <Card key={item.id} className="px-5 py-4">
                    <div className="mb-3 flex flex-wrap items-start justify-between gap-2">
                      <div>
                        <p className="text-sm font-medium">
                          {item.context?.contact || item.to_email || "Příjemce"}
                        </p>
                        <p className="text-xs text-ink-2">
                          {[item.context?.company, item.context?.campaign]
                            .filter(Boolean)
                            .join(" · ")}
                        </p>
                      </div>
                      <Badge status={item.status} />
                    </div>

                    <label className="mb-3 block">
                      <span className="mb-1 block text-xs font-medium text-ink-2">Příjemce</span>
                      <input
                        className={input}
                        value={editing ? edit.to_email : item.to_email || ""}
                        disabled={!editing}
                        onChange={(event) => setEdit({ ...edit, to_email: event.target.value })}
                      />
                    </label>
                    <label className="mb-3 block">
                      <span className="mb-1 block text-xs font-medium text-ink-2">Předmět</span>
                      <input
                        className={input}
                        value={editing ? edit.subject : item.subject || ""}
                        disabled={!editing}
                        onChange={(event) => setEdit({ ...edit, subject: event.target.value })}
                      />
                    </label>
                    <label className="mb-3 block">
                      <span className="mb-1 block text-xs font-medium text-ink-2">Obsah</span>
                      <textarea
                        className={`${input} min-h-32`}
                        value={editing ? edit.body : item.body || ""}
                        disabled={!editing}
                        onChange={(event) => setEdit({ ...edit, body: event.target.value })}
                      />
                    </label>

                    <div className="flex flex-wrap gap-2">
                      {editing ? (
                        <>
                          <button
                            className={button.primary}
                            disabled={busy}
                            onClick={() => saveEdit(item.id)}
                          >
                            Uložit úpravy
                          </button>
                          <button className={button.secondary} onClick={() => setEditId(null)}>
                            Zrušit
                          </button>
                        </>
                      ) : (
                        <>
                          <button className={button.secondary} onClick={() => startEdit(item)}>
                            Upravit
                          </button>
                          <button
                            className={button.primary}
                            disabled={busy}
                            onClick={() => approve(item.id)}
                          >
                            Schválit a zařadit k odeslání
                          </button>
                        </>
                      )}
                    </div>
                  </Card>
                );
              })}
            </div>
          )}

          <h2 className="mb-2 text-sm font-semibold">Kampaně</h2>
          {!campaigns.length ? (
            <Card>
              <Empty
                title="Zatím žádné kampaně"
                copy="Kampaň vznikne, jakmile rFlow napíše první e-maily pro nalezené kontakty."
              />
            </Card>
          ) : (
            <div className="space-y-3">
              {campaigns.map((campaign) => (
                <CampaignRow
                  key={campaign.id}
                  campaign={campaign}
                  pending={drafts.filter((item) => item.campaign_id === campaign.id).length}
                  busy={busy}
                  onEnd={() => endCampaign(campaign)}
                />
              ))}
            </div>
          )}

          <p className="mt-3 text-xs text-ink-3">
            Spuštění a pozastavení platí pro odesílání jako celek. „Ukončit“ zruší
            koncepty této kampaně čekající na schválení; naplánované e-maily
            zastavíte pozastavením odesílání.
          </p>
        </>
      ) : null}
    </div>
  );
}

function CampaignRow({
  campaign,
  pending,
  busy,
  onEnd,
}: {
  campaign: Campaign;
  pending: number;
  busy: boolean;
  onEnd: () => void;
}) {
  const recipients = campaign.recipients || [];
  const total = recipients.length || (campaign.prospect_ids || []).length;
  const steps = (campaign.sequence || []).length;
  return (
    <Card className="px-5 py-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <h3 className="text-base font-semibold">{campaign.name || "Kampaň bez názvu"}</h3>
            <Badge status={campaign.status} />
          </div>
          <p className="mt-1 text-xs text-ink-2">
            {total} {plural(total, "kontakt", "kontakty", "kontaktů")} ·{" "}
            {steps} {plural(steps, "e-mail", "e-maily", "e-mailů")} v sekvenci
            {pending ? ` · ${pending} čeká na vás` : ""} · vytvořeno{" "}
            {formatDate(campaign.created_at)}
          </p>
        </div>
        <button className={button.secondary} disabled={busy} onClick={onEnd}>
          Ukončit
        </button>
      </div>
    </Card>
  );
}
