"""Safety guard for destructive DDL operations in Alembic migrations.

Scans pending migration scripts for destructive operations (DROP TABLE,
DROP COLUMN, etc.) and blocks execution unless explicitly allowed via:

- The ``ALLOW_DESTRUCTIVE_DDL`` environment variable (global override), or
- A ``# reli:allow-destructive-ddl`` comment in the migration file itself
  (per-migration opt-in, preferred when data is preserved within the migration).
"""

import ast
import logging
import os
import re
from pathlib import Path

from alembic.script import ScriptDirectory

logger = logging.getLogger(__name__)

# Alembic op.* calls considered destructive
DESTRUCTIVE_OPS = frozenset(
    {
        "drop_table",
        "drop_column",
        "drop_index",
        "drop_constraint",
        "drop_all",
    }
)

# Raw SQL patterns considered destructive (case-insensitive)
_DESTRUCTIVE_SQL_PATTERNS = [
    re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE),
    re.compile(r"\bDROP\s+COLUMN\b", re.IGNORECASE),
    re.compile(r"\bALTER\s+TABLE\s+\S+\s+DROP\b", re.IGNORECASE),
    re.compile(r"\bTRUNCATE\b", re.IGNORECASE),
    re.compile(r"\bDELETE\s+FROM\b", re.IGNORECASE),
]

# Per-migration opt-in marker.  Add this comment to a migration file to
# acknowledge that the destructive operations are intentional and data has
# been preserved (e.g. migrated to another table before the column drop).
_ALLOW_MARKER = "# reli:allow-destructive-ddl"


class DestructiveDDLFound(RuntimeError):
    """Raised when a migration contains destructive DDL without explicit opt-in."""


def _extract_sql_text(node: ast.expr) -> str | None:
    """Return SQL text from a string literal, f-string, or text()/sa.text() call."""
    cur: ast.expr = node
    while isinstance(cur, ast.Call):
        if (isinstance(cur.func, ast.Name) and cur.func.id == "text") or (
            isinstance(cur.func, ast.Attribute) and cur.func.attr == "text"
        ):
            if cur.args:
                node = cur.args[0]
            else:
                text_kw = next((kw.value for kw in cur.keywords if kw.arg == "text"), None)
                if text_kw is None:
                    return None
                node = text_kw
            break
        if isinstance(cur.func, ast.Attribute):
            cur = cur.func.value
        else:
            break

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value

    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "{...}"
            for part in node.values
        )

    return None


def _find_destructive_ops_in_source(source: str) -> list[str]:
    """Parse Python source and return destructive op.* calls found in upgrade()."""
    findings: list[str] = []

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return findings

    for node in ast.walk(tree):
        # Look for function defs named "upgrade"
        if isinstance(node, ast.FunctionDef) and node.name == "upgrade":
            for child in ast.walk(node):
                # op.drop_table(...), op.drop_column(...), etc.
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr in DESTRUCTIVE_OPS
                ):
                    args_repr = ""
                    if child.args:
                        first = child.args[0]
                        if isinstance(first, ast.Constant) and isinstance(first.value, str):
                            args_repr = f"('{first.value}'...)"
                    findings.append(f"op.{child.func.attr}{args_repr}")

                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "execute"
                    and child.args
                ):
                    sql = _extract_sql_text(child.args[0])
                    if sql is not None:
                        for pattern in _DESTRUCTIVE_SQL_PATTERNS:
                            if pattern.search(sql):
                                findings.append(f"op.execute() with: {sql[:80]}")
                                break

    return findings


def check_pending_migrations(
    script_dir: ScriptDirectory,
    current_heads: set[str],
) -> None:
    """Check pending migrations for destructive DDL.

    Args:
        script_dir: Alembic ScriptDirectory instance.
        current_heads: Set of current revision IDs in the database.

    Raises:
        DestructiveDDLFound: If destructive DDL is found and
            ALLOW_DESTRUCTIVE_DDL is not set.
    """
    if os.environ.get("ALLOW_DESTRUCTIVE_DDL", "").lower() in ("1", "true", "yes"):
        return

    applied = {rev.revision for rev in script_dir.iterate_revisions(tuple(current_heads), "base")}

    all_findings: dict[str, list[str]] = {}

    for rev_script in script_dir.walk_revisions():
        rev_id = rev_script.revision
        if rev_id in applied:
            continue

        source_path = Path(rev_script.path) if rev_script.path else None
        if source_path is None or not source_path.exists():
            continue

        source = source_path.read_text()
        # Per-migration opt-in: skip safety check if the migration explicitly
        # acknowledges the destructive operation.
        if _ALLOW_MARKER in source:
            logger.info(
                "Skipping destructive DDL check for %s — per-migration opt-in marker present",
                rev_id,
            )
            continue
        findings = _find_destructive_ops_in_source(source)

        if findings:
            label = f"{rev_id} ({rev_script.doc or 'no description'})"
            all_findings[label] = findings

    if not all_findings:
        return

    lines = [
        "Destructive DDL detected in pending migrations!",
        "",
        "The following migrations contain operations that could destroy data:",
        "",
    ]
    for label, ops in all_findings.items():
        lines.append(f"  {label}:")
        for op in ops:
            lines.append(f"    - {op}")
    lines.extend(
        [
            "",
            "To apply these migrations, set the environment variable:",
            "  ALLOW_DESTRUCTIVE_DDL=true alembic upgrade head",
            "",
            "Or add the following comment to the migration file to opt-in per-migration",
            "(only after verifying data is preserved):",
            "  # reli:allow-destructive-ddl",
            "",
            "Or from Python (global override):",
            '  os.environ["ALLOW_DESTRUCTIVE_DDL"] = "true"',
        ]
    )

    raise DestructiveDDLFound("\n".join(lines))
