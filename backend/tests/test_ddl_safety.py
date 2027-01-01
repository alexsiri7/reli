"""Tests for the destructive DDL safety guard in Alembic migrations."""

import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory

from backend.alembic.safety import (
    DestructiveDDLFound,
    _find_destructive_ops_in_source,
    check_pending_migrations,
)


class TestFindDestructiveOps:
    """Test AST-based detection of destructive operations."""

    def test_detects_drop_table(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.drop_table('users')
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 1
        assert "drop_table" in findings[0]
        assert "users" in findings[0]

    def test_detects_drop_column(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.drop_column('users', 'email')
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 1
        assert "drop_column" in findings[0]

    def test_detects_drop_index(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.drop_index('ix_users_email', table_name='users')
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 1
        assert "drop_index" in findings[0]

    def test_detects_drop_constraint(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.drop_constraint('uq_users_email', 'users')
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 1
        assert "drop_constraint" in findings[0]

    def test_detects_execute_drop_table_sql(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.execute("DROP TABLE users")
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 1
        assert "DROP TABLE" in findings[0]

    def test_detects_execute_truncate_sql(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.execute("TRUNCATE TABLE users")
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 1
        assert "TRUNCATE" in findings[0]

    def test_detects_execute_delete_from_sql(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.execute("DELETE FROM users WHERE active = false")
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 1
        assert "DELETE FROM" in findings[0]

    @pytest.mark.parametrize(
        "statement",
        [
            'op.execute(text("DROP TABLE things"))',
            'op.execute(sa.text("DROP TABLE things"))',
            'op.execute(sa.text("DELETE FROM things"))',
            'op.execute(f"DROP TABLE {table}")',
            'op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")',
            'op.execute(sa.text(f"DROP TABLE {table}"))',
            'op.execute(text(f"TRUNCATE {table}"))',
        ],
    )
    def test_detects_destructive_sql_in_text_and_fstrings(self, statement):
        source = textwrap.dedent(f"""\
            from alembic import op
            import sqlalchemy as sa
            from sqlalchemy import text

            def upgrade():
                {statement}
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 1

    @pytest.mark.parametrize(
        "statement",
        [
            'op.execute(text("SELECT 1"))',
            'op.execute(sa.text("UPDATE things SET active = true"))',
            'op.execute(f"CREATE INDEX ix_{col} ON {table} ({col})")',
            'op.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")',
            'op.execute(sa.text(f"SELECT {truncate} FROM {table}"))',
        ],
    )
    def test_ignores_safe_sql_in_text_and_fstrings(self, statement):
        source = textwrap.dedent(f"""\
            from alembic import op
            import sqlalchemy as sa
            from sqlalchemy import text

            def upgrade():
                {statement}
        """)
        findings = _find_destructive_ops_in_source(source)
        assert findings == []

    def test_detects_multiple_destructive_ops(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.drop_column('users', 'old_field')
                op.drop_table('deprecated_table')
        """)
        findings = _find_destructive_ops_in_source(source)
        assert len(findings) == 2

    def test_ignores_safe_operations(self):
        source = textwrap.dedent("""\
            from alembic import op
            import sqlalchemy as sa

            def upgrade():
                op.create_table('new_table',
                    sa.Column('id', sa.Integer(), primary_key=True),
                )
                op.add_column('users', sa.Column('bio', sa.Text()))
                op.create_index('ix_users_bio', 'users', ['bio'])
        """)
        findings = _find_destructive_ops_in_source(source)
        assert findings == []

    def test_ignores_downgrade_function(self):
        source = textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.create_table('new_table')

            def downgrade():
                op.drop_table('new_table')
        """)
        findings = _find_destructive_ops_in_source(source)
        assert findings == []

    def test_handles_syntax_error(self):
        source = "this is not valid python {{{"
        findings = _find_destructive_ops_in_source(source)
        assert findings == []

    def test_handles_empty_source(self):
        findings = _find_destructive_ops_in_source("")
        assert findings == []


class TestCheckPendingMigrations:
    """Integration-style tests using a mock ScriptDirectory."""

    @pytest.mark.parametrize("value", ["true", "TRUE", "True", "1", "yes", "YES"])
    def test_env_var_override_allows_a_destructive_migration(self, tmp_path, monkeypatch, value):
        """ALLOW_DESTRUCTIVE_DDL lets through a migration that is refused without it, in any case."""
        migration_file = tmp_path / "abc123_drop_users.py"
        migration_file.write_text(
            textwrap.dedent("""\
            from alembic import op

            def upgrade():
                op.drop_table('users')
        """)
        )

        mock_rev = MagicMock()
        mock_rev.revision = "abc123"
        mock_rev.doc = "drop users"
        mock_rev.path = str(migration_file)

        mock_script_dir = MagicMock()
        mock_script_dir.walk_revisions.return_value = [mock_rev]

        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)
        with pytest.raises(DestructiveDDLFound):
            check_pending_migrations(mock_script_dir, current_heads=set())

        monkeypatch.setenv("ALLOW_DESTRUCTIVE_DDL", value)

        # Should not raise
        check_pending_migrations(mock_script_dir, current_heads=set())

    def test_blocks_destructive_migration(self, tmp_path, monkeypatch):
        """A pending migration with drop_table should raise."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        # Create a fake migration file
        versions_dir = tmp_path / "versions"
        versions_dir.mkdir()
        migration_file = versions_dir / "abc123_drop_users.py"
        migration_file.write_text(
            textwrap.dedent("""\
            revision = 'abc123'
            down_revision = None

            from alembic import op

            def upgrade():
                op.drop_table('users')

            def downgrade():
                op.create_table('users')
        """)
        )

        # Mock script directory
        mock_rev = MagicMock()
        mock_rev.revision = "abc123"
        mock_rev.doc = "drop users"
        mock_rev.path = str(migration_file)

        mock_script_dir = MagicMock()
        mock_script_dir.walk_revisions.return_value = [mock_rev]
        mock_script_dir.get_heads.return_value = ("abc123",)

        with pytest.raises(DestructiveDDLFound) as exc_info:
            check_pending_migrations(mock_script_dir, current_heads=set())

        error_msg = str(exc_info.value)
        assert "drop_table" in error_msg
        assert "ALLOW_DESTRUCTIVE_DDL" in error_msg
        assert "reli:allow-destructive-ddl" in error_msg

    def test_passes_safe_migration(self, tmp_path, monkeypatch):
        """A pending migration with only safe ops should pass."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        versions_dir = tmp_path / "versions"
        versions_dir.mkdir()
        migration_file = versions_dir / "def456_add_column.py"
        migration_file.write_text(
            textwrap.dedent("""\
            revision = 'def456'
            down_revision = None

            from alembic import op
            import sqlalchemy as sa

            def upgrade():
                op.add_column('users', sa.Column('bio', sa.Text()))

            def downgrade():
                op.drop_column('users', 'bio')
        """)
        )

        mock_rev = MagicMock()
        mock_rev.revision = "def456"
        mock_rev.doc = "add column"
        mock_rev.path = str(migration_file)

        mock_script_dir = MagicMock()
        mock_script_dir.walk_revisions.return_value = [mock_rev]
        mock_script_dir.get_heads.return_value = ("def456",)

        # Should not raise
        check_pending_migrations(mock_script_dir, current_heads=set())

    def test_skips_already_applied(self, tmp_path, monkeypatch):
        """Already-applied revisions should be skipped."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        versions_dir = tmp_path / "versions"
        versions_dir.mkdir()
        migration_file = versions_dir / "abc123_drop_users.py"
        migration_file.write_text(
            textwrap.dedent("""\
            revision = 'abc123'
            down_revision = None

            from alembic import op

            def upgrade():
                op.drop_table('users')

            def downgrade():
                pass
        """)
        )

        mock_rev = MagicMock()
        mock_rev.revision = "abc123"
        mock_rev.doc = "drop users"
        mock_rev.path = str(migration_file)

        mock_script_dir = MagicMock()
        mock_script_dir.walk_revisions.return_value = [mock_rev]

        # abc123 is already applied — should not raise
        check_pending_migrations(mock_script_dir, current_heads={"abc123"})

    def test_passes_merge_migration(self, tmp_path, monkeypatch):
        """A merge migration (empty upgrade/downgrade) should pass the DDL safety check."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        versions_dir = tmp_path / "versions"
        versions_dir.mkdir()
        migration_file = versions_dir / "1a2b3c4d5e6f_merge_heads.py"
        migration_file.write_text(
            textwrap.dedent("""\
            revision = '1a2b3c4d5e6f'
            down_revision = ('h2i3j4k5l6m7', 'l6m7n8o9p0q1')

            def upgrade() -> None:
                pass

            def downgrade() -> None:
                pass
        """)
        )

        mock_rev = MagicMock()
        mock_rev.revision = "1a2b3c4d5e6f"
        mock_rev.doc = "merge heads"
        mock_rev.path = str(migration_file)

        mock_script_dir = MagicMock()
        mock_script_dir.walk_revisions.return_value = [mock_rev]
        mock_script_dir.get_heads.return_value = ("1a2b3c4d5e6f",)

        # Should not raise — empty upgrade body has no destructive ops
        check_pending_migrations(mock_script_dir, current_heads=set())

    def test_allows_migration_with_per_migration_marker(self, tmp_path, monkeypatch):
        """Migration with # reli:allow-destructive-ddl marker bypasses the safety check."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        versions_dir = tmp_path / "versions"
        versions_dir.mkdir()
        migration_file = versions_dir / "ghi789_drop_col.py"
        migration_file.write_text(
            textwrap.dedent("""\
            # reli:allow-destructive-ddl — data migrated before this drop

            revision = 'ghi789'
            down_revision = None

            from alembic import op

            def upgrade():
                op.drop_column('things', 'parent_id')

            def downgrade():
                pass
        """)
        )

        mock_rev = MagicMock()
        mock_rev.revision = "ghi789"
        mock_rev.doc = "drop parent_id"
        mock_rev.path = str(migration_file)

        mock_script_dir = MagicMock()
        mock_script_dir.walk_revisions.return_value = [mock_rev]

        # Should NOT raise — marker opts this migration out of the safety check
        check_pending_migrations(mock_script_dir, current_heads=set())

    @pytest.mark.parametrize(
        "statement",
        [
            'op.execute(sa.text("DROP TABLE things"))',
            'op.execute(f"DROP TABLE {table}")',
        ],
    )
    def test_blocks_wrapped_and_fstring_destructive_migration(self, tmp_path, monkeypatch, statement):
        """Wrapped text() and f-string destructive SQL are refused without an opt-in."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        migration_file = tmp_path / "abc123_drop_things.py"
        migration_file.write_text(
            textwrap.dedent(f"""\
            from alembic import op
            import sqlalchemy as sa

            def upgrade():
                table = "things"
                {statement}
        """)
        )

        mock_rev = MagicMock()
        mock_rev.revision = "abc123"
        mock_rev.doc = "drop things"
        mock_rev.path = str(migration_file)

        mock_script_dir = MagicMock()
        mock_script_dir.walk_revisions.return_value = [mock_rev]

        with pytest.raises(DestructiveDDLFound):
            check_pending_migrations(mock_script_dir, current_heads=set())

    def test_existing_repository_migrations_pass(self, monkeypatch):
        """Every committed migration passes the safety check without ALLOW_DESTRUCTIVE_DDL."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        repo_root = Path(__file__).resolve().parents[2]
        script_dir = ScriptDirectory.from_config(AlembicConfig(str(repo_root / "alembic.ini")))

        check_pending_migrations(script_dir, current_heads=set())
