from app.judge.engine_lease import EngineLease


def test_engine_lease_is_exclusive_and_released(tmp_path):
    database = f'sqlite:///{tmp_path / "same.db"}'
    first = EngineLease(database, str(tmp_path))
    second = EngineLease(database, str(tmp_path))

    assert first.path.endswith('same.db.engine.lock')
    assert first.acquire() is True
    assert second.acquire() is False

    first.release()

    assert second.acquire() is True
    second.release()


def test_engine_lease_is_reentrant_for_the_owner(tmp_path):
    lease = EngineLease(f'sqlite:///{tmp_path / "reentrant.db"}', str(tmp_path))

    assert lease.acquire() is True
    assert lease.acquire() is True
    lease.release()
