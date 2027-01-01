"""Tests for the destructive DDL safety guard in Alembic migrations."""

import textwrap
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from alembic.script.revision import ResolutionError

from backend.alembic.safety import (
    DestructiveDDLFound,
    _find_destructive_ops_in_source,
    check_pending_migrations,
)


def _make_script_dir(tmp_path: Path, revisions: dict[str, str]) -> ScriptDirectory:
    versions_dir = tmp_path / "versions"
    versions_dir.mkdir(exist_ok=True)
    for filename, content in revisions.items():
        (versions_dir / filename).write_text(textwrap.dedent(content))
    return ScriptDirectory(str(tmp_path))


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
            'op.execute(sa.text(text="DROP TABLE things"))',
            'op.execute(sa.text("DELETE FROM things WHERE id = :id").bindparams(id=1))',
            'op.execute(sa.text("DROP TABLE things").execution_options(autocommit=True))',
            'op.execute(text(text="DROP TABLE things").bindparams(id=1).execution_options(autocommit=True))',
            'op.execute(f"DROP TABLE {table}")',
            'op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")',
            'op.execute(sa.text(f"DROP TABLE {table}"))',
            'op.execute(text(f"TRUNCATE {table}"))',
            'op.execute(sa.text(f"DELETE FROM {table} WHERE id = :id").bindparams(id=1))',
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
            'op.execute(sa.text(text="SELECT 1"))',
            'op.execute(sa.text("SELECT 1 FROM things WHERE id = :id").bindparams(id=1))',
            'op.execute(sa.text("UPDATE things SET active = true").execution_options(autocommit=True))',
            'op.execute(text("SELECT 1").bindparams(text="DROP TABLE things"))',
            'op.execute(f"CREATE INDEX ix_{col} ON {table} ({col})")',
            'op.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")',
            'op.execute(sa.text(f"SELECT {truncate} FROM {table}"))',
            'op.execute(sa.text(f"SELECT {truncate} FROM {table} WHERE id = :id").bindparams(id=1))',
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
    """Tests for check_pending_migrations against real Alembic ScriptDirectory graphs."""

    @pytest.mark.parametrize("value", ["true", "TRUE", "True", "1", "yes", "YES"])
    def test_env_var_override_allows_a_destructive_migration(self, tmp_path, monkeypatch, value):
        """ALLOW_DESTRUCTIVE_DDL lets through a migration that is refused without it, in any case."""
        script_dir = _make_script_dir(
            tmp_path,
            {
                "abc123_drop_users.py": """\
                    revision = 'abc123'
                    down_revision = None

                    from alembic import op

                    def upgrade():
                        op.drop_table('users')
                """,
            },
        )

        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)
        with pytest.raises(DestructiveDDLFound):
            check_pending_migrations(script_dir, current_heads=set())

        monkeypatch.setenv("ALLOW_DESTRUCTIVE_DDL", value)

        # Should not raise
        check_pending_migrations(script_dir, current_heads=set())

    def test_blocks_destructive_migration(self, tmp_path, monkeypatch):
        """A pending migration with drop_table should raise."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "abc123_drop_users.py": """\
                    revision = 'abc123'
                    down_revision = None

                    from alembic import op

                    def upgrade():
                        op.drop_table('users')

                    def downgrade():
                        op.create_table('users')
                """,
            },
        )

        with pytest.raises(DestructiveDDLFound) as exc_info:
            check_pending_migrations(script_dir, current_heads=set())

        error_msg = str(exc_info.value)
        assert "drop_table" in error_msg
        assert "ALLOW_DESTRUCTIVE_DDL" in error_msg
        assert "reli:allow-destructive-ddl" in error_msg

    def test_passes_safe_migration(self, tmp_path, monkeypatch):
        """A pending migration with only safe ops should pass."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "def456_add_column.py": """\
                    revision = 'def456'
                    down_revision = None

                    from alembic import op
                    import sqlalchemy as sa

                    def upgrade():
                        op.add_column('users', sa.Column('bio', sa.Text()))

                    def downgrade():
                        op.drop_column('users', 'bio')
                """,
            },
        )

        check_pending_migrations(script_dir, current_heads=set())

    def test_skips_already_applied(self, tmp_path, monkeypatch):
        """Already-applied head revisions should be skipped."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "abc123_drop_users.py": """\
                    revision = 'abc123'
                    down_revision = None

                    from alembic import op

                    def upgrade():
                        op.drop_table('users')

                    def downgrade():
                        pass
                """,
            },
        )

        check_pending_migrations(script_dir, current_heads={"abc123"})

    def test_skips_applied_destructive_ancestor(self, tmp_path, monkeypatch):
        """Applied ancestors of the current head are not scanned, while a fresh DB scans every revision."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "01_drop_users.py": """\
                    revision = 'rev_a'
                    down_revision = None

                    from alembic import op

                    def upgrade():
                        op.drop_table('users')
                """,
                "02_add_bio.py": """\
                    revision = 'rev_b'
                    down_revision = 'rev_a'

                    from alembic import op
                    import sqlalchemy as sa

                    def upgrade():
                        op.add_column('things', sa.Column('bio', sa.Text()))
                """,
                "03_add_index.py": """\
                    revision = 'rev_c'
                    down_revision = 'rev_b'

                    from alembic import op

                    def upgrade():
                        op.create_index('ix_things_bio', 'things', ['bio'])
                """,
            },
        )

        # Fresh DB scans every revision, including rev_a.
        with pytest.raises(DestructiveDDLFound):
            check_pending_migrations(script_dir, current_heads=set())

        # Partly migrated past rev_a (with safe rev_c pending): rev_a is already applied.
        check_pending_migrations(script_dir, current_heads={"rev_b"})

        # Fully migrated at head: rev_a is two steps below head and already applied.
        check_pending_migrations(script_dir, current_heads={"rev_c"})

    def test_blocks_unapplied_destructive_revision_on_partly_migrated_db(self, tmp_path, monkeypatch):
        """An unapplied unmarked destructive revision is refused without re-reporting applied ancestors."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "01_old_drop.py": """\
                    revision = 'rev_a'
                    down_revision = None

                    from alembic import op

                    def upgrade():
                        op.drop_table('legacy_table')
                """,
                "02_safe_middle.py": """\
                    revision = 'rev_b'
                    down_revision = 'rev_a'

                    from alembic import op
                    import sqlalchemy as sa

                    def upgrade():
                        op.add_column('things', sa.Column('bio', sa.Text()))
                """,
                "03_pending_drop.py": """\
                    revision = 'rev_c'
                    down_revision = 'rev_b'

                    from alembic import op

                    def upgrade():
                        op.drop_column('things', 'obsolete')
                """,
            },
        )

        with pytest.raises(DestructiveDDLFound) as exc_info:
            check_pending_migrations(script_dir, current_heads={"rev_b"})

        error_msg = str(exc_info.value)
        assert "rev_c" in error_msg
        assert "rev_a" not in error_msg

    def test_merge_graph_skips_applied_branch_ancestors_and_scans_unapplied_branch(self, tmp_path, monkeypatch):
        """A merge head marks both branches applied; being on one branch still scans the unapplied sibling."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "01_base.py": """\
                    revision = 'rev_base'
                    down_revision = None

                    def upgrade():
                        pass
                """,
                "02_branch_a_destructive.py": """\
                    revision = 'rev_branch_a'
                    down_revision = 'rev_base'

                    from alembic import op

                    def upgrade():
                        op.drop_table('old_branch_table')
                """,
                "03_branch_b_safe.py": """\
                    revision = 'rev_branch_b'
                    down_revision = 'rev_base'

                    def upgrade():
                        pass
                """,
                "04_merge.py": """\
                    revision = 'rev_merge'
                    down_revision = ('rev_branch_a', 'rev_branch_b')

                    def upgrade():
                        pass
                """,
                "05_after_merge.py": """\
                    revision = 'rev_top'
                    down_revision = 'rev_merge'

                    def upgrade():
                        pass
                """,
            },
        )

        # Only branch B is applied: branch A is not an ancestor of rev_branch_b and must still be refused.
        with pytest.raises(DestructiveDDLFound) as exc_info:
            check_pending_migrations(script_dir, current_heads={"rev_branch_b"})
        assert "rev_branch_a" in str(exc_info.value)

        # Merge is applied: both branches are ancestors of rev_merge, and rev_top is safe.
        check_pending_migrations(script_dir, current_heads={"rev_merge"})

    def test_unknown_current_head_raises_resolution_error(self, tmp_path, monkeypatch):
        """An unknown recorded revision fails resolution rather than allowing pending migrations through."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "01_destructive.py": """\
                    revision = 'abc12345'
                    down_revision = None

                    from alembic import op

                    def upgrade():
                        op.drop_table('users')
                """,
                "02_safe.py": """\
                    revision = 'def67890'
                    down_revision = 'abc12345'

                    def upgrade():
                        pass
                """,
            },
        )

        with pytest.raises(ResolutionError):
            check_pending_migrations(script_dir, current_heads={"pre_v4_rev"})

    def test_passes_merge_migration(self, tmp_path, monkeypatch):
        """A merge migration (empty upgrade/downgrade) should pass the DDL safety check."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "h2i3j4k5l6m7_branch_a.py": """\
                    revision = 'h2i3j4k5l6m7'
                    down_revision = None

                    def upgrade() -> None:
                        pass
                """,
                "l6m7n8o9p0q1_branch_b.py": """\
                    revision = 'l6m7n8o9p0q1'
                    down_revision = None

                    def upgrade() -> None:
                        pass
                """,
                "1a2b3c4d5e6f_merge_heads.py": """\
                    revision = '1a2b3c4d5e6f'
                    down_revision = ('h2i3j4k5l6m7', 'l6m7n8o9p0q1')

                    def upgrade() -> None:
                        pass

                    def downgrade() -> None:
                        pass
                """,
            },
        )

        check_pending_migrations(script_dir, current_heads=set())

    def test_allows_migration_with_per_migration_marker(self, tmp_path, monkeypatch):
        """Migration with # reli:allow-destructive-ddl marker bypasses the safety check."""
        monkeypatch.delenv("ALLOW_DESTRUCTIVE_DDL", raising=False)

        script_dir = _make_script_dir(
            tmp_path,
            {
                "ghi789_drop_col.py": """\
                    # reli:allow-destructive-ddl — data migrated before this drop

                    revision = 'ghi789'
                    down_revision = None

                    from alembic import op

                    def upgrade():
                        op.drop_column('things', 'parent_id')

                    def downgrade():
                        pass
                """,
            },
        )

        check_pending_migrations(script_dir, current_heads=set())
