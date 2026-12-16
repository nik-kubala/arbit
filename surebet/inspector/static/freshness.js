// Shared pure-JS freshness & reaction-window helper (zero build step, zero DOM).
// Consumed by 18790 Inspector UI (classic <script src="/freshness.js">) and
// compatible with AG-PREVIEW-18796 (globalThis.SurebetFreshness / CommonJS).
// Strictly separates:
//   (A) passive catalog quote age ("vek kurzu v ponuke", candidate TTL 300 s)
//   (B) post-revalidation confirmation age / execution reaction window
//       ("vek potvrdeného kurzu / reakčné okno", strictly from confirmed_at:
//        <=10 s optimal, 10–15 s elevated, >15 s expired/critical).
// Fail-closed on missing or clock-ahead (> 5 s) confirmed_at, expired deadlines
// (actionable_until / manual_review_until / identity_valid_until), and mixed
// invalid/expired legs. Never embeds simulation disclaimers on active cards.
"use strict";
(function (root) {
  const SCHEMA_VERSION = 1;
  const DEFAULT_CANDIDATE_TTL_SEC = 300;
  const DEFAULT_PUBLISH_MAX_AGE_SEC = 30;
  const DEFAULT_HIGH_ROI_MAX_AGE_SEC = 15;
  const DEFAULT_FRESH_ENOUGH_SEC = 15;
  const DEFAULT_REACTION_SOFT_SEC = 10;
  const DEFAULT_REACTION_HARD_SEC = 15;
  const DEFAULT_CLOCK_AHEAD_SEC = 5;

  const BOOK_LABELS = {
    FortunaSK: "Fortuna",
    NikeSK: "Niké",
    Tipos: "Tipos",
    Synottip: "SYNOTtip",
    TipsportSK: "Tipsport",
    Stake: "Stake",
    MonacoBetSK: "MonacoBet",
  };

  function bookShortName(bookmaker) {
    if (!bookmaker) return "–";
    return BOOK_LABELS[bookmaker] || String(bookmaker);
  }

  function finiteNum(v) {
    if (v === null || v === undefined || v === "" || typeof v === "boolean") return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function finitePos(v) {
    const n = finiteNum(v);
    return n !== null && n > 0 ? n : null;
  }

  function nonNegNum(v) {
    const n = finiteNum(v);
    return n !== null && n >= 0 ? n : null;
  }

  function cutoffNum(v, fallback) {
    const n = nonNegNum(v);
    return n !== null ? n : fallback;
  }

  /**
   * Half-up integer rounding matching Python `int(math.floor(x + 0.5))` and JS `Math.round(x)`
   * for all non-negative finite numbers.
   */
  function roundHalfUp(sec) {
    return Math.max(0, Math.floor(sec + 0.5));
  }

  /**
   * Format an age duration in clean Slovak human notation (zero raw decimal floats).
   * Examples: 0 -> "0 s", 4.2 -> "4 s", 10.5 -> "11 s", 59.6 -> "1 m",
   * 90 -> "1 m 30 s", 150.34 -> "2 m 30 s", 86400 -> "1 d", 90000 -> "1 d 1 h".
   */
  function formatAge(sec, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const fallback = o.fallback !== undefined ? o.fallback : "–";
    const n = nonNegNum(sec);
    if (n === null) return fallback;
    const total = roundHalfUp(n);
    let text;
    if (total < 60) {
      text = `${total} s`;
    } else if (total < 3600) {
      const m = Math.floor(total / 60);
      const s = total % 60;
      text = s > 0 ? `${m} m ${s} s` : `${m} m`;
    } else if (total < 86400) {
      const h = Math.floor(total / 3600);
      const m = Math.floor((total % 3600) / 60);
      text = m > 0 ? `${h} h ${m} m` : `${h} h`;
    } else {
      const d = Math.floor(total / 86400);
      const h = Math.floor((total % 86400) / 3600);
      text = h > 0 ? `${d} d ${h} h` : `${d} d`;
    }
    return o.prefix ? `${o.prefix}${text}` : text;
  }

  function formatThreshold(sec) {
    const n = nonNegNum(sec);
    if (n === null) return "–";
    if (n >= 60 && Math.abs(n - Math.round(n)) < 1e-6 && Math.round(n) % 60 === 0) {
      return formatAge(n);
    }
    if (Math.abs(n - Math.round(n)) < 1e-6) {
      return `${Math.round(n)} s`;
    }
    return `${String(Math.round(n * 100) / 100).replace(".", ",")} s`;
  }

  /**
   * Binding upper bound for reaction-window / publish expiry copy:
   * min(hard, publishMaxAge) when both > 0, else whichever > 0, else 0.
   */
  function effectiveHardLimit(hardSec, publishMaxAgeSec) {
    const h = nonNegNum(hardSec) || 0;
    const p = nonNegNum(publishMaxAgeSec) || 0;
    if (h > 0 && p > 0) return Math.min(h, p);
    return h > 0 ? h : p;
  }

  /**
   * True iff `age` strictly exceeds `thresh` AND its integer-rounded display
   * also exceeds `thresh` (prevents tautological "15 s > 15 s" / "10 s (> 10 s)").
   */
  function roundedExceedsThreshold(age, thresh) {
    if (age === null || thresh <= 0 || !(age > thresh)) return false;
    return roundHalfUp(age) > thresh;
  }

  function toneToTagClass(tone) {
    if (tone === "ok") return "ok";
    if (tone === "warn") return "warn";
    if (tone === "bad" || tone === "critical") return "bad";
    if (tone === "info") return "rs";
    return "stale";
  }

  function severityToTone(sev) {
    if (sev === "ok") return "ok";
    if (sev === "warn") return "warn";
    if (sev === "critical" || sev === "bad") return "bad";
    if (sev === "info") return "info";
    return "neutral";
  }

  function legMatches(a, b) {
    if (!a || !b) return false;
    if (!a.bookmaker || !b.bookmaker || String(a.bookmaker) !== String(b.bookmaker)) return false;
    const af = a.fixture_id ?? a.fixture ?? "";
    const bf = b.fixture_id ?? b.fixture ?? "";
    if (af && bf && String(af) !== String(bf)) return false;
    if (a.market_id != null && b.market_id != null && String(a.market_id) !== String(b.market_id)) return false;
    if (a.selection_id != null && b.selection_id != null) return String(a.selection_id) === String(b.selection_id);
    if (a.outcome != null && b.outcome != null && a.selection_id == null) return String(a.outcome) === String(b.outcome);
    return !af && !bf && a.market_id == null && a.selection_id == null;
  }

  function findRvLeg(opp, leg) {
    const rvLegs = opp && opp.revalidation && Array.isArray(opp.revalidation.legs) ? opp.revalidation.legs : [];
    return rvLegs.find((x) => legMatches(x, leg)) || null;
  }

  function findAllocLeg(opp, leg) {
    const alloc = opp ? (opp.allocation || (opp.revalidation && opp.revalidation.status === "confirmed" ? opp.revalidation.allocation : null)) : null;
    if (!alloc || !Array.isArray(alloc.legs)) return null;
    return alloc.legs.find((x) => legMatches(x, leg)) || null;
  }

  function resolvePolicyCutoffs(opp, policy) {
    const bf = opp && opp.freshness && typeof opp.freshness === "object" ? opp.freshness : null;
    const p = policy && typeof policy === "object" ? policy : {};
    const soft = cutoffNum(
      p.latency_warn_soft_sec !== undefined ? p.latency_warn_soft_sec : (bf ? bf.reaction_soft_sec : undefined),
      DEFAULT_REACTION_SOFT_SEC,
    );
    const hard = cutoffNum(
      p.latency_warn_hard_sec !== undefined ? p.latency_warn_hard_sec : (bf ? bf.reaction_hard_sec : undefined),
      DEFAULT_REACTION_HARD_SEC,
    );
    const candidateTtl = cutoffNum(
      bf && bf.candidate_ttl_sec !== undefined
        ? bf.candidate_ttl_sec
        : opp && opp.feasibility && opp.feasibility.verification
          ? opp.feasibility.verification.candidate_ttl_sec
          : undefined,
      DEFAULT_CANDIDATE_TTL_SEC,
    );
    const highRoi = Boolean(opp && (opp.high_roi_review || (finiteNum(opp.profit) !== null && Number(opp.profit) >= 10)));
    const publishMaxAge = cutoffNum(
      bf && bf.publish_max_age_sec !== undefined
        ? bf.publish_max_age_sec
        : opp && opp.actionable_window && opp.actionable_window.policy_max_age_sec !== undefined
          ? opp.actionable_window.policy_max_age_sec
          : opp && opp.feasibility && opp.feasibility.verification && opp.feasibility.verification.policy_max_age_sec !== undefined
            ? opp.feasibility.verification.policy_max_age_sec
            : undefined,
      highRoi ? DEFAULT_HIGH_ROI_MAX_AGE_SEC : DEFAULT_PUBLISH_MAX_AGE_SEC,
    );
    const freshEnough = cutoffNum(
      bf && bf.fresh_enough_sec !== undefined
        ? bf.fresh_enough_sec
        : opp && opp.feasibility && opp.feasibility.verification
          ? opp.feasibility.verification.fresh_enough_sec
          : undefined,
      DEFAULT_FRESH_ENOUGH_SEC,
    );
    const clockAhead = cutoffNum(
      p.clock_ahead_sec !== undefined ? p.clock_ahead_sec : (bf ? bf.clock_ahead_sec : undefined),
      DEFAULT_CLOCK_AHEAD_SEC,
    );
    return { soft, hard, candidateTtl, publishMaxAge, freshEnough, clockAhead };
  }

  /**
   * Compute the earliest applicable expiry deadline among actionable_until,
   * manual_review_until, and identity_valid_until for an opportunity.
   */
  function effectiveDeadlineOf(opp, opts) {
    const o = opp && typeof opp === "object" ? opp : {};
    const cfg = opts && typeof opts === "object" ? opts : {};
    const rvStatus = (o.revalidation && o.revalidation.status) || "detected";
    const bfPhase = o.freshness && typeof o.freshness.phase === "string" ? o.freshness.phase : null;
    const isEst = Boolean(cfg.estimated || bfPhase === "estimated_window" || rvStatus === "estimated");
    const isConf = Boolean(cfg.confirmed || bfPhase === "confirmed_window" || rvStatus === "confirmed" || o.actionable === true);
    const deadlines = [];
    const identUntil = finitePos(o.identity_valid_until);
    if (identUntil !== null) deadlines.push(identUntil);
    const actionUntil = finitePos(o.actionable_until);
    if (isConf && actionUntil !== null) deadlines.push(actionUntil);
    const manualUntil = finitePos(o.manual_review_until);
    if (isEst && manualUntil !== null) deadlines.push(manualUntil);
    return deadlines.length ? Math.min(...deadlines) : null;
  }

  /**
   * Build mathematically honest expired Slovak copy (status_sk, badge_sk, banner_sk):
   * - Never emits `> hardLbl` when `age != null && age <= effectiveHard` (e.g. early expire at 5 s).
   * - Never emits tautological `15 s > 15 s` at boundary values like 15.01 s.
   * - Cites binding `effectiveHard = min(hard, publishMaxAge)` when both > 0.
   */
  function buildExpiredCopy(age, effectiveHard) {
    const ageLabel = age !== null ? formatAge(age) : null;
    const hardLbl = effectiveHard > 0 ? formatThreshold(effectiveHard) : null;
    const exceedsHard = age !== null && effectiveHard > 0 && age > effectiveHard;
    const showAgeAndHard = exceedsHard && roundedExceedsThreshold(age, effectiveHard);

    if (showAgeAndHard && ageLabel && hardLbl) {
      return {
        status_sk: `Potvrdenie vypršalo (> ${hardLbl}) — nutná nová kontrola`,
        badge_sk: `Potvrdenie vypršalo (${ageLabel} > ${hardLbl}) — nutná nová kontrola`,
        banner_sk: `Potvrdenie vypršalo (${ageLabel} > ${hardLbl}) — nutná nová kontrola kurzu pred podaním.`,
      };
    }
    if (exceedsHard && hardLbl) {
      // Boundary case e.g. 15.01 s > 15 s where roundHalfUp(age) == 15 -> avoid "15 s > 15 s"
      const txt = `Potvrdenie vypršalo (> ${hardLbl}) — nutná nová kontrola`;
      return {
        status_sk: txt,
        badge_sk: txt,
        banner_sk: `Potvrdenie vypršalo (> ${hardLbl}) — nutná nová kontrola kurzu pred podaním.`,
      };
    }
    if (age !== null && ageLabel !== null) {
      // Early expiry (age <= effectiveHard, e.g. state=invalid or manual_review_until/actionable_until elapsed at 5 s)
      const txt = `Potvrdenie vypršalo (${ageLabel}) — nutná nová kontrola`;
      return {
        status_sk: txt,
        badge_sk: txt,
        banner_sk: `Potvrdenie vypršalo (${ageLabel}) — nutná nová kontrola kurzu pred podaním.`,
      };
    }
    if (hardLbl) {
      const txt = `Potvrdenie vypršalo (> ${hardLbl}) — nutná nová kontrola`;
      return {
        status_sk: txt,
        badge_sk: txt,
        banner_sk: `Potvrdenie vypršalo (> ${hardLbl}) — nutná nová kontrola kurzu pred podaním.`,
      };
    }
    return {
      status_sk: "Potvrdenie vypršalo — nutná nová kontrola",
      badge_sk: "Potvrdenie vypršalo — nutná nová kontrola",
      banner_sk: "Potvrdenie vypršalo — nutná nová kontrola kurzu pred podaním.",
    };
  }

  /**
   * Evaluate post-revalidation confirmation age against the execution reaction window
   * (<=10 s optimal, 10–15 s elevated, >15 s expired/critical by default).
   * Passive catalog quotes (opts.confirmed === false, opts.passive === true, or
   * passive/pending phase) NEVER trigger a reaction-window alarm.
   * Non-passive calls with missing/clock-ahead/negative age FAIL CLOSED to expired/bad.
   */
  function evaluateReactionWindow(confirmedAgeSec, policy, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const p = policy && typeof policy === "object" ? policy : {};
    const soft = cutoffNum(p.latency_warn_soft_sec, DEFAULT_REACTION_SOFT_SEC);
    const hard = cutoffNum(p.latency_warn_hard_sec, DEFAULT_REACTION_HARD_SEC);
    const publishMaxAge = o.publishMaxAgeSec !== undefined ? cutoffNum(o.publishMaxAgeSec, 0) : 0;
    const effectiveHard = effectiveHardLimit(hard, publishMaxAge);
    const estimated = Boolean(o.estimated);

    if (
      o.confirmed === false
      || o.passive === true
      || o.phase === "passive_catalog"
      || o.phase === "revalidation_pending"
      || o.ageKind === "passive"
      || o.ageKind === "catalog"
    ) {
      return {
        applicable: false,
        zone: "waiting",
        level: "passive",
        tone: "neutral",
        severity: "neutral",
        ageSec: null,
        ageLabel: null,
        softSec: soft,
        hardSec: hard,
        effectiveHardSec: effectiveHard,
        status_sk: "Čaká na potvrdenie",
        badge_sk: "Čaká na potvrdenie",
        banner_sk: null,
        warning: null,
      };
    }

    const age = nonNegNum(confirmedAgeSec);
    const ageLabel = age !== null ? formatAge(age) : null;
    const softLbl = formatThreshold(soft);

    const hitHard = hard > 0 && age !== null && age > hard;
    const hitPublish = publishMaxAge > 0 && age !== null && age > publishMaxAge;
    // Fail-closed: missing / invalid / negative / clock-ahead age in a non-passive window is expired!
    const isExpired = Boolean(o.expired) || age === null || hitHard || hitPublish;

    if (isExpired) {
      const copy = buildExpiredCopy(age, effectiveHard);
      return {
        applicable: true,
        zone: "expired",
        level: "hard_warn",
        tone: "bad",
        severity: "critical",
        ageSec: age !== null ? Math.round(age * 100) / 100 : null,
        ageLabel,
        softSec: soft,
        hardSec: hard,
        effectiveHardSec: effectiveHard,
        status_sk: copy.status_sk,
        badge_sk: copy.badge_sk,
        banner_sk: copy.banner_sk,
        warning: {
          field: "policy_latency_hard_warn",
          severity: "hard_warn",
          age_sec: age !== null ? Math.round(age * 100) / 100 : null,
          age_label: ageLabel,
          threshold_sec: effectiveHard,
          message: copy.banner_sk,
        },
      };
    }

    if (soft > 0 && age > soft) {
      const showAge = roundedExceedsThreshold(age, soft);
      const badgeSk = showAge
        ? (estimated
          ? `Overené pred ${ageLabel} · spomaľuje sa (bez garancie)`
          : `Potvrdené pred ${ageLabel} · spomaľuje sa`)
        : (estimated
          ? `Overené · spomaľuje sa (> ${softLbl}, bez garancie)`
          : `Potvrdené · spomaľuje sa (> ${softLbl})`);
      const bannerSk = showAge
        ? (estimated
          ? `Overené pred ${ageLabel} · spomaľuje sa (> ${softLbl}, bez garancie) — sledujte zmenu kurzu alebo znova overte.`
          : `Potvrdené pred ${ageLabel} · spomaľuje sa (> ${softLbl}) — sledujte zmenu kurzu alebo znova overte.`)
        : (estimated
          ? `Overené · spomaľuje sa (> ${softLbl}, bez garancie) — sledujte zmenu kurzu alebo znova overte.`
          : `Potvrdené · spomaľuje sa (> ${softLbl}) — sledujte zmenu kurzu alebo znova overte.`);
      return {
        applicable: true,
        zone: "elevated",
        level: "soft_warn",
        tone: "warn",
        severity: "warn",
        ageSec: Math.round(age * 100) / 100,
        ageLabel,
        softSec: soft,
        hardSec: hard,
        effectiveHardSec: effectiveHard,
        status_sk: badgeSk,
        badge_sk: badgeSk,
        banner_sk: bannerSk,
        warning: {
          field: "policy_latency_soft_warn",
          severity: "warn",
          age_sec: Math.round(age * 100) / 100,
          age_label: ageLabel,
          threshold_sec: soft,
          message: bannerSk,
        },
      };
    }

    const okBadge = estimated
      ? `Overené pred ${ageLabel} · bez garancie`
      : `Potvrdené pred ${ageLabel} · reakčné okno OK`;
    return {
      applicable: true,
      zone: "optimal",
      level: "ok",
      tone: "ok",
      severity: "ok",
      ageSec: Math.round(age * 100) / 100,
      ageLabel,
      softSec: soft,
      hardSec: hard,
      effectiveHardSec: effectiveHard,
      status_sk: okBadge,
      badge_sk: okBadge,
      banner_sk: null,
      warning: null,
    };
  }

  function resolveNow(opp, nowSec) {
    const n = finiteNum(nowSec);
    if (n !== null) return n;
    const bfAsOf = opp && opp.freshness ? finiteNum(opp.freshness.as_of) : null;
    if (bfAsOf !== null) return bfAsOf;
    return Date.now() / 1000;
  }

  /**
   * Compute age in seconds from a timestamp or snapshot age with strict clock-ahead guard:
   * if timestamp is > clockAheadSec (default 5 s) in the future, returns null (fail-closed)
   * instead of clamping to 0 s.
   */
  function ageFromTsOrSnapshot(ts, snapshotAge, asOf, nowSec, clockAheadSec) {
    const ahead = nonNegNum(clockAheadSec) ?? DEFAULT_CLOCK_AHEAD_SEC;
    const t = finitePos(ts);
    if (t !== null && nowSec !== null) {
      const raw = nowSec - t;
      if (raw < -ahead) return null;
      return Math.max(0, raw);
    }
    const snap = nonNegNum(snapshotAge);
    if (snap === null) return null;
    const ref = finitePos(asOf);
    if (ref !== null && nowSec !== null) {
      const delta = nowSec - ref;
      if (delta < -ahead) return null;
      return Math.max(0, snap + Math.max(0, delta));
    }
    return snap;
  }

  /**
   * Classify freshness of a single leg independently (e.g. Niké confirmed 4 s vs
   * Tipos passive catalog 2 m 30 s). Never mixes passive `updated` into `confirmedAt`,
   * enforces clock-ahead guard, and honors actionable_until / manual_review_until /
   * identity_valid_until expiry.
   */
  function classifyLegFreshness(leg, opp, rvLeg, allocLeg, policy, nowSec) {
    const l = leg && typeof leg === "object" ? leg : {};
    const o = opp && typeof opp === "object" ? opp : {};
    const now = resolveNow(o, nowSec);
    const bf = o.freshness && typeof o.freshness === "object" ? o.freshness : null;
    const asOf = bf ? finiteNum(bf.as_of) : null;
    const cutoffs = resolvePolicyCutoffs(o, policy);
    const effectiveHard = effectiveHardLimit(cutoffs.hard, cutoffs.publishMaxAge);

    const rl = rvLeg !== undefined ? rvLeg : findRvLeg(o, l);
    const al = allocLeg !== undefined ? allocLeg : findAllocLeg(o, l);

    let lf = l.freshness && typeof l.freshness === "object" ? l.freshness : null;
    if (!lf && bf && Array.isArray(bf.legs)) {
      const idx = Array.isArray(o.legs) ? o.legs.indexOf(l) : -1;
      if (idx >= 0 && bf.legs[idx] && (!l.bookmaker || bf.legs[idx].bookmaker === l.bookmaker)) {
        lf = bf.legs[idx];
      } else {
        lf = bf.legs.find((x) => x && x.bookmaker === l.bookmaker) || null;
      }
    }

    const bookmaker = String(l.bookmaker || (lf && lf.bookmaker) || "");
    const bookShort = bookShortName(bookmaker);
    const rvStatus = (o.revalidation && o.revalidation.status) || "detected";
    const revalLegStatus = (lf && typeof lf.revalidation_status === "string" && lf.revalidation_status)
      || (rl && typeof rl.status === "string" && rl.status)
      || null;
    const isLive = Boolean(o.live || (bf && bf.phase === "live") || (lf && lf.phase === "live"));

    const passiveUpdatedAt = finitePos(lf && lf.passive_updated_at) ?? finitePos(l.updated);
    const passiveAgeSec = ageFromTsOrSnapshot(
      passiveUpdatedAt,
      lf ? lf.passive_age_sec : null,
      asOf,
      now,
      cutoffs.clockAhead,
    );
    const passiveAgeLabel = passiveAgeSec !== null ? formatAge(passiveAgeSec) : null;
    const passiveWithinTtl = passiveAgeSec === null ? true : passiveAgeSec <= cutoffs.candidateTtl;

    // Strictly post-revalidation confirmation timestamp (NEVER passive l.updated).
    const oppPending = rvStatus === "refreshing" || (bf && bf.phase === "revalidation_pending");
    const oppInvalidated = rvStatus === "invalidated" || (bf && bf.phase === "invalidated");

    let confirmedAt = null;
    if (lf && "confirmed_at" in lf) {
      confirmedAt = finitePos(lf.confirmed_at);
    } else if (!oppPending && !oppInvalidated) {
      confirmedAt = finitePos(l.confirmed_at)
        ?? finitePos(rl && rl.confirmed_at)
        ?? finitePos(al && al.confirmed_at);
    }

    let phase;
    if (isLive) {
      phase = "live";
    } else if (lf && typeof lf.phase === "string" && lf.phase) {
      phase = lf.phase;
    } else if (oppInvalidated) {
      phase = "invalidated";
    } else if (oppPending) {
      phase = "revalidation_pending";
    } else if (confirmedAt !== null) {
      phase = rvStatus === "estimated" ? "estimated" : "confirmed";
    } else if (passiveUpdatedAt !== null || passiveAgeSec !== null) {
      phase = "passive_catalog";
    } else {
      phase = "missing";
    }

    const confirmedAgeSec = (phase === "confirmed" || phase === "estimated" || phase === "stale")
      ? ageFromTsOrSnapshot(confirmedAt, lf ? lf.confirmed_age_sec : null, asOf, now, cutoffs.clockAhead)
      : null;
    const confirmedAgeLabel = confirmedAgeSec !== null ? formatAge(confirmedAgeSec) : null;
    const effUntil = effectiveDeadlineOf(o, {
      confirmed: phase === "confirmed",
      estimated: phase === "estimated",
    });

    if (phase === "live") {
      const liveAge = passiveAgeLabel || "–";
      return {
        bookmaker,
        book_short: bookShort,
        phase: "live",
        passive_updated_at: passiveUpdatedAt,
        passive_age_sec: passiveAgeSec,
        passive_age_label: passiveAgeLabel,
        passive_within_ttl: true,
        confirmed_at: null,
        confirmed_age_sec: null,
        confirmed_age_label: null,
        reaction_zone: "live",
        revalidation_status: revalLegStatus,
        severity: "info",
        tone: "info",
        tag_class: "rs",
        short_badge_sk: passiveAgeLabel ? `${bookShort} · LIVE ${liveAge}` : `${bookShort} · LIVE`,
        cell_label_sk: passiveAgeLabel ? `LIVE ${liveAge}` : "LIVE",
        badge_sk: passiveAgeLabel ? `${bookShort} · LIVE ${liveAge}` : `${bookShort} · LIVE`,
        tooltip_sk: `${bookShort}: LIVE kurz (${liveAge}).`,
        tick_ts: passiveUpdatedAt,
        tick_phase: "live",
        effective_until: null,
      };
    }

    if (phase === "invalidated") {
      const timeoutNote = revalLegStatus && revalLegStatus.includes("timeout")
        ? " (timeout revalidácie)"
        : (revalLegStatus ? ` (${revalLegStatus})` : "");
      return {
        bookmaker,
        book_short: bookShort,
        phase: "invalidated",
        passive_updated_at: passiveUpdatedAt,
        passive_age_sec: passiveAgeSec,
        passive_age_label: passiveAgeLabel,
        passive_within_ttl: passiveWithinTtl,
        confirmed_at: null,
        confirmed_age_sec: null,
        confirmed_age_label: null,
        reaction_zone: "invalidated",
        revalidation_status: revalLegStatus,
        severity: "critical",
        tone: "bad",
        tag_class: "bad",
        short_badge_sk: revalLegStatus && revalLegStatus.includes("timeout")
          ? `${bookShort} · timeout`
          : `${bookShort} · zneplatnené`,
        cell_label_sk: revalLegStatus && revalLegStatus.includes("timeout")
          ? "timeout overenia"
          : "zneplatnené",
        badge_sk: `${bookShort} · zneplatnené${timeoutNote}`,
        tooltip_sk: `${bookShort}: revalidácia kurz zneplatnila${timeoutNote}.`,
        tick_ts: null,
        tick_phase: "invalidated",
        effective_until: null,
      };
    }

    if (phase === "revalidation_pending") {
      return {
        bookmaker,
        book_short: bookShort,
        phase: "revalidation_pending",
        passive_updated_at: passiveUpdatedAt,
        passive_age_sec: passiveAgeSec,
        passive_age_label: passiveAgeLabel,
        passive_within_ttl: passiveWithinTtl,
        confirmed_at: null,
        confirmed_age_sec: null,
        confirmed_age_label: null,
        reaction_zone: "waiting",
        revalidation_status: revalLegStatus,
        severity: "info",
        tone: "info",
        tag_class: "rs",
        short_badge_sk: passiveAgeLabel ? `${bookShort} · overuje sa (${passiveAgeLabel})` : `${bookShort} · overuje sa…`,
        cell_label_sk: passiveAgeLabel ? `overuje sa · ${passiveAgeLabel}` : "overuje sa…",
        badge_sk: passiveAgeLabel ? `${bookShort} · overuje sa (${passiveAgeLabel})` : `${bookShort} · overuje sa…`,
        tooltip_sk: `${bookShort}: prebieha kontrola kurzu u stávkovky${passiveAgeLabel ? ` (vek v ponuke ${passiveAgeLabel})` : ""}.`,
        tick_ts: passiveUpdatedAt,
        tick_phase: "revalidation_pending",
        effective_until: null,
      };
    }

    if (phase === "confirmed" || phase === "estimated" || phase === "stale") {
      const actionUntil = finitePos(o.actionable_until);
      const manualUntil = finitePos(o.manual_review_until);
      const identUntil = finitePos(o.identity_valid_until);
      const isActionExpired = o.actionable === true && actionUntil !== null && actionUntil <= now;
      const isManualExpired = (phase === "estimated" || rvStatus === "estimated" || (bf && bf.phase === "estimated_window"))
        && manualUntil !== null && manualUntil <= now;
      const isIdentityExpired = identUntil !== null && identUntil <= now;
      const isStale = phase === "stale" || isActionExpired || isManualExpired || isIdentityExpired || confirmedAgeSec === null;
      const rw = evaluateReactionWindow(
        confirmedAgeSec,
        { latency_warn_soft_sec: cutoffs.soft, latency_warn_hard_sec: cutoffs.hard },
        { publishMaxAgeSec: cutoffs.publishMaxAge, estimated: phase === "estimated", expired: isStale },
      );
      const isExp = rw.zone === "expired";
      const verb = phase === "estimated" ? "overené" : "potvrdené";
      const shortBadge = isExp
        ? (confirmedAgeLabel ? `${bookShort} · vypršalo ${confirmedAgeLabel}` : `${bookShort} · vypršalo`)
        : (confirmedAgeLabel ? `${bookShort} · ${verb} ${confirmedAgeLabel}` : `${bookShort} · ${verb}`);
      const cellLabel = isExp
        ? (confirmedAgeLabel ? `vypršalo ${confirmedAgeLabel}` : "vypršalo")
        : (confirmedAgeLabel ? `${verb} ${confirmedAgeLabel}` : verb);
      const sourceHint = revalLegStatus === "fresh_enough"
        ? " (čerstvý zber bez nového dopytu)"
        : revalLegStatus === "refreshed"
          ? " (čerstvo obnovené revalidáciou)"
          : "";
      const tip = isExp
        ? `${bookShort}: potvrdenie kurzu vypršalo${confirmedAgeLabel ? ` (${confirmedAgeLabel})` : ""}${effectiveHard > 0 ? ` (limit ${formatThreshold(effectiveHard)})` : ""} — pred podaním znova overte.`
        : rw.zone === "elevated"
          ? `${bookShort}: kurz ${verb} pred ${confirmedAgeLabel}${sourceHint} — reakčné okno sa spomaľuje (> ${formatThreshold(cutoffs.soft)}).`
          : `${bookShort}: kurz ${verb}${confirmedAgeLabel ? ` pred ${confirmedAgeLabel}` : ""}${sourceHint} (reakčné okno OK).`;
      const overPub = confirmedAgeSec !== null && cutoffs.publishMaxAge > 0 && confirmedAgeSec > cutoffs.publishMaxAge;
      return {
        bookmaker,
        book_short: bookShort,
        phase: isExp && (phase === "stale" || isStale || overPub) ? "stale" : phase,
        passive_updated_at: passiveUpdatedAt,
        passive_age_sec: passiveAgeSec,
        passive_age_label: passiveAgeLabel,
        passive_within_ttl: passiveWithinTtl,
        confirmed_at: confirmedAt,
        confirmed_age_sec: confirmedAgeSec !== null ? Math.round(confirmedAgeSec * 100) / 100 : null,
        confirmed_age_label: confirmedAgeLabel,
        reaction_zone: rw.zone,
        revalidation_status: revalLegStatus,
        severity: rw.severity,
        tone: rw.tone,
        tag_class: toneToTagClass(rw.tone),
        short_badge_sk: shortBadge,
        cell_label_sk: cellLabel,
        badge_sk: shortBadge,
        tooltip_sk: tip,
        tick_ts: confirmedAt ?? passiveUpdatedAt,
        tick_phase: phase,
        effective_until: effUntil,
      };
    }

    if (phase === "passive_catalog") {
      const tone = passiveWithinTtl ? "neutral" : "warn";
      const shortBadge = passiveAgeLabel ? `${bookShort} · ponuka ${passiveAgeLabel}` : `${bookShort} · čaká na overenie`;
      const cellLabel = passiveAgeLabel ? `ponuka ${passiveAgeLabel}` : "čaká na overenie";
      const tip = passiveWithinTtl
        ? `${bookShort}: pasívny vek kurzu v ponuke${passiveAgeLabel ? ` (${passiveAgeLabel})` : ""} v rámci limitu ${formatThreshold(cutoffs.candidateTtl)} — čaká na potvrdenie.`
        : `${bookShort}: kurz v pasívnej ponuke presiahol ${formatThreshold(cutoffs.candidateTtl)} (${passiveAgeLabel}) — pred stávkou overte.`;
      return {
        bookmaker,
        book_short: bookShort,
        phase: "passive_catalog",
        passive_updated_at: passiveUpdatedAt,
        passive_age_sec: passiveAgeSec,
        passive_age_label: passiveAgeLabel,
        passive_within_ttl: passiveWithinTtl,
        confirmed_at: null,
        confirmed_age_sec: null,
        confirmed_age_label: null,
        reaction_zone: "waiting",
        revalidation_status: revalLegStatus,
        severity: passiveWithinTtl ? "neutral" : "warn",
        tone,
        tag_class: toneToTagClass(tone),
        short_badge_sk: shortBadge,
        cell_label_sk: cellLabel,
        badge_sk: shortBadge,
        tooltip_sk: tip,
        tick_ts: passiveUpdatedAt,
        tick_phase: "passive_catalog",
        effective_until: null,
      };
    }

    return {
      bookmaker,
      book_short: bookShort,
      phase: "missing",
      passive_updated_at: null,
      passive_age_sec: null,
      passive_age_label: null,
      passive_within_ttl: true,
      confirmed_at: null,
      confirmed_age_sec: null,
      confirmed_age_label: null,
      reaction_zone: "waiting",
      revalidation_status: revalLegStatus,
      severity: "neutral",
      tone: "neutral",
      tag_class: "stale",
      short_badge_sk: `${bookShort} · bez času`,
      cell_label_sk: "–",
      badge_sk: `${bookShort} · bez času`,
      tooltip_sk: `${bookShort}: chýba časová značka kurzu.`,
      tick_ts: null,
      tick_phase: "missing",
      effective_until: null,
    };
  }

  function summarizeLegsFreshness(opp, policy, nowSec) {
    const o = opp && typeof opp === "object" ? opp : {};
    const rawLegs = Array.isArray(o.legs) ? o.legs : [];
    const items = rawLegs.map((l) => classifyLegFreshness(l, o, undefined, undefined, policy, nowSec));
    const confirmedItems = items.filter((x) => x.phase === "confirmed" || x.phase === "estimated");
    const passiveItems = items.filter((x) => x.phase === "passive_catalog" || x.phase === "revalidation_pending");
    const mixed = confirmedItems.length > 0 && passiveItems.length > 0;

    const expiredMissing = items.filter((x) => x.reaction_zone === "expired" && x.confirmed_age_sec === null);
    let bottleneck = null;
    if (expiredMissing.length > 0) {
      bottleneck = expiredMissing[0];
    } else if (passiveItems.length > 0) {
      bottleneck = passiveItems.reduce((acc, cur) => (
        !acc || (cur.passive_age_sec ?? -1) > (acc.passive_age_sec ?? -1) ? cur : acc
      ), null);
    } else if (items.length > 0) {
      bottleneck = items.reduce((acc, cur) => {
        const curAge = cur.confirmed_age_sec ?? cur.passive_age_sec ?? -1;
        const accAge = acc ? (acc.confirmed_age_sec ?? acc.passive_age_sec ?? -1) : -1;
        return !acc || curAge > accAge ? cur : acc;
      }, null);
    }
    return {
      legs: items,
      mixed,
      allConfirmed: items.length > 0 && confirmedItems.length === items.length,
      anyPassive: passiveItems.length > 0,
      bottleneck,
      bottleneck_bookmaker: bottleneck ? bottleneck.bookmaker : null,
    };
  }

  /**
   * Classify opportunity-level freshness.
   * Reads additive backend `opp.freshness` / `opp.legs[*].freshness` when present,
   * recomputing live ages against `nowSec`, and falls back identically on R19 payloads.
   */
  function classifyOpportunityFreshness(opp, policy, nowSec) {
    const o = opp && typeof opp === "object" ? opp : {};
    const now = resolveNow(o, nowSec);
    const bf = o.freshness && typeof o.freshness === "object" ? o.freshness : null;
    const asOf = bf ? finiteNum(bf.as_of) : null;
    const cutoffs = resolvePolicyCutoffs(o, policy);
    const effectiveHard = effectiveHardLimit(cutoffs.hard, cutoffs.publishMaxAge);
    const legSummary = summarizeLegsFreshness(o, policy, now);
    const rv = o.revalidation && typeof o.revalidation === "object" ? o.revalidation : {};
    const rvStatus = rv.status || "detected";

    const passiveUpdatedTs = (() => {
      const fromBf = finitePos(bf && bf.passive_oldest_updated_at);
      if (fromBf !== null) return fromBf;
      const vals = legSummary.legs.map((x) => x.passive_updated_at).filter((v) => v !== null);
      return vals.length ? Math.min(...vals) : null;
    })();
    const passiveAgeSec = ageFromTsOrSnapshot(
      passiveUpdatedTs,
      bf && bf.passive_age_sec !== undefined ? bf.passive_age_sec : o.passive_age_sec,
      asOf,
      now,
      cutoffs.clockAhead,
    );
    const passiveAgeLabel = passiveAgeSec !== null ? formatAge(passiveAgeSec) : null;
    const passiveWithinTtl = passiveAgeSec === null ? true : passiveAgeSec <= cutoffs.candidateTtl;

    const baseResult = {
      schema_version: SCHEMA_VERSION,
      as_of: now,
      passive_oldest_updated_at: passiveUpdatedTs,
      passive_age_sec: passiveAgeSec !== null ? Math.round(passiveAgeSec * 100) / 100 : null,
      passive_age_label: passiveAgeLabel,
      passive_within_ttl: passiveWithinTtl,
      candidate_ttl_sec: cutoffs.candidateTtl,
      confirmed_at: null,
      confirmed_age_sec: null,
      confirmed_age_label: null,
      quotes_revalidated: false,
      guarantee_verified: false,
      publish_max_age_sec: cutoffs.publishMaxAge,
      fresh_enough_sec: cutoffs.freshEnough,
      reaction_soft_sec: cutoffs.soft,
      reaction_hard_sec: cutoffs.hard,
      effective_hard_sec: effectiveHard,
      reaction_window_applicable: false,
      bottleneck_bookmaker: (bf && bf.bottleneck_bookmaker) || legSummary.bottleneck_bookmaker,
      legs: legSummary.legs,
      mixed_legs: legSummary.mixed,
      reason: (bf && bf.reason) || rv.reason || null,
      warning: null,
      effective_until: null,
    };

    if (o.live || (bf && bf.phase === "live")) {
      const ageTxt = passiveAgeLabel ? ` · ${passiveAgeLabel}` : "";
      return {
        ...baseResult,
        phase: "live",
        reaction_zone: "live",
        severity: "info",
        tone: "info",
        tag_class: "rs",
        status_sk: "LIVE kurz",
        badge_sk: `LIVE${ageTxt}`,
        banner_sk: null,
        tooltip_sk: "LIVE príležitosť — prematch reakčné okno sa neuplatňuje.",
        tick_ts: passiveUpdatedTs,
      };
    }

    if (rvStatus === "invalidated" || (bf && bf.phase === "invalidated")) {
      const why = baseResult.reason ? ` (${baseResult.reason})` : "";
      return {
        ...baseResult,
        phase: "invalidated",
        reaction_zone: "invalidated",
        severity: "critical",
        tone: "bad",
        tag_class: "bad",
        status_sk: "Overenie kurzu zlyhalo",
        badge_sk: `Zneplatnené${why}`,
        banner_sk: null,
        tooltip_sk: `Revalidácia neprešla${why}.`,
        tick_ts: null,
      };
    }

    if (rvStatus === "refreshing" || (bf && bf.phase === "revalidation_pending")) {
      const badge = passiveAgeLabel ? `Overuje sa… · ponuka ${passiveAgeLabel}` : "Overuje sa kurz…";
      return {
        ...baseResult,
        phase: "revalidation_pending",
        reaction_zone: "waiting",
        severity: "info",
        tone: "info",
        tag_class: "rs",
        status_sk: "Overuje sa kurz…",
        badge_sk: badge,
        banner_sk: null,
        tooltip_sk: `Prebieha prioritná kontrola kurzov u stávkoviek.${passiveAgeLabel ? ` Pasívny vek v ponuke: ${passiveAgeLabel}.` : ""}`,
        tick_ts: passiveUpdatedTs,
      };
    }

    const bfPhase = bf && typeof bf.phase === "string" ? bf.phase : null;
    const isConfirmedPhase = bfPhase === "confirmed_window" || (bfPhase === null && rvStatus === "confirmed");
    const isEstimatedPhase = bfPhase === "estimated_window" || (bfPhase === null && rvStatus === "estimated" && (finitePos(o.confirmed_at) !== null || rv.quotes_fresh === true || legSummary.legs.some((x) => x.confirmed_at !== null)));
    const actionUntil = finitePos(o.actionable_until);
    const manualUntil = finitePos(o.manual_review_until);
    const identUntil = finitePos(o.identity_valid_until);
    const actionExpired = (isConfirmedPhase || o.actionable === true) && actionUntil !== null && actionUntil <= now;
    const manualExpired = isEstimatedPhase && !isConfirmedPhase && manualUntil !== null && manualUntil <= now;
    const identityExpired = identUntil !== null && identUntil <= now;
    const stateInactive = o.state != null && o.state !== "active";
    const isExplicitExpired = bfPhase === "expired" || actionExpired || manualExpired || (stateInactive && (isConfirmedPhase || isEstimatedPhase));

    if (isConfirmedPhase || isEstimatedPhase || isExplicitExpired) {
      const effUntil = effectiveDeadlineOf(o, {
        confirmed: isConfirmedPhase,
        estimated: isEstimatedPhase && !isConfirmedPhase,
      });
      const legs = legSummary.legs;
      const badAgeLeg = legs.find((x) => x.confirmed_age_sec === null) || null;
      const anyLegMissingOrClockAhead = badAgeLeg !== null;
      const anyLegBadPhase = legs.length > 0 && legs.some(
        (x) => x.phase === "stale" || x.phase === "invalidated" || x.phase === "passive_catalog" || x.phase === "missing",
      );
      const anyLegExpired = anyLegBadPhase || (legs.length > 0 && legs.some((x) => x.reaction_zone === "expired"));

      // Strictly post-revalidation confirmation timestamp (earliest confirmed leg or backend confirmed_at).
      const validLegConfirmedTs = legs.map((x) => x.confirmed_at).filter((v) => v !== null);
      const allLegsHaveTs = legs.length > 0 && validLegConfirmedTs.length === legs.length;
      const confirmedAt = anyLegMissingOrClockAhead
        ? null
        : (
          (allLegsHaveTs ? Math.min(...validLegConfirmedTs) : null)
          ?? finitePos(bf && bf.confirmed_at)
          ?? ((rvStatus === "confirmed" || rvStatus === "estimated") ? finitePos(o.confirmed_at) : null)
        );

      let confirmedAgeSec;
      if (anyLegMissingOrClockAhead) {
        confirmedAgeSec = null;
      } else if (legs.length > 0 && legs.every((x) => x.confirmed_age_sec !== null)) {
        confirmedAgeSec = Math.max(...legs.map((x) => x.confirmed_age_sec));
      } else {
        confirmedAgeSec = ageFromTsOrSnapshot(
          confirmedAt,
          bf && bf.confirmed_age_sec !== undefined ? bf.confirmed_age_sec : o.confirmed_age_sec,
          asOf,
          now,
          cutoffs.clockAhead,
        );
      }

      const publishExpired = isExplicitExpired
        || identityExpired
        || anyLegMissingOrClockAhead
        || anyLegExpired
        || confirmedAgeSec === null
        || (cutoffs.publishMaxAge > 0 && confirmedAgeSec > cutoffs.publishMaxAge);

      const rw = evaluateReactionWindow(
        confirmedAgeSec,
        { latency_warn_soft_sec: cutoffs.soft, latency_warn_hard_sec: cutoffs.hard },
        {
          publishMaxAgeSec: cutoffs.publishMaxAge,
          estimated: isEstimatedPhase && !isConfirmedPhase,
          expired: publishExpired,
        },
      );
      const hardOnly = !isExplicitExpired
        && !identityExpired
        && !anyLegMissingOrClockAhead
        && !anyLegBadPhase
        && confirmedAgeSec !== null
        && (cutoffs.publishMaxAge <= 0 || confirmedAgeSec <= cutoffs.publishMaxAge)
        && cutoffs.hard > 0
        && confirmedAgeSec > cutoffs.hard;
      const phase = (publishExpired && !hardOnly)
        ? "expired"
        : (isEstimatedPhase && !isConfirmedPhase ? "estimated_window" : "confirmed_window");
      const quotesRevalidated = phase === "confirmed_window" || phase === "estimated_window";
      const guaranteeVerified = Boolean(
        phase === "confirmed_window"
        && (bf ? bf.guarantee_verified !== false : (o.allocation ? o.allocation.guarantee_safe !== false : true)),
      );
      const bottleneckBookmaker = (badAgeLeg && badAgeLeg.bookmaker) || baseResult.bottleneck_bookmaker;
      return {
        ...baseResult,
        phase,
        bottleneck_bookmaker: bottleneckBookmaker,
        confirmed_at: confirmedAt,
        confirmed_age_sec: rw.ageSec,
        confirmed_age_label: rw.ageLabel,
        quotes_revalidated: quotesRevalidated,
        guarantee_verified: guaranteeVerified,
        reaction_window_applicable: rw.applicable,
        reaction_zone: rw.zone,
        severity: rw.severity,
        tone: rw.tone,
        tag_class: toneToTagClass(rw.tone),
        status_sk: rw.status_sk,
        badge_sk: rw.badge_sk,
        banner_sk: rw.banner_sk,
        tooltip_sk: rw.zone === "expired"
          ? `Reakčné okno potvrdeného kurzu vypršalo${effectiveHard > 0 ? ` (limit ${formatThreshold(effectiveHard)})` : ""}. Pred podaním spustite „Overiť kurzy“.`
          : rw.zone === "elevated"
            ? `Vek potvrdeného kurzu presiahol ${formatThreshold(cutoffs.soft)} — odporúčame rýchle podanie alebo opätovné overenie.`
            : `Vek potvrdeného kurzu od revalidácie (optimálne reakčné okno ≤ ${formatThreshold(cutoffs.soft)}).`,
        warning: rw.warning,
        tick_ts: confirmedAt,
        effective_until: effUntil,
      };
    }

    // Phase A: passive_catalog (pre-revalidation, candidate TTL 300 s) — NEVER a critical reaction alarm!
    const ttlLbl = formatThreshold(cutoffs.candidateTtl);
    if (!passiveWithinTtl) {
      const showPassiveAge = roundedExceedsThreshold(passiveAgeSec, cutoffs.candidateTtl);
      const badge = showPassiveAge && passiveAgeLabel ? `Starší kurz v ponuke · ${passiveAgeLabel}` : `Starší kurz v ponuke (> ${ttlLbl})`;
      const banner = `Starší kurz v ponuke (> ${ttlLbl}) — pred stávkou overte kurzy.`;
      return {
        ...baseResult,
        phase: "passive_catalog",
        reaction_zone: "waiting",
        severity: "warn",
        tone: "warn",
        tag_class: "warn",
        status_sk: "Starší kurz v ponuke",
        badge_sk: badge,
        banner_sk: banner,
        tooltip_sk: `Pasívny kurz v ponuke presiahol kandidátny limit ${ttlLbl}. Pred stávkou je nutné overenie kurzov.`,
        tick_ts: passiveUpdatedTs,
      };
    }

    const passiveBadge = passiveAgeLabel
      ? `Čaká na potvrdenie · vek v ponuke ${passiveAgeLabel}`
      : "Čaká na potvrdenie";
    return {
      ...baseResult,
      phase: "passive_catalog",
      reaction_zone: "waiting",
      severity: "neutral",
      tone: "neutral",
      tag_class: "stale",
      status_sk: "Čaká na potvrdenie",
      badge_sk: passiveBadge,
      banner_sk: null,
      tooltip_sk: `Vek kurzu v pasívnej ponuke (kandidátny limit ${ttlLbl}). Reakčné okno (≤ ${formatThreshold(cutoffs.soft)} / > ${formatThreshold(effectiveHard)}) začína plynúť až po potvrdení kurzov.`,
      tick_ts: passiveUpdatedTs,
    };
  }

  const api = {
    SCHEMA_VERSION,
    DEFAULT_CANDIDATE_TTL_SEC,
    DEFAULT_PUBLISH_MAX_AGE_SEC,
    DEFAULT_HIGH_ROI_MAX_AGE_SEC,
    DEFAULT_FRESH_ENOUGH_SEC,
    DEFAULT_REACTION_SOFT_SEC,
    DEFAULT_REACTION_HARD_SEC,
    DEFAULT_CLOCK_AHEAD_SEC,
    BOOK_LABELS,
    bookShortName,
    formatAge,
    formatThreshold,
    effectiveHardLimit,
    effectiveDeadlineOf,
    toneToTagClass,
    severityToTone,
    evaluateReactionWindow,
    classifyLegFreshness,
    summarizeLegsFreshness,
    classifyOpportunityFreshness,
  };

  root.SurebetFreshness = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this));
