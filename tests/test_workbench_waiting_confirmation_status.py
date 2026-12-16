from tests.test_workbench_native_parent import _seed_turn, _target_store


def test_historical_waiting_confirmation_turn_is_readable_and_counted(tmp_path):
    store = _target_store(tmp_path)
    parent = store.create_task(title="Historical confirmation", runtime_kind="codex")
    turn_id = _seed_turn(store, int(parent.id), status="waiting_confirmation")

    turn = store.get_turn(str(turn_id))
    stats = store.workbench_stats()

    assert turn is not None and turn.status.value == "waiting_confirmation"
    assert stats["turns"]["waiting_confirmation"] == 1
