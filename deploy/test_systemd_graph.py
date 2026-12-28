"""Statická kontrola jednotiek bez čítania hostiteľa alebo spúšťania služieb.

python3 deploy/test_systemd_graph.py -v
python3 deploy/test_systemd_graph.py --dump  # JSON, bez príkazov a hodnôt prostredia

Samostatné pohľady: šablóny a historická snímka; v oboch kontrolujeme aj
integračné väzby Phase B. Nie je to emulátor systemd ani dôkaz nasadenia.
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from collections import defaultdict
from graphlib import TopologicalSorter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILES = {"templates": ROOT / "systemd", "snapshot": ROOT / "production/systemd"}
SUFFIXES = {".service", ".socket", ".timer", ".target", ".slice"}
GUARD = "surebet-server-collection-guard.service"
LINKS = {"BindsTo", "Requires", "Wants", "Upholds", "PartOf", "After", "Before", "JoinsNamespaceOf",
         "Requisite", "StopPropagatedFrom"}
MEMORY = {"MemoryHigh", "MemoryMax", "MemorySwapMax", "CPUQuota", "CPUWeight", "TasksMax"}
FIELDS = {
    "Unit": LINKS | {"AssertPathExists", "AssertPathIsDirectory", "DefaultDependencies", "RefuseManualStart"},
    "Service": MEMORY | {"Type", "Slice", "KillMode", "KillSignal", "TimeoutStopSec", "Restart",
                         "ExecStart", "ExecStopPost", "WatchdogSec"},
    "Slice": MEMORY,
    "Socket": {"Accept", "Service", "RemoveOnStop", "FlushPending"},
    "Timer": {"Unit"},
}


def directives(path):
    """Iba sledované direktívy; zachovaj opakovania, pokračovania aj resety."""
    section = pending = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        line, pending = pending + line, ""
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key in FIELDS.get(section, ()):
            yield key, value.strip()
    if pending:
        raise ValueError(f"Nedokončený riadok v {path.name}")


def template(name):
    prefix, at, rest = name.partition("@")
    return prefix + "@." + rest.rsplit(".", 1)[-1] if at else name


def unit_files(folder):
    return [p for p in sorted(folder.rglob("*")) if p.is_file() and p.suffix in SUFFIXES]


def read_profile(folder):
    bases = {}
    for path in unit_files(folder) + unit_files(ROOT / "phase-b"):
        previous = bases.setdefault(path.name, path)
        # Oba balíky majú tú istú slice. Neprepíš prípadný konflikt potichu.
        if previous != path and list(directives(previous)) != list(directives(path)):
            raise ValueError(f"Rozdielne definície: {previous} / {path}")
    drops = defaultdict(list)
    for tree in (folder, ROOT / "phase-b"):
        for path in sorted(tree.rglob("*.d/*.conf")):
            drops[path.parent.name[:-2]].append(path)
    pending = set(bases) | set(drops)
    result = {}
    while pending:
        name = pending.pop()
        if name in result:
            continue
        base = bases.get(name) or bases.get(template(name))
        if base is None:
            raise ValueError(f"Chýbajúca lokálna jednotka: {name}")
        instance = name.partition("@")[2].rsplit(".", 1)[0] or "%i"
        # Špecifický drop-in s rovnakým menom nahradí šablónový.
        files = {f.name: f for f in drops[template(name)] + drops[name]}
        fields = {}
        for file in [base] + [files[key] for key in sorted(files)]:
            for key, raw in directives(file):
                value = raw.replace("%i", instance)
                if key in LINKS:
                    if value:
                        fields.setdefault(key, []).extend(value.split())
                    else:
                        fields[key] = []
                elif key in ("ExecStart", "ExecStopPost"):
                    if value:
                        fields.setdefault(key, []).append(value)
                    else:
                        fields[key] = []
                else:
                    fields[key] = value
        if name.endswith(".socket"):
            suffix = "@.service" if fields.get("Accept") in {"yes", "true", "1"} else ".service"
            fields["Activates"] = fields.get("Service") or name[:-7] + suffix
        if name.endswith(".timer"):
            fields["Activates"] = fields.get("Unit") or name[:-6] + ".service"
        if name == "surebet-server-inspector.service":
            # Len prítomnosť prepínačov v sledovanom ExecStart; neexportuj cesty.
            command = " ".join(fields.get("ExecStart", []))
            fields["BetTrackerFlags"] = sorted(set(re.findall(
                r"(?:^|\s)(--bettracker-(?:db|scanner-state|auth-file|backups))(?=\s|=|$)", command)))
        fields["DropIns"] = sorted(files)
        result[name] = fields
        refs = {ref for key in LINKS for ref in fields.get(key, [])}
        refs.update(fields.get(key, "") for key in ("Activates", "Slice"))
        for ref in refs:
            if ref.startswith("surebet-"):
                pending.add(ref.replace("@%i.", "@."))
    return dict(sorted(result.items()))


def ordered(units):
    """Over iba explicitné After/Before. Wants, Requires a PartOf nie sú poradie."""
    graph = TopologicalSorter()
    for name, fields in units.items():
        graph.add(name, *(s.replace("@%i.", "@.") for s in fields.get("After", [])))
        for target in fields.get("Before", []):
            graph.add(target.replace("@%i.", "@."), name)
    return tuple(graph.static_order())


class ServiceGraph(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = {key: read_profile(path) for key, path in PROFILES.items()}

    def test_inventory_and_order(self):
        found = set(unit_files(ROOT))
        self.assertEqual(found, set(unit_files(ROOT / "phase-b")).union(
            *(unit_files(folder) for folder in PROFILES.values())))
        for profile, units in self.profiles.items():
            with self.subTest(profile=profile):
                self.assertTrue(set(units).issubset(ordered(units)))
                for name, fields in units.items():
                    if name.endswith(".service"):
                        self.assertTrue(fields.get("ExecStart"), name)
                        if fields.get("Type") != "oneshot":
                            self.assertEqual(len(fields["ExecStart"]), 1, name)
                    if "Activates" in fields:
                        self.assertIn(fields["Activates"], units, name)
                    for key in ("BindsTo", "Requires"):
                        if GUARD in fields.get(key, []):
                            self.assertIn(GUARD, fields.get("After", []), name)

    def test_guard_does_not_take_ui_down(self):
        for profile, units in self.profiles.items():
            with self.subTest(profile=profile):
                guard = units[GUARD]
                self.assertEqual(guard["Restart"], "no")
                self.assertEqual(guard["MemorySwapMax"], "0")
                self.assertIn("/run/surebet-server/live-approved", " ".join(guard["ExecStopPost"]))
                # Pre zastavenie sleduj aj tranzitívne väzby, nie iba priame BindsTo.
                stopped = {GUARD}
                while True:
                    count = len(stopped)
                    stopped.update(name for name, row in units.items()
                                   if any(stopped.intersection(row.get(key, ()))
                                          for key in ("BindsTo", "Requires", "PartOf", "StopPropagatedFrom")))
                    if len(stopped) == count:
                        break
                for service in ("server-inspector", "server-monitor", "phase-b-session-broker",
                                "phase-b-audit-broker"):
                    name = f"surebet-{service}.service"
                    self.assertIn(name, units)
                    self.assertNotIn(name, stopped)
                for service in ("server-scanner", "server-gateway", "server-browser@"):
                    name = f"surebet-{service}.service"
                    self.assertIn(GUARD, units[name]["BindsTo"], name)
                    self.assertIn(name, stopped)
                for suffix in ("socket", "service"):
                    self.assertIn(f"surebet-phase-b-exec-broker.{suffix}", stopped)

    def test_exec_activation_never_starts_guard_and_stops_on_guard_exit(self):
        sock = "surebet-phase-b-exec-broker.socket"
        svc = "surebet-phase-b-exec-broker.service"
        for profile, units in self.profiles.items():
            with self.subTest(profile=profile):
                self.assertEqual(units[sock]["Activates"], svc)
                # Socket activation and direct start must both leave even a stale approval inert.
                pending = [sock, svc]
                seen = set()
                while pending:
                    name = pending.pop()
                    if name in seen:
                        continue
                    seen.add(name)
                    for key in ("BindsTo", "Requires", "Wants", "Upholds"):
                        pending.extend(units.get(name, {}).get(key, []))
                self.assertNotIn(GUARD, seen)
                for name in (sock, svc):
                    for key in ("Requisite", "After", "StopPropagatedFrom"):
                        self.assertIn(GUARD, units[name][key], name)
                    self.assertEqual(units[name]["AssertPathExists"], "/run/surebet-server/live-approved")
                    self.assertEqual(units[name]["AssertPathIsDirectory"], "/run/surebet-phase-b-exec-guard/active")
                self.assertIn(sock, units[svc]["BindsTo"])
                self.assertEqual(units[svc]["RefuseManualStart"], "yes")
                self.assertEqual(units[svc]["Restart"], "no")
                # A normal socket's Before=sockets.target would order it before the guard via basic.target.
                self.assertEqual(units[sock]["DefaultDependencies"], "no")
                self.assertIn("shutdown.target", units[sock]["Before"])
                self.assertEqual(units[sock]["FlushPending"], "yes")
                self.assertEqual(units[sock]["RemoveOnStop"], "yes")
                # Spontaneous exit (including a watchdog kill) need not have a stop job.
                self.assertIn(f"-/usr/bin/systemctl --no-block stop {sock} {svc}", units[GUARD]["ExecStopPost"])

    def test_resource_envelope(self):
        for profile, units in self.profiles.items():
            with self.subTest(profile=profile):
                phase = units["surebet-phase-b.slice"]
                self.assertEqual((phase["MemoryHigh"], phase["MemoryMax"], phase["MemorySwapMax"]),
                                 ("3584M", "4G", "0"))
                for name, fields in units.items():
                    if not name.startswith("surebet-ro-"):
                        self.assertFalse(fields.get("CPUQuota"), name)
                    if name.startswith("surebet-phase-b-") and name.endswith(".service"):
                        self.assertEqual(fields["Slice"], "surebet-phase-b.slice", name)
                        self.assertEqual(fields["MemorySwapMax"], "0", name)
                        self.assertTrue(fields["MemoryMax"], name)

    def test_chromium_template_and_snapshot_instances(self):
        browser = self.profiles["templates"]["surebet-server-browser@.service"]
        self.assertEqual(browser["KillSignal"], "SIGTERM")
        self.assertEqual(browser["TimeoutStopSec"], "30s")
        self.assertEqual(browser["Restart"], "always")
        for profile, units in self.profiles.items():
            with self.subTest(profile=profile):
                prematch = units["surebet-server-browser@prematch.service"]
                xvfb = "surebet-server-xvfb@prematch.service"
                self.assertIn(xvfb, prematch["After"])
                self.assertIn(xvfb, prematch["Upholds"])
                self.assertNotIn(xvfb, prematch.get("Requires", []))
                self.assertIn(GUARD, prematch["BindsTo"])

    def test_release_owned_dropins_have_a_rollback_safe_prefix(self):
        # surebet-release čistí iba svoj menný priestor. Historická snímka
        # a lokálne override.conf nie sú nové súbory vlastnené vydaním.
        release = (ROOT / "bin/surebet-release").read_text(encoding="utf-8")
        self.assertIn("surebet-server*.d/50-surebet-*.conf", release)
        name = re.compile(r"50-surebet-([0-9]{2})-[a-z0-9]+(?:-[a-z0-9]+)*\.conf")
        seen = set()
        for path in PROFILES["templates"].glob("surebet-server*.d/*.conf"):
            match = name.fullmatch(path.name)
            self.assertIsNotNone(match, path)
            order = (path.parent, match.group(1))
            self.assertNotIn(order, seen, path)
            seen.add(order)

    def test_backup_service_and_explicit_tracker_cli(self):
        timer = self.profiles["templates"]["surebet-server-bettracker-backup.timer"]
        self.assertEqual(timer["Activates"], "surebet-server-bettracker-backup.service")
        # Chýbajúci --bettracker-backups je prípustný režim „len evidencia“.
        required = {"--bettracker-db", "--bettracker-scanner-state", "--bettracker-auth-file"}
        for profile, units in self.profiles.items():
            with self.subTest(profile=profile):
                flags = set(units["surebet-server-inspector.service"]["BetTrackerFlags"])
                if flags:
                    self.assertTrue(required <= flags)


if __name__ == "__main__":
    if sys.argv[1:] == ["--dump"]:
        for label, folder in PROFILES.items():
            rows = read_profile(folder)
            for row in rows.values():
                for field in ("ExecStart", "ExecStopPost"):
                    row.pop(field, None)
            print(json.dumps({label: rows}, sort_keys=True, ensure_ascii=False))
    else:
        unittest.main()
