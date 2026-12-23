"""Configuration constants, privacy redaction, and Windows safety helpers."""

from __future__ import annotations

import getpass
import logging
import os
import platform
import re
import stat
import subprocess
from pathlib import Path

SCHEMA_VERSION = "1.0"
TOOL_VERSION = "0.1.0"

# Microsoft Graph constants (read-only least-privilege delegated access)
MS_GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
MS_GRAPH_ALLOWED_HOST = "graph.microsoft.com"
MS_REQUIRED_SCOPE = "Tasks.Read"
MS_AUTHORITY_CONSUMERS = "https://login.microsoftonline.com/consumers"
MS_AUTHORITY_COMMON = "https://login.microsoftonline.com/common"

# Documented Google Tasks REST v1 limits (used for offline exception reporting)
GOOGLE_TASKS_MAX_TITLE_CHARS = 1024
GOOGLE_TASKS_MAX_NOTES_CHARS = 8192

# Redaction patterns for logs and reports
_BEARER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[A-Za-z0-9\-._~+/]+=*")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_SECRET_KV_RE = re.compile(
    r"(?i)(['\"]?(?:access_token|refresh_token|id_token|client_secret|password|authorization)"
    r"['\"]?\s*[:=]\s*['\"]?)([^'\"\s,&}]+)"
)

_WINDOWS_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def default_data_dir() -> Path:
    """Return an OS-appropriate private directory outside the project workspace."""
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return base / "migrate_todo"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    return base / "migrate_todo"


def find_repo_root(start: Path | None = None) -> Path | None:
    """Best-effort detection of the project root (looks for pyproject.toml or .git)."""
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists() or (candidate / "pyproject.toml").is_file():
            return candidate
    return None


def ensure_not_inside_repo(target: Path, repo_root: Path | None = None) -> None:
    """Refuse writing real exports or state inside the source repository."""
    root = repo_root.resolve() if repo_root is not None else find_repo_root()
    if root is None:
        return
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(root)
    except ValueError:
        return
    raise ValueError(
        f"Refusing to write private data inside repository workspace ({root}). "
        f"Choose an external private directory such as '{default_data_dir() / 'backups'}'."
    )


def redact_secrets(text: str) -> str:
    """Mask bearer tokens, JWTs, and common secret key/value pairs in text."""
    sanitized = _BEARER_RE.sub(r"\1[REDACTED]", text)
    sanitized = _JWT_RE.sub("[REDACTED_JWT]", sanitized)
    sanitized = _SECRET_KV_RE.sub(r"\1[REDACTED]", sanitized)
    return sanitized


def mask_email(value: str | None) -> str:
    """Mask an email or account identifier so logs remain privacy-safe."""
    if not value:
        return "<unknown>"
    if "@" not in value:
        if len(value) <= 6:
            return "***"
        return f"{value[:2]}***{value[-2:]}"
    local, domain = value.split("@", 1)
    prefix = local[0] if local else "*"
    return f"{prefix}***@{domain}"


class RedactingFormatter(logging.Formatter):
    """Logging formatter that scrubs tokens and secrets from formatted log lines."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


def configure_logging(level: int = logging.INFO) -> None:
    """Configure root logger with secret redaction."""
    root = logging.getLogger()
    root.setLevel(level)
    fmt = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not root.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(fmt)
        root.addHandler(stream_handler)
    else:
        for existing in root.handlers:
            existing.setFormatter(fmt)


def safe_dirname(source_id: str, max_length: int = 80) -> str:
    """Convert an opaque API ID into a safe Windows/POSIX directory name segment."""
    cleaned = _WINDOWS_ILLEGAL_CHARS_RE.sub("_", source_id).strip(" .")
    if not cleaned:
        cleaned = "item"
    # Prevent reserved Windows device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9)
    upper = cleaned.upper().split(".", 1)[0]
    if upper in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(COM|LPT)[1-9]", upper):
        cleaned = f"_{cleaned}"
    return cleaned[:max_length]


def build_icacls_command(path: Path, username: str | None = None) -> list[str]:
    """Build the Windows icacls command to restrict a directory to the current user."""
    user = username or os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    principal = f"{domain}\\{user}" if domain and "\\" not in user else user
    return [
        "icacls",
        str(path),
        "/inheritance:r",
        "/grant:r",
        f"{principal}:(OI)(CI)F",
    ]


def harden_directory_permissions(path: Path, dry_run: bool = False) -> tuple[bool, str]:
    """Apply restrictive OS permissions to a private backup or state directory.

    Returns (succeeded, message). Never raises on ACL-tool absence so callers can
    surface a clear warning to the user.
    """
    if platform.system() == "Windows":
        cmd = build_icacls_command(path)
        if dry_run:
            return True, f"DRY-RUN ACL command: {' '.join(cmd)}"
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                check=False,
                capture_output=True,
                text=True,
                shell=False,
            )
        except OSError as exc:
            return False, f"Could not invoke icacls to harden '{path}': {exc}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            return False, f"icacls exited {proc.returncode} for '{path}': {detail}"
        return True, f"Applied user-only ACL to '{path}'."

    if dry_run:
        return True, f"DRY-RUN chmod 0700 {path}"
    try:
        os.chmod(path, 0o700)
    except OSError as exc:
        return False, f"Could not chmod 0700 '{path}': {exc}"
    return True, f"Set POSIX mode 0700 on '{path}'."


def set_files_read_only(root: Path) -> int:
    """Mark all files inside a finalized backup directory read-only."""
    count = 0
    for item in root.rglob("*"):
        if item.is_file():
            current_mode = item.stat().st_mode
            item.chmod(current_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
            count += 1
    return count
