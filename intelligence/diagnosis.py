"""Topology-aware root-cause diagnosis for NetPulse AI (issue #2).

Diagnosis consumes anomaly-detector output, the topology graph and monitor
status. It never imports the simulator or collector and reads telemetry only
through SQLite helpers / monitor status, matching the dashboard rule.

Decision (recorded in docs/DECISIONS.md): cascading failure is NOT modelled.
Nodes downstream of a dead router that have no telemetry of their own are
reported as unobserved, never as healthy and never as faulty without direct
anomaly evidence.

Ranking: every directly anomalous node/link is a candidate, plus shared
upstream nodes/links that explain at least two affected targets. Candidates
are scored by coverage of affected targets, direct evidence, anomaly
severity and specificity (a smaller downstream subtree that still explains
the same targets ranks above a broad upstream one), so an injected link
fault ranks its own link first and a single-node fault is never blamed on
shared upstream infrastructure.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

import networkx as nx

TIER_RANK = {"core": 0, "distribution": 1, "access": 2, "customer": 3}

# Relative weights, not alert thresholds: scores only rank candidates
# against each other for the same anomaly window.
_WEIGHTS = {"coverage": 0.45, "direct": 0.25, "severity": 0.20, "specificity": 0.10}


@dataclass
class CandidateCause:
    """One ranked candidate root cause with its evidence."""

    candidate_id: str
    candidate_type: str  # "node" | "link"
    score: float
    confidence: str  # "high" | "medium" | "low"
    affected_targets: List[str]
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "candidate_type": self.candidate_type,
            "score": round(float(self.score), 6),
            "confidence": self.confidence,
            "affected_targets": list(self.affected_targets),
            "evidence": dict(self.evidence),
        }


@dataclass
class DiagnosisReport:
    """Ranked diagnosis for one anomaly window."""

    status: str  # "DIAGNOSED" | "UNKNOWN"
    candidates: List[CandidateCause] = field(default_factory=list)
    unobserved_nodes: List[str] = field(default_factory=list)
    cascading_modelled: bool = False
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "candidates": [c.to_dict() for c in self.candidates],
            "unobserved_nodes": list(self.unobserved_nodes),
            "cascading_modelled": self.cascading_modelled,
            "summary": self.summary,
        }


def _field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _tier(graph: nx.Graph, node: str) -> int:
    return TIER_RANK.get(str(graph.nodes[node].get("type", "")), 99)


def _children(graph: nx.Graph, node: str) -> List[str]:
    rank = _tier(graph, node)
    return [n for n in graph.neighbors(node) if _tier(graph, n) > rank]


def _parents(graph: nx.Graph, node: str) -> List[str]:
    rank = _tier(graph, node)
    return [n for n in graph.neighbors(node) if _tier(graph, n) < rank]


def _subtree(graph: nx.Graph, root: str) -> Set[str]:
    seen, stack = {root}, [root]
    while stack:
        for child in _children(graph, stack.pop()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def _link_endpoints(graph: nx.Graph, target_id: str) -> Optional[Tuple[str, str]]:
    for u, v in graph.edges():
        if target_id in (f"{u}-{v}", f"{v}-{u}"):
            return (u, v)
    return None


def _canonical_link_id(graph: nx.Graph, u: str, v: str) -> str:
    for a, b in graph.edges():
        if {a, b} == {u, v}:
            return f"{a}-{b}"
    return f"{u}-{v}"


def _downstream_node(graph: nx.Graph, u: str, v: str) -> str:
    return u if _tier(graph, u) >= _tier(graph, v) else v


class RootCauseDiagnoser:
    """Rank candidate causes by walking affected targets upstream."""

    def diagnose(
        self,
        anomalies: Iterable[Any],
        graph: nx.Graph,
        monitor_status: Optional[Dict[str, Any]] = None,
    ) -> DiagnosisReport:
        parsed = [self._parse(a, graph) for a in anomalies]
        # Dedupe repeated records for the same target/type, keeping the
        # strongest, so duplicates cannot inflate coverage or severity.
        deduped: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for record in parsed:
            if record is None:
                continue
            key = (record["target_id"], record["anomaly_type"])
            if key not in deduped or record["score"] > deduped[key]["score"]:
                deduped[key] = record
        records = list(deduped.values())
        unobserved = self._unobserved(graph, monitor_status)

        if not records:
            health = (monitor_status or {}).get("overall_health", "UNKNOWN")
            return DiagnosisReport(
                status="UNKNOWN",
                candidates=[],
                unobserved_nodes=unobserved,
                summary=(
                    f"No anomalies flagged (monitor status: {health}); "
                    "diagnosis is UNKNOWN, not healthy."
                ),
            )

        affected = {r["target_id"] for r in records}
        candidates = self._candidates(graph, records, affected)
        scored = [self._score(graph, c, records, affected) for c in candidates]
        scored.sort(key=lambda c: (-c.score, c.candidate_id))
        top = scored[0]
        return DiagnosisReport(
            status="DIAGNOSED",
            candidates=scored,
            unobserved_nodes=unobserved,
            summary=(
                f"Most likely cause: {top.candidate_type} {top.candidate_id} "
                f"(score {top.score:.3f}, {top.confidence} confidence), "
                f"explaining {len(top.affected_targets)} of "
                f"{len(affected)} affected target(s)."
            ),
        )

    # -- parsing ---------------------------------------------------------
    def _parse(self, item: Any, graph: nx.Graph) -> Optional[Dict[str, Any]]:
        target_id = _field(item, "target_id")
        if not target_id:
            return None
        target_id = str(target_id)
        target_type = str(_field(item, "target_type", "") or "")
        if target_type not in ("node", "link"):
            target_type = "node" if target_id in graph.nodes else "link"
        evidence = _field(item, "evidence", {}) or {}
        if not isinstance(evidence, dict):
            evidence = {}
        try:
            score = float(_field(item, "score", 0.0) or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        return {
            "target_id": target_id,
            "target_type": target_type,
            "anomaly_type": str(_field(item, "anomaly_type", "") or ""),
            "severity": str(_field(item, "severity", "") or ""),
            "score": score,
            "evidence": evidence,
        }

    # -- candidate generation ---------------------------------------------
    def _explained_targets(
        self, graph: nx.Graph, kind: str, cand_id: str, affected: Set[str]
    ) -> Set[str]:
        if kind == "node":
            subtree = _subtree(graph, cand_id) if cand_id in graph.nodes else set()
        else:
            ends = _link_endpoints(graph, cand_id)
            subtree = (
                _subtree(graph, _downstream_node(graph, *ends)) if ends else set()
            )
        explained = set()
        for target in affected:
            if target == cand_id:
                explained.add(target)
            elif target in subtree:
                explained.add(target)
            else:
                ends = _link_endpoints(graph, target)
                if ends and _downstream_node(graph, *ends) in subtree:
                    explained.add(target)
        return explained

    def _candidates(
        self, graph: nx.Graph, records: List[Dict[str, Any]], affected: Set[str]
    ) -> List[Tuple[str, str, bool]]:
        found: Dict[Tuple[str, str], bool] = {}
        for r in records:
            kind = r["target_type"]
            cand_id = r["target_id"]
            if kind == "link":
                ends = _link_endpoints(graph, cand_id)
                if ends:
                    cand_id = _canonical_link_id(graph, *ends)
            found[(kind, cand_id)] = True

        # Shared upstream candidates only when at least two distinct
        # targets are affected, so a single-node fault never blames the
        # shared infrastructure above it.
        if len(affected) >= 2:
            upstream: Set[Tuple[str, str]] = set()
            for r in records:
                node = self._affected_node(graph, r)
                if node is None:
                    continue
                current = node
                while True:
                    parents = _parents(graph, current)
                    if not parents:
                        break
                    parent = sorted(parents)[0]
                    upstream.add(("node", parent))
                    upstream.add(
                        ("link", _canonical_link_id(graph, parent, current))
                    )
                    current = parent
            for kind, cand_id in upstream:
                if (kind, cand_id) in found:
                    continue
                if len(self._explained_targets(graph, kind, cand_id, affected)) >= 2:
                    found[(kind, cand_id)] = False
        return [(k, i, direct) for (k, i), direct in found.items()]

    def _affected_node(
        self, graph: nx.Graph, record: Dict[str, Any]
    ) -> Optional[str]:
        if record["target_type"] == "node":
            return record["target_id"] if record["target_id"] in graph.nodes else None
        ends = _link_endpoints(graph, record["target_id"])
        return _downstream_node(graph, *ends) if ends else None

    # -- scoring -----------------------------------------------------------
    def _score(
        self,
        graph: nx.Graph,
        candidate: Tuple[str, str, bool],
        records: List[Dict[str, Any]],
        affected: Set[str],
    ) -> CandidateCause:
        kind, cand_id, direct = candidate
        explained = self._explained_targets(graph, kind, cand_id, affected)
        coverage = len(explained) / max(len(affected), 1)

        own = [r for r in records if r["target_id"] in explained]
        # Stable severity mapping (not batch-normalised): an unrelated
        # severe anomaly must not change existing candidate rankings.
        severity = (
            sum(r["score"] / (1.0 + r["score"]) if r["score"] > 0 else 0.0 for r in own)
            / len(own)
            if own
            else 0.0
        )

        if kind == "node" and cand_id in graph.nodes:
            subtree_size = len(_subtree(graph, cand_id))
        else:
            ends = _link_endpoints(graph, cand_id)
            subtree_size = (
                len(_subtree(graph, _downstream_node(graph, *ends))) if ends else 1
            )
        specificity = 1.0 / max(subtree_size, 1)

        score = (
            _WEIGHTS["coverage"] * coverage
            + _WEIGHTS["direct"] * (1.0 if direct else 0.0)
            + _WEIGHTS["severity"] * severity
            + _WEIGHTS["specificity"] * specificity
        )

        latencies = [
            r["evidence"]["observed_latency_ms"]
            for r in own
            if isinstance(r["evidence"].get("observed_latency_ms"), (int, float))
        ]
        losses = [
            r["evidence"]["observed_loss_pct"]
            for r in own
            if isinstance(r["evidence"].get("observed_loss_pct"), (int, float))
        ]
        if direct:
            reasoning = (
                f"Direct anomaly evidence on this {kind}; explains "
                f"{len(explained)} of {len(affected)} affected target(s)."
            )
        else:
            reasoning = (
                f"Shared upstream {kind} of {len(explained)} affected "
                "target(s); no direct anomaly on the candidate itself."
            )
        evidence: Dict[str, Any] = {
            "reasoning": reasoning,
            "direct_evidence": direct,
            "coverage": round(coverage, 6),
            "anomaly_types": sorted({r["anomaly_type"] for r in own if r["anomaly_type"]}),
            "severities": sorted({r["severity"] for r in own if r["severity"]}),
        }
        if latencies:
            evidence["max_observed_latency_ms"] = max(latencies)
        if losses:
            evidence["max_observed_loss_pct"] = max(losses)

        confidence = "high" if score >= 0.65 else "medium" if score >= 0.4 else "low"
        return CandidateCause(
            candidate_id=cand_id,
            candidate_type=kind,
            score=round(score, 6),
            confidence=confidence,
            affected_targets=sorted(explained),
            evidence=evidence,
        )

    @staticmethod
    def _unobserved(
        graph: nx.Graph, monitor_status: Optional[Dict[str, Any]]
    ) -> List[str]:
        if not monitor_status:
            return []
        targets = monitor_status.get("targets") or {}
        if not targets:
            return sorted(str(n) for n in graph.nodes)
        return sorted(str(n) for n in graph.nodes if str(n) not in targets)


def diagnose(
    anomalies: Iterable[Any],
    graph: nx.Graph,
    monitor_status: Optional[Dict[str, Any]] = None,
) -> DiagnosisReport:
    """Diagnose flagged anomalies against the topology."""
    return RootCauseDiagnoser().diagnose(anomalies, graph, monitor_status)


def diagnose_from_db(
    db_path: Optional[Union[str, Path]] = None,
    graph: Optional[nx.Graph] = None,
    limit: int = 100,
) -> DiagnosisReport:
    """Diagnose the most recent anomalies stored in SQLite.

    Reads only SQLite (anomalies table + monitor read model); the graph
    defaults to the synthetic topology definition, not simulator state.
    """
    from database.db import query_anomalies
    from monitoring.monitor import NetworkMonitor
    from network.topology import build_topology

    rows = query_anomalies(path=db_path, order="DESC", limit=limit)
    # Keep only the newest batch so stale faults do not outrank current ones.
    if rows:
        newest = rows[0]["timestamp"]
        rows = [r for r in rows if r["timestamp"] == newest]
    monitor = NetworkMonitor.from_db(db_path=db_path)
    return diagnose(rows, graph or build_topology(), monitor.get_network_status())
