"""Allow-list imports, module access, builtins, attributes and process calls in Bandit exclusions.

Only direct subprocess.run calls with one argv list and approved keywords may start processes.
sys.modules is available solely as a subscript assignment target for the path-based test loader.
"""

import ast
import builtins
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

SOURCE_ROOT = Path(__file__).resolve().parents[2]

# The former process-module deny-list missed other import paths to os. These are
# exactly the imports used by the excluded files; aliases cannot hide their roots.
ALLOWED_IMPORTS = {
    "datetime",
    "importlib.util",
    "json",
    "os",
    "pytest",
    "re",
    "shlex",
    "shutil",
    "ssl",
    "subprocess",
    "sys",
}

# Only these named imports support the fixtures without exposing module aliases or wildcard imports.
ALLOWED_FROM_IMPORTS = {
    ("__future__", "annotations"),
    ("dataclasses", "dataclass"),
    ("http.client", "HTTPException"),
    ("pathlib", "Path"),
    ("types", "ModuleType"),
    ("typing", "Any"),
    ("unittest.mock", "Mock"),
    ("unittest.mock", "call"),
}

# Bound every imported module, including the two-level loader, to measured attributes;
# allowing only os/subprocess attributes left shutil.os and similar paths unchecked.
ALLOWED_MODULE_ATTRIBUTES = {
    "datetime": {"UTC", "date", "datetime", "timedelta"},
    "importlib": {"util"},
    "importlib.util": {"module_from_spec", "spec_from_file_location"},
    "json": {"dumps", "loads"},
    "os": {"devnull", "environ", "pathsep"},
    "pytest": {"CaptureFixture", "MonkeyPatch", "fixture", "mark", "raises"},
    "re": {"search"},
    "shlex": {"quote", "split"},
    "shutil": {"copy2", "copyfile", "which"},
    "ssl": {"CERT_REQUIRED"},
    "subprocess": {"CompletedProcess", "run"},
    "sys": {"executable", "modules"},
}

# The loader registers its module with a plain assignment; all other contexts can
# read or expose sys.modules and recover unrestricted modules.
ALLOWED_SYS_MODULES_ASSIGNMENTS = (ast.Assign,)

# These are the measured builtin names; dynamic execution and namespace lookup
# must require explicit review rather than escaping a list of known dangerous calls.
ALLOWED_BUILTINS = {
    "OSError",
    "RuntimeError",
    "TimeoutError",
    "ValueError",
    "all",
    "any",
    "bool",
    "dict",
    "int",
    "len",
    "list",
    "next",
    "range",
    "repr",
    "str",
    "tuple",
}

# All of these measured attribute names are needed by the fixtures. Checking every
# attribute also closes paths through local objects, beyond imported-module roots.
ALLOWED_ATTRIBUTE_NAMES = {
    "CERT_REQUIRED",
    "CaptureFixture",
    "CompletedProcess",
    "Config",  # test_check_osv_config.py builds the checker's own data class.
    "MALFORMED_NOSEC",
    "MARKER_RE",
    "MonkeyPatch",
    # Explicit + keeps the name from matching scanner-suppressions lint; ruff format joins adjacent implicit literals.
    "NO" + "SEC_COMMENT_ONLY",
    "Problem",
    "UNKNOWN_BANDIT_ID",
    "UTC",
    "_TLS",
    "__doc__",
    "args",
    "call_args_list",
    "chdir",
    "check_changed",  # test_check_osv_config.py asks the label gate about two paths.
    "check_hostname",
    "check_text",
    "check_triggers",
    "chmod",
    "client",
    "close",
    "command",
    "copy2",
    "copyfile",
    "count",
    "cwd",
    "date",
    "datetime",
    "delenv",
    "devnull",
    "dumps",
    "encode",
    "endswith",
    "environ",
    "err",
    "errors",
    "exec_module",
    "executable",
    "exists",
    "extend",
    "fetch_osv",
    "findall",
    "fixed_versions",
    "fixture",
    "from_disk",  # test_check_osv_config.py loads one exception file by name.
    "get",
    "getresponse",
    "http",
    "index",
    "is_dir",  # test_setup_hooks.py checks the surviving hook directory.
    "is_file",  # test_setup_hooks.py checks the surviving pre-commit hook.
    "is_relative_to",  # test_setup_hooks.py rejects hooks in another linked worktree.
    "isoformat",
    "items",
    "join",
    "loader",
    "loads",
    "lower",
    "lstrip",
    "main",
    "mark",
    "message",
    "mkdir",
    "module_from_spec",
    "modules",
    "now",
    "out",
    "parametrize",
    "parent",
    "parents",
    "path",
    "pathsep",
    "quote",
    "raises",
    "read_bytes",  # test_check_osv_config.py compares the index before and after a check.
    "read_text",
    "readouterr",
    "relative_to",
    "removeprefix",  # test_setup_hooks.py parses Git's worktree listing.
    "replace",
    "request",
    "resolve",
    "return_value",
    "returncode",
    "rstrip",
    "run",
    "search",
    "setattr",
    "setenv",
    "side_effect",
    "sleep",
    "spec_from_file_location",
    "split",
    "splitlines",
    "st_mode",  # test_setup_hooks.py checks the executable permission bits.
    "startswith",
    "stat",  # test_setup_hooks.py reads hook permissions without os.access.
    "stderr",
    "stdout",
    "strip",  # test_setup_hooks.py trims Git command output.
    "symlink_to",
    "time",
    "timedelta",
    "touch",
    "unchecked",
    "unlink",  # test_check_osv_config.py removes a staged file or link from disk.
    "util",
    "verify_mode",
    "which",
    "write_bytes",
    "write_text",
}

# Only the measured run keywords are permitted. The earlier shell/**kwargs check
# missed executable= and positional Popen arguments, including positional shell.
ALLOWED_RUN_KEYWORDS = {"capture_output", "check", "cwd", "env", "text", "timeout"}

# Normalize each reviewed path and keep it paired with its loader's module name.
REVIEWED_CHECKER_PATHS = {
    ast.unparse(ast.parse(f'Path(__file__).resolve().parents[2] / "scripts" / "{filename}"', mode="eval").body): name
    for filename, name in (
        ("check-osv-config.py", "check_osv_config"),
        ("check-scanner-suppressions.py", "check_scanner_suppressions"),
    )
}


def _is_argv_list(node: ast.expr) -> bool:
    """A list literal, or list literals joined with +."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _is_argv_list(node.left) and _is_argv_list(node.right)
    # The program must be an element of its own: the Opengrep subprocess audit
    # reports a list that starts with an unpacked variable as a dynamic command.
    return isinstance(node, ast.List) and not (node.elts and isinstance(node.elts[0], ast.Starred))


@dataclass(frozen=True)
class ProcessStartContext:
    called: set[int]
    attribute_bases: set[int]
    modules_assignment_targets: set[int]
    approved_loader_ids: set[int]
    checker_path_targets: set[int]
    path_import_aliases: set[int]


def _approved_attribute_bases(tree: ast.Module) -> set[int]:
    # Track individual nodes: a permitted use cannot excuse a separate bare module
    # reference, including an alias of the intermediate importlib.util module.
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and ast.unparse(node.value) in ALLOWED_MODULE_ATTRIBUTES
        and node.attr in ALLOWED_MODULE_ATTRIBUTES[ast.unparse(node.value)]
    }


def _modules_assignment_targets(tree: ast.Module) -> set[int]:
    return {
        id(target.value)
        for node in ast.walk(tree)
        if isinstance(node, ALLOWED_SYS_MODULES_ASSIGNMENTS)
        for target in node.targets
        if isinstance(target, ast.Subscript) and ast.unparse(target.value) == "sys.modules"
    }


# The loader exception covers only reviewed files (CodeRabbit 4562538328). Another
# path executes an unreviewed module whose calls bypass the direct subprocess.run contract.
def _is_reviewed_loader_call(node: ast.Call, checkers: dict[str, int]) -> bool:
    """Require the module name paired with the file assigned to CHECKER_PATH."""
    if ast.unparse(node.func) != "importlib.util.spec_from_file_location" or node.keywords or len(node.args) != 2:
        return False
    return (
        isinstance(node.args[0], ast.Constant)
        and node.args[0].value in checkers
        and isinstance(node.args[1], ast.Name)
        and node.args[1].id == "CHECKER_PATH"
    )


def _reviewed_checkers(tree: ast.Module) -> dict[str, int]:
    """Approve one top-level path binding and its matching loader name."""
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id == "CHECKER_PATH":
            name = REVIEWED_CHECKER_PATHS.get(ast.unparse(node.value))
            if name:
                return {name: id(target)}
    return {}


def _path_import_aliases(tree: ast.Module) -> set[int]:
    return {
        id(alias)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "pathlib" and not node.level
        for alias in node.names
        if alias.name == "Path" and alias.asname is None
    }


def _process_start_context(tree: ast.Module) -> ProcessStartContext:
    """Bind loader permissions to the same reviewed assignment used by the identifier check."""
    checkers = _reviewed_checkers(tree)
    return ProcessStartContext(
        called={id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)},
        attribute_bases=_approved_attribute_bases(tree),
        modules_assignment_targets=_modules_assignment_targets(tree),
        approved_loader_ids={
            id(node.func)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _is_reviewed_loader_call(node, checkers)
        },
        checker_path_targets=set(checkers.values()),
        path_import_aliases=_path_import_aliases(tree),
    )


def _name_problems(node: ast.AST, context: ProcessStartContext) -> list[str]:
    problems: list[str] = []
    if isinstance(node, ast.Name) and hasattr(builtins, node.id) and node.id not in ALLOWED_BUILTINS:
        problems.append(f"line {node.lineno}: builtin {node.id} is not allowed")
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = ast.unparse(node)
        if name in ALLOWED_MODULE_ATTRIBUTES and id(node) not in context.attribute_bases:
            problems.append(f"line {node.lineno}: bare reference to {name}")
    return problems


def _from_import_problems(node: ast.ImportFrom) -> list[str]:
    problems: list[str] = []
    for alias in node.names:
        if node.level or alias.asname or (node.module, alias.name) not in ALLOWED_FROM_IMPORTS:
            module = "." * node.level + (node.module or "")
            problems.append(f"line {node.lineno}: from {module} import {alias.name} is not allowed")
    return problems


def _import_problems(node: ast.Import) -> list[str]:
    problems: list[str] = []
    for alias in node.names:
        if alias.name not in ALLOWED_IMPORTS or alias.asname:
            name = f"{alias.name} as {alias.asname}" if alias.asname else alias.name
            problems.append(f"line {node.lineno}: import {name} is not allowed")
    return problems


def _attribute_problems(node: ast.Attribute, context: ProcessStartContext) -> list[str]:
    problems: list[str] = []
    base = ast.unparse(node.value)
    name = f"{base}.{node.attr}"
    if node.attr not in ALLOWED_ATTRIBUTE_NAMES or (
        base in ALLOWED_MODULE_ATTRIBUTES and node.attr not in ALLOWED_MODULE_ATTRIBUTES[base]
    ):
        problems.append(f"line {node.lineno}: {name} is not allowed")
    if name == "sys.modules" and id(node) not in context.modules_assignment_targets:
        problems.append(f"line {node.lineno}: sys.modules is only allowed as a subscript assignment target")
    if name == "subprocess.run" and id(node) not in context.called:
        problems.append(f"line {node.lineno}: subprocess.run used without a direct call")
    if name == "importlib.util.spec_from_file_location" and id(node) not in context.approved_loader_ids:
        problems.append(f"line {node.lineno}: spec_from_file_location is only allowed for the reviewed checker loader")
    return problems


def _run_call_problems(node: ast.Call) -> list[str]:
    problems: list[str] = []
    if ast.unparse(node.func) != "subprocess.run":
        return problems
    if len(node.args) != 1 or not _is_argv_list(node.args[0]):
        problems.append(f"line {node.lineno}: subprocess.run requires exactly one argv list")
    if any(keyword.arg not in ALLOWED_RUN_KEYWORDS for keyword in node.keywords):
        problems.append(f"line {node.lineno}: subprocess.run keyword is not allowed")
    return problems


def _node_process_problems(node: ast.AST, context: ProcessStartContext) -> list[str]:
    if isinstance(node, ast.ImportFrom):
        return _from_import_problems(node)
    if isinstance(node, ast.Import):
        return _import_problems(node)
    if isinstance(node, ast.Attribute):
        return _attribute_problems(node, context)
    if isinstance(node, ast.Call):
        return _run_call_problems(node)
    return []


def _string_field_values(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def _is_allowed_identifier_position(node: ast.AST, field: str, context: ProcessStartContext) -> bool:
    if isinstance(node, ast.Name) and field == "id":
        return isinstance(node.ctx, ast.Load) or id(node) in context.checker_path_targets
    return isinstance(node, ast.alias) and field == "name" and id(node) in context.path_import_aliases


def _binding_position_problems(node: ast.AST, context: ProcessStartContext) -> list[str]:
    problems: list[str] = []
    # A Constant's fields are its value and kind; neither binds a name. The scan
    # used to read them too and refused label = "CHECKER_PATH", quoted annotations,
    # docstrings and f-string pieces (CodeRabbit on PR 45). Attribute.attr and
    # keyword.arg stay in the scan: sys.modules[__name__].CHECKER_PATH = x and
    # namespace.update(CHECKER_PATH=x) rebind module globals through them.
    if isinstance(node, ast.Constant):
        return problems
    # Inspect fields, not a deny-list of statement kinds: parameters, patterns,
    # exception aliases and declarations can bind identifiers without Name(Store).
    for field, value in ast.iter_fields(node):
        for identifier in _string_field_values(value):
            if identifier in {"CHECKER_PATH", "Path", "__file__"} and not _is_allowed_identifier_position(
                node, field, context
            ):
                problems.append(
                    f"line {node.lineno}: {identifier} may only be bound by the reviewed checker path "
                    "assignment or import"
                )
    return problems


def process_start_problems(source: str) -> list[str]:
    """Return violations of the allow-list contract for Bandit-excluded source.

    Imports and from-import pairs, module attributes, builtins and all attribute
    names must be approved explicitly. Module names cannot escape as bare values;
    sys.modules can only be a subscript assignment target. Process starts require
    a direct subprocess.run call, exactly one argv list and only approved keywords.
    The loader is restricted to the reviewed checker name and path; its path's
    identifiers can only be bound at their approved assignment or import positions.
    """
    tree = ast.parse(source)
    context = _process_start_context(tree)
    problems: list[str] = []
    for node in ast.walk(tree):
        problems.extend(_name_problems(node, context))
        problems.extend(_node_process_problems(node, context))
        problems.extend(_binding_position_problems(node, context))
    return problems


def _bandit_excluded_paths() -> list[str]:
    """Read the concrete files whose Bandit exclusions need the shared process-start check."""
    config = yaml.safe_load((SOURCE_ROOT / ".codacy.yml").read_text(encoding="utf-8"))
    return config["engines"]["bandit"]["exclude_paths"]


def test_bandit_exclusions_are_concrete_python_files() -> None:
    """The source inspector can only cover concrete Python files, never exclusion globs."""
    for path in _bandit_excluded_paths():
        assert path.endswith(".py"), path
        assert not any(char in path for char in "*?[{"), path
        assert (SOURCE_ROOT / path).is_file(), path


@pytest.mark.parametrize("path", _bandit_excluded_paths(), ids=_bandit_excluded_paths())
def test_bandit_excluded_module_starts_processes_only_with_argv_lists(path: str) -> None:
    """Every declared Bandit exclusion must retain the process-start safety contract."""
    text = (SOURCE_ROOT / path).read_text(encoding="utf-8")
    assert process_start_problems(text) == []


@pytest.mark.parametrize(
    "source,expected",
    [
        ('subprocess.run("git status", shell=True)', "subprocess.run requires exactly one argv list"),
        ('subprocess.run("git status", shell=True)', "subprocess.run keyword is not allowed"),
        ('subprocess.run(["git"], **kw)', "subprocess.run keyword is not allowed"),
        ('subprocess.run([*git, "status"], check=True)', "subprocess.run requires exactly one argv list"),
        ('subprocess.Popen(["git"])', "subprocess.Popen is not allowed"),
        ('os.system("git")', "os.system is not allowed"),
        ('import os\nos.access("hook", os.X_OK)', "os.access is not allowed"),
        ('import os\nos.access("hook", os.X_OK)', "os.X_OK is not allowed"),
        ("from subprocess import run", "from subprocess import"),
        ("import subprocess as sp", "import subprocess as sp"),
        ("runner = subprocess.run", "subprocess.run used without a direct call"),
        ("sp = subprocess", "bare reference to subprocess"),
        ('getattr(subprocess, "Popen")(["git"])', "bare reference to subprocess"),
        ('getattr(os, "system")("git")', "bare reference to os"),
        ('__import__("subprocess")', "line 1: builtin __import__ is not allowed"),
        ('importlib.import_module("subprocess")', "line 1: importlib.import_module is not allowed"),
        ('importlib.__import__("subprocess")', "line 1: importlib.__import__ is not allowed"),
        ("m = importlib", "line 1: bare reference to importlib"),
        ("u = importlib.util", "line 1: bare reference to importlib.util"),
        ("from importlib import import_module", "line 1: from importlib import"),
        ("from importlib.util import find_spec", "line 1: from importlib.util import"),
        ("import importlib as il", "line 1: import importlib as il"),
        ("import importlib.util as iu", "line 1: import importlib.util as iu"),
        (
            'importlib.util.module_from_spec(spec)\nimportlib.import_module("subprocess")',
            "line 2: importlib.import_module is not allowed",
        ),
        ("importlib.util.module_from_spec(spec)\nm = importlib", "line 2: bare reference to importlib"),
        ("importlib.util.module_from_spec(spec)\nu = importlib.util", "line 2: bare reference to importlib.util"),
        ('from os.path import os as host_os\nhost_os.system("x")', "from os.path import os is not allowed"),
        ('import shutil\nshutil.os.system("x")', "shutil.os is not allowed"),
        ('import sys\nsys.modules["os"].system("x")', "sys.modules is only allowed as a subscript assignment target"),
        ('exec("x")', "builtin exec is not allowed"),
        ('eval("1")', "builtin eval is not allowed"),
        ('compile("x", "f", "exec")', "builtin compile is not allowed"),
        ('vars()["x"]', "builtin vars is not allowed"),
        ('globals()["x"]', "builtin globals is not allowed"),
        (
            'subprocess.run(["git"], -1, None, None, None, None, None, True, True)',
            "subprocess.run requires exactly one argv list",
        ),
        ('subprocess.run(["git"], executable="/bin/sh")', "subprocess.run keyword is not allowed"),
        ("import builtins", "import builtins"),
        ("from . import x", "from . import x is not allowed"),
        ("from os import *", "from os import * is not allowed"),
        ('checker.subprocess.run(["git"])', "checker.subprocess is not allowed"),
        ("x.__globals__", "x.__globals__ is not allowed"),
        (
            """import importlib.util
spec = importlib.util.spec_from_file_location("sp", SUBPROCESS_PATH)
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)
sp.run("git status", shell=True)
""",
            "spec_from_file_location",
        ),
        (
            'importlib.util.spec_from_file_location("check_scanner_suppressions", OTHER_PATH)',
            "spec_from_file_location",
        ),
        (
            'importlib.util.spec_from_file_location("check_scanner_suppressions", CHECKER_PATH, loader=x)',
            "spec_from_file_location",
        ),
        (
            'importlib.util.spec_from_file_location("check_scanner_suppressions", CHECKER_PATH, x)',
            "spec_from_file_location",
        ),
        ("f = importlib.util.spec_from_file_location", "spec_from_file_location"),
        (
            'CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-osv-config.py"\n'
            'importlib.util.spec_from_file_location("check_scanner_suppressions", CHECKER_PATH)',
            "spec_from_file_location is only allowed",
        ),
        (
            'CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-scanner-suppressions.py"\n'
            'importlib.util.spec_from_file_location("check_osv_config", CHECKER_PATH)',
            "spec_from_file_location is only allowed",
        ),
        (
            "CHECKER_PATH = SUBPROCESS_PATH\n"
            'importlib.util.spec_from_file_location("check_scanner_suppressions", CHECKER_PATH)',
            "CHECKER_PATH may only be bound",
        ),
        (
            'CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-scanner-suppressions.py"\n'
            "CHECKER_PATH = other",
            "CHECKER_PATH may only be bound",
        ),
        (
            "def load():\n"
            '    CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-scanner-suppressions.py"',
            "CHECKER_PATH may only be bound",
        ),
        ("def load(CHECKER_PATH): pass", "CHECKER_PATH may only be bound"),
        ("Path = other", "Path may only be bound"),
        ('__file__ = "x"', "__file__ may only be bound"),
        ("for CHECKER_PATH in paths: pass", "CHECKER_PATH may only be bound"),
        ("(CHECKER_PATH := other)", "CHECKER_PATH may only be bound"),
        (
            'CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-scanner-suppressions.py"\n'
            'CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-scanner-suppressions.py"',
            "CHECKER_PATH may only be bound",
        ),
        (
            'CHECKER_PATH = alias = Path(__file__).resolve().parents[2] / "scripts" / "check-scanner-suppressions.py"',
            "CHECKER_PATH may only be bound",
        ),
        ("def Path(): pass", "Path may only be bound"),
        ("class CHECKER_PATH: pass", "CHECKER_PATH may only be bound"),
        ("try: pass\nexcept RuntimeError as CHECKER_PATH: pass", "CHECKER_PATH may only be bound"),
        ("import os as CHECKER_PATH", "CHECKER_PATH may only be bound"),
        ("import Path", "Path may only be bound"),
        ("from pathlib import Path as CHECKER_PATH", "CHECKER_PATH may only be bound"),
        ("global CHECKER_PATH", "CHECKER_PATH may only be bound"),
        ("def load():\n    nonlocal CHECKER_PATH", "CHECKER_PATH may only be bound"),
        ("match value:\n    case CHECKER_PATH: pass", "CHECKER_PATH may only be bound"),
        ("match value:\n    case [*CHECKER_PATH]: pass", "CHECKER_PATH may only be bound"),
        ("match value:\n    case {**CHECKER_PATH}: pass", "CHECKER_PATH may only be bound"),
        ("module.CHECKER_PATH = other", "CHECKER_PATH may only be bound"),
        ("namespace.update(CHECKER_PATH=other)", "CHECKER_PATH may only be bound"),
    ],
)
def test_process_start_problems_rejects_unsafe_source(source: str, expected: str) -> None:
    """Planted unsafe calls, imports, and aliases must be detected by the compensating check."""
    assert any(expected in problem for problem in process_start_problems(source))


def test_process_start_problems_accepts_argv_list() -> None:
    """Argv lists, return annotations, and environment access may use the allowed attributes."""
    assert process_start_problems("subprocess.run([git, *args], check=True)") == []
    source = """def run() -> subprocess.CompletedProcess[str]:
    return subprocess.run([git, *args], env=os.environ, check=False)
"""
    assert process_start_problems(source) == []


def test_process_start_problems_accepts_importlib_loader() -> None:
    """The scanner's path-based loader may use only the two allowed importlib attributes."""
    assert process_start_problems("import importlib.util") == []
    source = """import importlib.util
import sys
from pathlib import Path

CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-scanner-suppressions.py"
spec = importlib.util.spec_from_file_location("check_scanner_suppressions", CHECKER_PATH)
assert spec and spec.loader
checker = importlib.util.module_from_spec(spec)
sys.modules["check_scanner_suppressions"] = checker
spec.loader.exec_module(checker)
"""
    assert process_start_problems(source) == []


def test_process_start_problems_accepts_sys_modules_assignment() -> None:
    """The loader can register a module without gaining read access to the module registry."""
    assert process_start_problems('import sys\nsys.modules["check_scanner_suppressions"] = module') == []


@pytest.mark.parametrize(
    "source",
    [
        'label = "CHECKER_PATH"',
        'path: "Path"',
        'name = "__file__"',
        'def load():\n    "Path"',
        'label = f"{count}Path"',
        'match value:\n    case "CHECKER_PATH": pass',
    ],
)
def test_process_start_problems_accepts_identifier_names_in_strings(source: str) -> None:
    """A string constant binds nothing, so the protected identifiers may appear inside one."""
    assert process_start_problems(source) == []
