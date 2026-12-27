import Link from "next/link";
import { TriangleAlert } from "lucide-react";

import { MateLogo } from "@/components/mate-logo";
import type { LegalInfo } from "@/lib/api-types";
import { cn } from "@/lib/cn";
import type { Lang } from "@/lib/legal/load";

/** Frame of the two public pages: title, language switch, link to the other one. */
export function LegalPage({
  path,
  lang,
  title,
  info,
  children,
}: {
  path: "/legal/privacy" | "/legal/imprint";
  lang: Lang;
  title: string;
  info: LegalInfo | null;
  children: React.ReactNode;
}) {
  const de = lang === "de";
  const other =
    path === "/legal/privacy"
      ? { href: "/legal/imprint", label: "Impressum" }
      : { href: "/legal/privacy", label: de ? "Datenschutz" : "Privacy policy" };

  return (
    <div lang={lang} className="mx-auto w-full max-w-3xl px-6 py-10">
      <header className="flex flex-wrap items-center justify-between gap-4 pb-8">
        <Link href="/" className="flex items-center gap-2 text-sm font-semibold">
          <MateLogo className="h-6 w-6" />
          MATE
        </Link>
        <nav className="flex items-center gap-4 text-sm text-muted-foreground">
          <Link href={`${other.href}?lang=${lang}`} className="underline-offset-4 hover:underline">
            {other.label}
          </Link>
          <span className="flex gap-2">
            {(["de", "en"] as const).map((l) => (
              <Link
                key={l}
                href={`${path}?lang=${l}`}
                hrefLang={l}
                aria-current={l === lang ? "true" : undefined}
                aria-label={l === "de" ? "Deutsch" : "English"}
                className={cn(
                  "uppercase underline-offset-4 hover:underline",
                  l === lang && "font-medium text-foreground",
                )}
              >
                {l}
              </Link>
            ))}
          </span>
        </nav>
      </header>
      <main className="space-y-8 text-sm leading-relaxed">
        <h1 className="text-2xl font-semibold">{title}</h1>
        {info === null ? (
          <Notice>
            {de
              ? "Die Angaben des Betreibers können gerade nicht geladen werden. Bitte versuche es gleich noch einmal."
              : "The operator's details cannot be loaded right now. Please try again in a moment."}
          </Notice>
        ) : (
          <>
            {info.missing.length > 0 && (
              <Notice>
                {de
                  ? "Diese Seite ist noch nicht vollständig: Der Betreiber hat nicht alle Angaben eingetragen."
                  : "This page is not complete yet: the operator has not filled in all details."}
              </Notice>
            )}
            {children}
          </>
        )}
      </main>
    </div>
  );
}

function Notice({ children }: { children: React.ReactNode }) {
  return (
    <p
      role="status"
      className="flex items-start gap-2.5 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2"
    >
      <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
      {children}
    </p>
  );
}

export function LegalSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="space-y-3">
      <h2 className="text-base font-semibold">{title}</h2>
      {children}
    </section>
  );
}

/** A value from the server's settings, or a marker that it is still missing. */
export function Filled({ value, lang }: { value: string; lang: Lang }) {
  if (value) return <>{value}</>;
  return (
    <mark className="rounded bg-amber-500/20 px-1 text-foreground">
      {lang === "de" ? "noch nicht eingetragen" : "not filled in yet"}
    </mark>
  );
}

export function OperatorAddress({ info, lang }: { info: LegalInfo; lang: Lang }) {
  const { operator } = info;
  return (
    <address className="not-italic">
      <Filled value={operator.name} lang={lang} />
      {operator.address.length > 0 ? (
        operator.address.map((line) => <div key={line}>{line}</div>)
      ) : (
        <div>
          {lang === "de" ? "Anschrift: " : "Address: "}
          <Filled value="" lang={lang} />
        </div>
      )}
    </address>
  );
}

export function OperatorContact({ info, lang }: { info: LegalInfo; lang: Lang }) {
  const { email, phone } = info.operator;
  return (
    <p>
      {lang === "de" ? "E-Mail: " : "Email: "}
      {email ? (
        <a href={`mailto:${email}`} className="underline underline-offset-4">
          {email}
        </a>
      ) : (
        <Filled value="" lang={lang} />
      )}
      {phone && (
        <>
          <br />
          {lang === "de" ? "Telefon: " : "Phone: "}
          {phone}
        </>
      )}
    </p>
  );
}
