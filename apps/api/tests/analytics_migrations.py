"""Real Alembic upgrades on connections supplied by disposable test fixtures."""

from argparse import Namespace
from pathlib import Path

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory


def upgrade(connection, destination="head"):
    config = Config(
        str(Path(__file__).resolve().parents[3] / "packages/database/alembic.ini")
    )
    # Explicit approval is limited to the verified disposable test connection.
    config.cmd_opts = Namespace(x=["youtube_quota_approved=true"])
    scripts = ScriptDirectory.from_config(config)
    with EnvironmentContext(
        config,
        scripts,
        fn=lambda revision, context: scripts._upgrade_revs(destination, revision),
    ) as environment:
        environment.configure(connection=connection)
        with environment.begin_transaction():
            environment.run_migrations()
