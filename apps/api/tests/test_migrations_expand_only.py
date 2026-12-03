"""Expand-only migrations (01-foundation §3.5, 00-overview §4.8).

During a rolling update old pods run against the new schema. From 0019 on, a
revision's ``upgrade()`` may only add things; a drop, rename, type change or NOT
NULL tightening is a *contract* migration that ships a release after the code
stopped using the object, and says so in its docstring with a ``Contract:`` line.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"
FIRST_CHECKED = 19  # 0019_ha_foundation; older revisions predate the rule

_ALWAYS_CONTRACT = {"drop_table", "drop_column", "rename_table", "drop_constraint"}
_TIGHTENING_KW = {"new_column_name", "type_"}


def contract_ops(source: str) -> list[str]:
    """The contract operations inside ``upgrade()``, unless the module docstring
    carries a ``Contract:`` line."""
    tree = ast.parse(source)
    doc = ast.get_docstring(tree) or ""
    if any(line.strip().startswith("Contract:") for line in doc.splitlines()):
        return []
    found: list[str] = []
    for fn in tree.body:
        if not (isinstance(fn, ast.FunctionDef) and fn.name == "upgrade"):
            continue
        for node in ast.walk(fn):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            name = node.func.attr
            if name in _ALWAYS_CONTRACT:
                found.append(f"{name} (line {node.lineno})")
            elif name == "alter_column":
                for kw in node.keywords:
                    tightens = kw.arg == "nullable" and (
                        isinstance(kw.value, ast.Constant) and kw.value.value is False
                    )
                    if tightens or kw.arg in _TIGHTENING_KW:
                        found.append(f"alter_column({kw.arg}=...) (line {node.lineno})")
            elif (
                name == "execute"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                sql = node.args[0].value.upper()
                if "DROP " in sql or " RENAME " in sql:
                    found.append(f"execute(DROP/RENAME ...) (line {node.lineno})")
    return found


def _checked_revisions() -> list[Path]:
    return [
        p
        for p in sorted(VERSIONS.glob("*.py"))
        if p.name[:4].isdigit() and int(p.name[:4]) >= FIRST_CHECKED
    ]


@pytest.mark.parametrize(
    "snippet",
    [
        "def upgrade():\n    op.drop_column('jobs', 'title')\n",
        "def upgrade():\n    op.drop_table('jobs')\n",
        "def upgrade():\n    op.rename_table('jobs', 'jobs2')\n",
        "def upgrade():\n    op.alter_column('jobs', 'title', nullable=False)\n",
        "def upgrade():\n    op.alter_column('jobs', 'title', new_column_name='name')\n",
        "def upgrade():\n    with op.batch_alter_table('jobs') as b:\n"
        "        b.alter_column('title', type_=sa.Text())\n",
        "def upgrade():\n    op.execute('ALTER TABLE jobs DROP COLUMN title')\n",
    ],
)
def test_contract_operations_are_flagged(snippet: str) -> None:
    """Each of these breaks an old pod that still reads or writes the object."""
    assert contract_ops('"""rev"""\n' + snippet)


def test_expand_and_marked_contract_pass() -> None:
    expand = (
        '"""rev"""\n'
        "def upgrade():\n"
        "    op.add_column('jobs', sa.Column('x', sa.Integer(), nullable=True))\n"
        "    op.alter_column('jobs', 'title', nullable=True)\n"
        "def downgrade():\n"
        "    op.drop_column('jobs', 'x')\n"  # downgrade may drop what upgrade added
    )
    assert contract_ops(expand) == []
    marked = (
        '"""rev\n\nContract: jobs.title unused since 2027.02\n"""\n'
        "def upgrade():\n    op.drop_column('jobs', 'title')\n"
    )
    assert contract_ops(marked) == []


def test_migrations_expand_only() -> None:
    """Every revision from 0019 on is expand-only or declares itself a contract."""
    offenders = {p.name: ops for p in _checked_revisions() if (ops := contract_ops(p.read_text()))}
    assert offenders == {}, (
        "contract operations in an expand migration (old pods still use these objects); "
        "ship them a release later with a 'Contract: <object> unused since <release>' "
        f"docstring line: {offenders}"
    )
