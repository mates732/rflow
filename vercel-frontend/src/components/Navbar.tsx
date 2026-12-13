"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";

const navItems = [
  { name: "Přehled", href: "/dashboard" },
  { name: "Firmy a kontakty", href: "/companies" },
  { name: "E-mailové kampaně", href: "/campaigns" },
  { name: "Konverzace", href: "/conversations" },
  { name: "Nastavení", href: "/settings" },
];

export function Navbar() {
  const pathname = usePathname();
  const router = useRouter();

  // The sign-in screen stands alone.
  if (pathname === "/login") return null;

  async function logout() {
    await fetch("/api/auth/logout", { method: "POST" });
    router.push("/login");
  }

  return (
    <nav
      aria-label="Sekce"
      className="border-r border-edge bg-panel md:fixed md:inset-y-0 md:left-0 md:w-64 md:border-r-0"
    >
      <div className="flex flex-col gap-1 px-4 py-4 md:h-full md:px-3 md:py-6">
        <Link
          href="/dashboard"
          className="mb-4 flex items-center gap-2 px-2 py-1 text-lg font-semibold tracking-tight md:mb-8"
        >
          <span
            aria-hidden="true"
            className="flex size-7 items-center justify-center rounded-lg bg-accent text-white"
          >
            ≋
          </span>
          rFlow
        </Link>
        <div className="flex flex-wrap gap-1 md:flex-col md:gap-1">
          {navItems.map((item) => {
            const active =
              pathname === item.href ||
              (item.href === "/companies" && pathname.startsWith("/companies"));
            return (
              <Link
                key={item.href}
                href={item.href}
                aria-current={active ? "page" : undefined}
                className={`rounded-xl px-3 py-2 text-sm transition-colors ${
                  active
                    ? "bg-accent text-white"
                    : "text-ink-2 hover:bg-panel-2 hover:text-ink"
                }`}
              >
                {item.name}
              </Link>
            );
          })}
        </div>
        <div className="mt-4 border-t border-edge pt-4 md:mt-auto">
          <button
            onClick={logout}
            className="w-full rounded-xl px-3 py-2 text-left text-sm text-ink-2 transition-colors hover:bg-panel-2 hover:text-ink"
          >
            Odhlásit
          </button>
        </div>
      </div>
    </nav>
  );
}
