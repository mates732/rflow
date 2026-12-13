"use client";

import { useEffect, useState } from "react";
import Link from "next/link";

type InboxMessage = {
  id: string;
  subject: string;
  from: string;
  to: string;
  received_at: string;
  body: string;
  state: string;
  thread_ref: string;
};

export default function InboxMessagePage({
  params,
}: {
  params: { messageId: string };
}) {
  const [message, setMessage] = useState<InboxMessage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    fetch(`/api/proxy/inbox/${params.messageId}`)
      .then((r) => r.json())
      .then((data: any) => {
        setMessage(data);
        setLoading(false);
      })
      .catch((err) => {
        setError("Nepodařilo se načíst zprávu: " + String(err));
        setLoading(false);
      });
  }, [params.messageId]);

  if (loading) return <div className="py-8 text-center text-slate-500">Načítání...</div>;
  if (error) return <div className="py-8 text-center text-red-500">{error}</div>;
  if (!message) return <div className="py-8 text-center text-slate-500">Zpráva nebyla nalezena.</div>;

  return (
    <div className="max-w-2xl mx-auto space-y-6">
      <div className="flex items-center justify-between">
        <Link href="/inbox" className="text-sm text-blue-600 hover:text-blue-700 font-medium flex items-center gap-1">
          ← Zpět na doručenou poštu
        </Link>
      </div>

      <div className="bg-white p-6 rounded-xl shadow-sm border border-slate-200">
        <h1 className="text-xl font-bold text-slate-900 mb-2">{message.subject || "(bez předmětu)"}</h1>
        <div className="flex items-center gap-4 text-sm text-slate-500 mb-4">
          <span>Od: {message.from || "Neznámý"}</span>
          <span>Komu: {message.to || "—"}</span>
          <span>Přijato: {new Date(message.received_at).toLocaleString("cs-CZ")}</span>
        </div>
        <div className="prose prose-sm max-w-none">
          {message.body.split("\n\n").map((para, i) => (
            <p key={i} className="mb-4 text-slate-700 leading-relaxed whitespace-pre-wrap">
              {para}
            </p>
          ))}
        </div>
      </div>

      <div className="bg-white p-6 rounded-xl shadow-sm border border-slate-200">
        <h2 className="text-lg font-semibold mb-4 text-slate-900">Odpovědět</h2>
        <textarea
          className="w-full h-48 px-3 py-2 border border-slate-300 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent outline-none"
          placeholder="Napište svou odpověď..."
        ></textarea>
        <div className="mt-4 flex gap-2">
          <button className="bg-blue-600 text-white px-6 py-2 rounded-lg font-medium hover:bg-blue-700">
            Odeslat odpověď
          </button>
          <button className="bg-slate-200 text-slate-700 px-6 py-2 rounded-lg font-medium hover:bg-slate-300">
            Zrušit
          </button>
        </div>
      </div>
    </div>
  );
}
