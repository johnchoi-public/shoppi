"""let each shop choose which services the intake screen offers, and in what order

- service_types.intake_position: 1..12 = the service is one of the checkboxes on
  step 3 of the intake wizard, in that position; NULL = not on that screen.

Until now that screen showed Diagnosis followed by every active service, by name.
Existing shops keep what they see: the same services get the same order, up to
the 12 the screen now holds. A shop with more than that keeps the first 12, and
the rest stay in the catalog and in the screen's "add another service" list.

The backfill goes through the audit trigger like any other write (as "system",
source "migration"), so each shop's history shows where the positions came from.
It bumps the version of the services it touches, so a change request for one of
them that was still pending is closed as stale when someone tries to approve it.

The CHECK and UNIQUE constraints on the column are added by db/rls.py, which
scripts/migrate.py runs straight after this.

Revision ID: d4e6f8a0b2c3
Revises: c3d5e7f9a1b2
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "d4e6f8a0b2c3"
down_revision = "c3d5e7f9a1b2"
branch_labels = None
depends_on = None

INTAKE_SCREEN_MAX = 12  # as of this revision (shoppi.db.models.INTAKE_SCREEN_MAX)

# Diagnosis first, then by name: what the wizard showed before this change. Hidden
# (inactive) services were never shown. `name` alone can tie, so the row id settles it.
BACKFILL = sa.text("""
    UPDATE service_types s
       SET intake_position = ranked.position
      FROM (SELECT id, row_number() OVER (PARTITION BY shop_id ORDER BY is_diagnosis DESC, name, created_at, id) AS position
              FROM service_types
             WHERE active) AS ranked
     WHERE s.id = ranked.id AND ranked.position <= :max
""")


def backfill(conn) -> int:
    """Give every shop the intake screen it already had. Returns the number of services placed."""
    # The audit trigger refuses writes that don't say who is making them. Transaction-local;
    # put back afterwards so nothing later in this transaction is recorded under it by accident.
    previous = conn.execute(sa.text(
        "SELECT current_setting('app.actor', true), current_setting('app.source', true), current_setting('app.command', true)")).one()
    setting = sa.text("SELECT set_config('app.actor', :actor, true), set_config('app.source', :source, true), set_config('app.command', :command, true)")
    conn.execute(setting, {"actor": "system", "source": "migration", "command": "migrate.intake_screen"})
    placed = conn.execute(BACKFILL, {"max": INTAKE_SCREEN_MAX}).rowcount
    conn.execute(setting, {"actor": previous[0] or "", "source": previous[1] or "", "command": previous[2] or ""})
    return placed


def upgrade() -> None:
    op.add_column("service_types", sa.Column("intake_position", sa.Integer(), nullable=True))
    backfill(op.get_bind())


def downgrade() -> None:
    op.execute("ALTER TABLE service_types DROP CONSTRAINT IF EXISTS uq_service_intake_position")
    op.execute("ALTER TABLE service_types DROP CONSTRAINT IF EXISTS ck_service_intake_position")
    op.drop_column("service_types", "intake_position")
