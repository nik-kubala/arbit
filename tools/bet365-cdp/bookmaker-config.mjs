// Centralizovaný loader konfigurácie bookmakerov pre Node/CDP runtime (`surebet-bookmakers-config/1`, C7).
// Zhodná sémantika s `surebet/bookmaker_config.py`: ak `SUREBET_BOOKMAKERS_CONFIG` chýba, zachováva
// spätnú kompatibilitu s existujúcim `deploy/automat/prematch.json` (legacy režim).
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

export const CONFIG_SCHEMA = 'surebet-bookmakers-config/1';
export const BUDGETS_SCHEMA = 'surebet-source-budgets/1';
const HERE = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_BUDGETS_PATH = path.resolve(HERE, '../../surebet/source_budgets.json');
const PROXY_FORBIDDEN = new Set(['password', 'username', 'user', 'pass', 'url', 'auth']);

function isPlainObject(v) {
  return !!v && typeof v === 'object' && !Array.isArray(v);
}

function deepMerge(base, override) {
  const out = {...base};
  for (const [k, v] of Object.entries(override || {})) {
    if (isPlainObject(v) && isPlainObject(out[k])) out[k] = deepMerge(out[k], v);
    else out[k] = v;
  }
  return out;
}

function numOrNull(v, name, minVal = null) {
  if (v === null || v === undefined) return null;
  if (typeof v !== 'number' || !Number.isFinite(v)) throw new Error(`${name}: očakávam konečné číslo`);
  if (minVal !== null && v < minVal) throw new Error(`${name}: hodnota ${v} < ${minVal}`);
  return v;
}

function validateProxy(raw, label) {
  if (!raw) return {mode: 'direct', host: null, port: null, credentials_ref: null, remote_dns: true, tls_verify: true, telemetry_label: 'direct'};
  if (!isPlainObject(raw)) throw new Error(`${label}.proxy musí byť objekt`);
  for (const k of Object.keys(raw)) {
    if (PROXY_FORBIDDEN.has(k)) throw new Error(`${label}.proxy nesmie obsahovať ${k} – použi credentials_ref`);
  }
  const mode = String(raw.mode || 'direct');
  if (!['direct', 'http', 'socks5'].includes(mode)) throw new Error(`${label}.proxy.mode neplatné: ${mode}`);
  if (mode !== 'direct') {
    if (typeof raw.host !== 'string' || !raw.host.trim()) throw new Error(`${label}.proxy.host je povinný`);
    if (!Number.isInteger(raw.port) || raw.port < 1 || raw.port > 65535) throw new Error(`${label}.proxy.port neplatný`);
  }
  return {
    mode,
    host: mode === 'direct' ? null : raw.host.trim(),
    port: mode === 'direct' ? null : raw.port,
    credentials_ref: raw.credentials_ref ? String(raw.credentials_ref).trim() : null,
    remote_dns: raw.remote_dns !== false,
    tls_verify: raw.tls_verify !== false,
    telemetry_label: raw.telemetry_label ? String(raw.telemetry_label) : mode,
  };
}

export function loadSourceBudgets(budgetsPath = DEFAULT_BUDGETS_PATH) {
  const raw = JSON.parse(fs.readFileSync(budgetsPath, 'utf8'));
  if (!isPlainObject(raw) || raw.schema !== BUDGETS_SCHEMA || !isPlainObject(raw.sources)) {
    throw new Error(`${budgetsPath}: neplatná schéma source_budgets`);
  }
  return raw.sources;
}

export function loadBookmakerConfig({
  configPath = process.env.SUREBET_BOOKMAKERS_CONFIG || '',
  budgetsPath = DEFAULT_BUDGETS_PATH,
  legacyCfg = {},
} = {}) {
  const budgets = loadSourceBudgets(budgetsPath);
  const trimmed = String(configPath || '').trim();
  if (!trimmed) {
    const out = {};
    for (const [key, auth] of Object.entries(budgets)) {
      const legacyHard = Number(legacyCfg[`${key}_hard_max_rps`]);
      const legacyInit = Number(legacyCfg[`${key}_initial_rps`]);
      const eff = Number.isFinite(legacyHard) ? legacyHard : auth.legacy_operating_rps;
      const init = Number.isFinite(legacyInit) ? legacyInit : eff;
      out[key] = {
        key,
        bookmaker: auth.bookmaker,
        authoritative_source: 'legacy_fallback',
        enabled: !auth.active_restriction,
        authorization_kind: auth.authorization_kind,
        authorized_max_rps: auth.authorized_max_rps,
        operator_desired_max_rps: eff,
        technical_max_rps: auth.technical_max_rps,
        effective_ceiling_rps: eff,
        initial_rps: init,
        workers: 1,
        background_reserve_share: 0.15,
        freshness_mode: 'legacy',
        candidate_ttl_sec: 300,
        revalidation_deadline_ms: 4000,
        srl_exclusion: true,
        proxy: validateProxy(null, key),
      };
    }
    return {authoritative_source: 'legacy_fallback', bookmakers: out};
  }

  const raw = JSON.parse(fs.readFileSync(trimmed, 'utf8'));
  if (!isPlainObject(raw) || raw.schema !== CONFIG_SCHEMA) {
    throw new Error(`${trimmed}: očakávam schému ${CONFIG_SCHEMA}`);
  }
  const defaults = isPlainObject(raw.defaults) ? raw.defaults : {};
  const books = isPlainObject(raw.bookmakers) ? raw.bookmakers : {};
  const out = {};
  for (const key of new Set([...Object.keys(budgets), ...Object.keys(books)])) {
    const auth = budgets[key];
    if (!auth) throw new Error(`${trimmed}: bookmaker ${key} chýba v source_budgets.json`);
    const entry = books[key] ?? {};
    if (!isPlainObject(entry)) throw new Error(`${trimmed}: bookmakers.${key} musí byť objekt`);
    if ('enabled' in entry && typeof entry.enabled !== 'boolean') {
      throw new Error(`bookmakers.${key}.enabled musí byť boolean`);
    }
    const merged = deepMerge(defaults, entry);
    const desired = numOrNull(entry.desired_max_rps ?? auth.legacy_operating_rps, `bookmakers.${key}.desired_max_rps`, 0.05);
    const bounds = [auth.authorized_max_rps, desired, auth.technical_max_rps].filter(v => v !== null && v !== undefined);
    const eff = bounds.length ? Math.min(...bounds) : null;
    const initRaw = numOrNull(entry.initial_rps ?? auth.legacy_operating_rps, `bookmakers.${key}.initial_rps`, 0.05);
    // Tipsport: 429 už pri 0,68/s. Technický strop ani uložený backoff nemeníme.
    const configured = numOrNull(merged.adaptive_rate?.working_ceiling_rps ?? null, `bookmakers.${key}.adaptive_rate.working_ceiling_rps`, 0.05);
    const working = key === 'tipsport' ? Math.min(0.65, configured ?? Infinity, eff ?? Infinity)
      : configured !== null && eff !== null ? Math.min(configured, eff) : configured;
    const init = initRaw !== null && eff !== null ? Math.min(initRaw, eff, working ?? Infinity) : initRaw;
    const fresh = isPlainObject(merged.freshness) ? merged.freshness : {};
    const reval = isPlainObject(merged.revalidation) ? merged.revalidation : {};
    out[key] = {
      key,
      bookmaker: auth.bookmaker,
      authoritative_source: 'bookmakers.json',
      // Obmedzenie zdroja (ACCESS-STOP/429/403) je nezávislé veto – explicitné enabled ho neprebije.
      enabled: Boolean(entry.enabled ?? Object.hasOwn(books, key)) && !auth.active_restriction,
      mode: String(entry.mode || (['fortuna', 'tipos', 'monacobet'].includes(key) ? 'native' : 'cdp')),
      authorization_kind: auth.authorization_kind,
      authorized_max_rps: auth.authorized_max_rps,
      operator_desired_max_rps: desired,
      technical_max_rps: auth.technical_max_rps,
      effective_ceiling_rps: eff,
      initial_rps: init,
      workers: Number.isInteger(entry.workers) && entry.workers >= 1 ? entry.workers : 1,
      margin: numOrNull(merged.adaptive_rate?.margin ?? 1, `bookmakers.${key}.adaptive_rate.margin`, 1),
      adaptive_window_sec: numOrNull(merged.adaptive_rate?.window_sec ?? null, `bookmakers.${key}.adaptive_rate.window_sec`, 60),
      working_ceiling_rps: working,
      ramp_factor: numOrNull(merged.adaptive_rate?.ramp_factor ?? null, `bookmakers.${key}.adaptive_rate.ramp_factor`, 1.05),
      ramp_add: numOrNull(merged.adaptive_rate?.ramp_add ?? null, `bookmakers.${key}.adaptive_rate.ramp_add`, 0.1),
      ramp_windows: numOrNull(merged.adaptive_rate?.ramp_windows ?? null, `bookmakers.${key}.adaptive_rate.ramp_windows`, 1),
      limit_relax_sec: numOrNull(merged.adaptive_rate?.limit_relax_sec ?? null, `bookmakers.${key}.adaptive_rate.limit_relax_sec`, 300),
      limit_relax_factor: numOrNull(merged.adaptive_rate?.limit_relax_factor ?? null, `bookmakers.${key}.adaptive_rate.limit_relax_factor`, 1.01),
      limit_stale_sec: numOrNull(merged.adaptive_rate?.limit_stale_sec ?? null, `bookmakers.${key}.adaptive_rate.limit_stale_sec`, 0),
      latency_mult: numOrNull(merged.adaptive_rate?.latency_mult ?? null, `bookmakers.${key}.adaptive_rate.latency_mult`, 1.2),
      latency_add_ms: numOrNull(merged.adaptive_rate?.latency_add_ms ?? null, `bookmakers.${key}.adaptive_rate.latency_add_ms`, 50),
      background_reserve_share: Number.isFinite(merged.background_reserve_share) ? merged.background_reserve_share : 0.15,
      freshness_mode: String(fresh.prematch_policy_mode || fresh.mode || 'legacy'),
      candidate_ttl_sec: Number(fresh.candidate_ttl_sec || 300),
      revalidation_deadline_ms: Number(reval.deadline_ms || fresh.refresh_timeout_ms || 4000),
      srl_exclusion: merged.srl_exclusion === undefined ? true : Boolean(isPlainObject(merged.srl_exclusion) ? merged.srl_exclusion.enabled !== false : merged.srl_exclusion),
      proxy: validateProxy(merged.proxy, `bookmakers.${key}`),
    };
  }
  return {authoritative_source: 'bookmakers.json', bookmakers: out};
}

// PREMATCH používa centrálne povolené CDP zdroje, ostatné inštancie si ponechajú vlastné roly.
export function automationSites(central, sites, prematch) {
  // Chance (nový zdroj) sa bez povolenej centrály nespustí ANI pri ručne zadanom sites: legacy
  // permits vráti True napriek veto denied_403, preto sa bez centrály chance z requested sites vyradí.
  // Politika existujúcich zdrojov sa nemení; main.mjs má ako druhú vrstvu vlastný gate karty.
  if (!central) return sites.filter(s => s !== 'chance');
  const permitsCdp = key => central[key]?.enabled && central[key].mode === 'cdp';
  if (!prematch) return sites.filter(permitsCdp);
  // Chance je samostatný zdroj – jej povolenie NEzávisí od Tipsportu (legacy AUX väzba odstránená;
  // gateway ju plánuje nezávisle). Autorizačné kontroly Chance (enabled + mode cdp, veto
  // denied_403 premietnuté do enabled) ostávajú nedotknuté.
  return ['nike', 'doxxbet', 'tipsport', 'synottip', 'stake', 'chance'].filter(permitsCdp);
}


// Premietne vyhodnotenú konfiguráciu do plochých `site_*` kľúčov kompatibilných s `AdaptiveRate`.
export function toAdaptiveCfg(effectiveBook) {
  const k = effectiveBook.key;
  const out = {};
  if (effectiveBook.initial_rps != null) out[`${k}_initial_rps`] = effectiveBook.initial_rps;
  if (effectiveBook.effective_ceiling_rps != null) {
    out[`${k}_hard_max_rps`] = effectiveBook.effective_ceiling_rps;
    // Adaptívny strop štartuje na effektívnom strope (rovnako ako natívne adaptéry): učenie sa nesmie
    // odúčiteľne zaseknúť na initial rps; naučený strop zostáva persistovaný v stave regulátora.
    out[`${k}_adaptive_ceiling_rps`] = effectiveBook.effective_ceiling_rps;
  }
  if (effectiveBook.adaptive_window_sec != null) out[`${k}_rate_window_sec`] = effectiveBook.adaptive_window_sec;
  if (effectiveBook.working_ceiling_rps != null) out[`${k}_working_ceiling_rps`] = effectiveBook.working_ceiling_rps;
  if (effectiveBook.ramp_factor != null) out[`${k}_ramp_factor`] = effectiveBook.ramp_factor;
  if (effectiveBook.ramp_add != null) out[`${k}_ramp_add`] = effectiveBook.ramp_add;
  if (effectiveBook.ramp_windows != null) out[`${k}_ramp_windows`] = effectiveBook.ramp_windows;
  if (effectiveBook.limit_relax_sec != null) out[`${k}_limit_relax_sec`] = effectiveBook.limit_relax_sec;
  if (effectiveBook.limit_relax_factor != null) out[`${k}_limit_relax_factor`] = effectiveBook.limit_relax_factor;
  if (effectiveBook.limit_stale_sec != null) out[`${k}_limit_stale_sec`] = effectiveBook.limit_stale_sec;
  if (effectiveBook.latency_mult != null) out[`${k}_latency_mult`] = effectiveBook.latency_mult;
  if (effectiveBook.latency_add_ms != null) out[`${k}_latency_add_ms`] = effectiveBook.latency_add_ms;
  return out;
}
