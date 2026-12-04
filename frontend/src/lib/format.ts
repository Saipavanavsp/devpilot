export function money(value: number): string {
  if (value === 0) return "$0";
  return value < 0.01 ? "<$0.01" : `$${value.toFixed(2)}`;
}

export function count(value: number): string {
  if (value < 10_000) return value.toLocaleString("en");
  return new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(value);
}

export function duration(ms: number): string {
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  return minutes < 60 ? `${minutes}m ${seconds % 60}s` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

export function dateTime(value: string): string {
  return new Date(value).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" });
}

export function clock(value: string): string {
  return new Date(value).toLocaleTimeString("en-GB");
}

const LABELS: Record<string, string> = {
  awaiting_approval: "Waiting for approval",
  budget_exceeded: "Out of budget",
  with_generated_tests: "With new tests",
};

export function label(value: string): string {
  const text = LABELS[value] ?? value.replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** Only web links are followed; anything else is shown as text. */
export function safeUrl(url: string | null | undefined): string | null {
  return url && /^https:\/\//.test(url) ? url : null;
}
