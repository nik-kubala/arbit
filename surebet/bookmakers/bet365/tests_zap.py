"""Deterministické regresie ZAP; malé syntetické stromy, nie dôkaz protokolu webu."""
from __future__ import annotations

import gzip
import json
from contextlib import contextmanager
from pathlib import Path

from .zap import ZapStream, parse_records

FIX = Path(__file__).parent / "fixtures"


def load(name):
    with gzip.open(FIX / (name + ".json.gz"), "rt", encoding="utf-8") as handle:
        return json.load(handle)


@contextmanager
def raises_value_error():
    try:
        yield
    except ValueError:
        return
    raise AssertionError("ValueError sa nečakal")


FULL = "\x14detail\x01F|EV;IT=root;FI=11;|MG;IT=group;ID=40;SU=0;|MA;IT=column;ID=;|PA;IT=pick;ID=21;OD=1/1;SU=0;|"


def test_patch_preserves_omitted_fields_and_confirmation():
    stream = ZapStream()
    stream.receive(FULL, 100.0)
    stream.receive("\x15pick\x01U|OD=6/4;|", 101.0)
    snap = stream.snapshots["detail"]
    pick = next(d for k, d in snap.records if d.get("IT") == "pick")
    assert snap.usable and pick == {"IT": "pick", "ID": "21", "OD": "6/4", "SU": "0"}
    assert snap.record_times["pick"] == 101.0
    stream.receive("\x15__time\x01U|IN;TI=20261117150000000;UF=55;|", 120.0)
    assert snap.record_times["pick"] == 101.0


def test_insert_and_recursive_delete():
    stream = ZapStream()
    stream.receive(FULL, 100.0)
    stream.receive("\x15column/second\x01I|PA;IT=second;ID=22;OD=2/1;SU=0;|", 101.0)
    assert [d["IT"] for _, d in stream.snapshots["detail"].records][-2:] == ["pick", "second"]
    stream.receive("\x15root/group\x01D|", 102.0)
    assert stream.snapshots["detail"].records == [("EV", {"IT": "root", "FI": "11"})]


def test_gap_requires_new_snapshot_of_each_scope():
    stream = ZapStream()
    stream.receive(FULL + "\x08\x14other\x01F|PA;IT=other-pick;ID=23;OD=3/1;SU=0;|", 100.0)
    stream.invalidate("capture gap")
    stream.receive("\x15pick\x01U|OD=8/1;|", 101.0)
    assert not any(s.usable for s in stream.snapshots.values())
    stream.receive("\x14other\x01F|PA;IT=other-pick;ID=23;OD=4/1;SU=0;|", 102.0)
    assert stream.snapshots["other"].usable and not stream.snapshots["detail"].usable


def test_unknown_patch_and_time_reversal_fail_closed():
    stream = ZapStream()
    stream.receive(FULL, 100.0)
    stream.receive("\x15missing\x01U|OD=50/1;|", 101.0)
    assert not stream.snapshots["detail"].usable
    stream.receive(FULL, 102.0)
    stream.receive("\x15pick\x01U|OD=9/1;|", 99.0)
    assert not stream.snapshots["detail"].usable


def test_parse_records_joins_roots_and_drops_inner_frame():
    body = ("\x14one\x01F|EV;IT=root;FI=11;|PA;IT=pick;ID=21;OD=1/1;|"
            "\x08\x14two\x01F|CL;IT=menu;ID=;|EV;IT=event;ID=7;|")
    rows = parse_records(body)
    assert [kind for kind, _ in rows] == ["EV", "PA", "CL", "EV"]
    assert [fields["IT"] for _, fields in rows] == ["root", "pick", "menu", "event"]
    assert rows[2][1]["ID"] == ""      # ID= si drží prázdnu hodnotu
    assert rows[0][1] == {"IT": "root", "FI": "11"}      # prvý '=' rozdeľuje, nič viac


def test_parse_records_skips_interior_snapshot_root():
    rows = parse_records("\x14one\x01F|PA;IT=a;ID=1;|F|EV;IT=b;OD=2/1;|")
    assert rows == [("PA", {"IT": "a", "ID": "1"}), ("EV", {"IT": "b", "OD": "2/1"})]


def test_parse_records_rejects_token_without_value():
    for body in ("\x14one\x01F|PA;IT=a;BROKEN|", "\x14one\x01F|PA;IT=a;=x;|"):
        with raises_value_error():
            parse_records(body)


def test_receive_reports_only_structural_changes():
    stream = ZapStream()
    assert stream.receive(FULL, 100.0) == {"detail"}
    assert stream.receive("\x15pick\x01U|OD=6/4;|", 101.0) == {"detail"}
    assert stream.receive("\x15__time\x01U|IN;TI=20261117150000000;|", 120.0) == set()
    assert stream.receive("\x15root/missing\x01D|", 121.0) == set()      # už odstránené
    assert stream.receive("\x15column/second\x01I|PA;IT=second;ID=22;|", 122.0) == {"detail"}
    assert stream.receive("\x15missing\x01U|OD=50/1;|", 123.0) == set()  # zneplatnenie sa nehlási
    assert not stream.snapshots["detail"].usable


def test_control_frame_does_not_touch_rows():
    stream = ZapStream()
    stream.receive(FULL, 100.0)
    keep = list(stream.snapshots["detail"].records)
    stream.receive("\x15__time\x01U|IN;TI=20261117150000000;UF=55;|", 120.0)
    snap = stream.snapshots["detail"]
    assert snap.records == keep and snap.confirmed_at == 100.0 and snap.usable


def test_insert_with_single_segment_header_uses_owner_topic():
    stream = ZapStream()
    stream.receive(FULL, 100.0)
    stream.receive("\x15column\x01I|PA;IT=third;ID=23;|", 101.0)
    assert [d["IT"] for _, d in stream.snapshots["detail"].records][-1] == "third"


def test_insert_relative_header_across_topics():
    stream = ZapStream()
    stream.receive(FULL + "\x08\x14other\x01F|EV;IT=other-root;FI=12;|MA;IT=other-column;|", 100.0)
    stream.receive("\x15other-column/other-pick\x01I|PA;IT=other-pick;ID=24;|", 101.0)
    assert [d["IT"] for _, d in stream.snapshots["other"].records] == ["other-root", "other-column", "other-pick"]
    assert [d["IT"] for _, d in stream.snapshots["detail"].records] == ["root", "group", "column", "pick"]


def test_insert_unknown_parent_fails_closed():
    stream = ZapStream()
    stream.receive(FULL, 100.0)
    with raises_value_error():
        stream.receive("\x15detail/ghost/x\x01I|PA;IT=x;ID=1;|", 101.0)
    assert stream.snapshots["detail"].usable


def test_delete_of_absent_subtree_keeps_rows_and_time():
    stream = ZapStream()
    stream.receive(FULL, 100.0)
    keep = list(stream.snapshots["detail"].records)
    assert stream.receive("\x15group/ghost\x01D|", 101.0) == set()
    snap = stream.snapshots["detail"]
    assert snap.records == keep and snap.record_times["pick"] == 100.0 and snap.usable


def test_snapshot_of_one_topic_leaves_other_unusable():
    stream = ZapStream()
    stream.receive(FULL + "\x08\x14other\x01F|PA;IT=other-pick;ID=23;|", 100.0)
    stream.invalidate("capture gap")
    stream.receive(FULL + "\x08\x14other\x01F|PA;IT=other-pick;ID=23;|", 99.0)   # čas vzad
    assert [s.usable for s in stream.snapshots.values()] == [False, False]
    stream.receive(FULL, 101.0)
    assert stream.snapshots["detail"].usable and not stream.snapshots["other"].usable


def test_reinsert_moves_existing_row_under_new_parent():
    stream = ZapStream()
    stream.receive(FULL, 100.0)
    stream.receive("\x15root/pick\x01I|PA;IT=pick;ID=21;OD=5/2;|", 101.0)
    snap = stream.snapshots["detail"]
    assert [d["IT"] for _, d in snap.records] == ["root", "group", "column", "pick"]
    pick = next(d for _, d in snap.records if d.get("IT") == "pick")
    assert pick == {"IT": "pick", "ID": "21", "OD": "5/2"}      # telo vloženia nahrádza riadok
    assert snap.record_times["pick"] == 101.0
    stream.receive("\x15column\x01D|", 102.0)
    assert [d["IT"] for _, d in snap.records] == ["root", "group", "pick"]   # pick už pod column nevisí
    assert "pick" in snap.record_times and "column" not in snap.record_times


def test_patch_of_name_shared_by_topic_and_row_targets_the_topic():
    stream = ZapStream()
    stream.receive("\x14detail\x01F|EV;IT=detail;FI=11;|MA;IT=column;|", 100.0)
    assert stream.receive("\x15detail\x01U|OD=4/1;|", 101.0) == {"detail"}
    snap = stream.snapshots["detail"]
    assert next(d for _, d in snap.records if d.get("IT") == "detail") == {"IT": "detail", "FI": "11", "OD": "4/1"}


def test_prematch_socket_replay_keeps_last_native_price():
    stream, want = ZapStream(), {}
    for record in load("prematch"):
        if record["type"] != "ws" or record["socket"] != "socket-7":
            continue
        stream.receive(record["data"], record["at"])
        for root in record["data"].split("\x08"):
            if not root.startswith("\x14"):
                continue
            topic = root[1:].split("\x01")[0]
            for chunk in root.split("\x01", 1)[1][2:].split("|"):
                if chunk.startswith("PA;"):
                    fields = dict(token.partition("=")[::2] for token in chunk.split(";")[1:] if "=" in token)
                    want[topic] = (fields.get("ID"), fields.get("OD"), fields.get("SU"))
    assert all(snapshot.usable for snapshot in stream.snapshots.values())
    assert {topic: (rows[0][1].get("ID"), rows[0][1].get("OD"), rows[0][1].get("SU"))
            for topic, rows in ((t, s.records) for t, s in stream.snapshots.items())} == want


def test_price_update_then_older_update_or_snapshot_fails_closed():
    for late in ("\x15pick\x01U|OD=9/1;|", FULL):
        stream = ZapStream()
        stream.receive(FULL, 100.0)
        stream.receive("\x15pick\x01U|OD=6/4;|", 105.0)
        stream.receive(late, 104.0)
        assert not stream.snapshots["detail"].usable

def test_ambiguous_addresses_never_choose_an_occurrence():
    for full in (
        "\x14one\x01F|EV;IT=e;FI=11;|MA;IT=m;|PA;IT=p;ID=1;OD=1/1;|PA;IT=p;ID=2;OD=2/1;|",
        "\x14one\x01F|PA;IT=p;ID=1;OD=1/1;|\x08\x14two\x01F|PA;IT=p;ID=2;OD=2/1;|",
    ):
        stream = ZapStream()
        stream.receive(full, 100)
        stream.receive("\x15p\x01U|OD=9/1;|", 101)
        assert not any(s.usable for s in stream.snapshots.values())
        assert [d["OD"] for s in stream.snapshots.values() for k, d in s.records if k == "PA"] == ["1/1", "2/1"]


def test_insertion_and_move_preserve_the_consumers_market_parent():
    from .mapping import map_snapshot

    for move in (False, True):
        stream = ZapStream()
        full = ("\x14detail\x01F|EV;IT=e;FI=11;C1=1;CC=UEFA-NAT-LGE-A;N2=A;N3=B;BC=20300101000000;|"
                "MG;IT=g;ID=40;|MA;IT=alt;MA=4001;|MA;IT=regular;MA=40;|"
                "PA;IT=draw;FI=11;ID=2;N2=X;OD=1/1;SU=0;|"
                "PA;IT=away;FI=11;ID=3;N2=2;OD=1/1;SU=0;|")
        if move:
            full += "PA;IT=home;FI=11;ID=1;N2=1;OD=1/1;SU=0;|"
        stream.receive(full, 100)
        stream.receive("\x15alt/home\x01I|PA;IT=home;FI=11;ID=1;N2=1;OD=9/1;SU=0;|", 101)
        body = "F|" + "".join(kind + ";" + "".join(f"{k}={v};" for k, v in d.items()) + "|"
                              for kind, d in stream.snapshots["detail"].records)
        fixtures = map_snapshot(body, 101, transport="ws")
        assert [(m.type_id, s.price) for f in fixtures for m in f.markets for s in m.selections if s.id == "1"] == [("4001", 10)]
        assert not any(m.semantics for f in fixtures for m in f.markets)


def test_deleting_column_group_removes_its_offers():
    stream = ZapStream()
    stream.receive("\x14detail\x01F|EV;IT=e;FI=11;|MA;IT=m;MA=40;|CO;IT=c;|PA;IT=p;ID=21;OD=1/1;|", 100)
    stream.receive("\x15m/c\x01D|", 101)
    assert [(k, d.get("IT")) for k, d in stream.snapshots["detail"].records] == [("EV", "e"), ("MA", "m")]


def test_inserted_subtree_deletes_like_a_full_snapshot():
    stream = ZapStream()
    stream.receive("\x14detail\x01F|EV;IT=e;FI=11;|", 100)
    stream.receive("\x15e/g\x01I|MG;IT=g;ID=40;|MA;IT=m;MA=40;|PA;IT=p;ID=21;OD=1/1;|", 101)
    stream.receive("\x15e/g\x01D|", 102)
    assert stream.snapshots["detail"].records == [("EV", {"IT": "e", "FI": "11"})]


def test_recorded_catalogue_applies_typed_updates_and_fixture_insertions():
    initial = next(r for r in load("hockey-catalogue")
                   if r["type"] == "ws" and r["data"].startswith("\x14InPlay"))
    stream = ZapStream()
    topic, = stream.receive(initial["data"], initial["at"])
    for record in load("hockey-catalogue-deltas"):
        stream.receive(record["data"], record["at"])
        assert stream.snapshots[topic].usable
        if "FI;FI;IT=L-CF1-204747435C1_26_0;" in record["data"]:
            break
    rows = {d.get("IT"): (kind, d) for kind, d in stream.snapshots[topic].records}
    assert rows["L-CF1-204747435C1_26_0"][0] == "FI"
    assert rows["L204729095-475335633_26_0"][1]["OD"] == "2/5"


def test_unusable_overview_insertions_do_not_invalidate_independent_detail():
    stream = ZapStream()
    overview = ("\x14overview\x01F|CL;IT=overview-class;|PA;IT=ambiguous;ID=1;OD=1/1;|"
                "PA;IT=ambiguous;ID=2;OD=2/1;|")
    stream.receive(overview + "\x08" + FULL, 100)
    stream.receive("\x15overview-class/new-event\x01I|EV;IT=new-event;FI=12;|", 101)
    stream.receive("\x15new-event/new-market\x01I|MA;IT=new-market;ID=40;|", 102)
    stream.receive("\x15new-market\x01U|SU=1;|", 103)
    stream.receive("\x15pick\x01U|OD=3/1;|", 104)
    assert not stream.snapshots["overview"].usable
    assert stream.snapshots["detail"].usable
    assert [d["OD"] for k, d in stream.snapshots["detail"].records if k == "PA"] == ["3/1"]
    stream.receive("\x14overview\x01F|CL;IT=overview-class;|", 105)
    stream.receive("\x14other\x01F|PA;IT=new-market;ID=3;OD=4/1;|", 106)
    assert stream.snapshots["overview"].usable and stream.snapshots["other"].usable


def test_typed_patch_cannot_change_kind_or_address():
    for body in ("MA;OD=9/1;|", "PA;IT=another-pick;OD=9/1;|"):
        stream = ZapStream()
        stream.receive(FULL, 100)
        with raises_value_error():
            stream.receive("\x15pick\x01U|" + body, 101)
        assert [d["OD"] for kind, d in stream.snapshots["detail"].records if kind == "PA"] == ["1/1"]


def run():
    for name, fn in sorted(globals().copy().items()):
        if name.startswith("test_"):
            fn()


if __name__ == "__main__":
    run()
