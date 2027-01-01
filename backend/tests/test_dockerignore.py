"""What the Docker build context must keep out (#1706, #1994).

``COPY backend/ ./backend/`` takes whatever the working tree holds, so anything ``.dockerignore``
does not exclude reaches the image. This covers both the legacy data stores and exports
``.gitignore`` hides from the repository (kept in step with ``.gitignore``'s legacy-data blocks)
and ``backend/tests/``, which is not needed at runtime.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LEGACY_BLOCK_HEADERS = ("# Legacy data", "# Graph exports and database dumps")


def _dockerignore_rules() -> list[str]:
    return [
        line.strip()
        for line in (REPO_ROOT / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _legacy_gitignore_patterns() -> list[str]:
    patterns = []
    for block in (REPO_ROOT / ".gitignore").read_text().split("\n\n"):
        lines = block.strip().splitlines()
        if lines and lines[0].startswith(LEGACY_BLOCK_HEADERS):
            patterns += [line for line in lines if line and not line.startswith("#")]
    return patterns


def test_the_legacy_blocks_are_found():
    assert "*.db" in _legacy_gitignore_patterns()
    assert "*.sql.gz" in _legacy_gitignore_patterns()


def _at_any_depth(gitignore_pattern: str) -> str:
    """The .dockerignore form of a pattern: a slash-free one there matches the context root only.

    A rooted path such as ``backend/chroma_db/`` is covered by its last segment at any depth.
    """
    directory = "/" if gitignore_pattern.endswith("/") else ""
    return "**/" + gitignore_pattern.rstrip("/").rsplit("/", 1)[-1] + directory


def test_dockerignore_excludes_every_legacy_pattern_at_any_depth():
    dockerignore = set(_dockerignore_rules())
    missing = [p for p in _legacy_gitignore_patterns() if _at_any_depth(p) not in dockerignore]
    assert not missing, f".dockerignore does not exclude {missing} at any depth"


def test_dockerignore_excludes_backend_tests():
    """``COPY backend/ ./backend/`` must not ship the test suite in the image (#1994)."""
    assert {"backend/tests/", "backend/tests"} & set(_dockerignore_rules()), (
        ".dockerignore does not exclude backend/tests/"
    )
