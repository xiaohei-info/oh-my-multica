"""The rendered authoring issue description stays under the work item limit (whole-body budget, not just per source)."""
from __future__ import annotations

import pytest

import omac.pipeline.tasks as tasks_module
from omac.core.manifest import Contract
from omac.core.taskmeta import TaskKind
from omac.engines import create_engine
from omac.engines.models import EngineConfig
from omac.errors import ValidationError
from omac.pipeline.tasks import AuthoringTaskSpec

ENGINE = create_engine("multica", EngineConfig(engine_type="multica", workspace_id="ws"))
CONTRACT = Contract(objective="拆解 feature-x", acceptance=["manifest 可执行"], non_goals=["不写代码"])
REFS = [{"issue_id": "plan-issue", "label": "plan"}, {"issue_id": "acc-issue", "label": "acceptance"}]


def materialize(source_of_truth, refs=REFS, source_change=None):
    spec = AuthoringTaskSpec(kind=TaskKind.DECOMPOSE, title="decompose", dag_key="dag-x", assignee="alice",
                             contract=CONTRACT, source_refs=refs, source_of_truth=source_of_truth)
    spec.source_change = source_change
    body, refs = tasks_module._authoring_materialization(ENGINE, "issue-1", spec, None)
    return body, {ref.get("label"): ref for ref in refs}


def externalized(refs):
    return sorted(label for label, ref in refs.items() if ref.get("content_externalized") is True)


def test_sources_each_under_the_single_limit_but_over_the_body_budget_externalize_the_largest_first():
    plan, acceptance = "计" * 14_000, "验" * 12_000  # 42 KB + 36 KB: each inline-able, together over budget
    body, refs = materialize({"plan": plan, "acceptance": acceptance})

    assert externalized(refs) == ["plan"]
    assert len(body.encode("utf-8")) <= tasks_module._MAX_ISSUE_BODY_BYTES
    assert acceptance in body and plan not in body
    assert "omac work read issue-1 --source plan" in body


def test_externalizes_more_sources_until_the_body_fits():
    body, refs = materialize({"plan": "p" * 60_000, "acceptance": "a" * 58_000})

    assert externalized(refs) == ["acceptance", "plan"]
    assert len(body.encode("utf-8")) <= tasks_module._MAX_ISSUE_BODY_BYTES


def test_a_single_source_under_its_limit_plus_the_template_over_budget_is_externalized():
    body, refs = materialize({"plan": "p" * 54_900}, refs=REFS[:1])

    assert externalized(refs) == ["plan"]
    assert len(body.encode("utf-8")) <= tasks_module._MAX_ISSUE_BODY_BYTES


def test_a_large_source_change_diff_pushes_sources_out_of_the_body():
    change = {"diff": "+" * 30_000, "revision": "r2", "previous_revision": "r1"}
    body, refs = materialize({"plan": "p" * 30_000}, refs=REFS[:1], source_change=change)

    assert externalized(refs) == ["plan"]
    assert len(body.encode("utf-8")) <= tasks_module._MAX_ISSUE_BODY_BYTES


def test_sources_with_a_ref_are_externalized_before_a_larger_one_without_a_ref():
    body, refs = materialize({"design": "d" * 40_000, "plan": "p" * 30_000}, refs=REFS[:1])

    assert externalized(refs) == ["plan"]
    assert "d" * 40_000 in body
    assert len(body.encode("utf-8")) <= tasks_module._MAX_ISSUE_BODY_BYTES


def test_a_body_that_fits_is_left_inline():
    body, refs = materialize({"plan": "p" * 20_000, "acceptance": "a" * 20_000})

    assert externalized(refs) == []
    assert "p" * 20_000 in body and "a" * 20_000 in body


def test_a_body_over_the_hard_limit_without_refs_to_externalize_fails_with_a_fix():
    with pytest.raises(ValidationError, match="no source issue reference") as caught:
        materialize({"design": "d" * 40_000, "notes": "n" * 30_000}, refs=REFS[:1])
    assert "['design', 'notes']" in str(caught.value)


def test_a_single_source_over_its_limit_without_a_ref_still_fails_explicitly():
    with pytest.raises(ValidationError, match="Large upstream artifact 'design'"):
        materialize({"design": "d" * 70_000, "plan": "p"}, refs=REFS[:1])
