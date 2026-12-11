// Address search, candidates and suggestions while typing (Photon, through the server).
import { MESSAGES, readJson } from "./api.js";
import { els, state } from "./dom.js";
import { restoreConfirmedLocation, selectLocation, showMessage, hideSwap } from "./location.js";

export const SUGGEST_MIN_CHARS = 3;
export const SUGGEST_DELAY_MS = 300; // ask only after the user pauses typing

export function hideCandidates() {
  els.candidates.replaceChildren();
  els.candidates.hidden = true;
  els.input.setAttribute("aria-expanded", "false");
}

export function chooseCandidate(candidate) {
  cancelSuggestions();
  hideCandidates();
  els.input.value = candidate.name;
  els.input.focus();
  selectLocation(candidate.lat, candidate.lon, { source: "address", selection: ++state.selection });
}

// Search results take the focus (the user asked and now picks); suggestions leave it in the box.
export function showCandidates(candidates, { focus = true } = {}) {
  const buttons = candidates.map((candidate) => {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = candidate.name;
    button.addEventListener("click", () => chooseCandidate(candidate));
    item.append(button);
    return item;
  });
  els.candidates.replaceChildren(...buttons);
  els.candidates.hidden = false;
  els.input.setAttribute("aria-expanded", "true");
  if (focus) els.candidates.querySelector("button")?.focus();
}

export function onCandidateKey(event) {
  const buttons = [...els.candidates.querySelectorAll("button")];
  const index = buttons.indexOf(document.activeElement);
  if (event.key === "ArrowUp" && index === 0) {
    event.preventDefault();
    els.input.focus(); // back to the box from the first row
  } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const step = event.key === "ArrowDown" ? 1 : -1;
    buttons[(index + step + buttons.length) % buttons.length]?.focus();
  } else if (event.key === "Escape") {
    hideCandidates();
    els.input.focus();
  }
}

// Suggestions while typing (Photon, through the server) ----------------------------------

export function cancelSuggestions() {
  clearTimeout(state.suggestTimer);
  state.suggestAbort?.abort();
  state.suggestAbort = null;
  state.suggestToken += 1;
}

export function showSuggestNote(text) {
  els.suggestNote.textContent = text;
  els.suggestNote.hidden = !text;
}

export function onSearchInput() {
  cancelSuggestions();
  const q = els.input.value.trim();
  if (q.length < SUGGEST_MIN_CHARS) {
    hideCandidates();
    showSuggestNote("");
    return;
  }
  state.suggestTimer = setTimeout(() => loadSuggestions(q), SUGGEST_DELAY_MS);
}

export async function loadSuggestions(q) {
  const token = state.suggestToken;
  const controller = new AbortController();
  state.suggestAbort = controller;
  let response;
  try {
    response = await fetch(`/api/suggest?q=${encodeURIComponent(q)}`, { signal: controller.signal });
  } catch (error) {
    if (error.name !== "AbortError" && token === state.suggestToken) showSuggestNote(MESSAGES.suggest);
    return;
  }
  const body = await readJson(response);
  // Drop answers for text the user has already changed, or after Enter or a pick.
  if (token !== state.suggestToken || els.input.value.trim() !== q) return;
  if (!response.ok) {
    hideCandidates();
    showSuggestNote(body.message || MESSAGES.suggest);
    return;
  }
  showSuggestNote("");
  const suggestions = body.suggestions || [];
  if (suggestions.length) showCandidates(suggestions, { focus: false });
  else hideCandidates();
}

export function onSearchKey(event) {
  if (event.key === "ArrowDown" && !els.candidates.hidden) {
    event.preventDefault();
    els.candidates.querySelector("button")?.focus();
  } else if (event.key === "Escape" && !els.candidates.hidden) {
    hideCandidates();
  }
}

export async function submitQuery(event) {
  event.preventDefault();
  cancelSuggestions(); // Enter means search now; a late suggestion must not cover the results
  const selection = ++state.selection; // a later click or search wins over this one
  const q = els.input.value.trim();
  restoreConfirmedLocation();
  showMessage("");
  hideSwap();
  hideCandidates();
  els.button.disabled = true;
  try {
    let response;
    try {
      response = await fetch(`/api/geocode?q=${encodeURIComponent(q)}`);
    } catch (error) {
      console.error(error);
      if (selection === state.selection) showMessage(MESSAGES.server);
      return;
    }
    const body = await readJson(response);
    if (selection !== state.selection) return;
    if (!response.ok) {
      showMessage(body.message || MESSAGES.generic);
      return;
    }
    const candidates = body.candidates || [];
    if (candidates.length === 1) {
      const [only] = candidates;
      await selectLocation(only.lat, only.lon, { source: only.kind === "coordinate" ? "coordinate" : "address", selection });
    } else {
      showCandidates(candidates); // the user picks one; nothing is searched while typing
    }
  } finally {
    els.button.disabled = false;
  }
}
