// Operátorská stránka: tri samostatné korene, pôvod z data atributu tela
// (nastavuje server z --operator-origin; nikdy sa neodvodzuje z query/Host).
// Kontrola location.origin beží pred VŠETKÝMI hookmi.
import { mountArbControls } from "/operator/arb_controls.js";
import { mountOperatorStream } from "/operator/operator_stream.js";

const ORIGIN = document.body.dataset.operatorOrigin;
let unmounts = null;

function mountAll() {
  if (unmounts) return; // double-mount guard
  const arbRoot = document.getElementById("operator-arb");
  const reviewRoot = document.getElementById("operator-review");
  const outageRoot = document.getElementById("operator-outage");
  if (!arbRoot || !reviewRoot || !outageRoot) return;
  if (typeof ORIGIN !== "string" || location.origin !== ORIGIN) {
    arbRoot.textContent = "Ovládanie je dostupné len na autorizovanom pôvodnom Inspectore.";
    unmounts = [];
    return;
  }
  const list = [];
  list.push(mountArbControls(arbRoot, { inspectorOrigin: ORIGIN }));
  if (typeof window.mountReviewView === "function")
    list.push(window.mountReviewView(reviewRoot));
  // Proxy.js automaticky mountuje #outage-bar na DOMContentLoaded – náš koreň
  // má iné id, takže k dvojitému mountu nedôjde.
  if (typeof window.mountOutageBanner === "function")
    list.push(window.mountOutageBanner(outageRoot));
  const picker = document.getElementById("operator-stream-book");
  const streamRoot = document.getElementById("operator-stream");
  let stopStream;
  function selectBook() {
    stopStream?.();
    stopStream = picker.value ? mountOperatorStream(streamRoot, { bookmaker: picker.value, inspectorOrigin: ORIGIN }) : null;
  }
  picker.addEventListener("change", selectBook);
  selectBook();
  list.push(() => { picker.removeEventListener("change", selectBook); stopStream?.(); });
  unmounts = list;
}

function unmountAll() {
  if (!unmounts) return;
  for (const u of unmounts) { try { u && u(); } catch (_) {} }
  unmounts = null;
  for (const id of ["operator-arb", "operator-review", "operator-outage"]) {
    const el = document.getElementById(id);
    if (el) el.replaceChildren();
  }
}

mountAll();
window.addEventListener("pagehide", unmountAll);
window.addEventListener("pageshow", (e) => { if (e.persisted) mountAll(); });
