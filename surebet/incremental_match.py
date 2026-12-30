"""Inkrementálne párovanie: matcher.resolve po komponentoch, ktoré sa navzájom nemôžu ovplyvniť.

Párovanie číta zo zápasu len identitu (id, šport, liga, mená, začiatok, fáza, skóre, refs, …), nikdy
kurzy: tie sa iba kopírujú do skupín (_join) a provizórnych dvojíc (_provisional_pair). Kandidátov
merge_sources aj _hyp_scored hľadajú výhradne cez kľúče: (šport, blok času ±1, predpona mena), rovnaké
normalizované mená (bez ohľadu na čas a poradie strán), široké okno LOOSE_TIME v športoch WIDE_SCAN,
LIVE bloky ±1 a predpony legacy LIVE; kotvy spájajú zápasy so spoločným (priestor, ID).

Hrana grafu = kandidátsky pár, ktorý môže niečo zmeniť. V PREMATCH je pár s tvrdým vetom (iný šport,
čas, trieda, krajina súťaže, mená, iniciály) bez účinku: merge_sources ho preskočí (_decide skupiny =
_decide zakladateľa, skupina nesie jeho identitu) a hypotéza z neho nevznikne (_reason_from_detail aj
_ambiguity_reason dajú None). Výnimky sú hranami vždy: gender_ambiguous (hypotéza), kotvy, override a
všetky LIVE páry (konflikt skóre robí hypotézu aj z veta). Komponent súvislosti tohto grafu sa spáruje
sám presne tak ako v celku: kandidáti mimo neho sú vetovaní a poradie vo vnútri je zachované.

Graf je trvalý: pri zmene identity zápasu sa prepočítajú len jeho hrany (vetá sú čisté funkcie identity,
bez registra aliasov), komponenty sa preskladajú len tam, kde sa zmenili. Komponent s rovnakými členmi,
poradím a zdrojmi sa nepáruje znova: skupiny sa postavia z AKTUÁLNYCH zápasov rovnakými krokmi
(_copy + _promote zakladateľa, _join členov v poradí orient), neisté páry (dôkaz, ida, idb, dôvod)
prejdú spoločným výberom (_hyp_select: poradie, strop, provizórne skupiny z aktuálnych kurzov). Skupiny
sa zoradia podľa pozície zakladateľa – tak, ako vznikajú v merge_sources. Zmenené komponenty sa spárujú
naraz jedným plným behom nad ich zápasmi.

Plné párovanie ostáva pri MATCH_STORE (register mení aliasy aj cache), MATCH_TIER3, MATCH_TIER3_SHADOW
a duplicitných id. `check_every` > 0 porovná s plným resolve; rozdiel = chyba v logu, pamäť sa vyprázdni
a platí plný výsledok.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from . import matcher
from .models import Event, Resolution

log = logging.getLogger(__name__)

_SOFT = (None, "gender_ambiguous")      # výsledok _hard_veto, z ktorého môže vzniknúť spojenie či hypotéza


def _val(v):
    t = type(v)
    if t is dict:
        return tuple(v.items())
    if t is list:
        return tuple(v)
    if t is datetime:
        # rovnosť datetime v tej istej zóne ignoruje fold (o 3600 s iný okamih pri zmene času) a medzi
        # zónami porovnáva okamih; matcher číta timestamp aj rozdiely -> kľúčom je aj fold, zóna a posun
        return v, v.fold, v.tzinfo, v.utcoffset()
    return v


def _ident(ev: Event) -> tuple:
    """Všetky polia zápasu okrem kurzov (nadmnožina toho, čo párovanie číta)."""
    return tuple(_val(v) for k, v in vars(ev).items() if k != "markets")


def _keys(ev: Event, v2: bool, size: int) -> tuple[list, list]:
    """(vlastné kľúče, susedné kľúče) – nadmnožina kandidátskych indexov merge_sources a _hyp_scored."""
    pre = matcher._prefixes(ev.home, ev.away, v2)
    s = ev.sport
    if ev.live:
        b = matcher._bucket(ev, 900)
        own = [("L", s, b)]
        if not ev.start_real:
            own += [("Lp", s, p) for p in pre]
        near = [("L", s, b - 1), ("L", s, b + 1)]
    else:
        b = matcher._bucket(ev, size)
        own = [("P", s, b, p) for p in pre]
        nh, na = matcher._normalize(ev.home, v2), matcher._normalize(ev.away, v2)
        own.append(("N", s, nh, na) if nh <= na else ("N", s, na, nh))
        wide = matcher.V2_WIDE_SCAN if v2 else matcher.WIDE_SCAN
        k = int(matcher.LOOSE_TIME[s].total_seconds() // size) + 1 if s in wide else 1
        near = [("P", s, b + d, p) for d in range(-k, k + 1) if d for p in pre]
    for ns, ref in (ev.refs or {}).items():
        if ref is not None and str(ref) != "":
            own.append(("R", ns, str(ref)))
    return own, near


def _replay(founder: Event, joins: tuple, by_id: dict[str, Event]) -> Event:
    """Skupina rovnakými krokmi ako v merge_sources (_prom + _join), z aktuálnych zápasov."""
    g = matcher._copy(founder)
    matcher._promote(g, 0)
    for mid, rel in joins:
        matcher._join(g, by_id[mid], rel)
    return g


def _event_view(ev: Event) -> tuple:
    return _ident(ev), tuple((m, tuple((o, tuple(map(id, qs))) for o, qs in outs.items()))
                             for m, outs in ev.markets.items())


def resolution_view(res: Resolution) -> tuple:
    """Celý výsledok párovania na presné porovnanie (kurzy podľa identity objektu)."""
    return ([_event_view(g) for g in res.confirmed],
            [(_event_view(p.event), repr({k: v for k, v in vars(p).items() if k != "event"}))
             for p in res.provisional],
            res.decisions)


class MatchMemo:
    """Trvalý graf kandidátov + pamäť párovania po komponentoch; `resolve` má rovnaké rozhranie aj
    výsledok ako matcher.resolve."""

    def __init__(self, check_every: int = 0, max_edges: int = 250_000):
        self.check_every = check_every
        self.max_edges = max_edges
        self.evictions = 0
        self.calls = self.checks = 0
        self.key = None
        self.components = self.hits = self.misses = self.rematched = self.fallbacks = self.mismatches = 0
        self.pairs = 0                       # vyhodnotené kandidátske páry (vetá) – miera práce na grafe
        self._verified = {}
        self._verified_touched = set()
        self._sig_ids: dict = {}
        self._ev_rev = None
        self._ev_sigs: dict = {}
        self.clear_verified_plan()
        self._reset()

    def clear_verified_plan(self) -> None:
        """Uvoľni aj dôkazy starého plánu pred prípadným neúspešným prepočtom."""
        self._vp_opts = None
        self._vp_sigs: list = []
        self._vp_duplicates: set[str] = set()
        self._vp_plan: list = []
        self._vp_proposals: list = []
        self._vp_decisions: list = []
        self._vp_stats: tuple[int, int] = (0, 0)

    def _reset(self) -> None:
        self.nodes: dict[str, tuple] = {}            # id -> (identita, vlastné kľúče)
        self.index: dict[tuple, set[str]] = {}       # kľúč -> id zápasov
        self.adj: dict[str, set[str]] = {}           # hrany grafu
        self.comp_of: dict[str, int] = {}            # id -> číslo komponentu
        self.comps: dict[int, tuple] = {}            # číslo -> (členovia, poradie, zdroje, výsledok)
        self.next_comp = 0
        self.edges = 0

    def _sig_token(self, sig) -> int:
        tok = self._sig_ids.get(sig)
        if tok is None:
            tok = len(self._sig_ids) + 1
            self._sig_ids[sig] = tok
        return tok

    def verified_contexts(self, instance, items, evaluate) -> tuple:
        """Okrem FixtureEvidence číta _identity_claims_compatible aj skóre, ligu a titul hry."""
        sig_tok = self._sig_token
        key = tuple((ev.id, sig_tok(sig), ev.score, ev.league, ev.esport_game) for ev, sig in items)
        old = self._verified.get(instance)
        self._verified_touched.add(instance)
        if old is not None and old[0] == key:
            self.hits += 1
            return old[1]
        self.misses += 1
        self.rematched += len(items)
        contexts = evaluate(items)
        self._verified[instance] = key, contexts
        return contexts

    def sweep_verified(self, instances) -> None:
        self.calls += 1
        self.components += len(instances)
        for key in self._verified.keys() - self._verified_touched:
            del self._verified[key]
        self._verified_touched.clear()


    def resolve(self, sources: list[list[Event]], threshold: float = 0.8,
                time_tol: timedelta = timedelta(minutes=15), v2: bool | None = None,
                overrides: dict | None = None, store=None) -> Resolution:
        from . import config
        if store is not None or matcher._tier3_on() or getattr(config, "MATCH_TIER3_SHADOW", False):
            self._reset()
            self.fallbacks += 1
            return matcher.resolve(sources, threshold, time_tol, v2, overrides, store)
        self.calls += 1
        try:
            res = self._resolve(sources, threshold, time_tol, matcher._v2(v2), overrides)
        except _Fallback:                    # duplicitné ID, komponent mimo grafu alebo strop hrán
            self._reset()
            self.fallbacks += 1
            return matcher.resolve(sources, threshold, time_tol, v2, overrides, store)
        except Exception:                    # noqa: BLE001 – chyba pamäte nesmie zastaviť sken; platí plný resolve
            log.exception("Inkrementálne párovanie zlyhalo – pamäť vyprázdnená, platí plný resolve")
            self._reset()
            self.fallbacks += 1
            return matcher.resolve(sources, threshold, time_tol, v2, overrides, store)
        if self.check_every and self.calls % self.check_every == 0:
            self.checks += 1
            ref = matcher.resolve(sources, threshold, time_tol, v2, overrides, store)
            if resolution_view(ref) != resolution_view(res):
                self.mismatches += 1
                self._reset()
                log.error("Inkrementálne párovanie sa líši od plného resolve – pamäť vyprázdnená, platí plný výsledok")
                return ref
        return res

    # --- graf -------------------------------------------------------------------------------------

    def _drop(self, x: str, dirty: set, affected: set) -> None:
        _, own = self.nodes.pop(x)
        for key in own:
            ids = self.index[key]
            ids.discard(x)
            if not ids:
                del self.index[key]
        neighbors = self.adj.pop(x)
        self.edges -= len(neighbors)
        for n in neighbors:
            self.adj[n].discard(x)
            dirty.add(n)
        affected.add(self.comp_of.pop(x))

    def _check_edges(self, n: int) -> None:
        if self.edges + n > self.max_edges:
            self.evictions += 1
            log.warning("Inkrementálne párovanie: strop %d hrán – platí plný resolve", self.max_edges)
            raise _Fallback

    def _add(self, ev: Event, ident: tuple, by_id: dict, ov: dict, ctx: tuple, dirty: set) -> None:
        v2, size, time_tol = ctx
        x = ev.id
        own, near = _keys(ev, v2, size)
        index, adj = self.index, self.adj
        mine = adj[x] = set()
        cands: set[str] = set()
        for key in own:
            ids = index.get(key)
            if ids:
                if key[0] == "R":            # kotva: spoločné (priestor, ID) – hrana vždy
                    self._check_edges(len(ids))
                    mine.update(ids)
                    self._check_edges(len(mine))
                else:
                    cands.update(ids)
        for key in near:
            ids = index.get(key)
            if ids:
                cands.update(ids)
        cands -= mine
        hv = matcher._hard_veto
        for y in cands:
            b = by_id[y]
            self.pairs += 1
            if (ev.live or b.live or (ov and matcher._ov_pair(ov, x, y) is not None)
                    or hv(ev, b, time_tol) in _SOFT or hv(b, ev, time_tol) in _SOFT):
                mine.add(y)
                self._check_edges(len(mine))
        self.edges += len(mine)
        for y in mine:
            adj[y].add(x)
            dirty.add(y)
        for key in own:
            index.setdefault(key, set()).add(x)
        self.nodes[x] = (ident, own)

    # --- párovanie --------------------------------------------------------------------------------

    def _resolve(self, sources, threshold, time_tol, v2, overrides) -> Resolution:
        matcher._STORE = None                 # ako resolve(store=None): bez registra aliasov
        ov = matcher._norm_overrides(overrides)
        size = max(60, int(time_tol.total_seconds()))
        key = (threshold, time_tol, v2, tuple(sorted(ov.items())), matcher.MAX_HYPOTHESES, matcher.ORIENT_MARGIN,
               tuple(sorted(matcher.LOOSE_TIME.items())), matcher.FAR_TIME, frozenset(matcher.WIDE_SCAN),
               frozenset(matcher.V2_WIDE_SCAN))
        if key != self.key:
            self._reset()
            self.key = key
        flat: list[Event] = []
        src_of: list[int] = []
        for si, events in enumerate(sources):
            flat += events
            src_of += [si] * len(events)
        by_id = {ev.id: ev for ev in flat}
        if len(by_id) != len(flat):
            raise _Fallback
        pos = {ev.id: i for i, ev in enumerate(flat)}

        # 1) graf: zmiznuté a zmenené zápasy von, zmenené a nové dnu (hrany len pre ne)
        nodes = self.nodes
        dirty: set[str] = set()
        affected: set[int] = set()
        fresh: list[tuple[Event, tuple]] = []
        for ev in flat:
            ident = _ident(ev)
            old = nodes.get(ev.id)
            if old is None or old[0] != ident:
                fresh.append((ev, ident))
        gone = [x for x in nodes if x not in by_id]
        for x in gone:
            self._drop(x, dirty, affected)
        for ev, _ in fresh:
            if ev.id in nodes:
                self._drop(ev.id, dirty, affected)
        ctx = (v2, size, time_tol)
        for ev, ident in fresh:
            self._add(ev, ident, by_id, ov, ctx, dirty)

        # 2) komponenty: preskladať len dotknuté (BFS po hranách nevyjde mimo nich)
        comp_of, comps = self.comp_of, self.comps
        for x in dirty:
            c = comp_of.get(x)
            if c is not None:
                affected.add(c)
        pool: set[str] = {ev.id for ev, _ in fresh}
        for c in affected:
            members = comps.pop(c, None)
            if members is not None:
                pool.update(m for m in members[0] if m in by_id)
        adj = self.adj
        rebuilt: list[int] = []
        for start in list(pool):
            if start in comp_of and comp_of[start] in comps:
                continue
            c = self.next_comp
            self.next_comp += 1
            members, stack = {start}, [start]
            while stack:
                for n in adj[stack.pop()]:
                    if n not in members:
                        if n not in pool:
                            raise _Fallback      # hrana do nedotknutého komponentu – graf nie je konzistentný
                        members.add(n)
                        stack.append(n)
            for m in members:
                comp_of[m] = c
            comps[c] = (members, None, None, None)
            rebuilt.append(c)

        # 3) výsledok: nezmenený komponent z pamäte, ostatné jedným plným behom
        groups: list[tuple[int, Event]] = []
        scored: list[tuple] = []
        missed: list[int] = []
        for c, (members, order, srcs, result) in comps.items():
            now_order = tuple(sorted(members, key=pos.__getitem__))
            now_srcs = tuple(src_of[pos[m]] for m in now_order)
            if result is None or now_order != order or now_srcs != srcs:
                comps[c] = (members, now_order, now_srcs, None)
                missed.append(c)
                continue
            for founder, joins in result[0]:
                groups.append((pos[founder], _replay(by_id[founder], joins, by_id)))
            scored += [(e, a, b, by_id[a], by_id[b], why) for e, a, b, why in result[1]]
        self.components += len(comps)
        self.hits += len(comps) - len(missed)
        self.misses += len(missed)
        if missed:
            sub: list[list[Event]] = [[] for _ in sources]
            todo = sorted(pos[m] for c in missed for m in comps[c][0])
            self.rematched += len(todo)
            for i in todo:
                sub[src_of[i]].append(flat[i])
            trace: dict[tuple, tuple] = {}
            anchors = matcher._anchor_decisions(sub)
            merged = matcher.merge_sources(sub, threshold, time_tol, v2, trace, ov, anchors, {})
            hyp = matcher._hyp_scored(sub, threshold, time_tol, v2, trace, merged, ov)
            out: dict[int, tuple] = {c: ([], []) for c in missed}
            for g in merged:
                founder = next(iter(g.orient))
                c = comp_of[founder]
                if any(comp_of[m] != c for m in g.members):
                    raise _Fallback            # skupina cez dva komponenty – graf nepokryl kandidáta
                out[c][0].append((founder, tuple(g.orient.items())[1:]))
                groups.append((pos[founder], g))
            for t in hyp:
                c = comp_of[t[1]]
                if comp_of[t[2]] != c:
                    raise _Fallback
                out[c][1].append((t[0], t[1], t[2], t[5]))
            scored += hyp
            for c in missed:
                members, order, srcs, _ = comps[c]
                comps[c] = (members, order, srcs, out[c])
        groups.sort(key=lambda t: t[0])
        provisional, decisions = matcher._hyp_select(scored, {})
        return Resolution(confirmed=[g for _, g in groups], provisional=provisional, decisions=decisions)


class _Fallback(Exception):
    """Vstup, ktorý komponentové párovanie nepokrýva – platí plný resolve."""
