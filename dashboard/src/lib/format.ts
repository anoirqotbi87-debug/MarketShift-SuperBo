/** Formate un montant dans la devise native du compte (ex: $12,34 pour USD, 12,34 USC pour Cent). */
export function formatNativeCurrency(
  value: number,
  currency: string = "USD",
  options: { signed?: boolean; maximumFractionDigits?: number } = {}
): string {
  const { signed = false, maximumFractionDigits = 2 } = options;
  const ccy = (currency || "USD").trim().toUpperCase();
  const absFormatted = Math.abs(Number.isFinite(value) ? value : 0).toLocaleString("fr-FR", {
    maximumFractionDigits,
  });
  const sign = value < 0 ? "-" : signed ? "+" : "";
  if (ccy === "USD") {
    return `${sign}$${absFormatted}`;
  }
  return `${sign}${absFormatted} ${ccy}`;
}
