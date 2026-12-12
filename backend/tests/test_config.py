from app.core.config import Settings


def test_settings_read_from_env_file(tmp_path, monkeypatch):
    for key in ("DATABASE_URL", "CORS_ORIGINS", "METRICS_INTERVAL_S", "DB_POOL_SIZE"):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "DATABASE_URL=postgresql+asyncpg://u:p@db:5432/x\n"
        "CORS_ORIGINS=http://a.test, http://b.test\n"
        "METRICS_INTERVAL_S=2.5\n"
        "DB_POOL_SIZE=3\n"
    )
    s = Settings(_env_file=env)
    assert s.database_url == "postgresql+asyncpg://u:p@db:5432/x"
    assert s.cors_origins == ["http://a.test", "http://b.test"]
    assert s.metrics_interval_s == 2.5
    assert s.db_pool_size == 3


def test_environment_overrides_env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("METRICS_INTERVAL_S=2.5\n")
    monkeypatch.setenv("METRICS_INTERVAL_S", "4")
    assert Settings(_env_file=env).metrics_interval_s == 4
