"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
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
  formatWhen,
  getJson,
  personName,
  plural,
  type Conversation,
  type Outbox,
  type OutboxItem,
  postJson,
} from "@/lib/rflow";

type Filter = "all" | "needs" | "open" | "waiting";

const FILTERS: { key: Filter; label: string; match: (c: Conversation) => boolean }[] = [
  { key: "all", label: "Vše", match: () => true },
  { key: "needs", label: "Čeká na vás", match: (c) => c.status === "needs_human" || !!c.draft },
  {
    key: "open",
    label: "Otevřené",
    match: (c) => c.status !== "closed" && c.status !== "awaiting_reply",
  },
  { key: "waiting", label: "Bez odpovědi", match: (c) => c.status === "awaiting_reply" },
];

type Bubble = {
  key: string;
  direction: "sent" | "auto" | "in";
  at?: string;
  body: string;
  subject?: string;
  draftId?: string;
  scheduled?: boolean;
};

export default function ConversationsPage() {
  const [convos, setConvos] = useState<Conversation[]>([]);
  const [outbox, setOutbox] = useState<Outbox | null>(null);
  const [loading, setLoading] = useState(true);
  const [filter, setFilter] = useState<Filter>("all");
  const [selectedId, setSelectedId] = useState<string>("");
  const [reply, setReply] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [editId, setEditId] = useState<string | null>(null);
  const [edit, setEdit] = useState({ subject: "", body: "" });

  const load = useCallback(async () => {
    const [list, queue] = await Promise.all([
      getJson<Conversation[]>("conversations?awaiting=1"),
      getJson<Outbox>("outbox"),
    ]);
    setConvos(list || []);
    setOutbox(queue);
    setLoading(false);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const [list, queue] = await Promise.all([
        getJson<Conversation[]>("conversations?awaiting=1"),
        getJson<Outbox>("outbox"),
      ]);
      if (cancelled) return;
      setConvos(list || []);
      setOutbox(queue);
      setLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const shown = useMemo(() => {
    const match = FILTERS.find((entry) => entry.key === filter)?.match || (() => true);
    return convos.filter(match);
  }, [convos, filter]);

  const selected =
    convos.find((convo) => convo.id === selectedId) ||
    shown.find((convo) => convo.status === "needs_human" || convo.draft) ||
    shown[0] ||
    null;

  const replies = (outbox?.pending || []).filter((item) => item.kind === "reply");
  const scheduled = (outbox?.approved || []).filter((item) => item.kind === "reply");

  const bubbles = useMemo(() => {
    if (!selected) return [];
    const list: Bubble[] = [];
    (selected.emails || []).forEach((email, index) => {
      list.push({
        key: `email-${index}-${email.sent_at || ""}`,
        direction: "sent",
        at: email.sent_at,
        subject: email.subject,
        body: email.body,
      });
    });
    (selected.thread || []).forEach((entry, index) => {
      list.push({
        key: `msg-${index}-${entry.timestamp || ""}`,
        direction: entry.sender === "prospect" ? "in" : "auto",
        at: entry.timestamp,
        body: entry.content || "",
      });
    });
    const drafts: OutboxItem[] = replies.filter(
      (item) => item.prospect_id === selected.prospect_id,
    );
    if (selected.draft && !drafts.some((item) => item.id === selected.draft?.id)) {
      drafts.push({
        id: selected.draft.id,
        subject: selected.draft.subject,
        body: selected.draft.body,
        send_at: selected.draft.send_at,
        status: "pending_review",
      });
    }
    drafts.forEach((item) => {
      list.push({
        key: `draft-${item.id}`,
        direction: "sent",
        at: item.send_at || item.created_at,
        subject: item.subject,
        body: item.body || "",
        draftId: item.id,
      });
    });
    scheduled
      .filter((item) => item.prospect_id === selected.prospect_id)
      .forEach((item) => {
        list.push({
          key: `scheduled-${item.id}`,
          direction: "sent",
          at: item.send_at || item.created_at,
          subject: item.subject,
          body: item.body || "",
          scheduled: true,
        });
      });
    return list.sort((a, b) => {
      const x = Date.parse(a.at || "") || Number.POSITIVE_INFINITY;
      const y = Date.parse(b.at || "") || Number.POSITIVE_INFINITY;
      return x - y;
    });
  }, [selected, replies, scheduled]);

  async function saveReply() {
    if (!selected || !reply.trim()) {
      setMessage("Napište text odpovědi.");
      return;
    }
    setBusy(true);
    const result = await postJson(`conversations/${encodeURIComponent(selected.id)}/reply`, {
      body: reply.trim(),
    });
    setMessage(
      result.ok
        ? "Odpověď je uložená a čeká na schválení."
        : failureMessage(result.data, "Odpověď se nepodařilo uložit."),
    );
    if (result.ok) setReply("");
    await load();
    setBusy(false);
  }

  async function approveDraft(id: string) {
    setBusy(true);
    const result = await postJson(`outbox/${encodeURIComponent(id)}/approve`);
    setMessage(
      result.ok
        ? "Koncept je schválený a zařazený k odeslání."
        : failureMessage(result.data, "Koncept se nepodařilo schválit."),
    );
    await load();
    setBusy(false);
  }

  async function saveDraft(id: string) {
    setBusy(true);
    const result = await postJson(`outbox/${encodeURIComponent(id)}/edit`, edit);
    setMessage(
      result.ok
        ? "Koncept je upravený."
        : failureMessage(result.data, "Úpravu se nepodařilo uložit."),
    );
    if (result.ok) setEditId(null);
    await load();
    setBusy(false);
  }

  return (
    <div>
      <PageHeader
        title="Konverzace"
        description="Celá komunikace s každým kontaktem: odeslané e-maily, odpovědi i naplánované follow-upy."
      />

      {message ? (
        <div className="mb-3 rounded-md border border-edge bg-panel px-4 py-3 text-sm text-ink-2">
          {message}
        </div>
      ) : null}

      <div className="mb-3 flex flex-wrap gap-1">
        {FILTERS.map((entry) => (
          <button
            key={entry.key}
            onClick={() => setFilter(entry.key)}
            aria-pressed={filter === entry.key}
            className={`rounded-md px-3 py-1.5 text-sm transition-colors ${
              filter === entry.key
                ? "bg-panel-2 font-medium text-ink"
                : "text-ink-2 hover:bg-panel-2 hover:text-ink"
            }`}
          >
            {entry.label}
            <span className="ml-2 text-xs text-ink-3">
              {convos.filter(entry.match).length}
            </span>
          </button>
        ))}
      </div>

      {loading ? <Spinner /> : null}

      {!loading && !convos.length ? (
        <Card>
          <Empty
            title="Zatím žádná konverzace"
            copy="Jakmile někdo odpoví, celé vlákno se objeví tady."
          />
        </Card>
      ) : null}

      {!loading && convos.length ? (
        <div className="grid gap-4 lg:grid-cols-[minmax(240px,0.8fr)_minmax(0,1.4fr)]">
          <div className="scroll-quiet flex max-h-[70vh] flex-col gap-2 overflow-y-auto">
            {!shown.length ? (
              <Card className="px-4 py-4 text-sm text-ink-2">Nic v tomto filtru.</Card>
            ) : null}
            {shown.map((convo) => {
              const needs = convo.status === "needs_human" || !!convo.draft;
              const active = selected?.id === convo.id;
              return (
                <button
                  key={convo.id}
                  onClick={() => {
                    setSelectedId(convo.id);
                    setMessage("");
                    setEditId(null);
                  }}
                  className={`w-full rounded-md border bg-panel px-3 py-3 text-left transition-colors ${
                    active ? "border-edge-strong" : "border-edge hover:bg-panel-2"
                  }`}
                >
                  <span className="flex items-baseline justify-between gap-2">
                    <span className={`text-sm ${needs ? "font-semibold" : ""}`}>
                      {personName(convo)}
                    </span>
                    <span className="shrink-0 text-xs text-ink-3">
                      {formatWhen(convo.updated_at)}
                    </span>
                  </span>
                  <span className="mt-0.5 block text-xs text-ink-2">
                    {convo.company || convo.prospect_email || ""}
                  </span>
                  <span className="mt-1 block truncate text-xs text-ink-2">
                    {lastLine(convo)}
                  </span>
                </button>
              );
            })}
          </div>

          {selected ? (
            <Card className="px-4 py-4">
              <div className="mb-3 flex flex-wrap items-start justify-between gap-2 border-b border-edge pb-3">
                <div>
                  <h2 className="text-base font-semibold">{personName(selected)}</h2>
                  <p className="text-sm text-ink-2">
                    {[selected.company, selected.prospect_email].filter(Boolean).join(" · ")}
                  </p>
                </div>
                <Badge status={selected.status} />
              </div>

              <div className="scroll-quiet flex max-h-[46vh] flex-col gap-2 overflow-y-auto py-1">
                {!bubbles.length ? (
                  <p className="py-4 text-sm text-ink-2">Zatím žádné zprávy ve vlákně.</p>
                ) : null}
                {bubbles.map((bubble) => {
                  if (bubble.draftId) {
                    const id = bubble.draftId;
                    const editing = editId === id;
                    return (
                      <div
                        key={bubble.key}
                        className="rounded-md border border-edge bg-panel-2 px-3 py-3"
                      >
                        <p className="mb-2 text-xs font-medium text-wait">
                          Koncept čeká na vaše schválení
                          {bubble.at ? ` · ${formatWhen(bubble.at)}` : ""}
                        </p>
                        {editing ? (
                          <div className="space-y-2">
                            <input
                              className={input}
                              value={edit.subject}
                              onChange={(event) =>
                                setEdit({ ...edit, subject: event.target.value })
                              }
                              aria-label="Předmět konceptu"
                            />
                            <textarea
                              className={`${input} min-h-28`}
                              value={edit.body}
                              onChange={(event) => setEdit({ ...edit, body: event.target.value })}
                              aria-label="Obsah konceptu"
                            />
                            <div className="flex gap-2">
                              <button
                                className={button.primary}
                                disabled={busy}
                                onClick={() => saveDraft(id)}
                              >
                                Uložit
                              </button>
                              <button
                                className={button.secondary}
                                onClick={() => setEditId(null)}
                              >
                                Zrušit
                              </button>
                            </div>
                          </div>
                        ) : (
                          <>
                            <p className="whitespace-pre-wrap text-sm">{bubble.body}</p>
                            <div className="mt-2 flex flex-wrap gap-2">
                              <button
                                className={button.primary}
                                disabled={busy}
                                onClick={() => approveDraft(id)}
                              >
                                Schválit a odeslat
                              </button>
                              <button
                                className={button.secondary}
                                onClick={() => {
                                  setEditId(id);
                                  setEdit({
                                    subject: bubble.subject || "",
                                    body: bubble.body,
                                  });
                                }}
                              >
                                Upravit
                              </button>
                            </div>
                          </>
                        )}
                      </div>
                    );
                  }
                  const sent = bubble.direction !== "in";
                  return (
                    <div
                      key={bubble.key}
                      className={`max-w-[92%] rounded-xl px-3 py-2 text-sm ${
                        sent
                          ? "self-end bg-[var(--surface-3)]"
                          : "self-start border border-edge bg-panel-2"
                      }`}
                    >
                      <p className="mb-1 text-[11px] text-ink-3">
                        {bubble.direction === "auto" ? "rFlow · automaticky" : null}
                        {bubble.direction === "sent"
                          ? bubble.scheduled
                            ? "Naplánováno"
                            : "Odesláno"
                          : null}
                        {bubble.direction === "in" ? personName(selected) : null}
                        {bubble.at ? ` · ${formatWhen(bubble.at)}` : ""}
                        {bubble.subject ? ` · ${bubble.subject}` : ""}
                      </p>
                      <p className="whitespace-pre-wrap">{bubble.body}</p>
                    </div>
                  );
                })}
              </div>

              {selected.prospect_id && selected.prospect_status !== "opted_out" ? (
                <div className="mt-4 border-t border-edge pt-3">
                  <label className="mb-1 block text-xs font-medium text-ink-2" htmlFor="reply">
                    Ruční odpověď
                  </label>
                  <textarea
                    id="reply"
                    className={`${input} min-h-24`}
                    placeholder="Napište, co chcete poslat…"
                    value={reply}
                    onChange={(event) => setReply(event.target.value)}
                  />
                  <div className="mt-2 flex flex-wrap items-center gap-3">
                    <button className={button.primary} disabled={busy} onClick={saveReply}>
                      Uložit ke schválení
                    </button>
                    <span className="text-xs text-ink-3">
                      Odpověď odejde až po vašem schválení.
                    </span>
                  </div>
                </div>
              ) : (
                <p className="mt-4 border-t border-edge pt-3 text-sm text-ink-2">
                  Tomuto kontaktu nelze odpovědět (odhlásil se nebo nemá adresu).
                </p>
              )}
            </Card>
          ) : null}
        </div>
      ) : null}

      {!loading && convos.length ? (
        <p className="mt-3 text-xs text-ink-3">
          {replies.length
            ? `${replies.length} ${plural(replies.length, "odpověď čeká", "odpovědi čekají", "odpovědí čeká")} na schválení.`
            : "Žádná odpověď nečeká na schválení."}
        </p>
      ) : null}
    </div>
  );
}

function lastLine(convo: Conversation): string {
  const messages = convo.thread || [];
  const last = messages[messages.length - 1];
  if (last?.content) return last.content;
  const emails = convo.emails || [];
  const email = emails[emails.length - 1];
  if (email?.body) return email.body;
  return convo.status === "awaiting_reply" ? "Čeká na odpověď" : "Bez zpráv";
}
