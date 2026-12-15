"""Offline verifier for win11_runtime_verify.ps1. No system access beyond the capture folder."""
from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import ntpath
import re
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def number(value):
    value = str(value).strip()
    return int(value, 16 if value.lower().startswith("0x") else 10)


def text_file(path):
    with path.open("rb") as stream:
        bom = stream.read(2)
    return path.open(encoding="utf-16" if bom in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", newline="")


def records(path, *columns):
    with text_file(path) as stream:
        data = csv.DictReader(stream, strict=True)
        require(set(columns) <= set(data.fieldnames or ()), "missing CSV columns")
        count = 0
        for row in data:
            require(None not in row and all(row.get(c) for c in columns), "malformed CSV record")
            count += 1
            yield row
        require(count, "no observation, check trace and audit policy")


def norm(path):
    return ntpath.normpath(path.removeprefix("\\\\?\\").removeprefix("\\??\\")).casefold()


def local_address(endpoint, *, listener=False):
    value = endpoint.strip()
    if listener and value in {"*", "*:*", "-", "0.0.0.0:0", "[::]:0"}:
        return True
    if value.startswith("["):
        value = value[1:].split("]")[0]
    elif value.count(":") == 1:
        value = value.partition(":")[0]
    addr = ipaddress.ip_address(value.split("%")[0])
    return (getattr(addr, "ipv4_mapped", None) or addr).is_loopback


def handles(path, pid, game):
    with text_file(path) as stream:
        body = stream.read()
    require(re.search(rf"\bpid:\s*{pid}\b", body, re.I), "missing handle PID")
    rows = re.findall(r"^\s*[0-9a-f]+:\s+(.+)$", body, re.I | re.M)
    require(rows and not re.search(r"access (?:is )?denied|error opening", body, re.I),
            "no readable handles")
    for line in rows:
        if re.search(r"\bHearthstone\.exe\b", line, re.I):
            raise ValueError(f"PID {pid} has a Hearthstone.exe handle")
        if re.match(r"Process\b", line, re.I):
            require(not re.search(rf"\b{game}\b", line), f"PID {pid} has a game process handle")
            require(re.search(r"\.exe\b|\bpid[: ]+\d+", line, re.I), "unresolved process handle")


def modules(path, game):
    with text_file(path) as stream:
        body = stream.read()
    require(re.search(rf"\bHearthstone\.exe\s+pid:\s*{game}\b", body, re.I), "wrong DLL target")
    paths = {norm(m) for m in re.findall(r"([a-z]:\\[^\r\n]*?\.dll)\s*$", body, re.M | re.I)}
    require(paths, "no DLL list")
    return paths


def process_access(path, pids, game):
    for row in records(path, "SourcePID", "TargetPID"):
        source, target = number(row["SourcePID"]), number(row["TargetPID"])
        require(not (source in pids and target == game), f"game process access from PID {source}")


def procmon(path, pids, game, roots, baseline):
    read = False
    for line, row in enumerate(records(path, "PID", "Operation"), 2):
        pid = number(row["PID"])
        op = row["Operation"].casefold()
        if pid not in pids and pid != game:
            continue
        require("Path" in row and "Result" in row, "missing Procmon columns")
        name = norm(row["Path"])
        if pid == game and op == "load image" and name.endswith(".dll"):
            require(name in baseline, f"new DLL load on row {line}")
        if pid not in pids:
            continue
        if op in {"tcp connect", "udp send", "tcp send"}:
            remote = row["Path"].partition(" -> ")[2]
            require(remote and local_address(remote), f"nonlocal or unresolved endpoint on row {line}")
        if op.startswith(("write", "set", "delete", "createfile")):
            require(row["Path"], f"missing operation path on row {line}")
        base = ntpath.basename(name)
        detail = (row.get("Detail") or "").casefold()
        if op.startswith(("setrename", "setlink")) and any(root + "\\" in detail for root in roots):
            raise ValueError(f"protected rename/link destination on row {line}")
        if not (any(name == r or name.startswith(r + "\\") for r in roots)
                or base in {"power.log", "power_old.log", "log.config", "client.config"}):
            continue
        if op == "createfile":
            # ShareMode: Read, Write, Delete permits other handles to write.
            # Only Desired Access, Disposition and Options describe this open.
            access = detail.partition("desired access:")[2].partition("disposition:")[0]
            require(access and "disposition: open," in detail + ","
                    and re.search(r"read|list directory|synchronize|execute", access)
                    and not re.search(r"write|append|delete|all access|generic all|maximum allowed|overwrite|supersede", access)
                    and "delete on close" not in detail,
                    f"write-capable or unknown open on row {line}")
        elif not (op.startswith(("query", "read", "close", "notifychange"))
                  or op in {"directorycontrol", "cleanup"}):
            raise ValueError(f"non-read operation {op} on row {line}")
        if base == "power.log" and op == "readfile" and row["Result"].casefold() == "success":
            read = True
    require(read, "no successful Power.log read by the audited PIDs")


def tcp_snapshot(path, pids):
    count = 0
    columns = None
    with text_file(path) as stream:
        for row in csv.reader(stream, strict=True):
            if not row:
                continue
            row = [cell.strip() for cell in row]
            lower = [cell.casefold() for cell in row]
            if "pid" in lower:
                columns = (lower.index("pid"), lower.index("remote address"))
                continue
            if len(row) == 1 and lower[0].startswith(("tcpvcon", "copyright", "sysinternals")):
                continue
            require(len(row) >= 5, "unknown Tcpvcon CSV format")
            # Headerless Tcpvcon: protocol, image, PID, local, remote, state.
            pi, ri = columns or (2, 4)
            require(columns or lower[0].startswith(("tcp", "udp")), "unknown endpoint layout")
            pid = number(row[pi])
            count += 1
            if pid in pids:
                require(local_address(row[ri], listener=True), f"nonlocal endpoint for PID {pid}")
    require(count, "empty endpoint snapshot")


def wfp(path, pids):
    for row in records(path, "ProcessID", "DestAddress"):
        if number(row["ProcessID"]) in pids:
            require(local_address(row["DestAddress"]), "nonlocal WFP destination")


def verify(folder: Path) -> dict:
    results = {}

    def check(name, fn, *args):
        try:
            fn(*args)
            results[name] = "PASS"
        except (OSError, ValueError, IndexError, TypeError, csv.Error) as exc:
            results[name] = f"FAIL: {exc}"

    def run():
        with text_file(folder / "run.json") as stream:
            meta = json.load(stream)
        require(isinstance(meta, dict) and meta.get("complete") is True, "incomplete collection")
        game = number(meta.get("game_pid"))
        ids = meta.get("app_pids")
        require(isinstance(ids, list) and ids, "no monitored PIDs")
        pids = set(map(number, ids))
        require(game > 0 and min(pids) > 0 and game not in pids, "invalid PID selection")
        dirs = [meta.get(k) for k in ("game_dir", "blizzard_dir")]
        require(all(isinstance(d, str) and ntpath.isabs(d) for d in dirs), "missing protected roots")
        roots = [norm(d) for d in dirs]
        for phase in ("start", "end"):
            for pid in sorted(pids):
                file = f"handles-{phase}-{pid}.txt"
                check(file, handles, folder / file, pid, game)
            check("tcp-" + phase, tcp_snapshot, folder / f"tcp-{phase}.csv", pids)
        check("etw", process_access, folder / "etw.csv", pids, game)
        if meta.get("sysmon") or (folder / "sysmon.csv").exists():
            check("sysmon", process_access, folder / "sysmon.csv", pids, game)
        check("wfp", wfp, folder / "wfp.csv", pids)

        def images():
            baseline = modules(folder / "dll-before.txt", game)
            require(not modules(folder / "dll-after.txt", game) - baseline, "new game DLL detected")
        check("dll", images)
        check("procmon", lambda: procmon(folder / "procmon.csv", pids, game, roots,
                                         modules(folder / "dll-before.txt", game)))

    check("collection", run)
    return {"status": "PASS" if all(v == "PASS" for v in results.values()) else "FAIL", "checks": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    result = verify(args.folder)
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return int(result["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
