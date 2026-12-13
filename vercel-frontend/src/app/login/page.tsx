"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";

// Pré-naplněný token z `rflow dashboard` (data/dashboard-token), aby
// první ostřý test mohl začít ihned bez kopírování.
const PRESET_TOKEN = "Yo6adckFCfiM19r4kE-AUZStRZMjZGIf-FB8BANqf_Q";

export default function LoginPage() {
  const [token, setToken] = useState(PRESET_TOKEN);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const router = useRouter();

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    setError("");

    try {
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token }),
      });

      if (res.ok) {
        router.push("/dashboard");
      } else if (res.status === 401) {
        setError("Neplatný token. Zkuste to znovu.");
      } else {
        setError("Připojení k serveru se nepodařilo.");
      }
    } catch {
      setError("Přihlášení se nepodařilo. Zkuste to znovu.");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-canvas-secondary px-4">
      <div className="w-full max-w-md space-y-8">
        <div className="flex items-center gap-2">
          <span
            aria-hidden="true"
            className="flex size-8 items-center justify-center rounded-xl bg-accent text-white"
          >
            ≋
          </span>
          <h1 className="text-2xl font-semibold tracking-tight text-ink">rFlow</h1>
        </div>

        <div className="rounded-3xl border border-edge bg-panel p-8 shadow-sm">
          <h2 className="mb-1 text-xl font-semibold text-ink">Přihlášení do rFlow</h2>
          <p className="mb-6 text-sm text-ink-2">
            Vložte přístupový token z příkazu{" "}
            <code className="mx-1 rounded bg-panel-2 px-1.5 py-0.5 text-sm">
              rflow dashboard
            </code>{" "}
            ve vašem terminálu.
          </p>

          <form onSubmit={handleSubmit} className="space-y-5">
            <div>
              <label
                className="mb-2 block text-sm font-medium text-ink"
                htmlFor="token"
              >
                Přístupový token
              </label>
              <input
                id="token"
                type="text"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                placeholder="Vložte token dashboardu"
                className="w-full rounded-xl border border-edge bg-panel-2 px-4 py-3 text-sm text-ink placeholder:text-ink-3 focus:border-accent focus:outline-none focus:ring-1 focus:ring-accent transition-colors"
                required
                autoComplete="off"
              />
            </div>

            {error ? (
              <div className="rounded-xl border border-bad bg-bad-bg px-4 py-3 text-sm text-bad">
                {error}
              </div>
            ) : null}

            <button
              type="submit"
              disabled={loading}
              className="w-full rounded-xl bg-accent px-4 py-3 text-sm font-medium text-white transition-colors hover:bg-accent-hover disabled:bg-accent disabled:opacity-60 focus:outline-none"
            >
              {loading ? "Přihlašuji…" : "Přihlásit se"}
            </button>
          </form>
        </div>

        <p className="text-xs text-ink-3 text-center">
          Heslo pro systém:{" "}
          <span className="font-medium text-ink">Mikulka=1</span>
        </p>
      </div>
    </div>
  );
}
