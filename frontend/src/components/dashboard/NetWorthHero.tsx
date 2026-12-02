"use client";

import Link from "next/link";
import { GuillocheBand } from "@/components/ui/Guilloche";

/**
 * The note face: net worth as the one engraved surface in the app.
 *
 * The bar under the figure is the balance sheet drawn to scale — its full
 * length is everything owned, split by where it sits, and the hatched
 * section cut from the end is what's owed. What's left un-hatched is the
 * net worth figure above it.
 */

type Part = {
  key: string;
  label: string;
  value: number;
  detail: string;
  href: string;
  swatch: string;
};

export default function NetWorthHero({
  netWorth,
  cash,
  investments,
  college529,
  realEstate,
  liabilities,
  counts,
  realEstateDetail,
  hint,
  fmt,
}: {
  netWorth: number;
  cash: number;
  investments: number;
  college529: number;
  realEstate: number;
  liabilities: number;
  counts: { cash: number; investments: number; properties: number; cards: number; loans: number };
  realEstateDetail?: string;
  hint: string;
  fmt: (n: number) => string;
}) {
  const owned = Math.max(cash, 0) + Math.max(investments, 0) + Math.max(college529, 0) + Math.max(realEstate, 0);
  const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;
  const share = (v: number) => (owned > 0 ? Math.round((v / owned) * 100) : 0);

  const parts: Part[] = [
    {
      key: "cash",
      label: "Cash",
      value: cash,
      detail: plural(counts.cash, "account", "accounts"),
      href: "/settings?tab=accounts",
      swatch: "bg-green-500 dark:bg-green-400",
    },
    {
      key: "investments",
      label: "Investments",
      value: investments,
      detail: plural(counts.investments, "account", "accounts"),
      href: "/investments",
      swatch: "bg-blue-600 dark:bg-blue-400",
    },
    ...(college529 > 0
      ? [{
          key: "529",
          label: "529 plans",
          value: college529,
          detail: `${share(college529)}% of what you own`,
          href: "/investments",
          swatch: "bg-blue-300 dark:bg-blue-200",
        }]
      : []),
    {
      key: "realestate",
      label: "Real estate",
      value: realEstate,
      detail: realEstateDetail ?? plural(counts.properties, "property", "properties"),
      href: "/properties",
      swatch: "bg-[#C8902A]",
    },
  ];

  const owedPct = owned > 0 ? Math.min((liabilities / owned) * 100, 100) : 0;

  return (
    <section className="note-face mb-6" aria-labelledby="networth-label">
      {/* Engraving — decorative, fades toward the figure */}
      <div
        className="absolute right-0 top-0 h-36 md:h-[62%] w-full md:w-[64%] pointer-events-none
                   [mask-image:linear-gradient(to_left,black_40%,transparent_100%)]"
      >
        <GuillocheBand
          className="w-full h-full opacity-[0.32] dark:opacity-[0.24]
                     [mask-image:linear-gradient(to_bottom,black_55%,transparent_100%)]"
        />
      </div>

      <div className="relative px-6 sm:px-9 pt-8 pb-7">
        <p id="networth-label" className="label-wide text-sm font-medium text-content-secondary">
          Net worth
        </p>
        <p
          className={`figure-wide font-semibold leading-[0.95] mt-2 text-[44px] sm:text-[64px] lg:text-[76px] ${
            netWorth < 0 ? "text-loss" : "text-content-primary"
          }`}
          title={hint}
        >
          {fmt(netWorth)}
        </p>
        {owned > 0 && (
          <p className="text-sm text-content-muted mt-3 max-w-[60ch]">
            You own {fmt(owned)} and owe {fmt(liabilities)}.
          </p>
        )}

        {/* Balance sheet, to scale */}
        <div className="mt-9">
          {owned > 0 ? (
            <div
              className="relative h-4 rounded-[4px] overflow-hidden flex gap-[2px] bg-card"
              role="img"
              aria-label={`Of ${fmt(owned)} owned: ${parts
                .filter((p) => p.value > 0)
                .map((p) => `${p.label} ${share(p.value)}%`)
                .join(", ")}. Debts of ${fmt(liabilities)} cover ${Math.round(owedPct)}% of it.`}
            >
              {parts
                .filter((p) => p.value > 0)
                .map((p) => (
                  <span
                    key={p.key}
                    className={`h-full ${p.swatch}`}
                    style={{ flexBasis: `${(p.value / owned) * 100}%` }}
                  />
                ))}
              {owedPct > 0 && (
                <span
                  className="absolute right-0 top-0 h-full note-hatch bg-card border-l-2 border-red-600 dark:border-red-300"
                  style={{ width: `${owedPct}%` }}
                />
              )}
            </div>
          ) : (
            <p className="text-sm text-content-secondary">
              Nothing to chart yet.{" "}
              <Link href="/settings?tab=accounts" className="font-medium text-action underline underline-offset-4">
                Connect an account
              </Link>{" "}
              to see where your money sits.
            </p>
          )}

          <ul className="mt-5 grid grid-cols-2 sm:flex sm:flex-wrap items-start gap-x-9 gap-y-4">
            {parts.map((p) => (
              <li key={p.key}>
                <Link href={p.href} className="group block rounded-md -m-1.5 p-1.5 hover:bg-muted">
                  <span className="flex items-center gap-2 text-[13px] text-content-secondary">
                    <span className={`w-2.5 h-2.5 rounded-[2px] ${p.swatch}`} aria-hidden="true" />
                    {p.label}
                  </span>
                  <span className="block figure-wide text-[19px] font-semibold text-content-primary mt-1">
                    {fmt(p.value)}
                  </span>
                  <span className="block text-xs text-content-muted mt-0.5">{p.detail}</span>
                </Link>
              </li>
            ))}
            {/* Sits at the right end, under the hatched section it describes */}
            <li className="sm:ml-auto sm:text-right">
              <Link href="/settings?tab=accounts" className="group block rounded-md -m-1.5 p-1.5 hover:bg-muted">
                <span className="flex items-center sm:justify-end gap-2 text-[13px] text-content-secondary">
                  <span className="w-2.5 h-2.5 rounded-[2px] note-hatch border border-red-600 dark:border-red-300" aria-hidden="true" />
                  Owed
                </span>
                <span className="block figure-wide text-[19px] font-semibold text-loss mt-1">
                  {fmt(liabilities)}
                </span>
                <span className="block text-xs text-content-muted mt-0.5">
                  {plural(counts.cards, "card", "cards")}, {plural(counts.loans, "loan", "loans")}
                </span>
              </Link>
            </li>
          </ul>
        </div>
      </div>
    </section>
  );
}
