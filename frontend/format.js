// Number and date formats (tr-TR) and small text helpers shared by the cards.

export const metres = new Intl.NumberFormat("tr-TR", { maximumFractionDigits: 0 });
export const oneDecimal = new Intl.NumberFormat("tr-TR", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
export const wholeNumber = new Intl.NumberFormat("tr-TR", { maximumFractionDigits: 0 });

export const numberFormat = new Intl.NumberFormat("tr-TR", { minimumFractionDigits: 5, maximumFractionDigits: 5 });
export const twoDecimals = new Intl.NumberFormat("tr-TR", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
export const monthLong = new Intl.DateTimeFormat("tr-TR", { month: "long", year: "numeric", timeZone: "UTC" });
export const MONTHS_SHORT = ["Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"];
export const dayLong = new Intl.DateTimeFormat("tr-TR", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
export const upToTwoDecimals = new Intl.NumberFormat("tr-TR", { maximumFractionDigits: 2 });
export const dayMonth = new Intl.DateTimeFormat("tr-TR", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
export const percentOne = new Intl.NumberFormat("tr-TR", { style: "percent", minimumFractionDigits: 1, maximumFractionDigits: 1 });

export function directionLabel(azimuth) {
  const names = ["Kuzey", "Kuzeydoğu", "Doğu", "Güneydoğu", "Güney", "Güneybatı", "Batı", "Kuzeybatı"];
  return names[Math.floor((((azimuth % 360) + 360) % 360 + 22.5) / 45) % 8];
}

export function degrees(value) {
  return `${oneDecimal.format(value)}°`;
}

export function monthDate(month) {
  const [year, index] = month.split("-").map(Number);
  return new Date(Date.UTC(year, index - 1, 1));
}
