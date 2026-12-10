from nl2sql_bench.types import GoldenItem


def test_stratified_presets_are_deterministic_and_keep_rare_difficulties() -> None:
    from nl2sql_bench.questions import question_presets, resolve_questions

    items = [
        GoldenItem(f"q{i}", "Fixture question", "SELECT 1", "fixture", difficulty, {})
        for i, difficulty in enumerate(["easy"] * 18 + ["medium"] * 10 + ["hard"])
    ]
    presets = question_presets([], [])
    first = resolve_questions(items, presets, {"preset": "스모크 테스트"})
    explicit = {"preset": "난이도별 균등 샘플", "n": 10, "seed": 0}
    assert len(first.ids) == 10
    assert first.counts_by_difficulty == {"easy": 6, "medium": 3, "hard": 1}
    assert first.ids == resolve_questions(items, presets, explicit).ids
    assert first.ids != resolve_questions(items, presets, {**explicit, "seed": 19}).ids
    assert first.ids == resolve_questions(items, presets, {"ids": first.ids, "preset": "스모크 테스트"},
                                         resolved=True).ids
