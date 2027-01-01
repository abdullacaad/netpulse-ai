"""Tests for topology-aware root-cause diagnosis (issue #2)."""

from intelligence.anomaly import Anomaly, AnomalyDetector
from intelligence.diagnosis import diagnose, diagnose_from_db
from network.simulator import Simulator
from network.topology import build_topology


def _anomaly(target_type, target_id, score=2.0, anomaly_type="latency"):
    return Anomaly(
        timestamp="2026-11-19T12:00:00+00:00",
        target_type=target_type,
        target_id=target_id,
        anomaly_type=anomaly_type,
        severity="CRITICAL",
        score=score,
        evidence={"observed_latency_ms": 150.0, "observed_loss_pct": 4.0},
        baseline_latency_ms=30.0,
        baseline_loss_pct=0.1,
        threshold_latency_ms=40.0,
        threshold_loss_pct=1.0,
    )


def test_empty_anomalies_is_unknown_never_healthy():
    report = diagnose([], build_topology(), {"overall_health": "UNKNOWN", "targets": {}})
    assert report.status == "UNKNOWN"
    assert report.candidates == []
    assert report.cascading_modelled is False
    # No telemetry at all: every node is unobserved, none claimed healthy.
    assert "cust_1" in report.unobserved_nodes


def test_injected_link_fault_ranks_true_link_first():
    """Acceptance: injected link fault -> that link is the top candidate."""
    sim = Simulator(seed=7)
    detector = AnomalyDetector()
    history = []
    for _ in range(10):
        history.extend(sim.tick())
    detector.fit(history)

    sim.inject_fault("congestion", ("dist_1", "access_1"))
    anomalies = []
    for measurement in sim.tick():
        anomalies.extend(detector.detect(measurement))

    assert anomalies, "congestion fault should flag anomalies"
    report = diagnose(anomalies, build_topology())
    assert report.status == "DIAGNOSED"
    top = report.candidates[0]
    assert top.candidate_type == "link"
    assert top.candidate_id == "dist_1-access_1"
    assert top.evidence["direct_evidence"] is True


def test_single_node_fault_does_not_blame_shared_upstream():
    report = diagnose([_anomaly("node", "cust_1")], build_topology())
    assert report.candidates[0].candidate_id == "cust_1"
    ids = [c.candidate_id for c in report.candidates]
    assert "access_1" not in ids
    assert "dist_1" not in ids
    assert "core_1" not in ids


def test_shared_upstream_explains_multi_branch_fault():
    # cust_1 (via access_1) and cust_3 (via access_2) share dist_1.
    report = diagnose(
        [_anomaly("node", "cust_1"), _anomaly("node", "cust_3")],
        build_topology(),
    )
    ids = [c.candidate_id for c in report.candidates]
    assert "dist_1" in ids
    dist = next(c for c in report.candidates if c.candidate_id == "dist_1")
    assert set(dist.affected_targets) == {"cust_1", "cust_3"}
    # The specific shared upstream outranks the broader core router.
    assert ids.index("dist_1") < ids.index("core_1")


def test_dict_rows_from_sqlite_are_accepted():
    rows = [
        {
            "target_type": "link",
            "target_id": "access_1-dist_1",  # reversed orientation
            "anomaly_type": "packet_loss",
            "severity": "WARNING",
            "score": 3.0,
            "evidence": {"observed_loss_pct": 9.0},
        }
    ]
    report = diagnose(rows, build_topology())
    assert report.candidates[0].candidate_id == "dist_1-access_1"
    assert report.candidates[0].evidence["max_observed_loss_pct"] == 9.0


def test_unobserved_downstream_nodes_are_not_claimed_healthy(tmp_path):
    db = tmp_path / "netpulse.db"
    report = diagnose_from_db(db_path=db)
    assert report.status == "UNKNOWN"
    assert report.candidates == []
    assert len(report.unobserved_nodes) == 30


def test_duplicate_records_do_not_inflate_ranking():
    single = diagnose([_anomaly("node", "cust_1")], build_topology())
    duplicated = diagnose(
        [_anomaly("node", "cust_1")] * 5, build_topology()
    )
    assert duplicated.candidates[0].score == single.candidates[0].score


def test_zero_score_and_unknown_target_do_not_crash():
    report = diagnose(
        [_anomaly("node", "cust_1", score=0.0), _anomaly("node", "ghost_9")],
        build_topology(),
    )
    assert report.status == "DIAGNOSED"
    assert report.candidates[0].candidate_id in {"cust_1", "ghost_9"}
