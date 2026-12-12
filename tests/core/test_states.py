from pmcore.states import PLAN_STATE_LABELS, PlanState


def test_every_plan_state_has_a_german_label():
    assert set(PLAN_STATE_LABELS) == set(PlanState)
    assert all(isinstance(label, str) and label for label in PLAN_STATE_LABELS.values())
    assert len(set(PLAN_STATE_LABELS.values())) == len(PlanState)


def test_labels_are_the_agreed_texts():
    S = PlanState
    assert PLAN_STATE_LABELS == {
        S.DRAFT: "Entwurf",
        S.SCHEDULED: "geplant",
        S.WAITING_FOR_CREDENTIALS: "wartet auf Zugangsdaten",
        S.RUNNING: "läuft",
        S.PAUSED_WINDOW_END: "pausiert (Fenster zu Ende)",
        S.HALTED: "angehalten",
        S.START_MISSED: "Start verpasst",
        S.DONE: "fertig",
        S.CANCELLED: "abgebrochen",
    }
