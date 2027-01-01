"""Seed a demo SQLite database so the dashboard shows real pipeline data.

Simulates normal traffic, learns anomaly baselines, injects a congestion
fault on the dist_1-access_1 link, stores the fault telemetry and the
detected anomalies, then prints the ranked diagnosis. The dashboard itself
still reads SQLite only.

Usage: python scripts/seed_demo.py [db_path]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from database.db import DEFAULT_DB_PATH, init_db, insert_measurements
from intelligence.anomaly import AnomalyDetector
from intelligence.diagnosis import diagnose_from_db
from network.simulator import Simulator


def seed(db_path=DEFAULT_DB_PATH) -> dict:
    init_db(db_path)
    sim = Simulator(seed=7)
    history = []
    for _ in range(15):
        rows = sim.tick()
        history.extend(rows)
        insert_measurements(rows, db_path)

    detector = AnomalyDetector(db_path=db_path)
    detector.fit(history)

    sim.inject_fault("congestion", ("dist_1", "access_1"))
    anomalies = []
    for _ in range(3):
        rows = sim.tick()
        insert_measurements(rows, db_path)
        anomalies = detector.detect_measurements(rows, db_path=db_path)

    report = diagnose_from_db(db_path=db_path)
    return {
        "measurements": len(history) + 3 * 59,
        "anomalies_last_tick": len(anomalies),
        "diagnosis": report.to_dict(),
    }


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DB_PATH
    result = seed(target)
    print(f"Seeded {target}: {result['measurements']} measurements")
    print(result["diagnosis"]["summary"])
    for candidate in result["diagnosis"]["candidates"][:3]:
        print(
            f"  {candidate['candidate_type']} {candidate['candidate_id']} "
            f"score={candidate['score']} ({candidate['confidence']})"
        )
