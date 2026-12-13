"use client";

import { useEffect, useState } from "react";
import Link from "next/link";

type InboxMessage = {
  id: string;
  subject: string;
  from: string;
  received_at: string;
  snippet: string;
  state: string;
  thread_ref: string;
};

export default function InboxPage() {
  const [messages, setMessages] = useState<InboxMessage[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    fetch("/api/proxy/inbox")
      .then((r) => r.json())
      .then((data: any) => {
        setMessages(Array.isArray(data) ? data : data.messages || []);
        setLoading(false);
      })
      .catch((err) => {
        setError("Nepodařilo se načíst doručenou poštu: " + String(err));
        setLoading(false);
      });
  }, []);

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h1 className="text-2xl font-bold text-slate-900">Doručená pošta</h1>
        <button
          onClick={() => window.location.reload()}
          className="text-sm text-blue-600 hover:text-blue-700 font-medium flex items-center gap-1"
        >
          ↻ Obnovit
        </button>
      </div>

      {error && (
        <div className="p-4 bg-red-50 border border-red-200 rounded-lg text-sm text-red-700">
          {error}
        </div>
      )}

      {loading ? (
        <div className="py-8 text-center text-slate-500">Načítání...</div>
      ) : messages.length === 0 ? (
        <div className="py-8 text-center text-slate-500">
          Žádné zprávy v doručené poště.
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-slate-200">
                <th className="pb-3 text-sm font-semibold text-slate-500">Od</th>
                <th className="pb-3 text-sm font-semibold text-slate-500">Předmět</th>
                <th className="pb-3 text-sm font-semibold text-slate-500">Přijato</th>
                <th className="pb-3 text-sm font-semibold text-slate-500">Stav</th>
              </tr>
            </thead>
            <tbody>
              {messages.map((msg) => (
                <tr
                  key={msg.id}
                  className="border-b border-slate-100 hover:bg-slate-50 transition-colors"
                >
                  <td className="py-4 text-sm text-slate-900">{msg.from || "Neznámý odesílatel"}</td>
                  <td className="py-4 text-sm font-medium text-slate-900">
                    <Link href={`/inbox/${msg.id}`} className="hover:underline">
                      {msg.subject || "(bez předmětu)"}
                    </Link>
                  </td>
                  <td className="py-4 text-sm text-slate-500">
                    {new Date(msg.received_at).toLocaleString("cs-CZ")}
                  </td>
                  <td className="py-4 text-sm">
                    <span
                      className={`px-2 py-1 rounded-full text-xs font-medium ${
                        msg.state === "unread"
                          ? "bg-blue-100 text-blue-700"
                          : "bg-slate-100 text-slate-600"
                      }`}
                    >
                      {msg.state === "unread" ? "Nepřečtené" : "Přečtené"}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
