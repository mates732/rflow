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
  formatDate,
  getJson,
  personName,
  postJson,
  type Prospect,
  sourceLabel,
} from "@/lib/rflow";

type Filter = "all" | "new" | "contacted" | "replied" | "closed";

const CLOSED = ["opted_out", "lost", "closed", "bounced", "not_interested", "invalid"];

export default function CompaniesPage() {
  const [leads, setLeads] = useState<Prospect[]>([]);
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [openId, setOpenId] = useState<string | null>(null);
  const [draft, setDraft] = useState<Partial<Prospect> | null>(null);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");

  const load = useCallback(async () => {
    const data = await getJson<Prospect[]>("prospects");
    setLeads(data || []);
    setLoading(false);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const data = await getJson<Prospect[]>("prospects");
      if (cancelled) return;
      setLeads(data || []);
      setLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const rows = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return leads.filter((lead) => {
      const haystack = [lead.company, lead.first_name, lead.last_name, lead.email, lead.title]
        .join(" ")
        .toLowerCase();
      if (needle && !haystack.includes(needle)) return false;
      if (filter === "all") return true;
      if (filter === "closed") return CLOSED.includes((lead.status || "").toLowerCase());
      if (filter === "new") return ["new", "queued"].includes((lead.status || "").toLowerCase());
      return lead.status === filter;
    });
  }, [leads, query, filter]);

  const selected = leads.find((lead) => lead.id === openId) || null;

  function openLead(lead: Prospect) {
    setOpenId(lead.id);
    setMessage("");
    setDraft({
      first_name: lead.first_name || "",
      last_name: lead.last_name || "",
      email: lead.email || "",
      phone: lead.phone || "",
      title: lead.title || "",
      company: lead.company || "",
    });
  }

  function closeLead() {
    setOpenId(null);
    setDraft(null);
  }

  async function saveLead() {
    if (!selected || !draft) return;
    setSaving(true);
    const result = await postJson(`prospects/${encodeURIComponent(selected.id)}/profile`, draft);
    if (result.ok) {
      setMessage("Uloženo.");
      await load();
    } else {
      setMessage(failureMessage(result.data, "Změny se nepodařilo uložit."));
    }
    setSaving(false);
  }

  return (
    <div>
      <PageHeader
        title="Firmy a kontakty"
        description="Koho jsme našli, na koho máme e-mail a jak na tom každý kontakt je."
        actions={
          <a className={button.secondary} href="/api/proxy/export/prospects.csv">
            Export kontaktů
          </a>
        }
      />

      <div className="mb-4 flex flex-wrap gap-2">
        <input
          className={`${input} sm:max-w-xs`}
          type="search"
          placeholder="Hledat firmu, jméno nebo e-mail"
          aria-label="Hledat ve firmách a kontaktech"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        <select
          className={`${input} sm:max-w-[12rem]`}
          aria-label="Filtrovat podle stavu"
          value={filter}
          onChange={(event) => setFilter(event.target.value as Filter)}
        >
          <option value="all">Všechny stavy</option>
          <option value="new">Nové</option>
          <option value="contacted">Kontaktované</option>
          <option value="replied">Odpověděli</option>
          <option value="closed">Uzavřené</option>
        </select>
      </div>

      <Card className="overflow-hidden">
        {loading ? (
          <Spinner />
        ) : !leads.length ? (
          <Empty
            title="Zatím žádné kontakty"
            copy="Jakmile rFlow najde první firmy a lidi, objeví se tady i s e-mailem a zdrojem."
          />
        ) : !rows.length ? (
          <Empty title="Nic nenalezeno" copy="Zkuste jiné hledání nebo jiný stav." />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-sm">
              <thead>
                <tr className="border-b border-edge text-xs uppercase tracking-wide text-ink-3">
                  <th className="px-4 py-3 font-medium">Firma</th>
                  <th className="px-4 py-3 font-medium">Kontaktní osoba</th>
                  <th className="px-4 py-3 font-medium">E-mail</th>
                  <th className="hidden px-4 py-3 font-medium lg:table-cell">Zdroj</th>
                  <th className="hidden px-4 py-3 font-medium md:table-cell">Získáno</th>
                  <th className="px-4 py-3 font-medium">Stav</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((lead) => (
                  <tr
                    key={lead.id}
                    onClick={() => openLead(lead)}
                    className="cursor-pointer border-b border-edge last:border-0 hover:bg-panel-2"
                  >
                    <td className="px-4 py-3 font-medium">{lead.company || "—"}</td>
                    <td className="px-4 py-3">{personName(lead)}</td>
                    <td className="px-4 py-3">
                      <span className="block">{lead.email || "—"}</span>
                      <span className="mt-1 inline-block">
                        <Badge status={lead.email_status || "guess"} />
                      </span>
                    </td>
                    <td className="hidden px-4 py-3 text-ink-2 lg:table-cell">
                      {sourceLabel(lead.source)}
                    </td>
                    <td className="hidden whitespace-nowrap px-4 py-3 text-ink-2 md:table-cell">
                      {formatDate(lead.created_at)}
                    </td>
                    <td className="px-4 py-3">
                      <Badge status={lead.status} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {selected && draft ? (
        <div
          className="fixed inset-0 z-40 bg-black/60"
          role="dialog"
          aria-modal="true"
          aria-labelledby="lead-title"
          onClick={closeLead}
        >
          <div
            className="absolute inset-y-0 right-0 w-full max-w-md overflow-y-auto border-l border-edge bg-panel p-6"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="mb-4 flex items-start justify-between gap-3">
              <div>
                <h2 id="lead-title" className="text-lg font-semibold">
                  {selected.company || "Kontakt"}
                </h2>
                <p className="mt-1 flex items-center gap-2 text-sm text-ink-2">
                  {personName(selected)} <Badge status={selected.status} />
                </p>
              </div>
              <button className={button.ghost} onClick={closeLead} aria-label="Zavřít detail">
                Zavřít
              </button>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <Field label="Jméno">
                <input
                  className={input}
                  value={draft.first_name || ""}
                  onChange={(event) => setDraft({ ...draft, first_name: event.target.value })}
                />
              </Field>
              <Field label="Příjmení">
                <input
                  className={input}
                  value={draft.last_name || ""}
                  onChange={(event) => setDraft({ ...draft, last_name: event.target.value })}
                />
              </Field>
              <Field label="Telefon">
                <input
                  className={input}
                  value={draft.phone || ""}
                  onChange={(event) => setDraft({ ...draft, phone: event.target.value })}
                />
              </Field>
              <Field label="Pozice">
                <input
                  className={input}
                  value={draft.title || ""}
                  onChange={(event) => setDraft({ ...draft, title: event.target.value })}
                />
              </Field>
            </div>

            <Field label="E-mail">
              <input
                className={input}
                type="email"
                value={draft.email || ""}
                onChange={(event) => setDraft({ ...draft, email: event.target.value })}
              />
            </Field>
            <p className="-mt-1 mb-4 text-xs text-ink-3">
              Změna adresy ji vrátí mezi neověřené, dokud ji rFlow znovu neověří.
            </p>

            <Field label="Firma">
              <input
                className={input}
                value={draft.company || ""}
                onChange={(event) => setDraft({ ...draft, company: event.target.value })}
              />
            </Field>

            <p className="mb-4 text-xs text-ink-3">
              Zdroj: {sourceLabel(selected.source)} · získáno {formatDate(selected.created_at)}
            </p>

            {message ? <p className="mb-3 text-sm text-ink-2">{message}</p> : null}

            <div className="flex gap-2">
              <button className={button.primary} onClick={saveLead} disabled={saving}>
                {saving ? "Ukládám…" : "Uložit změny"}
              </button>
              <button className={button.secondary} onClick={closeLead}>
                Zrušit
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="mb-4 block">
      <span className="mb-1 block text-xs font-medium text-ink-2">{label}</span>
      {children}
    </label>
  );
}
