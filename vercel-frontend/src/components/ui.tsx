import type { ReactNode } from "react";
import { statusLabel } from "@/lib/rflow";

export const button = {
  primary:
    "inline-flex items-center justify-center rounded-xl bg-accent px-4 py-3 text-sm font-medium text-white transition-colors hover:bg-accent-hover disabled:bg-accent disabled:opacity-60 focus:outline-none focus:ring-1 focus:ring-accent",
  secondary:
    "inline-flex items-center justify-center rounded-xl border border-edge bg-panel px-4 py-3 text-sm font-medium text-ink transition-colors hover:bg-panel-2 disabled:opacity-60 focus:outline-none focus:ring-1 focus:ring-accent",
  ghost:
    "inline-flex items-center justify-center rounded-xl px-4 py-2 text-sm text-ink-2 transition-colors hover:bg-panel-2 hover:text-ink disabled:opacity-60 focus:outline-none focus:ring-1 focus:ring-accent",
};

export const input =
  "w-full rounded-xl border border-edge bg-panel-2 px-4 py-3 text-sm text-ink placeholder:text-ink-3 focus:border-accent focus:outline-none focus:ring-1 focus:ring-accent transition-colors";

export function Badge({ status }: { status?: string }) {
  const { label, tone } = statusLabel(status);
  return (
    <span
      className={`inline-flex items-center rounded-full border border-edge px-2.5 py-0.5 text-xs font-medium ${tone}`}
    >
      {label}
    </span>
  );
}

export function Card({
  children,
  className = "",
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`rounded-2xl border border-edge bg-panel ${className}`}>
      {children}
    </section>
  );
}

export function PageHeader({
  title,
  description,
  actions,
}: {
  title: string;
  description?: string;
  actions?: ReactNode;
}) {
  return (
    <header className="mb-8 flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-ink">{title}</h1>
        {description ? (
          <p className="mt-1 max-w-2xl text-sm text-ink-2">{description}</p>
        ) : null}
      </div>
      {actions ? <div className="flex flex-wrap gap-2">{actions}</div> : null}
    </header>
  );
}

export function Empty({ title, copy }: { title: string; copy: string }) {
  return (
    <div className="px-6 py-16 text-center">
      <p className="text-sm font-medium text-ink">{title}</p>
      <p className="mx-auto mt-2 max-w-md text-sm text-ink-2">{copy}</p>
    </div>
  );
}

export function Spinner({ label = "Načítání…" }: { label?: string }) {
  return <p className="py-12 text-center text-sm text-ink-2">{label}</p>;
}
