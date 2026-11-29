"""Offline regresie lokálnych zdrojov (`quality_resources`): /proc delty, PSI, swap, sieť, jednotky.

Falošný `/proc` strom v tempdir – test nikdy nečíta skutočný hostiteľský stav a na macOS nemá `/proc`.
"""
from __future__ import annotations

import os
import tempfile

from .quality_resources import ResourceSampler, resources

STAT1 = "cpu  1000 0 500 8000 500 0 0 0 0 0\ncpu0 1 2 3 4 5 6 7 8\nintr 123\n"
STAT2 = "cpu  1060 0 540 8000 500 0 0 0 0 0\n"
NET1 = ("Inter-|   Receive |  Transmit\n"
        " face |bytes packets errs drop fifo frame compressed multicast|"
        "bytes packets errs drop fifo colls carrier compressed\n"
        "    lo: 5000000 1 0 0 0 0 0 0 5000000 1 0 0 0 0 0 0\n"
        "  eth0: 1000000 1 0 0 0 0 0 0 2000000 1 0 0 0 0 0 0\n")
NET2 = ("Inter-|   Receive |  Transmit\n"
        " face |bytes packets errs drop fifo frame compressed multicast|"
        "bytes packets errs drop fifo colls carrier compressed\n"
        "    lo: 6000000 1 0 0 0 0 0 0 6000000 1 0 0 0 0 0 0\n"
        "  eth0: 2000000 1 0 0 0 0 0 0 3000000 1 0 0 0 0 0 0\n")
MEMINFO = ("MemTotal:       8192000 kB\nMemAvailable:   4096000 kB\n"
           "SwapTotal:      1024000 kB\nSwapFree:        512000 kB\n")
PSI_CPU = "some avg10=12.50 avg60=8.00 avg300=3.00 total=123456\n"
PSI_FULL = "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
LOADAVG = "1.50 1.00 0.50 2/100 12345\n"


def _proc(root: str, stat: str, net: str) -> str:
    for sub in ("net", "pressure"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    for name, body in (("stat", stat), ("net/dev", net), ("meminfo", MEMINFO),
                       ("pressure/cpu", PSI_CPU), ("pressure/memory", PSI_FULL),
                       ("pressure/io", PSI_FULL), ("loadavg", LOADAVG)):
        path = os.path.join(root, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
    return root


def _host_view() -> dict:
    return {"configured": True, "path": "/vary/lib/surebet/host.json", "error": None, "host": {
        "schema": "surebet-host-status/1", "at": 900.0,
        "host": {"hostname": "srv", "cpu_count": 4, "load": [0.5, 0.3, 0.2],
                 "mem_total_mb": 1.0, "mem_available_mb": 1.0, "swap_used_mb": 0.0,
                 "disks": [{"path": "/var/lib/surebet-server", "free_mb": 50000.0}]},
        "units": {"surebet-server-browser@prematch.service": {
            "active": "active", "sub": "running", "main_pid": 7, "restarts": 1,
            "memory_mb": 256.0, "memory_peak_mb": 700.5, "memory_max_mb": None,
            "cpu_pct": 12.5, "cpu_seconds": 10.0, "tasks": 5},
            "surebet-server-gateway.service": {"active": "active", "sub": "running", "main_pid": 8,
                                               "restarts": 0, "memory_mb": 128.0, "memory_peak_mb": 200.0,
                                               "memory_max_mb": 512.0, "cpu_pct": 3.0, "cpu_seconds": 1.0,
                                               "tasks": 2}},
        "alerts": ["host ok"],
    }}


def run() -> None:
    with tempfile.TemporaryDirectory(prefix="qres-proc-") as root:
        _proc(root, STAT1, NET1)
        sampler = ResourceSampler(proc=root, clock=lambda: 100.0)
        first = sampler.sample(_host_view(), {"points": 3}, {"updates": 9}, now=100.0)
        host, units = first["host"], first["units"]
        assert set(first) == {"host", "units", "history", "processing"}
        assert host["source"] == "host-status+local" and host["configured"] is True
        assert host["hostname"] == "srv" and host["cpu_count"] == 4 and host["load"] == [0.5, 0.3, 0.2]
        assert host["cpu_pct"] is None and host["net"]["rx_bytes_per_s"] is None       # bez predchádzajúcej vzorky
        assert host["net"]["rx_bytes"] == 1_000_000 and host["net"]["tx_bytes"] == 2_000_000   # lo sa nepočíta
        assert (host["mem_total_mb"], host["mem_available_mb"], host["mem_used_pct"]) == (8000.0, 4000.0, 50.0)
        assert (host["swap_total_mb"], host["swap_used_mb"], host["swap_used_pct"]) == (1000.0, 500.0, 50.0)
        assert host["psi"]["cpu"]["some"]["avg10"] == 12.5 and host["psi"]["memory"]["full"]["avg10"] == 0.0
        assert host["psi"]["io"]["some"]["total"] == 0 and host["alerts"] == ["host ok"]
        assert [u["label"] for u in units] == ["browser@prematch", "gateway"]
        assert units[0]["memory_peak_mb"] == 700.5 and units[0]["cpu_pct"] == 12.5
        assert first["history"] == {"points": 3} and first["processing"] == {"updates": 9}

        _proc(root, STAT2, NET2)                      # +10 s: busy +100 jiffies, sieť +1 MB na eth0
        second = sampler.sample(_host_view(), {"points": 4}, {"updates": 12}, now=110.0)
        assert second["host"]["cpu_pct"] == 100.0
        assert second["host"]["net"]["rx_bytes_per_s"] == 100_000.0
        assert second["host"]["net"]["tx_bytes_per_s"] == 100_000.0

        # cudzie/nečisté súhrny: skaláry a jedna úroveň slovníkova, nič nesiaľuje; inak null
        odd = resources(_host_view(), {"a": 1, "obj": object(), "deep": {"x": 2, "y": {"z": 3}},
                                       "long": "x" * 100, "n": None}, None, 110.0, proc=root, prev=None)
        assert odd["history"] == {"a": 1, "deep": {"x": 2, "y": {"z": 3}}, "n": None}
        assert odd["processing"] is None
        assert odd["host"]["cpu_pct"] is None          # resources() bez prev nemá interval

        # pokles počítadla (reštart rozhrania) = neznáme tempo, nie záporné číslo
        reset = resources(_host_view(), {}, {}, 110.0, proc=root,
                          prev={"at": 100.0, "cpu": None, "net": (9_000_000, 9_000_000)})
        assert reset["host"]["net"]["rx_bytes_per_s"] is None

        # bez /proc: lokálne merania null, swap a pamäť z host monitora, jednotky ostávajú
        noproc = resources(_host_view(), {}, {}, 100.0, proc=os.path.join(root, "missing"))
        assert noproc["host"]["cpu_pct"] is None and noproc["host"]["psi"]["cpu"] is None
        assert noproc["host"]["net"] is None and noproc["host"]["source"] == "host-status"
        assert noproc["host"]["swap_used_mb"] == 0.0 and noproc["units"][1]["label"] == "gateway"

        # nekonfigurovaný host monitor: len lokálne merania, žiadne jednotky
        local_only = resources({"configured": False, "path": None, "host": None, "error": None},
                               {}, {}, 100.0, proc=root)
        assert local_only["host"]["source"] == "local" and local_only["units"] == []
        assert local_only["host"]["mem_total_mb"] == 8000.0
        assert resources(None, {}, {}, 100.0, proc=root)["host"]["configured"] is False
    print("Inspector quality resources: /proc delty, PSI, swap, sieť, jednotky OK")


if __name__ == "__main__":
    run()
