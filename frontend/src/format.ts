// Display formatting for decimal strings. No float arithmetic on money:
// rounding is done on the decimal string itself.
import type { Money } from "./api";

/** Round a decimal string half-up to `dp` places, purely on its digits. */
export function roundDecimal(value: string, dp: number): string {
  const neg = value.trim().startsWith("-");
  const raw = value.trim().replace(/^[-+]/, "");
  if (!/^\d*(\.\d*)?(e[-+]?\d+)?$/i.test(raw)) return value;
  let [intPart, frac = ""] = expandExponent(raw).split(".");
  intPart = intPart || "0";
  if (frac.length <= dp) {
    frac = frac.padEnd(dp, "0");
  } else {
    const roundUp = Number(frac[dp]) >= 5;
    frac = frac.slice(0, dp);
    if (roundUp) {
      const digits = (intPart + frac).split("").map(Number);
      let i = digits.length - 1;
      while (i >= 0) {
        if (digits[i]! < 9) {
          digits[i]! += 1;
          break;
        }
        digits[i] = 0;
        i -= 1;
      }
      let joined = digits.join("");
      if (i < 0) joined = "1" + joined;
      intPart = joined.slice(0, joined.length - dp) || "0";
      frac = dp ? joined.slice(joined.length - dp) : "";
    }
  }
  const out = dp ? `${intPart}.${frac}` : intPart;
  const isZero = /^0+(\.0+)?$/.test(out);
  return neg && !isZero ? `-${out}` : out;
}

function expandExponent(s: string): string {
  const m = /^(\d*)(?:\.(\d*))?e([-+]?\d+)$/i.exec(s);
  if (!m) return s;
  const digits = (m[1] ?? "") + (m[2] ?? "");
  let point = (m[1] ?? "").length + Number(m[3]);
  if (point <= 0) return "0." + "0".repeat(-point) + digits;
  if (point >= digits.length) return digits + "0".repeat(point - digits.length);
  return digits.slice(0, point) + "." + digits.slice(point);
}

export function groupThousands(s: string): string {
  const [i = "", f] = s.split(".");
  const neg = i.startsWith("-");
  const g = i.replace("-", "").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return (neg ? "-" : "") + g + (f !== undefined ? "." + f : "");
}

const DP: Record<string, number> = { JPY: 0, BTC: 8, ETH: 6 };

export function money(m: Money | null | undefined, opts: { signed?: boolean } = {}): string {
  if (!m) return "—";
  const dp = DP[m.currency] ?? 2;
  const r = groupThousands(roundDecimal(m.amount, dp));
  const sign = opts.signed && !r.startsWith("-") && !/^0(\.0+)?$/.test(r) ? "+" : "";
  return `${sign}${r} ${m.currency}`;
}

export function signOf(m: Money | null | undefined): -1 | 0 | 1 {
  if (!m) return 0;
  const t = m.amount.trim();
  if (/^-?0*(\.0*)?$/.test(t.replace("-", ""))) return 0;
  return t.startsWith("-") ? -1 : 1;
}

export function decimal(v: string | null | undefined, dp = 5): string {
  return v === null || v === undefined ? "—" : roundDecimal(v, dp);
}

export function percent(v: string | null | undefined): string {
  if (v === null || v === undefined) return "—";
  const shifted = shiftPoint(v, 2);
  return `${roundDecimal(shifted, 1)}%`;
}

/** Multiply a decimal string by 10^n without floats. */
export function shiftPoint(v: string, n: number): string {
  const neg = v.startsWith("-");
  let [i = "0", f = ""] = v.replace("-", "").split(".");
  f = f.padEnd(n, "0");
  const ni = (i + f.slice(0, n)).replace(/^0+(?=\d)/, "");
  const nf = f.slice(n);
  return (neg ? "-" : "") + ni + (nf ? "." + nf : "");
}

export function duration(seconds: number): string {
  if (seconds <= 0) return "0m";
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  return [d ? `${d}d` : "", h ? `${h}h` : "", `${m}m`].filter(Boolean).join(" ");
}

export function when(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function label(code: string): string {
  return code
    .toLowerCase()
    .split("_")
    .map((w, i) => (i === 0 ? w.charAt(0).toUpperCase() + w.slice(1) : w))
    .join(" ");
}
