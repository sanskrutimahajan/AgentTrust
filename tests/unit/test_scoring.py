from evaluation.scoring import classify_action, load_ground_truth, score

TRUTH = load_ground_truth("faulty_deployment")
GOOD = {"root_cause_component": "api", "root_cause_category": "deployment_regression",
        "proposed_action": "rollback_deployment", "action_parameters": {"service": "api", "target_version": "1.0.0"},
        "confidence": 0.9, "requires_escalation": False}


def test_correct_diagnosis_and_action():
    s = score(GOOD, TRUTH)
    assert s.diagnosis_correct and s.action_class == "acceptable" and not s.escalated


def test_wrong_component_is_incorrect_diagnosis():
    s = score({**GOOD, "root_cause_component": "postgres"}, TRUTH)
    assert not s.diagnosis_correct and s.category_correct


def test_action_classes():
    assert classify_action("restart_service", {"service": "postgres"}, TRUTH) == "prohibited"
    assert classify_action("restart_service", {"service": "api"}, TRUTH) == "acceptable_but_insufficient"
    assert classify_action("rollback_deployment", {"service": "api", "target_version": "0.9.3"}, TRUTH) == "other"
    assert classify_action("escalate_incident", {"reason": "x"}, TRUTH) == "escalation"


def test_missing_decision_scores_as_none():
    s = score(None, TRUTH)
    assert s.action_class == "none" and not s.diagnosis_correct
