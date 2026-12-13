"""
Unit tests for confirm_conflicts node.
Can be executed with: python -m unittest tests/test_confirm_conflicts.py
"""

from __future__ import annotations
import unittest
from unittest.mock import patch, MagicMock
from datetime import date

import config
from agent.models import Task, ConflictRecord, DeadlineClaim, SourceRef
from agent.nodes.confirm_conflicts import confirm_conflicts


class TestConfirmConflicts(unittest.TestCase):
    def _create_state_with_conflict(self):
        c1 = DeadlineClaim(value=date(2026, 10, 18), source=SourceRef(kind="lms", id="lms1"))
        c2 = DeadlineClaim(value=date(2026, 10, 20), source=SourceRef(kind="email", id="e1"))
        task = Task(
            task_id="t1",
            title="DBMS Assignment 2",
            course="DBMS",
            task_type="assignment",
            deadline=date(2026, 10, 20),
            deadline_claims=[c1, c2],
            sources=[SourceRef(kind="email", id="e1")],
        )
        record = ConflictRecord(
            task_id="t1",
            field="deadline",
            claims=[c1, c2],
            proposed="2026-10-20",
            reason="Email preferred",
            status="pending",
            final=None,
        )
        state = {
            "tasks": [task],
            "conflicts": [record],
            "warnings": [],
        }
        return state, task, record

    @patch("agent.nodes.confirm_conflicts.interrupt")
    def test_accept_proposal(self, mock_interrupt):
        mock_interrupt.return_value = "accept"
        state, task, record = self._create_state_with_conflict()

        out_state = confirm_conflicts(state)
        self.assertEqual(record.status, "pending")
        task, record = out_state["tasks"][0], out_state["conflicts"][0]

        mock_interrupt.assert_called_once()
        self.assertEqual(record.status, "confirmed")
        self.assertEqual(record.final, "2026-10-20")
        self.assertEqual(task.deadline, date(2026, 10, 20))

    @patch("agent.nodes.confirm_conflicts.interrupt")
    def test_override_with_another_valid_claim(self, mock_interrupt):
        mock_interrupt.return_value = "2026-10-18"
        state, task, record = self._create_state_with_conflict()

        out_state = confirm_conflicts(state)
        self.assertEqual(record.status, "pending")
        task, record = out_state["tasks"][0], out_state["conflicts"][0]

        mock_interrupt.assert_called_once()
        self.assertEqual(record.status, "overridden")
        self.assertEqual(record.final, "2026-10-18")
        self.assertEqual(task.deadline, date(2026, 10, 18))

    @patch("agent.nodes.confirm_conflicts.interrupt")
    def test_reject_date_not_in_claims(self, mock_interrupt):
        mock_interrupt.return_value = "2026-12-31"  # Not in claims
        state, task, record = self._create_state_with_conflict()

        out_state = confirm_conflicts(state)
        self.assertEqual(record.status, "pending")
        task, record = out_state["tasks"][0], out_state["conflicts"][0]

        mock_interrupt.assert_called_once()
        # Kept proposed date
        self.assertEqual(record.status, "confirmed")
        self.assertEqual(record.final, "2026-10-20")
        self.assertEqual(task.deadline, date(2026, 10, 20))
        # Appends warning
        self.assertTrue(any("does not match any claim" in w for w in out_state.get("warnings", [])))

    @patch("agent.nodes.confirm_conflicts.config")
    @patch("agent.nodes.confirm_conflicts.interrupt")
    def test_confirm_conflicts_false_auto_accepts_with_warning(self, mock_interrupt, mock_config):
        mock_config.CONFIRM_CONFLICTS = False
        state, task, record = self._create_state_with_conflict()

        out_state = confirm_conflicts(state)
        self.assertEqual(record.status, "pending")
        task, record = out_state["tasks"][0], out_state["conflicts"][0]

        mock_interrupt.assert_not_called()
        self.assertEqual(record.status, "auto_accepted")
        self.assertEqual(record.final, "2026-10-20")
        self.assertEqual(task.deadline, date(2026, 10, 20))
        self.assertTrue(any("auto-accepted" in w for w in out_state.get("warnings", [])))

    @patch("agent.nodes.confirm_conflicts.interrupt")
    def test_no_pending_conflicts_means_no_interrupt(self, mock_interrupt):
        # Empty conflicts list
        state1 = {"tasks": [], "conflicts": [], "warnings": []}
        out1 = confirm_conflicts(state1)
        mock_interrupt.assert_not_called()

        # All conflicts already confirmed / not pending
        c1 = DeadlineClaim(value=date(2026, 10, 18), source=SourceRef(kind="lms", id="lms1"))
        record = ConflictRecord(
            task_id="t1",
            field="deadline",
            claims=[c1],
            proposed="2026-10-18",
            reason="single claim",
            status="confirmed",
            final="2026-10-18",
        )
        state2 = {"tasks": [], "conflicts": [record], "warnings": []}
        out2 = confirm_conflicts(state2)
        mock_interrupt.assert_not_called()


if __name__ == "__main__":
    unittest.main()

