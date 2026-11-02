"""
Unit tests for Orchestrator Tools (Milestone M2).
Tests use mocked LLM calls — no real API key required.
Can be executed with: python -m unittest tests/test_tools.py
"""

from __future__ import annotations
import unittest
from unittest.mock import MagicMock, patch
from datetime import date

from agent.models import (
    RawEmail, RawLMSItem, Task, EmailVerdict, DuplicateResult,
    DuplicateGroup, DeadlineClaim, SourceRef,
)
from agent.tools.registry import TOOL_REGISTRY, get_tool, all_tool_names
from agent.tools.duplicate_checker import _validate_groups, _merge_task_group
from agent.tools.conflict_resolver import _pick_by_heuristic


# ─── Registry Tests ──────────────────────────────────────────────────────────

class TestToolRegistry(unittest.TestCase):
    def test_all_expected_tools_registered(self):
        names = all_tool_names()
        for expected in ["classify_emails", "extract_tasks", "check_duplicates",
                         "resolve_conflicts", "estimate_effort", "finish"]:
            self.assertIn(expected, names)

    def test_get_existing_tool(self):
        entry = get_tool("classify_emails")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.name, "classify_emails")

    def test_get_nonexistent_tool(self):
        self.assertIsNone(get_tool("delete_everything"))


# ─── Duplicate Checker Logic Tests ───────────────────────────────────────────

class TestDuplicateChecker(unittest.TestCase):
    def _make_task(self, task_id: str, title: str) -> Task:
        return Task(
            task_id=task_id,
            title=title,
            task_type="assignment",
            sources=[SourceRef(kind="email", id="e1")],
        )

    def test_validate_groups_valid(self):
        task_ids = {"t1", "t2", "t3"}
        groups = [
            DuplicateGroup(task_ids=["t1", "t2"], merged_title="DBMS Assignment 3", confidence=0.9, reason="same"),
        ]
        valid, errors = _validate_groups(groups, task_ids)
        self.assertEqual(len(valid), 1)
        self.assertEqual(len(errors), 0)

    def test_validate_groups_unknown_id(self):
        task_ids = {"t1", "t2"}
        groups = [
            DuplicateGroup(task_ids=["t1", "t99"], merged_title="Merged", confidence=0.9, reason="x"),
        ]
        valid, errors = _validate_groups(groups, task_ids)
        self.assertEqual(len(valid), 0)
        self.assertGreater(len(errors), 0)

    def test_validate_groups_single_id(self):
        task_ids = {"t1"}
        groups = [
            DuplicateGroup(task_ids=["t1"], merged_title="Singular", confidence=0.9, reason="x"),
        ]
        valid, errors = _validate_groups(groups, task_ids)
        self.assertEqual(len(valid), 0)
        self.assertGreater(len(errors), 0)

    def test_validate_groups_duplicate_id_across_groups(self):
        task_ids = {"t1", "t2", "t3"}
        groups = [
            DuplicateGroup(task_ids=["t1", "t2"], merged_title="A", confidence=0.9, reason="x"),
            DuplicateGroup(task_ids=["t2", "t3"], merged_title="B", confidence=0.9, reason="y"),
        ]
        valid, errors = _validate_groups(groups, task_ids)
        # t2 appears in both — second group should be rejected
        self.assertEqual(len(valid), 1)
        self.assertGreater(len(errors), 0)

    def test_merge_task_group_merges_sources(self):
        t1 = Task(
            task_id="t1", title="DBMS A3",
            task_type="assignment",
            sources=[SourceRef(kind="email", id="e1")],
            deadline_claims=[DeadlineClaim(value=date(2026, 10, 20), source=SourceRef(kind="email", id="e1"))],
        )
        t2 = Task(
            task_id="t2", title="DBMS Assignment 3",
            task_type="assignment",
            sources=[SourceRef(kind="lms", id="lms1")],
            deadline_claims=[DeadlineClaim(value=date(2026, 10, 18), source=SourceRef(kind="lms", id="lms1"))],
        )
        group = DuplicateGroup(task_ids=["t1", "t2"], merged_title="DBMS Assignment 3", confidence=0.9, reason="same")
        merged = _merge_task_group(group, {"t1": t1, "t2": t2})
        # Merged task should have 2 sources and 2 deadline claims
        self.assertEqual(len(merged.sources), 2)
        self.assertEqual(len(merged.deadline_claims), 2)
        self.assertEqual(merged.title, "DBMS Assignment 3")


# ─── Conflict Resolver Tests ─────────────────────────────────────────────────

class TestConflictResolver(unittest.TestCase):
    def _make_claim(self, date_val: date, source_kind: str, source_id: str) -> DeadlineClaim:
        return DeadlineClaim(value=date_val, source=SourceRef(kind=source_kind, id=source_id))

    def test_heuristic_prefers_email_over_lms(self):
        claims = [
            self._make_claim(date(2026, 10, 18), "lms", "lms1"),
            self._make_claim(date(2026, 10, 20), "email", "e1"),
        ]
        chosen, reason = _pick_by_heuristic(claims)
        # Email claim should win
        self.assertEqual(chosen.source.kind, "email")

    def test_heuristic_prefers_later_source_time(self):
        from datetime import datetime, timezone
        claims = [
            DeadlineClaim(
                value=date(2026, 10, 18),
                source=SourceRef(kind="lms", id="lms1"),
                source_time=datetime(2026, 10, 5, tzinfo=timezone.utc),
            ),
            DeadlineClaim(
                value=date(2026, 10, 20),
                source=SourceRef(kind="lms", id="lms2"),
                source_time=datetime(2026, 10, 7, tzinfo=timezone.utc),
            ),
        ]
        chosen, reason = _pick_by_heuristic(claims)
        # Later source_time (Oct 7) should win
        self.assertEqual(str(chosen.value), "2026-10-20")


# ─── Email Classifier Tests ───────────────────────────────────────────────────

class TestEmailClassifier(unittest.TestCase):
    def test_empty_list(self):
        from agent.tools.email_classifier import classify_emails
        result = classify_emails([])
        self.assertEqual(result, {})

    @patch("agent.tools.email_classifier.config")
    def test_no_api_key_defaults_to_academic(self, mock_config):
        from agent.tools.email_classifier import classify_emails
        mock_config.GROQ_API_KEY = ""
        mock_config.TOOL_MODEL = "llama-3.1-8b-instant"
        emails = [
            RawEmail(id="e1", subject="Test", sender="prof@uni.edu", date="2026-11-01", body="Hello"),
        ]
        result = classify_emails(emails)
        self.assertEqual(result["e1"].is_academic, True)
        # With no API key, either defaults to academic (dev mode) or fails gracefully
        self.assertTrue(result["e1"].is_academic)
        self.assertIsInstance(result["e1"].reason, str)


if __name__ == "__main__":
    unittest.main()
