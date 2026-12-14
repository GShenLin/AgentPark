from types import SimpleNamespace

from src.peer_network.egress import PeerEgress
from src.peer_network.egress_journal import EgressJournal


def test_confirmed_results_reorder_exits_and_survive_restart(tmp_path):
    path = tmp_path / "egress.sqlite3"
    journal = EgressJournal(path)
    service = SimpleNamespace(
        egress_journal=journal, store=SimpleNamespace(grants={peer: SimpleNamespace(name=peer) for peer in "abc"}),
        remote=SimpleNamespace(hosts={}), connections=SimpleNamespace(links={}, status=lambda peer: "connected"),
    )
    exits = PeerEgress(service, enabled=True)
    exits.available = lambda peer: True
    def record(identifier, peer, outcome):
        journal.start(identifier, "model.example.test", "test", "503")
        journal.target(identifier, peer, peer)
        journal.finish(identifier, outcome)
    record("a-failure", "a", "unavailable")
    record("c-success", "c", "completed")
    assert [device.peer_id for device in exits.candidates()] == ["c", "b", "a"]
    assert journal.priorities()["a"].priority == -1
    record("c-cancel", "c", "cancelled")
    record("c-unknown", "c", "delivery_unknown")
    assert journal.priorities()["c"].priority == 1
    record("a-success", "a", "completed")
    assert journal.priorities()["a"].consecutive_failures == 0
    assert [device.peer_id for device in exits.candidates()] == ["a", "c", "b"]
    record("a-down", "a", "connection_failed")
    record("a-down-again", "a", "unavailable")
    assert journal.priorities()["a"].consecutive_failures == 2
    restored = EgressJournal(path)
    assert restored.priorities() == journal.priorities()


def test_non_target_errors_do_not_mark_an_exit_and_busy_exits_are_skipped(tmp_path):
    journal = EgressJournal(tmp_path / "egress.sqlite3")
    journal.start("no-peer", "model.example.test", "test", "503")
    journal.finish("no-peer", "unavailable")
    assert journal.priorities() == {}
    service = SimpleNamespace(
        egress_journal=journal, store=SimpleNamespace(grants={peer: SimpleNamespace(name=peer) for peer in "ab"}),
        remote=SimpleNamespace(hosts={}), connections=SimpleNamespace(links={}, status=lambda peer: "connected"),
    )
    exits = PeerEgress(service, enabled=True)
    exits.available = lambda peer: True
    exits._has_capacity = lambda peer: peer != "a"
    assert [device.peer_id for device in exits.candidates()] == ["b"]
