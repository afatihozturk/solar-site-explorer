// Tabs of the analysis panel (V2-4b): "Arazi" and "Üretim". Yerleşim comes with V2-6, Karşılaştırma with V2-8.
import { els } from "./dom.js";

function select(tab, { focus = false } = {}) {
  for (const button of els.tabButtons) {
    const selected = button === tab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    document.getElementById(button.getAttribute("aria-controls")).hidden = !selected;
  }
  if (focus) tab.focus();
}

// WAI-ARIA tabs pattern: arrow keys move between tabs, Home and End jump to the ends.
function onKey(event) {
  const buttons = els.tabButtons;
  const index = buttons.indexOf(event.target);
  if (index < 0) return;
  let next = null;
  if (event.key === "ArrowRight") next = buttons[(index + 1) % buttons.length];
  else if (event.key === "ArrowLeft") next = buttons[(index - 1 + buttons.length) % buttons.length];
  else if (event.key === "Home") next = buttons[0];
  else if (event.key === "End") next = buttons[buttons.length - 1];
  if (!next) return;
  event.preventDefault();
  select(next, { focus: true });
}

export function initTabs() {
  for (const button of els.tabButtons) button.addEventListener("click", () => select(button));
  els.tabs.addEventListener("keydown", onKey);
}
