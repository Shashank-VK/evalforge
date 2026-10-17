from pathlib import Path
from types import SimpleNamespace

from typer.testing import CliRunner

from evalforge import cli
from evalforge.config import Settings
from evalforge.exceptions import ValidationFailedError


runner = CliRunner()


def test_get_repo_uses_configured_database_path(monkeypatch, tmp_path):
    db_path = tmp_path / "cli.db"
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(db_path=str(db_path)))

    repo = cli.get_repo()

    assert repo.db_path == str(db_path)
    repo.close()


def make_spec():
    return SimpleNamespace(
        name="test-experiment",
        cases="datasets/test.jsonl",
        spec_hash="spec-hash",
        configs=[
            SimpleNamespace(
                id="cfg-1",
                provider="mock",
                model="mock-v1",
                config_hash="config-hash",
            )
        ],
        scorers=["contains"],
        seed=42,
    )


def make_run(run_id="run-1", completed_cases=1):
    return SimpleNamespace(
        id=run_id,
        completed_cases=completed_cases,
        experiment_spec={
            "name": "test-experiment",
            "cases": "datasets/support.jsonl",
            "configs": [
                {
                    "id": "cfg-1",
                    "provider": "mock",
                    "model": "mock-v1",
                    "prompt": "Question: {{ question }}",
                }
            ],
        },
    )


class FakeRepo:
    def __init__(self, run=None):
        self.run = run
        self.closed = False
        self.cleared = False

    def get_run(self, run_id):
        if self.run is None:
            return None
        return self.run if run_id == self.run.id else None

    def clear_all(self):
        self.cleared = True

    async def aclose(self):
        self.closed = True


def test_validate_prints_dataset_and_configuration_summary(monkeypatch):
    spec = make_spec()
    dataset = SimpleNamespace(name="test", cases=["case-1"], content_hash="dataset-hash")
    monkeypatch.setattr(cli.Planner, "load_experiment_spec", lambda _: spec)
    monkeypatch.setattr(cli.Planner, "resolve_file_path", lambda path, base_dir: Path(path))
    monkeypatch.setattr(cli.Planner, "load_dataset", lambda _: dataset)

    result = runner.invoke(cli.app, ["validate", "experiments/test.yaml"])

    assert result.exit_code == 0
    assert "Specification is valid" in result.output
    assert "test-experiment" in result.output
    assert "1 valid cases" in result.output
    assert "provider=mock" in result.output


def test_validate_reports_validation_failures(monkeypatch):
    def fail_to_load(_):
        raise ValidationFailedError("bad experiment")

    monkeypatch.setattr(cli.Planner, "load_experiment_spec", fail_to_load)

    result = runner.invoke(cli.app, ["validate", "bad.yaml"])

    assert result.exit_code == 1
    assert "Validation Error" in result.output
    assert "bad experiment" in result.output


def test_validate_reports_unexpected_failures(monkeypatch):
    monkeypatch.setattr(cli.Planner, "load_experiment_spec", lambda _: (_ for _ in ()).throw(RuntimeError("boom")))

    result = runner.invoke(cli.app, ["validate", "bad.yaml"])

    assert result.exit_code == 1
    assert "Unexpected Error" in result.output
    assert "boom" in result.output


def test_run_applies_overrides_scores_completed_run_and_closes_repo(monkeypatch):
    spec = make_spec()
    run = make_run()
    repo = FakeRepo(run)
    calls = {}
    summaries = []

    class FakeExecutor:
        def __init__(self, repository):
            calls["repository"] = repository

        async def run_experiment(self, **kwargs):
            calls["run_kwargs"] = kwargs
            return run

    async def fake_score(**kwargs):
        calls["score_kwargs"] = kwargs
        return ["score"]

    monkeypatch.setattr(cli, "get_repo", lambda: repo)
    monkeypatch.setattr(cli.Planner, "load_experiment_spec", lambda _: spec)
    monkeypatch.setattr(cli, "Executor", FakeExecutor)
    monkeypatch.setattr(cli.ScorerRegistry, "execute_scorers_for_run", fake_score)
    monkeypatch.setattr(cli.ConsoleReporter, "print_run_summary", summaries.append)

    result = runner.invoke(
        cli.app,
        [
            "run",
            "experiments/test.yaml",
            "--max-concurrency",
            "2",
            "--spending-cap",
            "1.5",
            "--seed",
            "7",
        ],
    )

    assert result.exit_code == 0
    assert spec.seed == 7
    assert calls["repository"] is repo
    assert calls["run_kwargs"]["max_concurrency"] == 2
    assert calls["run_kwargs"]["spending_cap_usd"] == 1.5
    assert calls["score_kwargs"]["run_id"] == run.id
    assert repo.closed is True
    assert summaries == [run]


def test_run_can_skip_scoring_when_requested(monkeypatch):
    spec = make_spec()
    run = make_run(completed_cases=0)
    repo = FakeRepo(run)
    score_calls = []

    class FakeExecutor:
        def __init__(self, repository):
            pass

        async def run_experiment(self, **kwargs):
            return run

    async def fake_score(**kwargs):
        score_calls.append(kwargs)
        return []

    monkeypatch.setattr(cli, "get_repo", lambda: repo)
    monkeypatch.setattr(cli.Planner, "load_experiment_spec", lambda _: spec)
    monkeypatch.setattr(cli, "Executor", FakeExecutor)
    monkeypatch.setattr(cli.ScorerRegistry, "execute_scorers_for_run", fake_score)
    monkeypatch.setattr(cli.ConsoleReporter, "print_run_summary", lambda _: None)

    result = runner.invoke(cli.app, ["run", "test.yaml", "--no-score"])

    assert result.exit_code == 0
    assert score_calls == []
    assert repo.closed is True


def test_run_reports_execution_errors(monkeypatch):
    class FailingExecutor:
        def __init__(self, repository):
            pass

        async def run_experiment(self, **kwargs):
            raise RuntimeError("run boom")

    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())
    monkeypatch.setattr(cli.Planner, "load_experiment_spec", lambda _: make_spec())
    monkeypatch.setattr(cli, "Executor", FailingExecutor)

    result = runner.invoke(cli.app, ["run", "test.yaml"])

    assert result.exit_code == 1
    assert "Execution Error" in result.output
    assert "run boom" in result.output


def test_resume_reports_missing_run(monkeypatch):
    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())

    result = runner.invoke(cli.app, ["resume", "missing-run"])

    assert result.exit_code == 1
    assert "Run missing-run not found" in result.output


def test_resume_executes_remaining_work_and_rescores(monkeypatch):
    run = make_run()
    repo = FakeRepo(run)
    calls = {}
    summaries = []

    class FakeExecutor:
        def __init__(self, repository):
            pass

        async def run_experiment(self, **kwargs):
            calls["resume_kwargs"] = kwargs
            return run

    async def fake_score(**kwargs):
        calls["score_kwargs"] = kwargs
        return ["score"]

    monkeypatch.setattr(cli, "get_repo", lambda: repo)
    monkeypatch.setattr(cli, "Executor", FakeExecutor)
    monkeypatch.setattr(cli.ScorerRegistry, "execute_scorers_for_run", fake_score)
    monkeypatch.setattr(cli.ConsoleReporter, "print_run_summary", summaries.append)

    result = runner.invoke(cli.app, ["resume", run.id])

    assert result.exit_code == 0
    assert calls["resume_kwargs"]["resume_run_id"] == run.id
    assert calls["score_kwargs"]["run_id"] == run.id
    assert repo.closed is True
    assert summaries == [run]


def test_resume_reports_execution_errors(monkeypatch):
    run = make_run()

    class FailingExecutor:
        def __init__(self, repository):
            pass

        async def run_experiment(self, **kwargs):
            raise RuntimeError("resume boom")

    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo(run))
    monkeypatch.setattr(cli, "Executor", FailingExecutor)

    result = runner.invoke(cli.app, ["resume", run.id])

    assert result.exit_code == 1
    assert "Resume Error" in result.output
    assert "resume boom" in result.output


def test_score_reports_missing_run(monkeypatch):
    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())

    result = runner.invoke(cli.app, ["score", "missing-run"])

    assert result.exit_code == 1
    assert "Run missing-run not found" in result.output


def test_score_persists_requested_scorer_results(monkeypatch):
    run = make_run()
    repo = FakeRepo(run)
    calls = {}
    summaries = []

    async def fake_score(**kwargs):
        calls.update(kwargs)
        return ["score-1", "score-2"]

    monkeypatch.setattr(cli, "get_repo", lambda: repo)
    monkeypatch.setattr(cli.ScorerRegistry, "execute_scorers_for_run", fake_score)
    monkeypatch.setattr(cli.ConsoleReporter, "print_run_summary", summaries.append)

    result = runner.invoke(cli.app, ["score", run.id, "--scorer", "contains"])

    assert result.exit_code == 0
    assert "Computed 2 evaluation score(s)" in result.output
    assert calls["run_id"] == run.id
    assert calls["specific_scorer_name"] == "contains"
    assert repo.closed is True
    assert summaries == [run]


def test_score_reports_scoring_errors(monkeypatch):
    run = make_run()
    repo = FakeRepo(run)

    async def fail_to_score(**kwargs):
        raise RuntimeError("score boom")

    monkeypatch.setattr(cli, "get_repo", lambda: repo)
    monkeypatch.setattr(cli.ScorerRegistry, "execute_scorers_for_run", fail_to_score)

    result = runner.invoke(cli.app, ["score", run.id])

    assert result.exit_code == 1
    assert "Scoring Error" in result.output
    assert "score boom" in result.output


def test_compare_prints_passed_gate_result(monkeypatch):
    comparison = SimpleNamespace(
        gates_passed=True,
        baseline_name="baseline",
        candidate_name="candidate",
        baseline_run_id="baseline-id",
        candidate_run_id="candidate-id",
        quality_delta=0.1,
        latency_p50_delta_ms=0.0,
        cost_delta_usd=0.0,
        regressions=[],
        improvements=[],
        gate_evaluations=[],
    )
    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())
    monkeypatch.setattr(cli.GateEvaluator, "load_gate_config", lambda _: "gate-config")
    monkeypatch.setattr(cli.RunComparator, "compare", lambda *args, **kwargs: comparison)
    monkeypatch.setattr(cli.ConsoleReporter, "print_comparison", lambda value: value)

    result = runner.invoke(cli.app, ["compare", "baseline-id", "candidate-id", "--gate", "gates.yaml"])

    assert result.exit_code == 0
    assert "CI GATE PASSED" in result.output


def test_compare_exits_nonzero_for_failed_gate(monkeypatch):
    comparison = SimpleNamespace(gates_passed=False)
    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())
    monkeypatch.setattr(cli.GateEvaluator, "load_gate_config", lambda _: "gate-config")
    monkeypatch.setattr(cli.RunComparator, "compare", lambda *args, **kwargs: comparison)
    monkeypatch.setattr(cli.ConsoleReporter, "print_comparison", lambda value: value)

    result = runner.invoke(cli.app, ["compare", "baseline-id", "candidate-id", "--gate", "gates.yaml"])

    assert result.exit_code == 1
    assert "CI GATE FAILURE" in result.output


def test_compare_without_gate_skips_gate_status_message(monkeypatch):
    comparison = SimpleNamespace(gates_passed=True)
    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())
    monkeypatch.setattr(cli.RunComparator, "compare", lambda *args, **kwargs: comparison)
    monkeypatch.setattr(cli.ConsoleReporter, "print_comparison", lambda value: value)

    result = runner.invoke(cli.app, ["compare", "baseline-id", "candidate-id"])

    assert result.exit_code == 0
    assert "CI GATE" not in result.output


def test_compare_reports_comparison_errors(monkeypatch):
    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())
    monkeypatch.setattr(cli.RunComparator, "compare", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("compare boom")))

    result = runner.invoke(cli.app, ["compare", "baseline-id", "candidate-id"])

    assert result.exit_code == 1
    assert "Comparison Error" in result.output
    assert "compare boom" in result.output


def test_export_supports_html_and_json_formats(monkeypatch, tmp_path):
    repo = FakeRepo()
    exports = []
    monkeypatch.setattr(cli, "get_repo", lambda: repo)
    monkeypatch.setattr(
        cli.HtmlReporter,
        "export_to_file",
        lambda run_id, repository, output: exports.append(("html", run_id, repository, output)),
    )
    monkeypatch.setattr(
        cli.JsonReporter,
        "export_to_file",
        lambda run_id, repository, output: exports.append(("json", run_id, repository, output)),
    )

    html_path = tmp_path / "report.html"
    json_path = tmp_path / "report.json"
    html_result = runner.invoke(cli.app, ["export", "run-123", "--format", "html", "--output", str(html_path)])
    json_result = runner.invoke(cli.app, ["export", "run-123", "--format", "json", "--output", str(json_path)])

    assert html_result.exit_code == 0
    assert json_result.exit_code == 0
    assert exports == [
        ("html", "run-123", repo, str(html_path)),
        ("json", "run-123", repo, str(json_path)),
    ]


def test_export_rejects_unsupported_format(monkeypatch):
    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())

    result = runner.invoke(cli.app, ["export", "run-123", "--format", "xml"])

    assert result.exit_code == 1
    assert "Unsupported format" in result.output


def test_export_reports_reporter_errors(monkeypatch):
    monkeypatch.setattr(cli, "get_repo", lambda: FakeRepo())
    monkeypatch.setattr(
        cli.HtmlReporter,
        "export_to_file",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("export boom")),
    )

    result = runner.invoke(cli.app, ["export", "run-123"])

    assert result.exit_code == 1
    assert "Export Error" in result.output
    assert "export boom" in result.output


def test_demo_reset_rejects_explicit_wrong_key(monkeypatch):
    settings = Settings(demo_mode=True, demo_admin_key="configured-key")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    result = runner.invoke(cli.app, ["demo-reset", "--key", "wrong-key"])

    assert result.exit_code == 1
    assert "invalid demo admin key" in result.output.lower()


def test_demo_reset_is_disabled_before_authentication(monkeypatch):
    settings = Settings(demo_mode=False, demo_admin_key="configured-key")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    result = runner.invoke(cli.app, ["demo-reset", "--key", "wrong-key"])

    assert result.exit_code == 1
    assert "disabled outside demo mode" in result.output.lower()


def test_demo_reset_uses_configured_key_and_reseeds(monkeypatch):
    settings = Settings(demo_mode=True, demo_admin_key="configured-key")
    repo = FakeRepo()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_repo", lambda: repo)
    monkeypatch.setattr("evalforge.seed.seed_demo_data", lambda repository: ["run-a", "run-b"])

    result = runner.invoke(cli.app, ["demo-reset"])

    assert result.exit_code == 0
    assert repo.cleared is True
    assert "Seeded 2 runs" in result.output


def test_serve_passes_host_and_port_to_uvicorn(monkeypatch):
    calls = []
    fake_uvicorn = SimpleNamespace(run=lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setitem(__import__("sys").modules, "uvicorn", fake_uvicorn)

    result = runner.invoke(cli.app, ["serve", "--host", "0.0.0.0", "--port", "9000"])

    assert result.exit_code == 0
    assert calls == [(
        ("evalforge.server.app:app",),
        {"host": "0.0.0.0", "port": 9000, "reload": False},
    )]
