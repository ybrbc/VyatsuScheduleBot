"""Add independent teacher schedule and moderated contact storage."""

from alembic import op
import sqlalchemy as sa

revision = "20261223_01"
down_revision = "20260904_01"
branch_labels = None
depends_on = None


def upgrade():
    # init_db() calls create_all before Alembic. Also support normal upgrades
    # on an existing database via alembic upgrade head.
    metadata = sa.MetaData()
    profiles = sa.Table(
        "teacher_profiles",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("name_key", sa.String(150), nullable=False, unique=True),
    )
    periods = sa.Table(
        "teacher_source_periods",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("department_id", sa.String(20), nullable=False),
        sa.Column("department_name", sa.Text, nullable=False),
        sa.Column("start_date", sa.Date, nullable=False, index=True),
        sa.Column("end_date", sa.Date, nullable=False),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("published", sa.Boolean, nullable=False),
        sa.Column("checksum", sa.String(64)),
        sa.Column("raw_html", sa.LargeBinary),
        sa.Column("checked_at", sa.DateTime),
        sa.Column("imported_at", sa.DateTime),
        sa.Column("error", sa.Text),
        sa.UniqueConstraint(
            "department_id", "start_date", "end_date", name="uq_teacher_source_period"
        ),
    )
    lessons = sa.Table(
        "teacher_lessons",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "source_period_id",
            sa.Integer,
            sa.ForeignKey(periods.c.id, ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "teacher_id", sa.Integer, sa.ForeignKey(profiles.c.id), nullable=False
        ),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("start_time", sa.Time, nullable=False),
        sa.Column("end_time", sa.Time, nullable=False),
        sa.Column("room", sa.Text),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("lesson_type", sa.Text),
        sa.Column("groups", sa.JSON, nullable=False),
        sa.Column("raw", sa.Text, nullable=False),
    )
    sa.Index("ix_teacher_lessons_teacher_day", lessons.c.teacher_id, lessons.c.day)
    sa.Table(
        "teacher_contacts",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "teacher_id",
            sa.Integer,
            sa.ForeignKey(profiles.c.id),
            nullable=False,
            index=True,
        ),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("value", sa.String(254), nullable=False),
        sa.Column("status", sa.String(15), nullable=False, index=True),
        sa.Column("proposed_by", sa.BigInteger, nullable=False, index=True),
        sa.Column("proposer_name", sa.Text, nullable=False),
        sa.Column(
            "created_at", sa.DateTime, nullable=False, server_default=sa.func.now()
        ),
        sa.Column("moderated_by", sa.BigInteger),
        sa.Column("moderated_at", sa.DateTime),
        sa.UniqueConstraint("teacher_id", "kind", "value", name="uq_teacher_contact"),
        sa.CheckConstraint(
            "kind IN ('tg', 'vk', 'email')", name="ck_teacher_contact_kind"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'removed')",
            name="ck_teacher_contact_status",
        ),
    )
    metadata.create_all(op.get_bind(), checkfirst=True)


def downgrade():
    for table in (
        "teacher_contacts",
        "teacher_lessons",
        "teacher_source_periods",
        "teacher_profiles",
    ):
        op.drop_table(table)
