"""Static client boundary checks. Parse repository sources without importing them."""
from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ("backend/app", "backend/hs_benchmark", "backend/scripts")
REQUIREMENTS = ("backend/requirements.txt", "backend/requirements-dev.txt")
AUDITOR = "backend/scripts/audit_client_compliance.py"
WATCHER = "backend/app/logs/watcher.py"
DPAPI = "backend/app/knowledge/secrets.py"
PROCESS_FILES = {"backend/app/llm/llama_manager.py", "backend/app/training/pipeline.py"}
BANNED = frozenset("""
    pymem frida capstone pyautogui pynput keyboard mouse pydirectinput pywinauto ahk
    uiautomation scapy pyshark mitmproxy pcapy pydivert win32process win32api win32gui
    win32con win32event cffi fireplace pyrosetta
""".split())
NATIVE = re.compile(
    r"ReadProcessMemory|WriteProcessMemory|OpenProcess|VirtualAllocEx|CreateRemoteThread|"
    r"SetWindowsHookEx|SendInput|mouse_event|keybd_event", re.IGNORECASE,
)
BUILTINS = {"eval", "exec", "compile", "__import__"}
EXPORTS = {"crypt32": {"CryptProtectData", "CryptUnprotectData"}, "kernel32": {"LocalFree"}}
CTYPES_HELPERS = {
    "Structure", "Array", "POINTER", "byref", "cast", "c_byte", "c_char", "c_void_p",
    "create_string_buffer", "string_at", "WinError", "get_last_error", "wintypes", "WinDLL",
}


def _string(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _library(call: ast.Call) -> str | None:
    name = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "name"), None)
    return _string(name)


class ClientAudit(ast.NodeVisitor):
    def __init__(self, path: str, tree: ast.Module):
        self.path = path
        self.aliases: dict[str, str] = {}
        if path == DPAPI:
            self.aliases.update({lib: f"dll:{lib}" for lib in EXPORTS})
            self.parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        self.errors: list[str] = []

    def fail(self, node: ast.AST, message: str) -> None:
        self.errors.append(f"{self.path}:{node.lineno}: {message}")

    def name(self, node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self.name(node.value)}.{node.attr}"
        if isinstance(node, ast.Call):
            function = self.name(node.func)
            if function == "ctypes.WinDLL":
                return "dll:" + (_library(node) or "?")
            if function == "importlib.import_module" and node.args:
                return _string(node.args[0]) or ""
            if function in {"getattr", "builtins.getattr"} and len(node.args) >= 2:
                return f"{self.name(node.args[0])}.{_string(node.args[1]) or '?'}"
        return ""

    def check_symbol(self, node: ast.AST, name: str) -> None:
        root, _, rest = name.partition(".")
        if root.lower() in BANNED:
            self.fail(node, f"forbidden module {root}")
        elif self.path not in PROCESS_FILES and (
            root == "subprocess" or name.startswith(("asyncio.subprocess", "asyncio.create_subprocess_"))
        ):
            self.fail(node, "subprocess outside approved files")
        elif name in {"socket.SOCK_RAW", "ctypes.CDLL", "ctypes.OleDLL", "os.system"} or (
            root == "builtins" and rest in BUILTINS
        ):
            self.fail(node, f"forbidden symbol {name}")
        elif root == "ctypes":
            helper = rest in CTYPES_HELPERS or (rest.startswith("wintypes.") and rest.count(".") == 1)
            if self.path != DPAPI or (rest and not helper):
                self.fail(node, f"unapproved ctypes access {name}")
        elif root.startswith("dll:") and rest:
            symbol, _, attribute = rest.partition(".")
            if symbol not in EXPORTS.get(root[4:], ()) or attribute not in {"", "argtypes", "restype"}:
                self.fail(node, f"unapproved DLL export {name}")

    def check_dll_use(self, node: ast.AST) -> None:
        # Only direct export lookups and local name bindings keep the handle
        # traceable. A container, instance attribute or returned handle does not.
        parent = self.parents[node]
        if isinstance(parent, (ast.Attribute, ast.Expr)):
            return
        if isinstance(parent, ast.Assign) and all(isinstance(t, ast.Name) for t in parent.targets):
            return
        if isinstance(parent, ast.AnnAssign) and isinstance(parent.target, ast.Name):
            return
        if isinstance(parent, ast.Call) and self.name(parent.func) in {"getattr", "builtins.getattr"}:
            return
        self.fail(node, "DLL handle must stay local for export checks")

    def visit_Name(self, node: ast.Name) -> None:
        if self.path == DPAPI and isinstance(node.ctx, ast.Load) and self.name(node).startswith("dll:"):
            if "." not in self.name(node):
                self.check_dll_use(node)

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            self.check_symbol(node, item.name)
            root = item.name.split(".")[0]
            self.aliases[item.asname or root] = item.name if item.asname else root

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for item in node.names:
            if item.name == "*" and node.module in {"ctypes", "socket", "os", "builtins", "asyncio", "importlib"}:
                self.fail(node, f"wildcard hides audited symbols from {node.module}")
            name = f"{node.module}.{item.name}" if node.module else item.name
            self.check_symbol(node, name)
            self.aliases[item.asname or item.name] = name

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer = self.aliases
        self.aliases = outer.copy()
        self.generic_visit(node)
        self.aliases = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        name = self.name(node.value)
        for target in node.targets:
            if name and isinstance(target, ast.Name):
                self.aliases[target.id] = name

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if isinstance(node.target, ast.Name) and node.value and (name := self.name(node.value)):
            self.aliases[node.target.id] = name

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.check_symbol(node, self.name(node))
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if self.name(node.value) in {"builtins.__dict__", "__builtins__"}:
            key = _string(node.slice)
            if key is None or key in BUILTINS:
                self.fail(node, "forbidden builtins lookup")
        self.generic_visit(node)

    def check_log_open(self, node: ast.Call, name: str) -> None:
        if name.endswith((".write_text", ".write_bytes")):
            self.fail(node, "log watcher must not write files")
        if name != "open" and not name.endswith(".open"):
            return
        # open(path, mode) and Path.open(path, mode) differ from path.open(mode).
        position = 1 if name in {"open", "builtins.open", "io.open", "Path.open", "pathlib.Path.open"} else 0
        mode = next((k.value for k in node.keywords if k.arg == "mode"), None)
        if mode is None and len(node.args) > position:
            mode = node.args[position]
        unpacked = any(isinstance(arg, ast.Starred) for arg in node.args) or any(k.arg is None for k in node.keywords)
        if unpacked or (mode is not None and _string(mode) not in {"r", "rb", "rt", "br", "tr"}):
            self.fail(node, "log watcher requires a constant read-only open mode")

    def visit_Call(self, node: ast.Call) -> None:
        name = self.name(node.func)
        if name.removeprefix("builtins.") in BUILTINS:
            self.fail(node, f"forbidden call {name}")
        if name in {"ctypes.WinDLL", "WinDLL"}:
            if (self.path != DPAPI or name == "WinDLL" or _library(node) not in EXPORTS or len(node.args) > 1
                    or any(k.arg not in {"name", "use_last_error"} for k in node.keywords)):
                self.fail(node, "WinDLL requires an approved literal DPAPI library")
            else:
                self.check_dll_use(node)
        if name == "importlib.import_module":
            module = _string(node.args[0]) if node.args else None
            if module:
                self.check_symbol(node, module)
            else:
                self.fail(node, "dynamic import requires a literal module")
        if name in {"getattr", "builtins.getattr"}:
            self.check_symbol(node, self.name(node))
        if self.path == WATCHER:
            self.check_log_open(node, name)
        self.generic_visit(node)


def audit_source(path: str, source: str) -> list[str]:
    errors = []
    for line, text in enumerate(source.splitlines(), 1):
        if match := NATIVE.search(text):
            errors.append(f"{path}:{line}: forbidden native identifier {match[0]}")
        if path == DPAPI and re.search("user32|ntdll", text, re.IGNORECASE):
            errors.append(f"{path}:{line}: forbidden DLL in DPAPI module")
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return [*errors, f"{path}:{exc.lineno}: syntax error: {exc.msg}"]
    visitor = ClientAudit(path, tree)
    visitor.visit(tree)
    return errors + visitor.errors


def audit_requirements(path: str, source: str) -> list[str]:
    errors = []
    for number, line in enumerate(source.splitlines(), 1):
        # Include direct VCS references, wheel filenames and #egg= names.
        spec = re.split(r"(?:^|\s)#", line, maxsplit=1)[0].lower()
        for package in re.findall(r"[a-z0-9]+", spec):
            if package in BANNED or package == "agpl":
                errors.append(f"{path}:{number}: prohibited dependency {package}")
                break
    return errors


def audit(root: Path) -> tuple[int, list[str]]:
    errors = []
    count = 0
    for folder in SOURCES:
        directory = root / folder
        if not directory.is_dir():
            errors.append(f"{folder}: missing scan directory")
            continue
        for file in sorted(directory.rglob("*.py")):
            path = file.relative_to(root).as_posix()
            if path == AUDITOR:
                continue
            count += 1
            try:
                errors.extend(audit_source(path, file.read_text(encoding="utf-8-sig")))
            except (OSError, UnicodeError) as exc:
                errors.append(f"{path}: {exc}")
    for path in REQUIREMENTS:
        try:
            errors.extend(audit_requirements(path, (root / path).read_text(encoding="utf-8-sig")))
        except (OSError, UnicodeError) as exc:
            errors.append(f"{path}: {exc}")
    return count, errors


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    count, errors = audit(parser.parse_args(argv).root)
    for error in errors:
        print(error)
    print(f"Client compliance: {count} Python files, {len(REQUIREMENTS)} requirements files, {len(errors)} violations")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
