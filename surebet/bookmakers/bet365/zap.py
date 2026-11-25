"""Natívny ZAP rámec: telo snímky na riadky a delty na strom tém.

Bez siete a bez hodín – čas rámca dodáva volajúci. Neznámy tvar zlyhá `ValueError`, neznámy cieľ
delty zneplatní snímku (`usable=False`) a riadky nechá tak, ako boli; nič sa nedomýšľa.
"""
from __future__ import annotations

from dataclasses import dataclass

# Poradie druhov v tele snímky určuje rodiča; nižšie číslo = vyššie v strome.
_RANK = {"CL": 0, "CT": 1, "EV": 2, "MG": 3, "TG": 3, "ES": 3,
         "MA": 4, "TE": 4, "SC": 4, "CO": 5, "PA": 6, "SL": 6}
_CONTROL = "__"        # __time a spol. nesú čas rámca, nie kurz
_ADDRESS_LIMIT = 50_000


@dataclass
class Snapshot:
    topic: str
    records: list[tuple[str, dict[str, str]]]
    loaded_at: float
    confirmed_at: float
    record_times: dict[str, float]
    price_times: dict[str, float]
    usable: bool


def _frame(root: str) -> tuple[str, str, str]:
    """`\\x14topic\\x01F|…`, `\\x15cesta\\x01U|…`, alebo holé telo snímky bez hlavičky."""
    if root[:1] in ("\x14", "\x15"):
        header, _, rest = root[1:].partition("\x01")
        op, sep, body = rest.partition("|")
        if not sep:
            raise ValueError("neplatný ZAP rámec")
        if (root[0] == "\x14" and op != "F") or (root[0] == "\x15" and op not in ("U", "I", "D")):
            raise ValueError("neplatný ZAP rámec")
        return op, header, body
    return "F", "", root


def _fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for token in text.split(";"):
        if not token:
            continue
        key, sep, value = token.partition("=")     # prvý '=' delí, prázdna hodnota zostáva
        if not sep or not key:
            raise ValueError("neplatný ZAP segment")
        fields[key] = value
    return fields


def _rows(body: str) -> list[tuple[str, dict[str, str]]]:
    rows: list[tuple[str, dict[str, str]]] = []
    for chunk in body.split("|"):
        if not chunk:
            continue
        kind, _, rest = chunk.partition(";")
        if kind == "F":
            continue        # vnútorný koreň v jednom tele (dve snímky za sebou)
        rows.append((kind, _fields(rest)))
    return rows


def parse_records(data: str) -> list[tuple[str, dict[str, str]]]:
    """Všetky riadky všetkých koreňov tela v poradí; `F` koreň nie je riadok."""
    rows: list[tuple[str, dict[str, str]]] = []
    for root in data.split("\x08"):
        if not root:
            continue
        op, _header, body = _frame(root)
        if op != "F":
            raise ValueError("neplatný ZAP rámec")
        rows.extend(_rows(body))
    return rows


class ZapStream:
    """Jedna socketová snímka: témy, ich strom riadkov a časy potvrdenia."""

    def __init__(self) -> None:
        self.snapshots: dict[str, Snapshot] = {}
        self.reason: str | None = None
        self._index: dict[str, dict[str, int | None]] = {}
        self._parents: dict[str, dict[str, str | None]] = {}
        self._children: dict[str, dict[str, list[str]]] = {}
        self._owner: dict[str, set[str]] = {}

    def invalidate(self, reason: str) -> None:
        self.reason = reason
        for snapshot in self.snapshots.values():
            snapshot.usable = False

    def receive(self, data: str, at: float) -> set[str]:
        """-> témy, ktorých riadky sa zmenili; samotné zneplatnenie sa nehlási."""
        changed: set[str] = set()
        for root in data.split("\x08"):
            if not root:
                continue
            if root[:1] not in ("\x14", "\x15"):
                raise ValueError("neplatný ZAP rámec")
            op, header, body = _frame(root)
            if not header:
                raise ValueError("neplatný ZAP rámec")
            changed |= self._apply(op, header, body, at)
        return changed

    def _apply(self, op: str, header: str, body: str, at: float) -> set[str]:
        if op == "F":
            previous = self.snapshots.get(header)
            if previous is not None and at < previous.confirmed_at:
                previous.usable = False
                return set()
            self._load(header, _rows(body), at)
            return {header}
        if op == "U" and header.startswith(_CONTROL):
            return set()
        path = [part for part in header.split("/") if part]
        if not path:
            raise ValueError("neplatný ZAP rámec")
        topic = path[0] if len(path) > 1 else header
        if topic not in self.snapshots:
            owners = self._owner.get(topic, set())
            topic = next(iter(owners)) if len(owners) == 1 else None
        if topic is None:
            if op != "U":
                raise ValueError("neznáma ZAP snímka")
            for snapshot in self.snapshots.values():    # rozsah je neznámy, nie celý stream
                snapshot.usable = False
            return set()
        snapshot = self.snapshots[topic]
        if op == "I" and body.startswith("FI;FI;"):
            body = body[3:]     # zachytený vnorený marker v LIVE vložení FI
        if not snapshot.usable:
            index = self._index[topic]
            if (op == "I" and len(path) == 2 and header == "/".join(path) and at >= snapshot.confirmed_at
                    and (path[0] == topic or path[0] in index) and path[1] not in index):
                rows = _rows(body)
                if len(rows) == 1 and rows[0][1].get("IT") == path[1]:
                    if len(index) >= _ADDRESS_LIMIT:
                        raise ValueError("prekročený limit ZAP adries")
                    # Uchovaj iba smerovanie potomkov, nie stav ani potvrdenie neplatnej témy.
                    index[path[1]] = None
                    self._claim(topic, path[1])
            return set()
        if at < snapshot.confirmed_at:
            snapshot.usable = False
            return set()
        if op == "U":
            position = self._index[topic].get(header)
            if position is None:
                snapshot.usable = False      # U dokazuje riadok, ktorý nemáme; súrodenci zostávajú
                return set()
            kind, row = snapshot.records[position]
            fields = _fields(body.partition("|")[0].removeprefix(kind + ";"))
            if fields.get("IT", header) != header:
                raise ValueError("ZAP aktualizácia mení adresu")
            row.update(fields)
            snapshot.record_times[header] = at
            if "OD" in fields:
                snapshot.price_times[header] = at
            snapshot.confirmed_at = at
            return {topic}
        if op == "D":
            target = path[-1]
            if target not in self._index[topic]:
                return set()        # už odstránené; cena ani použiteľnosť sa nemení
            self._drop(topic, target)
            snapshot.confirmed_at = at
            return {topic}
        if op == "I":
            parent = path[-2] if len(path) > 1 else header
            if parent == topic:
                parent = None
            if parent is not None and parent not in self._index[topic]:
                raise ValueError("neznámy rodič ZAP vloženia")
            stack: list[tuple[int, str]] = []
            for kind, fields in _rows(body):
                rank = _RANK.get(kind, 9)
                while stack and stack[-1][0] >= rank:
                    stack.pop()
                self._insert(topic, kind, fields, stack[-1][1] if stack else parent, at)
                if "IT" in fields:
                    stack.append((rank, fields["IT"]))
            snapshot.confirmed_at = at
            return {topic}
        raise ValueError("neplatný ZAP rámec")

    def _load(self, topic: str, rows: list[tuple[str, dict[str, str]]], at: float) -> None:
        records: list[tuple[str, dict[str, str]]] = []
        index: dict[str, int | None] = {}
        parents: dict[str, str | None] = {}
        children: dict[str, list[str]] = {}
        stack: list[tuple[int, str]] = []
        ambiguous = False
        for kind, fields in rows:
            records.append((kind, fields))
            it = fields.get("IT")
            if it is None:
                continue
            rank = _RANK.get(kind, 9)
            while stack and stack[-1][0] >= rank:
                stack.pop()
            parent = stack[-1][1] if stack else None
            ambiguous |= it in index
            index[it] = len(records) - 1
            parents[it] = parent
            if parent is not None:
                children.setdefault(parent, []).append(it)
            stack.append((rank, it))
        for owner, kids in children.items():
            children[owner] = list(dict.fromkeys(kid for kid in kids if parents.get(kid) == owner))
        previous = self._index.get(topic, {})
        self.snapshots[topic] = Snapshot(topic, records, at, at, dict.fromkeys(index, at),
                                         {d["IT"]: at for _, d in records if "IT" in d and "OD" in d}, not ambiguous)
        self._index[topic] = index
        self._parents[topic] = parents
        self._children[topic] = children
        for it in previous:
            self._owner[it].discard(topic)
            if not self._owner[it]:
                del self._owner[it]
        for it in index:
            self._claim(topic, it)

    def _claim(self, topic: str, it: str) -> None:
        owners = self._owner.setdefault(it, set())
        owners.add(topic)
        if len(owners) > 1:
            for owner in owners:
                self.snapshots[owner].usable = False

    def _insert(self, topic: str, kind: str, fields: dict[str, str], parent: str | None, at: float) -> None:
        snapshot = self.snapshots[topic]
        index = self._index[topic]
        it = fields.get("IT")
        block = [(kind, fields)]
        if it in index:
            subtree = self._descendants(topic, it)
            if parent in subtree:
                snapshot.usable = False
                raise ValueError("cyklické ZAP vloženie")
            block += [(k, d) for k, d in snapshot.records if d.get("IT") in subtree and d.get("IT") != it]
            snapshot.records[:] = [(k, d) for k, d in snapshot.records if d.get("IT") not in subtree]
            self._relink(topic, it, parent)
        elif it is not None:
            self._parents[topic][it] = parent
            self._link(topic, it, parent)
        position = len(snapshot.records)
        if parent is not None:
            siblings = self._descendants(topic, parent)
            position = max(i for i, (_kind, row) in enumerate(snapshot.records) if row.get("IT") in siblings) + 1
        snapshot.records[position:position] = block
        index.clear()
        index.update((d["IT"], i) for i, (_k, d) in enumerate(snapshot.records) if "IT" in d)
        if it is not None:
            snapshot.record_times[it] = at
            if "OD" in fields:
                snapshot.price_times[it] = at
            else:
                snapshot.price_times.pop(it, None)
            self._claim(topic, it)

    def _relink(self, topic: str, it: str, parent: str | None) -> None:
        old = self._parents[topic].get(it)
        if old == parent:
            return
        if old is not None and it in self._children[topic].get(old, ()):
            self._children[topic][old].remove(it)
        self._parents[topic][it] = parent
        self._link(topic, it, parent)

    def _link(self, topic: str, it: str, parent: str | None) -> None:
        if parent is None or parent == it:
            return
        kids = self._children[topic].setdefault(parent, [])
        if it not in kids:
            kids.append(it)

    def _descendants(self, topic: str, it: str) -> set[str]:
        gone, stack = {it}, [it]
        while stack:
            for child in self._children[topic].get(stack.pop(), ()):
                if child not in gone:
                    gone.add(child)
                    stack.append(child)
        return gone

    def _drop(self, topic: str, it: str) -> None:
        snapshot = self.snapshots[topic]
        children = self._children[topic]
        parents = self._parents[topic]
        gone = self._descendants(topic, it)
        parent = parents.pop(it, None)
        if parent is not None and parent in children:
            children[parent] = [kid for kid in children[parent] if kid != it]
        for dead in gone:
            children.pop(dead, None)
            parents.pop(dead, None)
            snapshot.record_times.pop(dead, None)
            snapshot.price_times.pop(dead, None)
            self._owner[dead].discard(topic)
            if not self._owner[dead]:
                del self._owner[dead]
        snapshot.records[:] = [(kind, fields) for kind, fields in snapshot.records
                               if fields.get("IT") not in gone]
        self._index[topic] = {fields["IT"]: position
                              for position, (_kind, fields) in enumerate(snapshot.records) if "IT" in fields}
