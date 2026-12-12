// Spoločný journal s klasickým Inspectorom. Bez trvalého zápisu nezačni nový POST.
const KEY = "surebet.inspector.arb.incorrect-match-pending";
const text = (s) => typeof s === "string" && s.length > 0;
const same = (a, b) => a.key === b.key && a.episode_since === b.episode_since && a.attempt_id === b.attempt_id;

export function pendingReports() {
  const list = JSON.parse(localStorage.getItem(KEY) ?? "[]");
  if (!Array.isArray(list)) throw new Error("Nečitateľné hlásenia");
  return list;
}

function save(list) {
  localStorage.setItem(KEY, JSON.stringify(list));
}

export function dismissReport(token) {
  save(pendingReports().filter(t => !same(t, token)));
}

export async function sendReport(token, post) {
  const list = pendingReports();
  const existing = list.find(t => same(t, token));
  const { key, attempt_id, episode_since, reason, report_id } = existing || token;
  if (!text(key) || !text(attempt_id) || !Number.isFinite(episode_since) || episode_since <= 0 || typeof reason !== "string")
    throw new Error("Chýba identita hlásenia");
  const body = { key, episode_since, reason, attempt_id };
  if (text(report_id)) body.report_id = report_id;
  if (!existing) save([...list, body]);
  let result;
  try {
    result = await post("/api/arb/incorrect-match", body);
    if (result?.ok !== true) throw new Error("Nepotvrdené hlásenie");
  } catch (e) {
    const data = e.body ?? result;
    if ((e.status === 400 && ["episode_mismatch", "episode_since", "key_required"].includes(data?.error))
        || (e.status === 404 && ["report_not_found", "opportunity_not_found"].includes(data?.error))) {
      dismissReport(body);
    } else if (!body.report_id && text(data?.report_id)) {
      save(pendingReports().map(t => same(t, body) ? { ...t, report_id: data.report_id } : t));
    }
    throw e;
  }
  dismissReport(body);
}
