"""Production infrastructure pushes must declare their blast radius."""

from pathlib import Path


def test_full_infra_deploy_is_explicit_opt_in():
    workflow = (Path(__file__).parents[1] / ".github/workflows/deploy-infra.yml").read_text()
    assert "Require explicit deployment scope" in workflow
    assert "Conflicting deployment scopes" in workflow
    assert "Infra deployment requires an explicit scoped or full release marker" in workflow
    assert "if: ${{ contains(github.event.head_commit.message, '[full-infra-deploy]') }}" in workflow
    assert "if: ${{ contains(github.event.head_commit.message, '[scoped-monthly-readiness]') }}" in workflow


def test_predictor_dispatch_pull_request_only_tests_the_scoped_change():
    workflow = (Path(__file__).parents[1] / ".github/workflows/deploy-infra.yml").read_text()
    test_job, deploy_job = workflow.split("\n  deploy:\n", 1)
    assert "pull_request:" in test_job
    assert "EUCLIDEAN_TEST_SYNTHESIZED_TEMPLATE" in test_job
    assert "id-token: write" not in test_job
    assert "AWS_ACCESS_KEY_ID_INPUT:" not in test_job
    assert "if: github.ref == 'refs/heads/main' && " in deploy_job
    assert "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')" in deploy_job
    assert "--scope predictor-dispatch --sha" in deploy_job
    assert "--scope alpha-input-pinning --sha" in deploy_job
    assert "--scope alpha-receipt --sha" in deploy_job
    assert "if: ${{ contains(github.event.head_commit.message, '[scoped-alpha-receipt]') }}" in deploy_job
