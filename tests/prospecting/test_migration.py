"""Elle yazılan migration'ın ORM modelleriyle birebir aynı şemayı ürettiğini doğrular."""
import importlib.util
import os

import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from app.prospecting.db import ProspectBase

VERSIONS = os.path.join(os.path.dirname(__file__), "..", "..", "alembic", "versions")
# Modülün migration'ları, uygulanma sırasıyla
MIGRATIONS = ["d7a1b3c5e902_prospecting_initial.py", "e8b2c4d6f013_prospect_phone.py"]


def _load_migration(filename):
    # Migration dosyasını modül olarak yükle
    spec = importlib.util.spec_from_file_location(filename[:-3], os.path.join(VERSIONS, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_matches_models():
    migrations = [_load_migration(filename) for filename in MIGRATIONS]
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        # customers yabancı anahtarı için asgari tablo
        conn.exec_driver_sql("CREATE TABLE customers (id INTEGER PRIMARY KEY)")
        for migration in migrations:
            migration.op = Operations(MigrationContext.configure(conn))
            migration.upgrade()

        diffs = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}),
                                 ProspectBase.metadata)
        # Beklenen farklar: customers tablosu modülün değil; customer_id FK'si yalnızca migration'da
        unexpected = [
            d for d in diffs
            if not (d[0] == "remove_table" and d[1].name == "customers")
            and not (d[0] == "remove_fk" and d[1].table.name == "prospects")
        ]
        assert unexpected == []

        rules = dict(conn.exec_driver_sql("SELECT country, rule FROM prospect_country_rules").fetchall())
        assert rules == {code: "once_izin" for code in ("DE", "PL", "AT", "IT", "ES")}

        for migration in reversed(migrations):
            migration.downgrade()
        remaining = set(sa.inspect(conn).get_table_names())
        assert remaining == {"customers"}
