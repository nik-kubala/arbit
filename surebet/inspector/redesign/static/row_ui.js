// Spoločný riadok zoznamu podľa predlohy: ROI | dva riadky (dátum + tímy + výber + logo + kurz) | ikona športu.
import { h, fmt, isNum, referenceBookBadge as bookBadge, bookInfo, sportInfo, ico } from "./core.js";

/** Vráti [ROI bunka, hlavný stĺpec, bunka športu]. `o`: now, ageText, ageTitle, badges[], roiTitle, roiCls, market, timeFmt */
export function rowCells(r, o) {
  const timeOf = o.timeFmt || fmt.time;
  const ok = isNum(r.event.start), when = ok ? fmt.dayLabel(r.event.start, o.now) : "—", time = ok ? timeOf(r.event.start) : "";
  const bet = (l) => [
    h("span", { class: "c-sel", title: l.selection_name || l.outcome }, l.selection_name || l.outcome),
    h("span", { class: "c-logo" }, bookBadge(l.book, { size: "sm" })),
    h("b", { class: "c-odd num", style: { color: bookInfo(l.book).accent } }, fmt.odds(l.price).replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1")),
  ];
  const [a, b, ...rest] = r.legs;
  const line1 = h("div", { class: "row-line l1" },
    h("span", { class: "c-when" }, when),
    h("span", { class: "c-info" },
      h("span", { class: "when-inline" }, `${when} ${time} · `),
      h("span", { class: "c-teams" }, r.event.home, h("span", { class: "vs" }, " vs. "), r.event.away),
      h("span", { class: "c-age", title: o.ageTitle }, `– ${o.ageText}`)),
    a ? bet(a) : null);
  const line2 = h("div", { class: "row-line l2" },
    h("span", { class: "c-when" }, time),
    h("span", { class: "c-info" }, h("span", { class: "c-market", title: o.market }, o.market), ...(o.badges || [])),
    b ? bet(b) : null);
  const extra = rest.map((l) => h("div", { class: "row-line lx" }, h("span", { class: "c-when" }), h("span", { class: "c-info" }), bet(l)));
  return [
    h("div", { class: `row-roi num ${o.roiCls || ""}`, title: o.roiTitle }, fmt.roi(r.profit)),
    h("div", { class: "row-main" }, line1, line2, ...extra),
    h("div", { class: "row-sport", title: "" }, ico(sportInfo(r.event.sport).icon, { size: 36 })),
  ];
}

export const rowBadge = (text, cls = "", title = "") => h("span", { class: `row-badge ${cls}`, title }, text);
