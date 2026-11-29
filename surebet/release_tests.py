"""Testy deploy/bin/surebet-release: build-only `stage` a samostatná publikácia/rollback Inspector app.js.

Skript sa spúšťa naozaj (bash) nad dočasným SUREBET_RELEASE_ROOT, takže sa netýka /opt ani služieb.
flock na macOS nie je, preto test dodá úspešný stub – uzamykanie medzi procesmi rieši kernel, netestuje sa tu.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "bin" / "surebet-release"
JS = "surebet/inspector/static/app.js"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _release(root: Path, rev: str, body: str) -> Path:
    d = root / "releases" / rev
    (d / Path(JS).parent).mkdir(parents=True)
    (d / "REVISION").write_text(rev + "\n")
    (d / JS).write_text(body)
    return d


def run():
    tmp = Path(tempfile.mkdtemp(prefix="surebet-release-tests-"))
    try:
        root = tmp / "opt"
        (root / "releases").mkdir(parents=True)
        live = _release(root, "aaaa1111", "old-app\n")
        staged = _release(root, "bbbb2222", "new-app\n")
        (root / "current").symlink_to(root / "releases" / "aaaa1111")
        (root / "previous").write_text("cccc3333\n")
        stub = tmp / "bin"
        stub.mkdir()
        (stub / "flock").write_text("#!/bin/sh\nexit 0\n")
        (stub / "flock").chmod(0o755)

        def release(*args):
            env = dict(os.environ, SUREBET_RELEASE_ROOT=str(root), PATH=f"{stub}:{os.environ['PATH']}")
            return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)

        backup = root / "asset-backups" / "inspector-app.js.aaaa1111.orig"
        manifest = root / "asset-backups" / "inspector-app.js.aaaa1111.json"
        link = os.readlink(root / "current")

        # publikácia: jediná atómová výmena app.js, záloha originálu, symlinky a previous bez zmeny
        r = release("publish-inspector-app", "bbbb2222")
        assert r.returncode == 0, r.stderr
        assert (live / JS).read_text() == "new-app\n"
        assert backup.read_text() == "old-app\n"
        text = manifest.read_text()
        assert f"published_sha256={_sha(staged / JS)}" in text, text
        assert f"origin_sha256={_sha(backup)}" in text and "source_rev=bbbb2222" in text, text
        assert os.readlink(root / "current") == link
        assert (root / "previous").read_text() == "cccc3333\n"

        # opakovaná publikácia nič nezmení a nezničí zálohu pôvodného originálu
        r = release("publish-inspector-app", "bbbb2222")
        assert r.returncode == 0 and "bez zmeny" in r.stdout, r.stderr
        assert backup.read_text() == "old-app\n"

        # cudzia zmena na disku: rollback ju nesmie prepísať
        (live / JS).write_text("tampered\n")
        r = release("rollback-inspector-app")
        assert r.returncode != 0 and "medzitým" in r.stderr, r.stderr
        assert (live / JS).read_text() == "tampered\n"

        # Pád pri príprave druhej výmeny nesmie zneplatniť rollback prvého klienta.
        (live / JS).write_text("new-app\n")
        _release(root, "cccc3333", "next-app\n")
        (stub / "cp").write_text('#!/bin/sh\ncase "$2" in */.app.js.new.*) exit 42;; esac\nexec /bin/cp "$@"\n')
        (stub / "cp").chmod(0o755)
        r = release("publish-inspector-app", "cccc3333")
        assert r.returncode == 42 and (live / JS).read_text() == "new-app\n", r.stderr
        (stub / "cp").unlink()

        # riadny rollback frontendu samostatne (bez aktivácie, bez reštartu)
        (live / JS).write_text("new-app\n")
        r = release("rollback-inspector-app", "aaaa1111")
        assert r.returncode == 0, r.stderr
        assert (live / JS).read_text() == "old-app\n"
        assert not manifest.exists() and backup.exists()

        # po rollbacku niet čo vracať a zdroj = bežiaca verzia sa odmietne
        r = release("rollback-inspector-app")
        assert r.returncode != 0 and "nie je evidovaná" in r.stderr, r.stderr
        r = release("publish-inspector-app", "aaaa1111")
        assert r.returncode != 0 and "nie je čo" in r.stderr, r.stderr
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
