import logging
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic_ai.models.test import TestModel
from sqlmodel import Session

from app.backends.base import Task
from app.models import CategoryCache, SortingProject
from app.sorter import (
    Assignment,
    CategorizedItems,
    categorize,
    compute_reorder,
    render_prompt,
    sort_project,
    validate_assignments,
)


def test_render_prompt_with_hits_and_misses():
    prompt = render_prompt(
        categories=["🥬 Vegetables", "🍎 Fruit"],
        description="Supermarket route",
        hits={"Apples": "🍎 Fruit"},
        misses=[Task(id="42", content="Cinnamon")],
    )
    assert "🥬 Vegetables" in prompt
    assert "🍎 Fruit" in prompt
    assert "Supermarket route" in prompt
    assert "Apples" in prompt
    assert "Cinnamon" in prompt
    assert "id=42" in prompt


def test_render_prompt_no_hits_omits_reference_block():
    prompt = render_prompt(
        categories=["A", "B"], description=None, hits={},
        misses=[Task(id="1", content="X")],
    )
    assert "Already assigned" not in prompt


def test_schemas():
    a = Assignment(item_id="1", category_name="A")
    c = CategorizedItems(assignments=[a])
    assert c.assignments[0].item_id == "1"


@pytest.mark.asyncio
async def test_categorize_with_test_model():
    fixed = {
        "assignments": [
            {"item_id": "1", "category_name": "🍎 Fruit"},
            {"item_id": "2", "category_name": "🥬 Vegetables"},
        ]
    }
    model = TestModel(custom_output_args=fixed)

    result = await categorize(
        model=model,
        categories=["🥬 Vegetables", "🍎 Fruit"],
        description=None,
        hits={},
        misses=[Task(id="1", content="Apples"), Task(id="2", content="Lettuce")],
    )

    ids = {a.item_id: a.category_name for a in result.assignments}
    assert ids == {"1": "🍎 Fruit", "2": "🥬 Vegetables"}


def test_validate_assignments_drops_invalid_category():
    raw = CategorizedItems(assignments=[
        Assignment(item_id="1", category_name="Fruit"),
        Assignment(item_id="2", category_name="MadeUp"),
    ])
    valid = validate_assignments(
        raw, categories=["Fruit", "Vegetables"], requested_ids={"1", "2"},
    )
    assert len(valid) == 1
    assert valid[0].item_id == "1"


def test_validate_assignments_drops_unknown_item():
    raw = CategorizedItems(assignments=[
        Assignment(item_id="99", category_name="Fruit"),
    ])
    valid = validate_assignments(
        raw, categories=["Fruit"], requested_ids={"1"},
    )
    assert valid == []


def test_validate_assignments_deduplicates_item_id():
    raw = CategorizedItems(assignments=[
        Assignment(item_id="1", category_name="Fruit"),
        Assignment(item_id="1", category_name="Vegetables"),
    ])
    valid = validate_assignments(
        raw, categories=["Fruit", "Vegetables"], requested_ids={"1"},
    )
    assert len(valid) == 1
    assert valid[0].category_name == "Fruit"


def test_compute_reorder_groups_by_category_preserves_intra_order():
    tasks = [
        Task(id="T1", content="Milk"),
        Task(id="T2", content="Apples"),
        Task(id="T3", content="Yogurt"),
        Task(id="T4", content="Lettuce"),
    ]
    categories = ["🥬 Vegetables", "🍎 Fruit", "🥛 Dairy"]
    assignments = {
        "T1": "🥛 Dairy",
        "T2": "🍎 Fruit",
        "T3": "🥛 Dairy",
        "T4": "🥬 Vegetables",
    }

    ordered = compute_reorder(tasks, categories, assignments)
    assert ordered == ["T4", "T2", "T1", "T3"]


def test_compute_reorder_orphans_go_to_end():
    tasks = [
        Task(id="T1", content="Cinnamon"),
        Task(id="T2", content="Apples"),
    ]
    ordered = compute_reorder(
        tasks, ["🍎 Fruit"], {"T2": "🍎 Fruit"},
    )
    assert ordered == ["T2", "T1"]


@pytest.mark.asyncio
async def test_sort_project_all_hits_skips_llm(session: Session):
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🥬 Vegetables", "🍎 Fruit"],
    ))
    session.add(CategoryCache(project_id=pid, content_key="apples",
                              category_name="🍎 Fruit"))
    session.add(CategoryCache(project_id=pid, content_key="lettuce",
                              category_name="🥬 Vegetables"))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T1", content="Apples"),
        Task(id="T2", content="Lettuce"),
    ])
    backend.reorder = AsyncMock()

    async def _spy(**_):
        raise AssertionError("LLM should not be called")

    reorder_callback_calls: list[tuple] = []

    def _on_reorder(pid_, ids):
        reorder_callback_calls.append((pid_, set(ids)))

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_spy, on_reorder=_on_reorder,
    )

    args = backend.reorder.await_args.args
    assert args[1] == ["T2", "T1"]
    assert reorder_callback_calls == [(pid, {"T1", "T2"})]


@pytest.mark.asyncio
async def test_sort_project_partial_miss_calls_llm_and_writes_cache(session: Session):
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🥬 Vegetables", "🍎 Fruit"],
    ))
    session.add(CategoryCache(project_id=pid, content_key="apples",
                              category_name="🍎 Fruit"))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T1", content="Apples"),
        Task(id="T2", content="Cinnamon"),
    ])
    backend.reorder = AsyncMock()

    async def _llm(**kw):
        assert {t.id for t in kw["misses"]} == {"T2"}
        # Assign to a different category from T1 so a reorder is required.
        return CategorizedItems(assignments=[
            Assignment(item_id="T2", category_name="🥬 Vegetables"),
        ])

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_llm, on_reorder=lambda p, ids: None,
    )

    cinnamon = session.get(CategoryCache, (pid, "cinnamon"))
    assert cinnamon is not None
    assert cinnamon.category_name == "🥬 Vegetables"
    backend.reorder.assert_awaited_once()


def test_render_prompt_with_additional_instructions():
    prompt = render_prompt(
        categories=["A", "B"],
        description=None,
        hits={},
        misses=[Task(id="1", content="Apples")],
        additional_instructions="fix obvious typos",
    )
    assert "fix obvious typos" in prompt
    assert "transformed_content" in prompt


def test_render_prompt_without_additional_instructions():
    prompt = render_prompt(
        categories=["A", "B"],
        description=None,
        hits={},
        misses=[Task(id="1", content="Apples")],
    )
    assert "transformed_content" not in prompt


@pytest.mark.asyncio
async def test_sort_project_applies_transformation_and_caches_it(session: Session):
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🍎 Fruit"],
        additional_instructions="fix obvious typos",
    ))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T1", content="Aplles"),
        Task(id="T2", content="Milk"),
    ])
    backend.reorder = AsyncMock()
    backend.update_task_content = AsyncMock()

    async def _llm(**kw):
        return CategorizedItems(assignments=[
            Assignment(item_id="T1", category_name="🍎 Fruit",
                       transformed_content="Apples"),
            Assignment(item_id="T2", category_name="🍎 Fruit",
                       transformed_content=None),
        ])

    update_calls: list[tuple] = []

    def _on_reorder(pid_, ids):
        pass

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_llm, on_reorder=_on_reorder,
    )

    # update_task_content called for T1 (typo fixed), not T2 (no change)
    backend.update_task_content.assert_awaited_once()
    call_args = backend.update_task_content.await_args
    assert call_args.args[1] == "T1"
    assert call_args.args[2] == "Apples"

    # cache row has transformed_content populated
    row = session.get(CategoryCache, (pid, "aplles"))
    assert row is not None
    assert row.transformed_content == "Apples"


@pytest.mark.asyncio
async def test_sort_project_keeps_a_name_changed_meanwhile(session: Session):
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🍎 Fruit"],
        additional_instructions="fix obvious typos",
    ))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(side_effect=[
        [Task(id="T1", content="Aplles")],
        [Task(id="T1", content="Pears")],  # renamed while the LLM was busy
    ])
    backend.update_task_content = AsyncMock()

    async def _llm(**kw):
        return CategorizedItems(assignments=[
            Assignment(item_id="T1", category_name="🍎 Fruit",
                       transformed_content="Apples"),
        ])

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x", categorize_fn=_llm,
    )
    backend.update_task_content.assert_not_awaited()


@pytest.mark.asyncio
async def test_sort_project_does_not_place_a_renamed_task_by_its_old_name(session: Session):
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🥛 Dairy", "🍎 Fruit"],
    ))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(side_effect=[
        [Task(id="T1", content="Apple"), Task(id="T2", content="Milk")],
        [Task(id="T1", content="Apple"), Task(id="T2", content="Lemon")],
    ])
    backend.reorder = AsyncMock()

    async def _llm(**kw):
        return CategorizedItems(assignments=[
            Assignment(item_id="T1", category_name="🍎 Fruit"),
            Assignment(item_id="T2", category_name="🥛 Dairy"),
        ])

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x", categorize_fn=_llm,
    )
    backend.reorder.assert_not_awaited()


@pytest.mark.asyncio
async def test_sort_project_cached_transformation_applied_on_hit(session: Session):
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🍎 Fruit"],
        additional_instructions="fix obvious typos",
    ))
    session.add(CategoryCache(
        project_id=pid, content_key="aplles",
        category_name="🍎 Fruit", transformed_content="Apples",
    ))
    session.add(CategoryCache(
        project_id=pid, content_key="milk",
        category_name="🍎 Fruit", transformed_content=None,
    ))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T1", content="Aplles"),
        Task(id="T2", content="Milk"),
    ])
    backend.reorder = AsyncMock()
    backend.update_task_content = AsyncMock()

    async def _spy(**_):
        raise AssertionError("LLM should not be called on full cache hit")

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_spy, on_reorder=lambda p, ids: None,
    )

    # update_task_content called for T1 (cached transform differs from content)
    backend.update_task_content.assert_awaited_once()
    call_args = backend.update_task_content.await_args
    assert call_args.args[1] == "T1"
    assert call_args.args[2] == "Apples"


@pytest.mark.asyncio
async def test_sort_project_suppression_covers_updated_ids(session: Session):
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🍎 Fruit", "🥛 Dairy"],
        additional_instructions="fix typos",
    ))
    session.add(CategoryCache(
        project_id=pid, content_key="aplles",
        category_name="🍎 Fruit", transformed_content="Apples",
    ))
    session.add(CategoryCache(
        project_id=pid, content_key="milk",
        category_name="🥛 Dairy", transformed_content=None,
    ))
    session.commit()

    backend = MagicMock()
    # Put Milk (Dairy, idx 1) before Aplles (Fruit, idx 0) so sorting must
    # reorder — otherwise the "no-op reorder" short-circuit kicks in and
    # T2 wouldn't appear in the suppression set.
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T2", content="Milk"),
        Task(id="T1", content="Aplles"),
    ])
    backend.reorder = AsyncMock()
    backend.update_task_content = AsyncMock()

    on_reorder_calls: list[tuple] = []

    def _on_reorder(pid_, ids):
        on_reorder_calls.append((pid_, set(ids)))

    async def _spy(**_):
        raise AssertionError("LLM should not be called")

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_spy, on_reorder=_on_reorder,
    )

    assert len(on_reorder_calls) == 1
    _, affected = on_reorder_calls[0]
    # Both T1 (content update) and T2 (reorder) should be in affected
    assert "T1" in affected
    assert "T2" in affected


@pytest.mark.asyncio
async def test_sort_project_partial_miss_log_records(
    session: Session, caplog: pytest.LogCaptureFixture
):
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🥬 Vegetables", "🍎 Fruit"],
    ))
    session.add(CategoryCache(project_id=pid, content_key="apples",
                              category_name="🍎 Fruit"))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T1", content="Apples"),
        Task(id="T2", content="Cinnamon"),
    ])
    backend.reorder = AsyncMock()

    # Put T2 in a different category so sorting reorders.
    llm_category = "🥬 Vegetables"

    async def _llm(**kw):
        return CategorizedItems(assignments=[
            Assignment(item_id="T2", category_name=llm_category),
        ])

    caplog.set_level(logging.INFO, logger="app.sorter")
    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_llm, on_reorder=lambda p, ids: None,
    )

    messages = [r.message for r in caplog.records]

    # cache hit line for Apples
    cache_hit_lines = [m for m in messages if "cache hit" in m]
    assert any("Apples" in m and "🍎 Fruit" in m for m in cache_hit_lines), (
        f"Expected a cache hit line with 'Apples' and '🍎 Fruit', got: {cache_hit_lines}"
    )

    # need LLM line for Cinnamon
    need_llm_lines = [m for m in messages if "need LLM" in m]
    assert any("Cinnamon" in m for m in need_llm_lines), (
        f"Expected a need-LLM line with 'Cinnamon', got: {need_llm_lines}"
    )

    # LLM categorized line for Cinnamon
    llm_cat_lines = [m for m in messages if "LLM categorized" in m]
    assert any("Cinnamon" in m and llm_category in m for m in llm_cat_lines), (
        f"Expected an LLM categorized line with 'Cinnamon' and '{llm_category}', got: {llm_cat_lines}"
    )

    # reordered line
    reorder_lines = [m for m in messages if "reordered" in m]
    assert reorder_lines, f"Expected a 'reordered' log line, got messages: {messages}"


@pytest.mark.asyncio
async def test_sort_project_skips_reorder_when_already_sorted(session: Session):
    """No-op reorder short-circuit: when the current order already matches
    the computed order, skip the reorder API call entirely."""
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🥬 Vegetables", "🍎 Fruit"],
    ))
    session.add(CategoryCache(project_id=pid, content_key="lettuce",
                              category_name="🥬 Vegetables"))
    session.add(CategoryCache(project_id=pid, content_key="apples",
                              category_name="🍎 Fruit"))
    session.commit()

    backend = MagicMock()
    # Already in correct order (Vegetables before Fruit)
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T1", content="Lettuce"),
        Task(id="T2", content="Apples"),
    ])
    backend.reorder = AsyncMock()

    async def _llm(**_):
        raise AssertionError("LLM should not be called; all cache hits")

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_llm, on_reorder=lambda p, ids: None,
    )

    backend.reorder.assert_not_awaited()


@pytest.mark.asyncio
async def test_sort_project_writes_terminal_cache_for_transformed_form(
    session: Session,
):
    """When the LLM returns a transformation, the cache should have an
    entry under both the original key AND the transformed key so the
    echo sort cycle hits cache instead of calling the LLM again."""
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🥬 Vegetables", "🍎 Fruit"],
        additional_instructions="add emoji",
    ))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T1", content="tomatte"),
        Task(id="T2", content="apples"),
    ])
    backend.reorder = AsyncMock()
    backend.update_task_content = AsyncMock()

    async def _llm(**kw):
        return CategorizedItems(assignments=[
            Assignment(item_id="T1", category_name="🥬 Vegetables",
                       transformed_content="🍅 Tomate"),
            Assignment(item_id="T2", category_name="🍎 Fruit",
                       transformed_content="🍎 Apples"),
        ])

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_llm, on_reorder=lambda p, ids: None,
    )

    # Original keys cached with transformation
    tomatte = session.get(CategoryCache, (pid, "tomatte"))
    assert tomatte is not None
    assert tomatte.transformed_content == "🍅 Tomate"

    # Terminal keys cached for the transformed form; no further transformation
    tomate_terminal = session.get(CategoryCache, (pid, "🍅 tomate"))
    assert tomate_terminal is not None
    assert tomate_terminal.category_name == "🥬 Vegetables"
    assert tomate_terminal.transformed_content is None


@pytest.mark.asyncio
async def test_sort_project_retries_llm_call_once(session: Session):
    """If the first LLM call raises, try a second time before giving up."""
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🥬 Vegetables", "🍎 Fruit"],
    ))
    session.commit()

    backend = MagicMock()
    backend.get_tasks = AsyncMock(return_value=[
        Task(id="T1", content="Apples"),
        Task(id="T2", content="Lettuce"),
    ])
    backend.reorder = AsyncMock()

    calls = 0

    async def _flaky_llm(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient upstream 400")
        return CategorizedItems(assignments=[
            Assignment(item_id="T1", category_name="🍎 Fruit"),
            Assignment(item_id="T2", category_name="🥬 Vegetables"),
        ])

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_flaky_llm, on_reorder=lambda p, ids: None,
    )

    assert calls == 2
    # Both items should have been categorized and cached
    assert session.get(CategoryCache, (pid, "apples")) is not None
    assert session.get(CategoryCache, (pid, "lettuce")) is not None


@pytest.mark.asyncio
async def test_sort_project_retry_picks_up_new_items(session: Session):
    """On retry, the sorter should re-fetch the task list and include any
    items that were added between attempts."""
    pid = uuid4()
    session.add(SortingProject(
        id=pid, name="Lidl", provider="todoist",
        external_project_id="999",
        categories=["🥬 Vegetables", "🍎 Fruit"],
    ))
    session.commit()

    # First fetch: 2 items. Second fetch (after the first LLM failure):
    # an extra item T3 has appeared.
    fetch_calls = 0

    async def _stateful_get_tasks(_project):
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            return [Task(id="T1", content="Apples"),
                    Task(id="T2", content="Lettuce")]
        return [Task(id="T1", content="Apples"),
                Task(id="T2", content="Lettuce"),
                Task(id="T3", content="Banana")]

    backend = MagicMock()
    backend.get_tasks = _stateful_get_tasks
    backend.reorder = AsyncMock()

    seen_misses: list[set[str]] = []
    llm_calls = 0

    async def _llm(**kw):
        nonlocal llm_calls
        llm_calls += 1
        seen_misses.append({m.content for m in kw["misses"]})
        if llm_calls == 1:
            raise RuntimeError("flaky")
        return CategorizedItems(assignments=[
            Assignment(item_id=m.id, category_name="🍎 Fruit")
            for m in kw["misses"]
        ])

    await sort_project(
        project_id=pid, session=session,
        backend=backend, llm_model="x",
        categorize_fn=_llm, on_reorder=lambda p, ids: None,
    )

    # First attempt saw only {Apples, Lettuce}, retry saw those plus Banana
    assert seen_misses[0] == {"Apples", "Lettuce"}
    assert seen_misses[1] == {"Apples", "Lettuce", "Banana"}
    assert session.get(CategoryCache, (pid, "banana")) is not None
