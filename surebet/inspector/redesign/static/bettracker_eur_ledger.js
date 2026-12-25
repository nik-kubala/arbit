"use strict";
/* EUR ledger – pripravenosť kont pre bránu LIVE (R45).
   Panel ručného BetTrackera v2 (/operator/bettracker/): pre každú SK
   stávkovku ukáže stav EUR ledger konta rovnakou logikou ako
   PilotLedgerBridge.live_blockers (surebet/execution/pilot_ledger.py) a ponúkne
   ovládače na založenie konta, aktiváciu a zosúladenie výpisu.
   Sieť: výhradne existujúci autentifikovaný klient bettracker.js
   (/api/bettracker/v2, kľúč vlastníka len v pamäti karty). Sumy sa NIKDY
   nepredfixujú – vlastník ich zadá podľa účtu v stávkovke. Zostatky ani PII sa
   nikdy nelogujú. Načítava sa z bettracker.html po bettracker.js; servuje sa
   generickou cestou /operator/redesign/static/ (žiadna zmena server.py). */
(function () {
  const EUR = "EUR";
  const SCALE = 2;
  const DEFAULT_MAX_AGE_US = 86_400 * 1_000_000; // 24 h – zhoda s pilot_ledger.py

  function maxAgeUs(a) {
    const raw = a && a.rules ? a.rules.max_balance_age_s : null;
    return Number.isInteger(raw) && raw > 0 ? raw * 1_000_000 : DEFAULT_MAX_AGE_US;
  }

  function eurCandidates(accounts, book) {
    const out = [];
    for (const a of accounts || []) {
      if (a && a.book === book && a.currency === EUR && a.scale === SCALE && a.status !== "closed") out.push(a);
    }
    return out;
  }

  // Kódy a poradie zhodné s live_blockers: missing / not_active / not_reconciled / stale.
  function accountBlockers(a, nowUs) {
    if (!a || a.status === "closed") return ["missing"];
    const out = [];
    if (a.status !== "active") out.push("not_active");
    const rec = a.reconciled_us;
    if (!Number.isSafeInteger(rec)) { out.push("not_reconciled"); return out; }
    const age = nowUs - rec;
    if (age < 0 || age > maxAgeUs(a)) out.push("stale");
    return out;
  }

  function bookStatus(accounts, book, nowUs) {
    const cands = eurCandidates(accounts, book);
    if (cands.length !== 1) {
      return { book, state: "missing", ambiguous: cands.length > 1, account: null, blockers: ["missing"] };
    }
    const a = cands[0];
    const blockers = accountBlockers(a, nowUs);
    return { book, state: blockers.length ? blockers[0] : "ready", ambiguous: false, account: a, blockers };
  }

  globalThis.BTEurLedger = { EUR, SCALE, DEFAULT_MAX_AGE_US, maxAgeUs, eurCandidates, accountBlockers, bookStatus };
  if (typeof document === "undefined") return; // node testy: len čistá logika vyššie

  const PANEL_ID = "eur-ledger-panel";
  const STATE_LABEL = {
    missing: ["chýba EUR konto", "bad"],
    not_active: ["konto nie je aktívne", "warn"],
    not_reconciled: ["chýba zosúladenie výpisu", "warn"],
    stale: ["zosúladenie je staré", "warn"],
    ready: ["pripravené pre LIVE", "ok"],
  };

  function nowUs() {
    const ov = S.overview;
    return ov && Number.isSafeInteger(ov.as_of_us) ? ov.as_of_us : Date.now() * 1000;
  }

  function rowsHtml(books) {
    const accounts = [...S.accounts.values()];
    const now = nowUs();
    return books.map(({book, label}) => {
      const st = bookStatus(accounts, book, now);
      const meta = STATE_LABEL[st.state] || [st.state, ""];
      const note = st.ambiguous ? '<div class="hint">Viac otvorených EUR kont – brána ich počíta ako chýbajúce.</div>' : "";
      const acct = st.account ? esc(acctLabel(st.account.id)) : "—";
      const rec = st.account && Number.isSafeInteger(st.account.reconciled_us) ? fmtUs(st.account.reconciled_us) : "—";
      return '<tr><td>' + esc(label) + '</td><td><span class="tag ' + meta[1] + '">' + esc(meta[0]) + '</span>' + note + '</td><td>' + acct + '</td><td>' + rec + '</td></tr>';
    }).join("");
  }

  function formsHtml(books) {
    const accounts = [...S.accounts.values()];
    const now = nowUs();
    const out = [];
    for (const {book, label: name} of books) {
      const st = bookStatus(accounts, book, now);
      if (st.state === "ready") continue;
      const label = esc(name);
      const b = st.blockers;
      if (b.includes("missing")) {
        out.push(st.ambiguous
          ? '<p class="hint">' + label + ': uzavri prebytočné EUR kontá v kartách nižšie – brána LIVE akceptuje len jedno otvorené EUR konto (škála 2) na stávkovku.</p>'
          : '<form class="fin" data-eur-form="init" data-book="' + esc(book) + '">' +
              '<h3>' + label + ' – založiť EUR konto</h3>' +
              '<div class="field"><label for="eur-alias-' + esc(book) + '">Pseudonym konta</label>' +
              '<input id="eur-alias-' + esc(book) + '" type="text" required maxlength="512" autocomplete="off"></div>' +
              '<p class="hint">Mena EUR a škála 2 sa nastavia automaticky (podmienka brány LIVE). Počiatočný zostatok potom zapíšeš v karte konta ako pohyb hotovosti – sumy sa nikdy nepredfixujú.</p>' +
              '<div class="row"><button type="submit" class="btn primary" ' + disAttr("account") + '>Založiť EUR konto</button></div>' +
            '</form>');
      }
      if (st.account && (b.includes("not_reconciled") || b.includes("stale"))) {
        const id = esc(st.account.id);
        out.push('<form class="fin" data-eur-form="reconcile" data-account="' + id + '">' +
            '<h3>' + label + ' – zosúladiť výpis s ledgerom</h3>' +
            moneyGroup("eur-stmt-" + id, "Zostatok podľa výpisu stávkovky", EUR) +
            datetimeField("eur-obs-" + id, "Čas pozorovania výpisu") +
            '<div class="field"><label for="eur-reason-' + id + '">Dôvod</label>' +
            '<input id="eur-reason-' + id + '" type="text" required maxlength="300" autocomplete="off"></div>' +
            evidenceFields("eur-evx-" + id, { defaultType: "account_statement" }) +
            '<div class="row"><button type="submit" class="btn primary" ' + disAttr("reconcile") + '>Porovnať a zapísať zosúladenie</button></div>' +
          '</form>');
      }
      if (st.account && b.includes("not_active")) {
        const id = esc(st.account.id);
        const needRec = b.includes("not_reconciled") || b.includes("stale");
        out.push('<form class="fin" data-eur-form="activate" data-account="' + id + '">' +
            '<h3>' + label + ' – aktivovať konto</h3>' +
            (needRec ? '<p class="hint">Server aktiváciu povolí až po čerstvom zosúladení výpisu.</p>' : "") +
            '<div class="field"><label for="eur-actreason-' + id + '">Dôvod aktivácie</label>' +
            '<input id="eur-actreason-' + id + '" type="text" required maxlength="300" autocomplete="off"></div>' +
            evidenceFields("eur-eva-" + id, { defaultType: "operator_attestation" }) +
            '<div class="row"><button type="submit" class="btn primary" ' + disAttr("account_status") + '>Aktivovať konto</button></div>' +
          '</form>');
      }
    }
    return out.join("");
  }

  function mountPanel() {
    const view = document.getElementById("view");
    if (!view) return;
    const old = document.getElementById(PANEL_ID);
    if (old) old.remove();
    const sec = document.createElement("section");
    sec.id = PANEL_ID;
    sec.className = "card";
    const books = S.overview?.eur_books;
    if (!Array.isArray(books) || !books.length ||
        books.some(row => !row?.book || row.book === "stake" || !row.label)) {
      sec.innerHTML = '<p role="alert">Zoznam účtov EUR nie je dostupný. Obnov prehľad.</p>';
      view.prepend(sec);
      return;
    }
    sec.innerHTML = '<h2>EUR ledger – pripravenosť pre LIVE</h2>' +
      '<p class="hint">Stav podľa brány LIVE (rovnaká logika ako pilot_ledger.live_blockers): práve jedno otvorené EUR konto so škálou 2 na stávkovku, stav „aktívny“ a zosúladenie výpisu nie staršie ako limit politiky konta (inak 24 h). Sumy sa nikdy nepredfixujú – zadávaš ich podľa účtu v stávkovke. Zápis ide len do knihy BetTrackera, stávkovke sa nič neodošle.</p>' +
      '<div class="tbl-wrap"><table class="tbl">' +
      '<tr><th>Stávkovka</th><th>Stav brány</th><th>Konto</th><th>Zosúladené</th></tr>' +
      rowsHtml(books) +
      '</table></div>' +
      formsHtml(books);
    view.prepend(sec);
    sec.querySelectorAll("form[data-eur-form]").forEach((form) => form.addEventListener("submit", onEurForm));
  }

  async function onEurForm(e) {
    e.preventDefault();
    const form = e.target;
    const kind = form.dataset.eurForm;
    if (kind === "init") {
      const book = form.dataset.book;
      const entry = S.overview?.eur_books?.find(row => row.book === book);
      if (!entry) return banner("Obnov prehľad účtov EUR.", "bad");
      const alias = (document.getElementById("eur-alias-" + book)?.value || "").trim();
      if (!alias) return banner("Zadaj pseudonym konta.", "bad");
      const r = await sendCommand("account", { book, alias, currency: EUR, scale: SCALE }, {
        title: "Založiť EUR konto",
        summaryRows: [["Stávkovka", esc(entry.label)], ["Pseudonym", esc(alias)], ["Mena / škála", EUR + " / " + SCALE]],
      });
      if (r) await renderView(true);
      return;
    }
    const acctId = form.dataset.account;
    if (!S.accounts.get(acctId)) return;
    if (kind === "reconcile") {
      const statement_minor = parseMinor(document.getElementById("eur-stmt-" + acctId)?.value || "", SCALE, { signed: true });
      const observed_us = dt("eur-obs-" + acctId);
      const reason = (document.getElementById("eur-reason-" + acctId)?.value || "").trim();
      const evd = readEvidence("eur-evx-" + acctId);
      if (statement_minor == null) return banner("Zadaj presný zostatok z výpisu (napr. 47,60).", "bad");
      if (!observed_us) return banner("Zadaj čas pozorovania výpisu.", "bad");
      if (!reason) return banner("Zadaj dôvod zosúladenia.", "bad");
      if (!evd.at_us) return banner("Zadaj platný čas dokladu.", "bad");
      const r = await sendCommand("reconcile", { account: acctId, statement_minor, observed_us, reason, evidence: evd }, {
        title: "Zosúladiť výpis s ledgerom",
        summaryRows: [["Konto", esc(acctLabel(acctId))], ["Výpis podľa stávkovky", fmtMinor(statement_minor, EUR, SCALE)],
          ["Čas výpisu", fmtUs(observed_us)], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]],
      });
      if (r) await renderView(true);
      return;
    }
    if (kind === "activate") {
      const reason = (document.getElementById("eur-actreason-" + acctId)?.value || "").trim();
      const evd = readEvidence("eur-eva-" + acctId);
      if (!reason) return banner("Zadaj dôvod aktivácie.", "bad");
      if (!evd.at_us) return banner("Zadaj platný čas dokladu.", "bad");
      const r = await sendCommand("account_status", { account: acctId, status: "active", reason, evidence: evd }, {
        title: "Aktivovať EUR konto",
        summaryRows: [["Konto", esc(acctLabel(acctId))], ["Nový stav", "active"], ["Dôvod", esc(reason)], ["Doklad", evSummary(evd)]],
      });
      if (r) await renderView(true);
    }
  }

  // Panel sa pripája k existujúcemu vykresleniu pohľadu „Kontá a pravidlá“.
  if (typeof renderAccounts === "function") {
    const origRenderAccounts = renderAccounts;
    renderAccounts = function () {
      origRenderAccounts();
      if (S.view === "accounts") mountPanel();
    };
  }
})();
