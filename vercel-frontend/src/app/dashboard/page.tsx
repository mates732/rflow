"use client";

import { useCallback, useEffect, useState } from "react";
import { button, Card, PageHeader, Spinner } from "@/components/ui";
import {
  activityLabel,
  formatWhen,
  getJson,
  type Overview,
  plural,
  postJson,
} from "@/lib/rflow";

export default function OverviewPage() {
  const [data, setData] = useState<Overview | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [pilotToday, setPilotToday] = useState(false);

  const load = useCallback(async () => {
    const overview = await getJson<Overview>("overview");
    setData(overview);
    setError(overview ? "" : "Přehled se nepodařilo načíst.");
    setLoading(false);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const overview = await getJson<Overview>("overview");
      if (cancelled) return;
      setPilotToday(new Intl.DateTimeFormat("en-CA", {
        timeZone: "Europe/Prague", year: "numeric", month: "2-digit", day: "2-digit",
      }).format(new Date()) === "2026-12-08");
      setData(overview);
      setError(overview ? "" : "Přehled se nepodařilo načíst.");
      setLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  async function toggleSending(action: "pause" | "resume") {
    setBusy(true);
    const result = await postJson(`sending/${action}`);
    if (!result.ok) setError("Změnu se nepodařilo uložit.");
    await load();
    setBusy(false);
  }

  if (loading) return <Spinner />;

  const paused = !!data?.sending_paused;
  const running = data?.campaigns.running ?? 0;
  const total = data?.campaigns.total ?? 0;
  const awaiting = data?.outbox.awaiting_approval ?? 0;
  const scheduled = data?.outbox.scheduled ?? 0;

  const stateLine = paused
    ? `Odesílání je pozastavené.${data?.sending_paused_reason ? ` Důvod: ${data.sending_paused_reason}.` : ""}`
    : running
      ? `Odesílání běží, ${running} ${plural(running, "aktivní kampaň", "aktivní kampaně", "aktivních kampaní")}.`
      : total
        ? "Kampaně čekají na spuštění."
        : "Zatím není žádná kampaň.";

  const kpis = [
    { label: "Firmy", value: data?.companies ?? 0, note: "firem celkem" },
    { label: "Kontakty", value: data?.contacts ?? 0, note: "lidí k oslovení" },
    { label: "Odeslané e-maily", value: data?.emails_sent ?? 0, note: "odesláno z vašich schránek" },
    { label: "Odpovědi", value: data?.replies ?? 0, note: "kontaktů odpovědělo" },
    { label: "Pozitivní odpovědi", value: data?.positive_replies ?? 0, note: "mají zájem nebo chtějí schůzku" },
    { label: "Ke schválení", value: awaiting, note: "e-mailů čeká na vás" },
  ];

  return (
    <div className="space-y-6">
      <PageHeader title="Přehled" description="Stav outreachu a výsledky na jednom místě." />

      {error ? (
        <div className="rounded-md border border-edge bg-panel px-4 py-3 text-sm text-bad">
          {error}
        </div>
      ) : null}

      {pilotToday && (
        <Card className="space-y-2 px-5 py-4">
          <h2 className="font-semibold">Dnešní plán: až 5 nových e-mailů</h2>
          <p className="text-sm text-ink-2">
            Každý návrh musíte v aplikaci schválit zvlášť. Skutečný počet závisí na
            nalezených firmách a splnění kontrol; schválení neznamená automaticky odeslání.
          </p>
          <a className={button.secondary} href="/outbox">Zkontrolovat e-maily ({awaiting})</a>
        </Card>
      )}

      <Card className="flex flex-wrap items-center justify-between gap-4 px-5 py-4">
        <div>
          <p className="text-xs uppercase tracking-wide text-ink-3">Stav odesílání</p>
          <p className="mt-1 flex items-center gap-2 text-lg font-medium">
            <span
              aria-hidden="true"
              className={`h-2 w-2 rounded-full ${paused ? "bg-bad" : "bg-good"}`}
            />
            {stateLine}
          </p>
          <p className="mt-1 text-sm text-ink-2">
            {scheduled
              ? `${scheduled} ${plural(scheduled, "e-mail naplánován", "e-maily naplánovány", "e-mailů naplánováno")} k odeslání.`
              : "Nic naplánovaného k odeslání."}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          {paused ? (
            <button className={button.primary} disabled={busy} onClick={() => toggleSending("resume")}>
              Spustit odesílání
            </button>
          ) : (
            <button className={button.secondary} disabled={busy} onClick={() => toggleSending("pause")}>
              Pozastavit odesílání
            </button>
          )}
          <a className={button.ghost} href="/campaigns">
            Kampaně
          </a>
        </div>
      </Card>

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-3">
        {kpis.map((kpi) => (
          <Card key={kpi.label} className="px-4 py-4">
            <p className="text-sm text-ink-2">{kpi.label}</p>
            <p className="mt-1 text-3xl font-semibold tabular-nums">{kpi.value}</p>
            <p className="mt-1 text-xs text-ink-3">{kpi.note}</p>
          </Card>
        ))}
      </div>

      <Card className="px-5 py-4">
        <p className="text-xs uppercase tracking-wide text-ink-3">Poslední aktivita</p>
        <p className="mt-1 text-sm">
          {data?.last_activity ? (
            <>
              {activityLabel(data.last_activity.agent)}{" "}
              <span className="text-ink-2">· {formatWhen(data.last_activity.created_at)}</span>
            </>
          ) : (
            "Zatím žádná aktivita."
          )}
        </p>
      </Card>
    </div>
  );
}
