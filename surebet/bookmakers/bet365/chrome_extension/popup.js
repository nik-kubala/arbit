"use strict";

const list = document.getElementById("tabs");
const message = document.getElementById("message");

async function render() {
  const reply = await chrome.runtime.sendMessage({type: "list"});
  list.replaceChildren();
  if (!reply.tabs.length) {
    list.textContent = "Nie je otvorená žiadna Bet365 karta.";
    return;
  }
  for (const tab of reply.tabs) {
    const row = document.createElement("article");
    const name = document.createElement("div");
    name.textContent = tab.title;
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

render().catch(() => { message.textContent = "Rozšírenie nie je dostupné. Obnovte ho v chrome://extensions."; });
