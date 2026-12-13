"""Guard against direct credential references in Python logging and print calls."""

import ast
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_LOG_METHODS = {
    "critical",
    "debug",
    "error",
    "exception",
    "fatal",
    "info",
    "log",
    "warn",
    "warning",
}
_SECRET_NAME = re.compile(
    r"(?:[A-Z0-9]+_)*(?:DATABASE_URL|PASSWORD|API_KEY|PRIVATE_KEY|SECRET_KEY|"
    r"FERNET_KEY|TOKEN|SECRET|WEBHOOK_URL)|EVIDENCE_KEY(?:_[A-Z0-9_]+)?"
)


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _is_output_call(call: ast.Call) -> bool:
    func = call.func
    if _name(func) == "print":
        return True
    if not isinstance(func, ast.Attribute) or func.attr not in _LOG_METHODS:
        return False
    receiver = func.value
    return (
        _name(receiver).lower().endswith(("log", "logger", "logging"))
        or isinstance(receiver, ast.Call)
        and _name(receiver.func) == "getLogger"
    )


def _secret_reference(node: ast.AST) -> str:
    if isinstance(node, ast.expr) and _SECRET_NAME.fullmatch(name := _name(node)):
        return name

    key = None
    if isinstance(node, ast.Subscript) and _name(node.value) == "environ":
        key = node.slice
    elif isinstance(node, ast.Call):
        func = node.func
        if _name(func) == "getenv" and node.args:
            key = node.args[0]
        elif isinstance(func, ast.Attribute) and func.attr == "get":
            if _name(func.value) == "environ" and node.args:
                key = node.args[0]
        elif _name(func) == "getattr" and len(node.args) >= 2:
            key = node.args[1]
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        if _SECRET_NAME.fullmatch(key.value):
            return key.value
    return ""


def _direct_secret_logs(source: str, filename: str = "<test>") -> set[tuple[int, str]]:
    return {
        (call.lineno, secret)
        for call in ast.walk(ast.parse(source, filename=filename))
        if isinstance(call, ast.Call) and _is_output_call(call)
        for arg in [*call.args, *(kw.value for kw in call.keywords)]
        for node in ast.walk(arg)
        if (secret := _secret_reference(node))
    }


@pytest.mark.parametrize(
    ("source", "setting"),
    [
        (
            'logger.info(f"Database URL: {settings.DATABASE_URL[:50]}...")',
            "DATABASE_URL",
        ),
        ('self._log.error("Key: %r", settings.OANDA_API_KEY)', "OANDA_API_KEY"),
        ('print("Key: {}".format(settings.FERNET_KEY))', "FERNET_KEY"),
        ('logging.warning("Token: %s" % os.environ["GITHUB_TOKEN"])', "GITHUB_TOKEN"),
        ('print(os.environ.get("SMTP_PASSWORD"))', "SMTP_PASSWORD"),
        ('print(os.getenv("LINEAR_API_KEY"))', "LINEAR_API_KEY"),
        (
            'print(getattr(settings, "EVIDENCE_KEY_PE").get_secret_value())',
            "EVIDENCE_KEY_PE",
        ),
        (
            'logger.info("config", extra={"value": settings.SLACK_WEBHOOK_URL})',
            "SLACK_WEBHOOK_URL",
        ),
    ],
)
def test_detects_direct_secret_logging(source, setting):
    assert _direct_secret_logs(source) == {(1, setting)}


def test_ignores_non_logging_uses_and_names_in_message_text():
    assert not _direct_secret_logs(
        'logger.warning("DATABASE_URL is not set")\n'
        "create_engine(settings.DATABASE_URL)\n"
        'logger.info("Environment: %s", settings.ENVIRONMENT)\n'
        'logger.info("Token budget: %s", settings.AGENT_QA_MEMORY_MAX_TOKENS)'
    )


def test_no_direct_secret_logging():
    violations = []
    for directory in ("src", "scripts"):
        for path in sorted((_ROOT / directory).rglob("*.py")):
            filename = path.relative_to(_ROOT).as_posix()
            violations.extend(
                f"{filename}:{line}: {setting}"
                for line, setting in sorted(
                    _direct_secret_logs(path.read_text(encoding="utf-8"), filename)
                )
            )
    assert not violations, "Do not log secret settings directly:\n" + "\n".join(
        violations
    )
