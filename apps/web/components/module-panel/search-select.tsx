"use client";

import { memo, useEffect, useId, useMemo, useState, type KeyboardEvent } from "react";
import { Check, ChevronsUpDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { cn } from "@/lib/cn";

export interface SearchOption {
  value: string;
  label: string;
  /** Heading the option is listed under. */
  group?: string;
  /** Small text under the label. */
  hint?: string;
  /** Found by the search, but not shown. */
  keywords?: string;
}

/** Options that contain every word of `query`, those with a match in the label first; grouped. */
function search(options: readonly SearchOption[], query: string): SearchOption[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const inLabel: SearchOption[] = [];
  const elsewhere: SearchOption[] = [];
  for (const o of options) {
    const label = o.label.toLowerCase();
    const all = `${label} ${o.hint ?? ""} ${o.keywords ?? ""}`.toLowerCase();
    if (words.every((w) => label.includes(w))) inLabel.push(o);
    else if (words.every((w) => all.includes(w))) elsewhere.push(o);
  }
  const groups = new Map<string, SearchOption[]>();
  for (const o of [...inLabel, ...elsewhere]) {
    const group = groups.get(o.group ?? "");
    if (group) group.push(o);
    else groups.set(o.group ?? "", [o]);
  }
  return [...groups.values()].flat();
}

/** A dropdown with a search box, for lists too long for a `Select`. */
export function SearchSelect({
  id,
  label,
  noun,
  value,
  options,
  onChange,
  placeholder = "Choose…",
  className,
}: {
  /** Of the button, for a `<Label htmlFor>`. */
  id?: string;
  /** What is chosen, for screen readers: "Plugin". */
  label: string;
  /** Plural, for the search box and the count: "plugins". */
  noun: string;
  value: string;
  options: readonly SearchOption[];
  onChange: (value: string) => void;
  placeholder?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const current = options.find((o) => o.value === value);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          id={id}
          variant="outline"
          aria-label={`${label}: ${current?.label ?? placeholder}`}
          className={cn("w-full justify-between font-normal", className)}
        >
          <span className={cn("truncate", !current && "text-muted-foreground")}>
            {current?.label ?? placeholder}
          </span>
          <ChevronsUpDown className="size-4 shrink-0 opacity-50" aria-hidden />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-[var(--radix-popover-trigger-width)] min-w-72 max-w-[calc(100vw-2rem)] p-0"
      >
        <SearchList
          label={label}
          noun={noun}
          value={value}
          options={options}
          onPick={(next) => {
            setOpen(false);
            onChange(next);
          }}
        />
      </PopoverContent>
    </Popover>
  );
}

/** Mounted while the dropdown is open, so every opening starts with an empty search. */
function SearchList({
  label,
  noun,
  value,
  options,
  onPick,
}: {
  label: string;
  noun: string;
  value: string;
  options: readonly SearchOption[];
  onPick: (value: string) => void;
}) {
  const listId = useId();
  const [query, setQuery] = useState("");
  const found = useMemo(() => search(options, query), [options, query]);
  const [active, setActive] = useState(() => Math.max(0, found.findIndex((o) => o.value === value)));

  useEffect(() => {
    document.getElementById(`${listId}-${active}`)?.scrollIntoView({ block: "nearest" });
  }, [listId, active, found]);

  const onKeyDown = (e: KeyboardEvent) => {
    const step = { ArrowDown: 1, ArrowUp: -1, PageDown: 8, PageUp: -8 }[e.key];
    if (step !== undefined) {
      e.preventDefault();
      setActive((i) => Math.max(0, Math.min(found.length - 1, i + step)));
    } else if (e.key === "Enter" && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (found[active]) onPick(found[active].value);
    }
  };

  return (
    <>
      <div className="border-b p-2">
        <Input
          type="search"
          role="combobox"
          aria-expanded
          aria-autocomplete="list"
          aria-controls={listId}
          aria-activedescendant={found[active] ? `${listId}-${active}` : undefined}
          aria-label={`Search ${noun}`}
          placeholder={`Search ${noun}…`}
          autoComplete="off"
          spellCheck={false}
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
            setActive(0);
          }}
          onKeyDown={onKeyDown}
        />
      </div>
      <div id={listId} role="listbox" aria-label={label} className="max-h-72 overflow-y-auto p-1">
        {found.map((o, i) => (
          <div key={o.value} role="presentation">
            {o.group && o.group !== found[i - 1]?.group && (
              <div role="presentation" className="px-2 pb-1 pt-2 text-xs font-medium text-muted-foreground">
                {o.group}
              </div>
            )}
            <Option
              id={`${listId}-${i}`}
              option={o}
              index={i}
              active={i === active}
              selected={o.value === value}
              onActive={setActive}
              onPick={onPick}
            />
          </div>
        ))}
      </div>
      <p role="status" className="border-t px-3 py-1.5 text-xs text-muted-foreground">
        {found.length === 0 ? `No ${noun} match “${query.trim()}”.` : `${found.length} of ${options.length} ${noun}`}
      </p>
    </>
  );
}

const Option = memo(
  function Option({
    id,
    option,
    index,
    active,
    selected,
    onActive,
    onPick,
  }: {
    id: string;
    option: SearchOption;
    index: number;
    active: boolean;
    selected: boolean;
    onActive: (index: number) => void;
    onPick: (value: string) => void;
  }) {
    return (
      <div
        id={id}
        role="option"
        aria-selected={selected}
        onPointerMove={() => onActive(index)}
        onClick={() => onPick(option.value)}
        className={cn(
          "flex cursor-pointer items-start gap-2 rounded-sm px-2 py-1.5 text-sm",
          active && "bg-accent text-accent-foreground",
          selected && "font-medium",
        )}
      >
        <Check className={cn("mt-0.5 size-4 shrink-0", !selected && "opacity-0")} aria-hidden />
        <span className="min-w-0">
          <span className="block break-words">{option.label}</span>
          {option.hint && (
            <span className="block truncate text-xs font-normal text-muted-foreground">{option.hint}</span>
          )}
        </span>
      </div>
    );
  },
  // `onPick` is new on every render of the parent; it always does the same.
  (a, b) =>
    a.id === b.id && a.option === b.option && a.index === b.index && a.active === b.active && a.selected === b.selected,
);
