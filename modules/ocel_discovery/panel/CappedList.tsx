"use client";

import { useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { formatNumber } from "@/lib/format";

const SHORT = 50;

/** The first rows of a ranked list, and all of them on request: a log can have thousands. */
export function CappedList<T>({
  rows,
  children,
}: {
  rows: T[];
  children: (shown: T[]) => ReactNode;
}) {
  const [all, setAll] = useState(false);
  return (
    <>
      {children(all ? rows : rows.slice(0, SHORT))}
      {!all && rows.length > SHORT && (
        <Button variant="ghost" size="sm" className="mt-2 cursor-pointer" onClick={() => setAll(true)}>
          Show all {formatNumber(rows.length)}
        </Button>
      )}
    </>
  );
}
