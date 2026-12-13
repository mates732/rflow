import type { Metadata } from "next";
import { Suspense } from "react";
import { Inter } from "next/font/google";
import "./globals.css";
import { Navbar } from "@/components/Navbar";

const inter = Inter({ subsets: ["latin"] });

export const metadata: Metadata = {
  title: "rFlow",
  description: "Každodenní řízení automatizovaného e-mailového outreachu.",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="cs">
      <body className={`${inter.className} min-h-screen bg-canvas-secondary text-ink`}>
        <Suspense fallback={null}>
          <Navbar />
        </Suspense>
        <main className="md:ml-60">
          <div className="mx-auto w-full max-w-5xl px-4 py-6 md:px-8 md:py-10">
            {children}
          </div>
        </main>
      </body>
    </html>
  );
}
