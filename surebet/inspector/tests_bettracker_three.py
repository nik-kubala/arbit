"""Tri nezávislé prijatia a nová kontrola po každom doklade."""
import tempfile

from types import SimpleNamespace

from . import tests_betproof as feed
from .redesign.bettracker_schema import migrate
from .redesign.bettracker_store import BetError
from .tests_bettracker_flow import Flow
from .tests_bettracker_v2 import configure


class Three(Flow):

    def __init__(self, path):
        from pathlib import Path
        self.clock = feed.MutableClock()
        self.base = Path(path)
        self.db = self.base / "v2.db"
        self.path = self.base / "scanner.json"
        self.backups = self.base / "copies"
        self.backups.mkdir(mode=0o700)
        migrate(None, self.db, now=self.clock.us())
        self.selection = feed.make_selection3(self.clock)
        self.first = self.clock.t - 50
        srow, arb = feed.make_rows3(self.clock, self.selection)
        self.arb = arb
        self.arb.revalidator = SimpleNamespace(min_profit_pct=1.)
        self.open()
        self.accounts = [configure(self.co.store, b.lower().replace("sk", ""), self.clock.us())
                         for b, *_ in feed.BOOKS3]
        self.op = None
        self.refresh()

    def refresh(self, seconds=0, **kw):
        self.clock.advance(seconds)
        feed.refresh3(self.arb, self.path, self.clock, self.selection, self.first, **kw)

    def reserve(self):
        sel = {k: self.selection[k] for k in ("key", "inspector_since", "legs")}
        self.op = self.act("select", **sel)["op"]
        self.act("quote", accounts=self.accounts, budget_minor=10000, order=[0, 1, 2])
        plan = self.detail()["plans"][0]
        self.stakes = plan["allocation"]["stakes_minor"]
        self.consent = plan["consent_hash"]
        self.act("reserve", rev=plan["rev"], consent_hash=self.consent)
        assert self.detail()["state"] == "reserved", self.detail()

    def ready(self):
        self.reserve()
        checks = []
        for i, t in enumerate(self.detail()["tickets"]):
            self.refresh(18)
            cmd = self.cmd("prepare", i, method="guest")
            result = self.co.command(cmd)["detail"]
            assert result["prefill"]["index"] == i
            self.act("prepared", i, prepare_id=result["prepare_id"],
                     observed_odds=t["planned_odds"], selection_checked=True)
            checks.append(dict(ticket=t["id"], account=t["account"],
                               stake_minor=t["planned_minor"],
                               odds=t["planned_odds"], identity_checked=True))
        self.refresh(18)
        self.act("ready", checks=checks, consent_hash=self.consent)
        self.refresh(18)
        t0 = self.detail()["tickets"][0]
        self.act("intent", 0, declared_minor=t0["planned_minor"],
                 declared_odds=t0["planned_odds"], consent_hash=self.consent)

    def accept(self, i, **kw):
        t = self.detail()["tickets"][i]
        data = dict(accepted_minor=t["planned_minor"], accepted_odds=t["planned_odds"],
                    accepted_us=self.clock.us(), submitted_us=self.clock.us(),
                    external_id="EXT" + str(i), evidence=self.evidence("R" + str(i)))
        data.update(kw)
        return self.act("accept", i, **data)

    def cont(self, accepted=(0,)):
        self.refresh(6, accepted=accepted)
        return self.act("continuation")

    def intent_next(self, i, continuation_hash):
        t = self.detail()["tickets"][i]
        return self.act("intent", i, consent_hash=self.consent,
                        continuation_hash=continuation_hash,
                        declared_minor=t["planned_minor"],
                        declared_odds=t["planned_odds"])



def _refused(fn):
    try:
        fn()
    except BetError as exc:
        assert exc.status in (409, 422), exc.code
        return
    raise AssertionError("expected refusal")

def three_base(f):
    """Reserve 3 legs; planned stakes match allocation."""
    f.ready()
    assert len(f.detail()["tickets"]) == 3
    assert f.detail()["tickets"][0]["submission"] == "intent_recorded"


def a_accept_b_rejected_no_c_intent(f):
    """§15.10: A accepted, B rejected → intent(C) refused."""
    f.ready()
    f.accept(0)
    assert f.detail()["state"] == "partially_submitted"
    cont = f.cont()
    f.intent_next(1, cont["continuation_hash"])
    f.act("reject", 1, reason="odmietnuté", effective_us=f.clock.us(),
          evidence=f.evidence("refB"))
    _refused(lambda: f.intent_next(2, cont["continuation_hash"]))
    _refused(lambda: f.act("continuation"))


def a_accept_b_unknown_no_c_intent(f):
    """§15.10: A accepted, B unknown → no C intent, B hold kept."""
    f.ready()
    f.accept(0)
    cont = f.cont()
    assert cont["continuation_hash"]
    f.intent_next(1, cont["continuation_hash"])
    f.act("unknown", 1, reason="stratená odpoveď", effective_us=f.clock.us(),
          evidence=f.evidence("unkB"))
    _refused(lambda: f.intent_next(2, cont["continuation_hash"]))
    assert f.detail()["tickets"][1]["hold_minor"] == f.stakes[1]


def a_accept_b_changed_price_no_c(f):
    """§15.10/12: B accepted odds differ from declared → terms_changed, no C."""
    f.ready()
    f.accept(0)
    cont = f.cont()
    f.intent_next(1, cont["continuation_hash"])
    t1 = f.detail()["tickets"][1]
    f.accept(1, accepted_odds="9.9" if t1["planned_odds"] != "9.9" else "8.8")
    st = f.detail()
    assert st["tickets"][2]["submission"] == "awaiting_manual", st
    _refused(lambda: f.intent_next(2, cont["continuation_hash"]))


def a_accept_b_higher_amount_no_c(f):
    """§15.10: B accepted for higher amount than planned → no C intent."""
    f.ready()
    f.accept(0)
    cont = f.cont()
    f.intent_next(1, cont["continuation_hash"])
    t1 = f.detail()["tickets"][1]
    f.accept(1, accepted_minor=t1["planned_minor"] + 500)
    _refused(lambda: f.intent_next(2, cont["continuation_hash"]))


def a_b_exact_then_continuation_c(f):
    """§15.12: A+B exact, fresh continuation → C intent allowed."""
    f.ready()
    f.accept(0)
    cont = f.cont()
    f.intent_next(1, cont["continuation_hash"])
    f.accept(1)
    cont2 = f.cont(accepted=(0, 1))
    assert cont2["continuation_hash"] and cont2["continuation_hash"] != cont["continuation_hash"]
    f.intent_next(2, cont2["continuation_hash"])
    assert f.detail()["tickets"][2]["submission"] == "intent_recorded"


def stale_version_refused(f):
    """§15.12: intent with continuation hash from before A's version bump refused."""
    f.ready()
    f.accept(0)
    cont = f.cont()
    old_hash = cont["continuation_hash"]
    f.intent_next(1, old_hash)
    f.accept(1)
    # old hash (for B) must not authorize C without new continuation
    _refused(lambda: f.intent_next(2, old_hash))
    # and a tampered hash refused
    _refused(lambda: f.intent_next(2, "0" * 64))


def corrected_a_after_proposal(f):
    f.ready()
    accepted = f.accept(0)
    t, b, _ = f.detail()['tickets']
    cont = f.cont()
    stale = f.cmd('intent', 1, consent_hash=f.consent, continuation_hash=cont['continuation_hash'],
                  declared_minor=b['planned_minor'], declared_odds=b['planned_odds'])
    f.act('correct', 0, target_seq=accepted['seq'], reason='oprava dokladu', evidence=f.evidence('R0-new'),
          replacement=dict(external_id='EXT0-new', accepted_minor=t['accepted_minor'],
                           accepted_odds=t['accepted_odds'], accepted_us=t['accepted_us']))
    try:
        f.co.command(stale)
    except BetError as exc:
        assert exc.status == 409 and exc.code == 'stale_version'
    else:
        raise AssertionError('Zmena prijatého dokladu nezneplatnila pôvodný súhlas.')
    _refused(lambda: f.intent_next(1, cont['continuation_hash']))
    op = f.detail()
    assert op['tickets'][0]['external_id'] == 'EXT0-new'
    assert all(t['submission'] == 'awaiting_manual' for t in op['tickets'][1:])


def run():
    for test in (three_base, a_accept_b_rejected_no_c_intent,
                 a_accept_b_unknown_no_c_intent, a_accept_b_changed_price_no_c,
                 a_accept_b_higher_amount_no_c, a_b_exact_then_continuation_c,
                 stale_version_refused, corrected_a_after_proposal):
        with tempfile.TemporaryDirectory() as tmp:
            f = Three(tmp)
            try:
                test(f)
                print("OK", test.__name__)
            finally:
                f.co.close()


if __name__ == "__main__":
    run()
