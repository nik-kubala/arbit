"use strict";

const list = document.getElementById("tabs");
const message = document.getElementById("message");
const autoBox = document.getElementById("auto");
const autoBlock = document.getElementById("auto-block");

function renderAuto(reply) {
  autoBox.checked = reply.auto === true;
  autoBlock.hidden = !reply.blocked;
  autoBlock.textContent = reply.blocked
    ? "Bet365 odmietol prístup (401/403/429). Auto režim sa sám znova nepripojí – vypnite a zapnite ho, keď je blokácia preč."
    : "";
}

async function render() {
  const reply = await chrome.runtime.sendMessage({type: "list"});
  renderAuto(reply);
  list.replaceChildren();
  if (!reply.tabs.length) {
    list.textContent = "Nie je otvorená žiadna Bet365 karta.";
    return;
  }
  for (const tab of reply.tabs) {
    const row = document.createElement("article");
    const name = document.createElement("div");
    name.textContent = tab.title + (tab.auto ? " (auto)" : "");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = tab.capturing ? "Vypnúť zber" : "Zapnúť zber";
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const result = await chrome.runtime.sendMessage({type: "toggle", tabId: tab.id});
        message.textContent = result.error || (result.capturing ? "Zber zapnutý. Teraz ručne obnovte vybranú kartu." : "Zber vypnutý.");
      } catch {
        message.textContent = "Rozšírenie nie je dostupné. Obnovte ho v chrome://extensions.";
      } finally {
        await render();
      }
    });
    row.append(name, button);
    list.append(row);
  }
}

autoBox.addEventListener("change", async () => {
  autoBox.disabled = true;
  try {
    const reply = await chrome.runtime.sendMessage({type: "auto", value: autoBox.checked});
    if (reply.error) message.textContent = reply.error;
    else message.textContent = reply.auto
      ? "Automatický režim zapnutý; nové Bet365 karty sa pripoja samy."
      : "Automatický režim vypnutý; automatické karty sú odpojené.";
    renderAuto(reply);
  } catch {
    message.textContent = "Rozšírenie nie je dostupné. Obnovte ho v chrome://extensions.";
  } finally {
    autoBox.disabled = false;
    await render();
  }
});

render().catch(() => { message.textContent = "Rozšírenie nie je dostupné. Obnovte ho v chrome://extensions."; });
