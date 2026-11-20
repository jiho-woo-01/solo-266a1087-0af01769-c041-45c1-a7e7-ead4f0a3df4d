"""Leave-one-sampling-group-out analysis tests."""

import time

import pytest

from app import service as service_mod

ROSTER = [
    {"household_id": "H1", "district": "D1", "size_band": "S1", "init_weight": 1.0},
    {"household_id": "H2", "district": "D1", "size_band": "S2", "init_weight": 2.0},
    {"household_id": "H3", "district": "D2", "size_band": "S1", "init_weight": 1.0},
    {"household_id": "H4", "district": "D2", "size_band": "S2", "init_weight": 3.0},
    {"household_id": "H5", "district": "D1", "size_band": "S1", "init_weight": 4.0},
]

TARGETS = [
    {"dimension": "district", "group_name": "D1", "target_count": 9.0},
    {"dimension": "district", "group_name": "D2", "target_count": 6.0},
    {"dimension": "size_band", "group_name": "S1", "target_count": 8.0},
    {"dimension": "size_band", "group_name": "S2", "target_count": 7.0},
]

TRIPS = [
    {"household_id": "H1", "sampling_group": "G1", "total_trips": 4, "transit_trips": 2},
    {"household_id": "H2", "sampling_group": "G1", "total_trips": 5, "transit_trips": 1},
    {"household_id": "H3", "sampling_group": "G2", "total_trips": 3, "transit_trips": 1},
    {"household_id": "H4", "sampling_group": "G2", "total_trips": 6, "transit_trips": 3},
    {"household_id": "H5", "sampling_group": "G3", "total_trips": 2, "transit_trips": 2},
]


def _wait_weighting(client, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get("/weighting/status").json()
        if body["status"] not in ("running", "pending", "missing"):
            return body
        time.sleep(0.05)
    raise AssertionError("weighting did not finish in time")


def _wait_analysis(client, analysis_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/analysis/{analysis_id}").json()
        if body["status"] != "running":
            return body
        time.sleep(0.05)
    raise AssertionError("analysis did not finish in time")


def _setup_balanced(client, roster=None, targets=None):
    assert client.post(
        "/tables/respondents", json={"records": roster or ROSTER}
    ).status_code == 200
    assert client.post(
        "/tables/targets", json={"records": targets or TARGETS}
    ).status_code == 200
    job = client.post("/weighting/jobs").json()
    final = _wait_weighting(client)
    assert final["status"] == "balanced"
    return job["job_id"]


def test_requires_balanced_formal_job(client):
    # No tables at all.
    resp = client.post("/analysis/jobs?job_id=1", json={"records": TRIPS})
    assert resp.status_code == 409
    assert resp.json()["error"] == "missing_table"

    # Tables but no formal weighting job yet.
    client.post("/tables/respondents", json={"records": ROSTER})
    client.post("/tables/targets", json={"records": TARGETS})
    resp = client.post("/analysis/jobs?job_id=1", json={"records": TRIPS})
    assert resp.status_code == 409
    assert resp.json()["error"] == "not_ready"

    # Unbalanced formal job -> no formal weights to compare against.
    bad_targets = [
        {"dimension": "district", "group_name": "D1", "target_count": 100.0},
        {"dimension": "district", "group_name": "D2", "target_count": 1.0},
        {"dimension": "size_band", "group_name": "S1", "target_count": 100.0},
        {"dimension": "size_band", "group_name": "S2", "target_count": 1.0},
    ]
    client.post("/tables/targets", json={"records": bad_targets})
    client.post("/weighting/jobs")
    assert _wait_weighting(client)["status"] == "unbalanced"
    resp = client.post("/analysis/jobs?job_id=1", json={"records": TRIPS})
    assert resp.status_code == 409
    assert resp.json()["error"] == "result_unavailable"


def test_rejects_stale_job_id(client):
    job_id = _setup_balanced(client)
    resp = client.post(
        f"/analysis/jobs?job_id={job_id + 99}", json={"records": TRIPS}
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_payload"
    assert resp.json()["details"]["current_job_id"] == job_id


def test_trip_validation_rejects_bad_counts(client):
    job_id = _setup_balanced(client)
    base = {"household_id": "H1", "sampling_group": "G1"}

    # transit > total
    bad = [dict(t) for t in TRIPS]
    bad[0] = {**base, "total_trips": 2, "transit_trips": 3}
    resp = client.post(f"/analysis/jobs?job_id={job_id}",
                       json={"records": bad})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_payload"

    # negative count
    bad = [dict(t) for t in TRIPS]
    bad[0] = {**base, "total_trips": 2, "transit_trips": -1}
    resp = client.post(f"/analysis/jobs?job_id={job_id}",
                       json={"records": bad})
    assert resp.status_code == 400

    # fractional count
    bad = [dict(t) for t in TRIPS]
    bad[0] = {**base, "total_trips": 2.5, "transit_trips": 1}
    resp = client.post(f"/analysis/jobs?job_id={job_id}",
                       json={"records": bad})
    assert resp.status_code == 400

    # duplicate household
    bad = TRIPS + [dict(TRIPS[0])]
    resp = client.post(f"/analysis/jobs?job_id={job_id}",
                       json={"records": bad})
    assert resp.status_code == 400

    # unknown household
    bad = [dict(t) for t in TRIPS]
    bad[0] = {**base, "household_id": "NOPE", "total_trips": 2,
              "transit_trips": 1}
    resp = client.post(f"/analysis/jobs?job_id={job_id}",
                       json={"records": bad})
    assert resp.status_code == 400

    # missing household (roster coverage)
    resp = client.post(f"/analysis/jobs?job_id={job_id}",
                       json={"records": TRIPS[:-1]})
    assert resp.status_code == 400
    assert resp.json()["details"]["missing_count"] == 1


@pytest.mark.parametrize("record_count", [1, 9])
def test_sampling_group_count_bounds(client, record_count):
    if record_count > len(TRIPS):
        # Coverage requires one record per household, so build a bigger
        # roster to reach nine distinct sampling groups.
        roster = [
            {"household_id": f"H{i}", "district": "D1", "size_band": "S1",
             "init_weight": 1.0}
            for i in range(1, record_count + 1)
        ]
        targets = [
            {"dimension": "district", "group_name": "D1",
             "target_count": float(record_count)},
            {"dimension": "size_band", "group_name": "S1",
             "target_count": float(record_count)},
        ]
        job_id = _setup_balanced(client, roster, targets)
        base = [
            {"household_id": f"H{i}", "total_trips": 1, "transit_trips": 0}
            for i in range(1, record_count + 1)
        ]
    else:
        job_id = _setup_balanced(client)
        base = [dict(t) for t in TRIPS]

    trips = [
        dict(trip, sampling_group=f"G{i % record_count}")
        for i, trip in enumerate(base)
    ]
    resp = client.post(f"/analysis/jobs?job_id={job_id}",
                       json={"records": trips})
    assert resp.status_code == 400
    assert resp.json()["details"]["sampling_group_count"] == record_count


def test_report_contains_full_sample_and_every_drop_one_case(client):
    job_id = _setup_balanced(client)
    start = client.post(f"/analysis/jobs?job_id={job_id}",
                        json={"records": TRIPS})
    assert start.status_code == 200
    body = start.json()
    assert body["status"] == "running"
    assert body["job_id"] == job_id
    assert body["respondent_version"] == 1
    assert body["target_version"] == 1
    assert body["sampling_group_count"] == 3

    report = _wait_analysis(client, body["analysis_id"])
    assert report["status"] == "completed"
    assert report["job_id"] == job_id
    assert report["respondent_version"] == 1
    assert report["target_version"] == 1

    # Full-sample share uses the formal weights and is reproduced exactly.
    weights = {
        r["household_id"]: r["weight"]
        for r in client.get("/weighting/weights").json()["weights"]
    }
    total = sum(weights[t["household_id"]] * t["total_trips"] for t in TRIPS)
    transit = sum(
        weights[t["household_id"]] * t["transit_trips"] for t in TRIPS
    )
    full = report["full_sample"]
    assert full["estimable"] is True
    assert full["weighted_total_trips"] == pytest.approx(total, rel=1e-9)
    assert full["weighted_transit_trips"] == pytest.approx(transit, rel=1e-9)
    assert full["transit_share"] == pytest.approx(transit / total, rel=1e-9)

    # Exactly one case per sampling group; no excluded group is repeated.
    cases = report["cases"]
    assert {c["excluded_group"] for c in cases} == {"G1", "G2", "G3"}
    group_sizes = {"G1": 2, "G2": 2, "G3": 1}
    for case in cases:
        assert case["remaining_households"] == 5 - group_sizes[
            case["excluded_group"]
        ]
        assert case["outcome"] in ("estimable", "not_estimable")
        if case["outcome"] == "estimable":
            assert case["change_pp"] == pytest.approx(
                (case["transit_share"] - full["transit_share"]) * 100.0,
                rel=1e-9,
            )
        else:
            assert case["change_pp"] is None
        # A case that cannot be balanced must list every target's difference;
        # a balanced case lists none.
        if case["balanced"]:
            assert case["differences"] == []
            assert case["objective_difference_sum"] < 1e-4
        else:
            assert len(case["differences"]) == 4
            for diff in case["differences"]:
                assert abs(
                    (diff["weighted_count"] - diff["target_count"])
                    - diff["difference"]
                ) < 1e-6

    # The most influential group is the one with the largest |change|.
    sensitivity = report["sensitivity"]
    changes = {c["excluded_group"]: c["change_pp"] for c in cases
               if c["change_pp"] is not None}
    expected = max(changes, key=lambda g: abs(changes[g]))
    assert sensitivity["most_influential_group"] == expected


def test_zero_denominator_marks_not_estimable(client):
    job_id = _setup_balanced(client)
    # All households report zero trips: every share has a zero denominator.
    trips = [dict(t, total_trips=0, transit_trips=0) for t in TRIPS]
    start = client.post(f"/analysis/jobs?job_id={job_id}",
                        json={"records": trips})
    report = _wait_analysis(client, start.json()["analysis_id"])
    assert report["full_sample"]["estimable"] is False
    assert report["full_sample"]["transit_share"] is None
    for case in report["cases"]:
        assert case["transit_share"] is None
        assert case["change_pp"] is None
        assert case["outcome"] == "not_estimable"
        assert case.get("note")


@pytest.mark.parametrize("record_count", [2, 8])
def test_sampling_group_count_accepts_bounds(client, record_count):
    roster = [
        {"household_id": f"H{i}", "district": "D1", "size_band": "S1",
         "init_weight": 1.0}
        for i in range(1, record_count + 1)
    ]
    targets = [
        {"dimension": "district", "group_name": "D1",
         "target_count": float(record_count)},
        {"dimension": "size_band", "group_name": "S1",
         "target_count": float(record_count)},
    ]
    job_id = _setup_balanced(client, roster, targets)
    trips = [
        {"household_id": f"H{i}", "sampling_group": f"G{i}",
         "total_trips": 2, "transit_trips": 1}
        for i in range(1, record_count + 1)
    ]
    start = client.post(f"/analysis/jobs?job_id={job_id}",
                        json={"records": trips})
    assert start.status_code == 200
    report = _wait_analysis(client, start.json()["analysis_id"])
    assert report["status"] == "completed"
    assert report["sampling_group_count"] == record_count
    assert len(report["cases"]) == record_count


def test_emptied_target_group_still_counts_its_difference(client):
    """When dropping a sampling group empties a whole target group, its
    weighted count is zero and its full difference is reported."""
    roster = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 1.0},
        {"household_id": "H2", "district": "D1", "size_band": "S1",
         "init_weight": 1.0},
        {"household_id": "H3", "district": "D2", "size_band": "S2",
         "init_weight": 1.0},
        {"household_id": "H4", "district": "D2", "size_band": "S2",
         "init_weight": 1.0},
    ]
    targets = [
        {"dimension": "district", "group_name": "D1", "target_count": 2.0},
        {"dimension": "district", "group_name": "D2", "target_count": 2.0},
        {"dimension": "size_band", "group_name": "S1", "target_count": 2.0},
        {"dimension": "size_band", "group_name": "S2", "target_count": 2.0},
    ]
    job_id = _setup_balanced(client, roster, targets)
    # G1 is exactly all of district D2 and size band S2.
    trips = [
        {"household_id": "H1", "sampling_group": "G2", "total_trips": 2,
         "transit_trips": 1},
        {"household_id": "H2", "sampling_group": "G2", "total_trips": 2,
         "transit_trips": 1},
        {"household_id": "H3", "sampling_group": "G1", "total_trips": 2,
         "transit_trips": 0},
        {"household_id": "H4", "sampling_group": "G1", "total_trips": 2,
         "transit_trips": 0},
    ]
    start = client.post(f"/analysis/jobs?job_id={job_id}",
                        json={"records": trips})
    report = _wait_analysis(client, start.json()["analysis_id"])
    case = next(c for c in report["cases"] if c["excluded_group"] == "G1")
    assert case["balanced"] is False
    by_group = {(d["dimension"], d["group_name"]): d
                for d in case["differences"]}
    assert by_group[("district", "D2")]["weighted_count"] == pytest.approx(
        0.0, abs=1e-9
    )
    assert by_group[("district", "D2")]["difference"] == pytest.approx(
        -2.0, abs=1e-6
    )
    assert by_group[("size_band", "S2")]["difference"] == pytest.approx(
        -2.0, abs=1e-6
    )
    # The absolute-difference objective counts both emptied groups.
    assert case["objective_difference_sum"] >= 4.0 - 1e-6


def test_drop_one_keeps_original_targets_and_bounds(client):
    """Re-weighting a subset uses the original targets, the initial-weight
    bounds and the formal weights as the movement reference."""
    job_id = _setup_balanced(client)
    captured = []
    original = service_mod.weighting.solve_reweighted

    def spy(households, target_rows, reference):
        result = original(households, target_rows, reference)
        captured.append((households, target_rows, list(reference), result))
        return result

    monkeypatch_attr = pytest.MonkeyPatch()
    monkeypatch_attr.setattr(
        service_mod.weighting, "solve_reweighted", spy
    )
    try:
        start = client.post(f"/analysis/jobs?job_id={job_id}",
                            json={"records": TRIPS})
        report = _wait_analysis(client, start.json()["analysis_id"])
    finally:
        monkeypatch_attr.undo()

    assert report["status"] == "completed"
    assert len(captured) == 3  # one call per dropped group

    formal = {
        r["household_id"]: r["weight"]
        for r in client.get("/weighting/weights").json()["weights"]
    }
    init = {h["household_id"]: h["init_weight"] for h in ROSTER}
    for households, target_rows, reference, result in captured:
        # Targets are the untouched originals, in both dimensions.
        targets = {(t[0], t[1]): t[2] for t in target_rows}
        assert targets == {
            ("district", "D1"): 9.0,
            ("district", "D2"): 6.0,
            ("size_band", "S1"): 8.0,
            ("size_band", "S2"): 7.0,
        }
        # The movement reference is the formal weight of each kept household.
        assert reference == [
            formal[hh["household_id"]] for hh in households
        ]
        # Bounds stay tied to the *initial* weights, not the reference.
        for hh, weight in zip(households, result.weights):
            base = init[hh["household_id"]]
            assert 0.5 * base - 1e-9 <= weight <= 2.0 * base + 1e-9


def test_failure_reports_reason_without_partial_report(client, monkeypatch):
    job_id = _setup_balanced(client)

    def boom(households, target_rows, reference):
        raise RuntimeError("solver exploded")

    monkeypatch.setattr(service_mod.weighting, "solve_reweighted", boom)
    start = client.post(f"/analysis/jobs?job_id={job_id}",
                        json={"records": TRIPS})
    report = _wait_analysis(client, start.json()["analysis_id"])
    assert report["status"] == "failed"
    assert "solver exploded" in report["error_reason"]
    assert "cases" not in report
    assert "full_sample" not in report

    # The formal results are untouched.
    weights = client.get("/weighting/weights").json()
    assert weights["job_id"] == job_id
    assert len(weights["weights"]) == 5


def test_json_body_can_carry_job_id(client):
    job_id = _setup_balanced(client)
    resp = client.post(
        "/analysis/jobs",
        json={"job_id": job_id, "records": TRIPS},
    )
    assert resp.status_code == 200
    report = _wait_analysis(client, resp.json()["analysis_id"])
    assert report["status"] == "completed"
    assert report["job_id"] == job_id


def test_missing_job_id_rejected(client):
    _setup_balanced(client)
    resp = client.post("/analysis/jobs", json={"records": TRIPS})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_payload"


def test_analysis_does_not_change_formal_results(client):
    job_id = _setup_balanced(client)
    before = client.get("/weighting/weights").json()
    start = client.post(f"/analysis/jobs?job_id={job_id}",
                        json={"records": TRIPS})
    _wait_analysis(client, start.json()["analysis_id"])
    after = client.get("/weighting/weights").json()
    assert after == before
    assert client.get("/weighting/status").json()["status"] == "balanced"


def test_csv_upload_matches_json(client):
    job_id = _setup_balanced(client)
    csv_text = (
        "household_id,sampling_group,total_trips,transit_trips\n"
        + "".join(
            f"{t['household_id']},{t['sampling_group']},"
            f"{t['total_trips']},{t['transit_trips']}\n"
            for t in TRIPS
        )
    ).encode()
    resp = client.post(
        f"/analysis/jobs/csv?job_id={job_id}",
        files={"file": ("trips.csv", csv_text, "text/csv")},
    )
    assert resp.status_code == 200
    report = _wait_analysis(client, resp.json()["analysis_id"])
    assert report["status"] == "completed"
    assert {c["excluded_group"] for c in report["cases"]} == {"G1", "G2", "G3"}


def test_analysis_uses_snapshot_across_table_replacement(client, monkeypatch):
    job_id = _setup_balanced(client)
    gate = TimeGate()
    original = service_mod.weighting.solve_reweighted

    def blocking(households, target_rows, reference):
        gate.open()
        gate.wait()
        return original(households, target_rows, reference)

    monkeypatch.setattr(service_mod.weighting, "solve_reweighted", blocking)
    start = client.post(f"/analysis/jobs?job_id={job_id}",
                        json={"records": TRIPS})
    analysis_id = start.json()["analysis_id"]
    assert gate.opened.wait(timeout=5)

    # Replace the roster while the analysis is running; this supersedes the
    # formal job, but the accepted analysis must still finish on its snapshot.
    new_roster = [
        {"household_id": "N1", "district": "D1", "size_band": "S1",
         "init_weight": 2.0},
        {"household_id": "N2", "district": "D2", "size_band": "S2",
         "init_weight": 2.0},
    ]
    assert client.post("/tables/respondents",
                       json={"records": new_roster}).status_code == 200
    monkeypatch.undo()
    gate.release()

    report = _wait_analysis(client, analysis_id)
    assert report["status"] == "completed"
    assert report["job_id"] == job_id
    assert report["respondent_version"] == 1
    assert {c["excluded_group"] for c in report["cases"]} == {"G1", "G2", "G3"}
    # Old formal results stop being served for the new pair.
    assert client.get("/weighting/weights").status_code == 409


def test_latest_endpoint_and_unknown_id(client):
    resp = client.get("/analysis/latest")
    assert resp.status_code == 404
    assert resp.json()["error"] == "analysis_not_found"

    job_id = _setup_balanced(client)
    start = client.post(f"/analysis/jobs?job_id={job_id}",
                        json={"records": TRIPS})
    expected = _wait_analysis(client, start.json()["analysis_id"])
    latest = client.get("/analysis/latest").json()
    assert latest["analysis_id"] == expected["analysis_id"]

    missing = client.get("/analysis/9999")
    assert missing.status_code == 404


class TimeGate:
    def __init__(self):
        import threading

        self.opened = threading.Event()
        self._release = threading.Event()

    def open(self):
        self.opened.set()

    def wait(self):
        self._release.wait(timeout=10)

    def release(self):
        self._release.set()
