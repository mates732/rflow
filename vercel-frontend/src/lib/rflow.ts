// Shared client-side helpers for the five rFlow screens. Every call goes
// through the existing proxy route, which forwards to the dashboard API with
// the signed-in token — no new backend surface.

export async function getJson<T>(path: string): Promise<T | null> {
  try {
    const response = await fetch(`/api/proxy/${path}`, { cache: "no-store" });
    if (!response.ok) return null;
    return (await response.json()) as T;
  } catch {
    return null;
  }
}

export async function postJson<T>(
  path: string,
  body?: unknown,
): Promise<{ ok: boolean; data: T | null }> {
  try {
    const response = await fetch(`/api/proxy/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = (await response.json().catch(() => null)) as T | null;
    return { ok: response.ok, data };
  } catch {
    return { ok: false, data: null };
  }
}

export function failureMessage(data: unknown, fallback: string): string {
  if (data && typeof data === "object" && "message" in data) {
    const message = (data as { message?: unknown }).message;
    if (typeof message === "string" && message) return message;
  }
  return fallback;
}

// ── Shapes ──

export type Overview = {
  companies: number;
  contacts: number;
  emails_sent: number;
  replies: number;
  positive_replies: number;
  campaigns: { total: number; running: number; by_status: Record<string, number> };
  outbox: { awaiting_approval: number; scheduled: number };
  sending_paused: boolean;
  sending_paused_reason: string;
  last_activity: { agent?: string; action_type?: string; created_at?: string } | null;
};

export type Prospect = {
  id: string;
  company?: string;
  first_name?: string;
  last_name?: string;
  email?: string;
  email_status?: string;
  source?: string;
  created_at?: string;
  status?: string;
  title?: string;
  phone?: string;
};

export type CampaignStep = {
  step: number;
  subject: string;
  body: string;
  delay_days?: number;
};

export type Campaign = {
  id: string;
  name?: string;
  status?: string;
  created_at?: string;
  sequence?: CampaignStep[];
  prospect_ids?: string[];
  recipients?: { id: string; email: string; status?: string; first_name?: string; last_name?: string }[];
};

export type OutboxItem = {
  id: string;
  kind?: string;
  to_email?: string;
  subject?: string;
  body?: string;
  status?: string;
  prospect_id?: string;
  campaign_id?: string;
  send_at?: string;
  created_at?: string;
  context?: { company?: string; contact?: string; campaign?: string };
};

export type Outbox = {
  paused?: string | boolean | null;
  pending?: OutboxItem[];
  approved?: OutboxItem[];
  sent?: OutboxItem[];
};

export type ThreadMessage = { sender?: string; content?: string; timestamp?: string };
export type ThreadEmail = { step: number; subject: string; body: string; sent_at?: string };

export type Conversation = {
  id: string;
  prospect_id?: string;
  company?: string;
  first_name?: string;
  last_name?: string;
  prospect_email?: string;
  status?: string;
  stage?: string;
  intent?: string;
  updated_at?: string;
  prospect_status?: string;
  thread?: ThreadMessage[];
  emails?: ThreadEmail[];
  draft?: { id: string; subject?: string; body?: string; send_at?: string } | null;
};

export type SendingMode = {
  mode?: string;
  provider?: string;
  held?: number;
};

export type Inbox = {
  id: string;
  address?: string;
  name?: string;
  state?: string;
  main?: boolean;
  cold_sent_today?: number;
  cold_cap?: number;
  first_emails_waiting?: number;
};

export type Inboxes = {
  native?: boolean;
  sending_paused?: string | null;
  inboxes?: Inbox[];
  max_daily_sends?: number;
  per_inbox_daily_cap?: number;
};

// ── Czech labels ──

const STATUS_LABELS: Record<string, [string, string]> = {
  new: ["Nový", "text-info"],
  queued: ["Ve frontě", "text-info"],
  contacted: ["Kontaktován", "text-info"],
  replied: ["Odpověděl", "text-good"],
  interested: ["Má zájem", "text-good"],
  meeting: ["Schůzka", "text-good"],
  closed_won: ["Vyhráno", "text-good"],
  closed_lost: ["Ztraceno", "text-ink-2"],
  lost: ["Ztraceno", "text-ink-2"],
  not_interested: ["Nemá zájem", "text-bad"],
  opted_out: ["Odhlášen", "text-bad"],
  bounced: ["Nedoručeno", "text-bad"],
  draft: ["Koncept", "text-wait"],
  active: ["Aktivní", "text-good"],
  paused: ["Pozastavená", "text-bad"],
  completed: ["Dokončená", "text-ink-2"],
  failed: ["Selhala", "text-bad"],
  open: ["Otevřená", "text-info"],
  closed: ["Uzavřená", "text-ink-2"],
  needs_human: ["Čeká na vás", "text-wait"],
  awaiting_reply: ["Čeká na odpověď", "text-info"],
  pending_review: ["Ke schválení", "text-wait"],
  approved: ["Naplánováno", "text-info"],
  sent: ["Odesláno", "text-good"],
  rejected: ["Zamítnuto", "text-ink-2"],
  cancelled: ["Zrušeno", "text-ink-2"],
  verified: ["Ověřená", "text-good"],
  risky: ["Catch-all", "text-wait"],
  guess: ["Neověřená", "text-ink-2"],
  invalid: ["Neplatná", "text-bad"],
};

export function statusLabel(status?: string): { label: string; tone: string } {
  const hit = STATUS_LABELS[(status || "").toLowerCase()];
  return hit ? { label: hit[0], tone: hit[1] } : { label: status || "—", tone: "text-ink-2" };
}

const SOURCE_LABELS: Record<string, string> = {
  scraped_mailto: "Z webu firmy",
  scraped: "Z webu firmy",
  hunter: "Hunter",
  pattern: "Odvozená adresa",
  manual: "Ručně",
  linkedin: "LinkedIn",
  search: "Webové hledání",
  imported: "Import",
};

export function sourceLabel(source?: string): string {
  if (!source) return "—";
  return SOURCE_LABELS[source.toLowerCase()] || "Web";
}

const AGENT_LABELS: Record<string, string> = {
  scout: "Vyhledávání firem",
  writer: "Psaní e-mailů",
  sender: "Odesílání e-mailů",
  handler: "Zpracování odpovědí",
  analyst: "Analýza",
  operator: "Ruční zásah",
  dashboard: "Ruční zásah",
  main: "Automatická činnost",
};

export function activityLabel(agent?: string): string {
  return AGENT_LABELS[(agent || "").toLowerCase()] || "Automatická činnost";
}

export function formatWhen(value?: string | null): string {
  if (!value) return "—";
  const text = String(value).trim().replace(" ", "T");
  const iso = /^\d{4}-\d\d-\d\dT/.test(text) && !/[zZ]$|[+-]\d\d:?\d\d$/.test(text)
    ? `${text}Z`
    : text;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString("cs-CZ", {
    day: "numeric",
    month: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatDate(value?: string | null): string {
  if (!value) return "—";
  const text = String(value).trim().replace(" ", "T");
  const iso = /^\d{4}-\d\d-\d\dT/.test(text) && !/[zZ]$|[+-]\d\d:?\d\d$/.test(text)
    ? `${text}Z`
    : text;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleDateString("cs-CZ", { day: "numeric", month: "numeric", year: "numeric" });
}

export function personName(person: {
  first_name?: string;
  last_name?: string;
  email?: string;
  prospect_email?: string;
}): string {
  return (
    [person.first_name, person.last_name].filter(Boolean).join(" ") ||
    person.prospect_email ||
    person.email ||
    "Bez jména"
  );
}

export function plural(count: number, one: string, few: string, many: string): string {
  if (count === 1) return one;
  if (count >= 2 && count <= 4) return few;
  return many;
}
