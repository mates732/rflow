"use client";

import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import {
  Badge,
  button,
  Card,
  input,
  PageHeader,
  Spinner,
} from "@/components/ui";
import {
  failureMessage,
  getJson,
  type Inboxes,
  postJson,
  type SendingMode,
} from "@/lib/rflow";

const MODE_LABELS: Record<string, string> = {
  manual: "Ruční",
  approval_queue: "Schvalovací fronta",
  automatic: "Automatický",
};

export default function SettingsPage() {
  const router = useRouter();
  const [mode, setMode] = useState<SendingMode | null>(null);
  const [inboxes, setInboxes] = useState<Inboxes | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [form, setForm] = useState({
    address: "",
    name: "",
    smtp_host: "",
    smtp_port: "587",
    username: "",
    password: "",
  });

  const load = useCallback(async () => {
    const [sending, mailboxes] = await Promise.all([
      getJson<SendingMode>("sending-mode"),
      getJson<Inboxes>("inboxes"),
    ]);
    setMode(sending);
    setInboxes(mailboxes);
    setLoading(false);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const [sending, mailboxes] = await Promise.all([
        getJson<SendingMode>("sending-mode"),
        getJson<Inboxes>("inboxes"),
      ]);
      if (cancelled) return;
      setMode(sending);
      setInboxes(mailboxes);
      setLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  async function setSending(modeName: "manual" | "approval_queue") {
    setBusy(true);
    const result = await postJson("sending-mode", { mode: modeName });
    setMessage(
      result.ok
        ? `Režim odesílání: ${MODE_LABELS[modeName].toLowerCase()}.`
        : failureMessage(result.data, "Režim se nepodařilo změnit."),
    );
    await load();
    setBusy(false);
  }

  async function connectSmtp() {
    if (!form.address.trim() || !form.smtp_host.trim() || !form.password) {
      setMessage("Vyplňte adresu, SMTP server a heslo.");
      return;
    }
    setBusy(true);
    const result = await postJson<{ success?: boolean; address?: string; message?: string }>(
      "inboxes/connect/smtp",
      {
        address: form.address.trim(),
        name: form.name.trim(),
        smtp_host: form.smtp_host.trim(),
        smtp_port: Number(form.smtp_port) || 587,
        username: form.username.trim(),
        password: form.password,
      },
    );
    setMessage(
      result.ok
        ? `Schránka ${result.data?.address || form.address} je připojená.`
        : failureMessage(result.data, "Schránku se nepodařilo připojit."),
    );
    if (result.ok) {
      setForm({ address: "", name: "", smtp_host: "", smtp_port: "587", username: "", password: "" });
    }
    await load();
    setBusy(false);
  }

  if (loading) return <Spinner />;

  const currentMode = mode?.mode || "approval_queue";

  return (
    <div className="space-y-6">
      <PageHeader
        title="Nastavení"
        description="Schránky, ze kterých se odesílá, a základní pravidla kampaní."
      />

      {message ? (
        <div className="rounded-md border border-edge bg-panel px-4 py-3 text-sm text-ink-2">
          {message}
        </div>
      ) : null}

      <section>
        <h2 className="mb-2 text-sm font-semibold">Odesílání e-mailů</h2>
        <Card className="px-5 py-4">
          <p className="text-sm">
            Nyní: <strong>{MODE_LABELS[currentMode] || currentMode}</strong>
          </p>
          <p className="mt-1 text-sm text-ink-2">
            Každý e-mail před odesláním projde kontrolami blokací, odhlášení,
            duplicit, adres a oprávnění.
          </p>
          <div className="mt-4 flex flex-wrap gap-2">
            <button
              className={currentMode === "manual" ? button.secondary : button.primary}
              disabled={busy || currentMode === "manual"}
              onClick={() => setSending("manual")}
            >
              Ruční režim
            </button>
            <button
              className={currentMode === "approval_queue" ? button.secondary : button.primary}
              disabled={busy || currentMode === "approval_queue"}
              onClick={() => setSending("approval_queue")}
            >
              Schvalovací fronta
            </button>
          </div>
          <p className="mt-3 text-xs text-ink-3">
            Automatické odesílání se zapíná jen výslovně, v místním dashboardu
            v části Nastavení.
          </p>
        </Card>
      </section>

      <section>
        <h2 className="mb-2 text-sm font-semibold">E-mailové schránky</h2>
        <Card className="divide-y divide-[var(--line)]">
          {!inboxes?.native ? (
            <p className="px-5 py-4 text-sm text-ink-2">
              Odesílání přes vlastní schránky vyžaduje Gmail, Microsoft 365 nebo
              SMTP. Aktuální poskytovatel je nastavený na Instantly.
            </p>
          ) : !inboxes.inboxes?.length ? (
            <p className="px-5 py-4 text-sm text-ink-2">Zatím není připojená žádná schránka.</p>
          ) : (
            inboxes.inboxes.map((inbox) => (
              <div
                key={inbox.id}
                className="flex flex-wrap items-center justify-between gap-2 px-5 py-3"
              >
                <div>
                  <p className="text-sm font-medium">
                    {inbox.address || "Hlavní schránka"}
                    {inbox.main ? <span className="ml-2 text-xs text-ink-3">hlavní</span> : null}
                  </p>
                  <p className="text-xs text-ink-2">
                    Dnes {inbox.cold_sent_today ?? 0} z {inbox.cold_cap ?? 0} e-mailů
                    {inbox.first_emails_waiting
                      ? ` · ${inbox.first_emails_waiting} čeká`
                      : ""}
                  </p>
                </div>
                <Badge status={inbox.state === "sending" ? "active" : inbox.state} />
              </div>
            ))
          )}
        </Card>
        {inboxes?.sending_paused ? (
          <p className="mt-2 text-sm text-wait">Veškeré odesílání je pozastavené. Spustíte je v Přehledu.</p>
        ) : null}
      </section>

      <section>
        <h2 className="mb-2 text-sm font-semibold">Připojit schránku (SMTP)</h2>
        <Card className="px-5 py-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-ink-2">E-mailová adresa</span>
              <input
                className={input}
                type="email"
                value={form.address}
                onChange={(event) => setForm({ ...form, address: event.target.value })}
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-ink-2">Jméno odesílatele</span>
              <input
                className={input}
                value={form.name}
                onChange={(event) => setForm({ ...form, name: event.target.value })}
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-ink-2">SMTP server</span>
              <input
                className={input}
                placeholder="smtp.vasedomena.cz"
                value={form.smtp_host}
                onChange={(event) => setForm({ ...form, smtp_host: event.target.value })}
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-ink-2">Port</span>
              <input
                className={input}
                inputMode="numeric"
                value={form.smtp_port}
                onChange={(event) => setForm({ ...form, smtp_port: event.target.value })}
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-ink-2">
                Uživatelské jméno
              </span>
              <input
                className={input}
                placeholder="Stejné jako adresa"
                value={form.username}
                onChange={(event) => setForm({ ...form, username: event.target.value })}
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-ink-2">Heslo</span>
              <input
                className={input}
                type="password"
                autoComplete="new-password"
                value={form.password}
                onChange={(event) => setForm({ ...form, password: event.target.value })}
              />
            </label>
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <button className={button.primary} disabled={busy} onClick={connectSmtp}>
              Připojit schránku
            </button>
            <span className="text-xs text-ink-3">
              Gmail a Microsoft 365 se přihlašují v prohlížeči na počítači, kde
              rFlow běží, v místním dashboardu.
            </span>
          </div>
        </Card>
      </section>

      <section>
        <h2 className="mb-2 text-sm font-semibold">Přihlášení a bezpečnost</h2>
        <Card className="px-5 py-4">
          <p className="text-sm text-ink-2">
            Dashboard je dostupný jen s přístupovým tokenem a přihlášení se ukládá
            do zabezpečené cookie. Token se nikdy neposílá do e-mailů.
          </p>
          <button
            className={`${button.secondary} mt-3`}
            onClick={async () => {
              await fetch("/api/auth/logout", { method: "POST" });
              router.push("/login");
            }}
          >
            Odhlásit se
          </button>
        </Card>
      </section>
    </div>
  );
}
