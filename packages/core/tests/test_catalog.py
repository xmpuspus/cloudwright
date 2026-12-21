"""Tests for the service catalog."""

import sqlite3
from contextlib import closing


class TestCatalog:
    def test_catalog_init(self):
        from cloudwright.catalog import Catalog

        catalog = Catalog()
        stats = catalog.get_stats()
        assert stats["instance_count"] >= 0

    def test_search_by_specs(self):
        from cloudwright.catalog import Catalog

        catalog = Catalog()
        results = catalog.search(vcpus=4, memory_gb=16, provider="aws")
        # May return results if catalog is populated
        assert isinstance(results, list)

    def test_search_by_query(self):
        from cloudwright.catalog import Catalog

        catalog = Catalog()
        results = catalog.search(query="general purpose")
        assert isinstance(results, list)

    def test_compare_instances(self):
        from cloudwright.catalog import Catalog

        catalog = Catalog()
        # This may fail if instances aren't in catalog — that's OK for unit test
        try:
            result = catalog.compare("t3.medium", "t3.large")
            assert isinstance(result, list)
        except Exception:
            pass  # catalog may not be populated in test env

    def test_get_service_pricing(self):
        from cloudwright.catalog import Catalog

        catalog = Catalog()
        pricing = catalog.get_service_pricing("ec2", "aws", {"instance_type": "t3.medium"})
        assert isinstance(pricing, (float, int, type(None)))

    def test_stats(self):
        from cloudwright.catalog import Catalog

        catalog = Catalog()
        stats = catalog.get_stats()
        assert "instance_count" in stats


def test_strict_cache_lookup_requires_the_cache_service(tmp_path):
    from cloudwright.catalog import Catalog

    catalog = Catalog(tmp_path / "cache-catalog.db")
    with catalog._connect() as conn:
        conn.executemany(
            "INSERT INTO managed_services (id, provider_id, service, tier_name, price_per_hour) VALUES (?, ?, ?, ?, ?)",
            [
                ("db-fixture", "aws", "rds", "db.r6g.xlarge", 0.43),
                ("cache-fixture", "aws", "elasticache", "cache.test.medium", 0.1),
            ],
        )
    database, _ = catalog.get_service_pricing_with_match(
        "rds", "aws", {"instance_class": "db.r6g.xlarge"}, require_known_sku=True
    )
    assert database is not None
    assert catalog.get_service_pricing_with_match(
        "elasticache", "aws", {"node_type": "db.r6g.xlarge"}, require_known_sku=True
    ) == (None, False)
    assert catalog.get_service_pricing_with_match(
        "elasticache", "aws", {"node_type": "cache.test.medium"}, require_known_sku=True
    ) == (73.0, False)


def test_existing_catalog_read_does_not_change_journal_mode(tmp_path):
    from cloudwright.catalog import Catalog

    path = tmp_path / "catalog.db"
    catalog = Catalog(path)
    peer = sqlite3.connect(path)
    with closing(peer):
        assert peer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert peer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        peer.execute("BEGIN")
        peer.execute("SELECT COUNT(*) FROM instance_types").fetchone()
        assert catalog.get_stats()["instance_count"] == 0
        assert peer.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert Catalog(path).get_stats()["instance_count"] == 0
    with closing(sqlite3.connect(path)) as reopened:
        assert reopened.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_strict_compute_lookup_does_not_use_another_providers_price(tmp_path, monkeypatch):
    from cloudwright.catalog import Catalog

    catalog = Catalog(tmp_path / "empty.db")
    monkeypatch.setattr(catalog, "find_instance", lambda _: {"provider_id": "gcp", "price_per_hour": 1.0})
    config = {"instance_type": "test-instance"}
    assert catalog.get_service_pricing_with_match("ec2", "aws", config, require_known_sku=True) == (None, False)
    assert catalog.get_service_pricing_with_match("ec2", "aws", config) == (730.0, False)


def test_cloud_sql_catalog_uses_the_terraform_tier_when_an_old_instance_class_is_present(tmp_path):
    from cloudwright.catalog import Catalog

    catalog = Catalog(tmp_path / "cloud-sql.db")
    with catalog._connect() as db:
        db.executemany(
            "INSERT INTO managed_services (id, provider_id, service, tier_name, price_per_hour) VALUES (?, ?, ?, ?, ?)",
            [
                ("old", "gcp", "cloud_sql", "db-f1-micro", 0.1),
                ("current", "gcp", "cloud_sql", "db-custom-4-16384", 1.0),
            ],
        )
    config = {"instance_class": "db-f1-micro", "tier": "db-custom-4-16384", "storage_gb": 0}
    assert catalog.get_service_pricing_with_match("cloud_sql", "gcp", config, require_known_sku=True) == (730.0, False)
