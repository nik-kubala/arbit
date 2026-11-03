"""Jednorazové nastavenie webového panelu na serveri (Linux so systemd).

    ./venv/bin/python -m surebet.web_setup

Spýta sa na heslo, uloží jeho hash do .env, vytvorí službu surebet-web,
povolí port vo firewalle (ak je ufw zapnutý) a vypíše adresu panelu.
"""
import getpass
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from . import envfile
from .web import ROOT, hash_password

UNIT = Path("/etc/systemd/system/surebet-web.service")


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def main():
    env = envfile.read()
    port = int(env.get("WEB_PORT", "8090"))
    if not _port_free(port) and not UNIT.exists():
        for p in range(8090, 8200):
            if _port_free(p):
                port = p
                break

    print("Nastav heslo do panelu (min. 10 znakov). Pri písaní sa nezobrazuje.")
    while True:
        pw = getpass.getpass("Heslo: ")
        if len(pw) < 10:
            print("Príliš krátke, aspoň 10 znakov.")
            continue
        if getpass.getpass("Zopakuj heslo: ") != pw:
            print("Heslá sa nezhodujú, skús znova.")
            continue
        break

    envfile.write({
        "WEB_PASSWORD_HASH": hash_password(pw),
        "WEB_SECRET": env.get("WEB_SECRET") or secrets.token_hex(32),
        "WEB_PORT": str(port),
        "WEB_HOST": env.get("WEB_HOST", "0.0.0.0"),
    })

    if not shutil.which("systemctl"):
        print(f"Heslo uložené. Spusti panel: {sys.executable} -m surebet.web")
        return

    UNIT.write_text(f"""[Unit]
Description=Surebet web panel
After=network-online.target

[Service]
WorkingDirectory={ROOT}
ExecStart={sys.executable} -m surebet.web
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
""", encoding="utf-8")
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "enable", "surebet-web"], check=False)
    subprocess.run(["systemctl", "restart", "surebet-web"], check=False)

    if shutil.which("ufw"):
        st = subprocess.run(["ufw", "status"], capture_output=True, text=True).stdout
        if "Status: active" in st:
            subprocess.run(["ufw", "allow", f"{port}/tcp"], check=False)

    ip = "IP_SERVERA"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            ip = s.getsockname()[0]
    except OSError:
        pass
    print(f"\n✅ Panel beží: http://{ip}:{port}\n   Prihlás sa heslom, ktoré si práve zadal.")


if __name__ == "__main__":
    main()
