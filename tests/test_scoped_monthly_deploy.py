"""The month-end release must not carry unrelated infrastructure drift."""

import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "infra" / "tools"))
import deploy_scoped_monthly
from deploy_scoped_monthly import HIGH_MEMORY_TASK_ARN, scoped_ibes_template, scoped_template
from deploy_scoped_monthly import scoped_predictor_dispatch_template, scoped_alpha_input_pinning_template, ALPHA_INPUT_PINNING_FIELDS


def _templates():
    current = {"Resources": {
        "Pipeline": {"Type": "AWS::StepFunctions::StateMachine", "Properties": {
            "DefinitionString": "old", "StateMachineName": "monthly",
        }},
        "StepFunctionRoleC4BAB6F8": {"Type": "AWS::IAM::Role", "Properties": {
            "Policies": [{"PolicyDocument": {"Statement": [{
                "Action": "ecs:RunTask", "Resource": ["existing-task"],
            }]}}],
        }},
        "UnrelatedRetention": {"Type": "AWS::S3::Bucket", "Properties": {
            "LifecycleConfiguration": "deployed",
        }},
    }}
    candidate = copy.deepcopy(current)
    candidate["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = "new"
    candidate["Resources"]["StepFunctionRoleC4BAB6F8"]["Properties"]["Policies"][0][
        "PolicyDocument"
    ]["Statement"][0]["Resource"].append(HIGH_MEMORY_TASK_ARN)
    candidate["Resources"]["UnrelatedRetention"]["Properties"][
        "LifecycleConfiguration"
    ] = "unreleased"
    return current, candidate


def test_scoped_template_preserves_unrelated_live_resources():
    current, candidate = _templates()
    result = scoped_template(current, candidate)
    assert result["Resources"]["UnrelatedRetention"] == current["Resources"][
        "UnrelatedRetention"
    ]
    assert result["Resources"]["Pipeline"]["Properties"]["DefinitionString"] == "new"
    assert current["Resources"]["Pipeline"]["Properties"]["DefinitionString"] == "old"


def test_ibes_scope_copies_only_the_scheduler_roles_and_workflow():
    current, candidate = _templates()
    for template in (current, candidate):
        template["Resources"]["IbesEpsRule"] = {"Type": "AWS::Events::Rule", "Properties": {
            "Description": "IBES", "Targets": [], "ScheduleExpression": "unchanged",
        }}
        template["Resources"]["IbesEpsEventsRoleA176D860"] = {
            "Type": "AWS::IAM::Role", "Properties": {"Policies": []},
        }
    candidate["Resources"]["IbesEpsRule"]["Properties"]["Targets"] = [{"Arn": "state-machine"}]
    candidate["Resources"]["IbesEpsRule"]["Properties"]["ScheduleExpression"] = "unexpected"
    for name in ("IbesEpsRefresh", "IbesEpsRefreshRole78AA7412"):
        candidate["Resources"][name] = {"Type": "Scoped", "Properties": {}}
    result = scoped_ibes_template(current, candidate)["Resources"]
    assert result["IbesEpsRule"]["Properties"]["Targets"] == [{"Arn": "state-machine"}]
    assert result["IbesEpsRule"]["Properties"]["ScheduleExpression"] == "unchanged"
    assert result["Pipeline"] == current["Resources"]["Pipeline"]
    assert result["UnrelatedRetention"] == current["Resources"]["UnrelatedRetention"]


def test_scoped_template_rejects_extra_iam_permission():
    current, candidate = _templates()
    candidate["Resources"]["StepFunctionRoleC4BAB6F8"]["Properties"]["Policies"][0][
        "PolicyDocument"
    ]["Statement"][0]["Resource"].append("unexpected-task")
    with pytest.raises(RuntimeError, match="changes IAM beyond"):
        scoped_template(current, candidate)


def test_scoped_template_accepts_pipeline_only_revision_after_iam_cutover():
    current, candidate = _templates()
    current["Resources"]["StepFunctionRoleC4BAB6F8"]["Properties"]["Policies"] = copy.deepcopy(
        candidate["Resources"]["StepFunctionRoleC4BAB6F8"]["Properties"]["Policies"]
    )
    result = scoped_template(current, candidate)
    assert result["Resources"]["Pipeline"]["Properties"]["DefinitionString"] == "new"
    assert result["Resources"]["StepFunctionRoleC4BAB6F8"] == current["Resources"]["StepFunctionRoleC4BAB6F8"]


def _dispatch_templates():
    current, candidate = _templates()
    definition = {"States": {"FilterCompletedPredictors": {
        "Parameters": {"Payload": {"mode": "dispatch"}},
    }}}
    current["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = json.dumps(definition)
    definition["States"]["FilterCompletedPredictors"]["Parameters"]["Payload"][
        "quality_migration.$"
    ] = "$.monthly_context.quality_migration"
    candidate["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = json.dumps(definition)
    return current, candidate


def test_predictor_dispatch_scope_copies_only_the_mapping_and_rolls_back():
    current, candidate = _dispatch_templates()
    released = scoped_predictor_dispatch_template(current, candidate)
    assert released["Resources"]["Pipeline"] == candidate["Resources"]["Pipeline"]
    assert released["Resources"]["StepFunctionRoleC4BAB6F8"] == current["Resources"]["StepFunctionRoleC4BAB6F8"]
    assert released["Resources"]["UnrelatedRetention"] == current["Resources"]["UnrelatedRetention"]
    assert scoped_predictor_dispatch_template(released, candidate) == released
    assert scoped_predictor_dispatch_template(released, current) == current


@pytest.mark.parametrize("field,value,expected_error", [
    ("quality_migration.$", "$.quality_migration", "Unexpected predictor dispatch migration mapping"),
    ("mode", "reconcile", "changes ASL beyond its migration mapping"),
])
def test_predictor_dispatch_scope_rejects_other_asl_changes(field, value, expected_error):
    current, candidate = _dispatch_templates()
    properties = candidate["Resources"]["Pipeline"]["Properties"]
    definition = json.loads(properties["DefinitionString"])
    definition["States"]["FilterCompletedPredictors"]["Parameters"]["Payload"][field] = value
    properties["DefinitionString"] = json.dumps(definition)
    with pytest.raises(RuntimeError, match=expected_error):
        scoped_predictor_dispatch_template(current, candidate)


def test_scoped_release_uses_existing_cdk_deploy_role(monkeypatch):
    calls = []

    class FakeSts:
        def assume_role(self, **kwargs):
            calls.append(kwargs)
            return {"Credentials": {
                "AccessKeyId": "a", "SecretAccessKey": "b", "SessionToken": "c",
            }}

    monkeypatch.setattr(deploy_scoped_monthly.boto3, "client", lambda *args, **kwargs: FakeSts())
    monkeypatch.setattr(deploy_scoped_monthly.boto3, "Session", lambda **kwargs: kwargs)
    session = deploy_scoped_monthly._deployment_session()
    assert calls == [{
        "RoleArn": deploy_scoped_monthly.DEPLOY_ROLE,
        "RoleSessionName": "ScopedMonthlyRelease",
    }]
    assert session["aws_access_key_id"] == "a"


def test_alpha_manifest_scope_releases_only_two_exact_mappings():
    current, candidate = _templates()
    old = {"States": {"RunAlphaModel": {"Parameters": {"Payload": {"output_key": "unchanged"}}}}}
    new = copy.deepcopy(old)
    new["States"]["RunAlphaModel"]["Parameters"]["Payload"].update(ALPHA_INPUT_PINNING_FIELDS)
    current["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = json.dumps(old)
    candidate["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = json.dumps(new)
    released = scoped_alpha_input_pinning_template(current, candidate)
    expected = copy.deepcopy(current)
    expected["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = json.dumps(new)
    assert released == expected
    assert scoped_alpha_input_pinning_template(released, candidate) == released
    for field in (*ALPHA_INPUT_PINNING_FIELDS, "output_key"):
        wrong = copy.deepcopy(new)
        wrong["States"]["RunAlphaModel"]["Parameters"]["Payload"][field] = "unexpected"
        candidate["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = json.dumps(wrong)
        with pytest.raises(RuntimeError, match="changes ASL beyond"):
            scoped_alpha_input_pinning_template(current, candidate)



def _alpha_receipt_templates():
    current, candidate = _templates()
    path = Path(__file__).parents[1] / "infra/assets/pipeline_definition.json"
    new = json.loads(path.read_text())
    old = copy.deepcopy(new)
    for field in deploy_scoped_monthly.ALPHA_RECEIPT_SELECTOR:
        old["States"]["RunAlphaModel"]["ResultSelector"].pop(field)
    gate = old["States"]["CheckAlphaModelResult"]
    gate.pop("QueryLanguage")
    gate["Choices"][0].pop("Condition")
    gate["Choices"][0]["And"] = deploy_scoped_monthly.ALPHA_RECEIPT_LEGACY_CONDITIONS
    current["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = json.dumps(old)
    candidate["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = json.dumps(new)
    return current, candidate


def test_alpha_receipt_scope_preserves_all_unrelated_resources_and_supports_exact_rollback():
    current, candidate = _alpha_receipt_templates()
    scoped = deploy_scoped_monthly.scoped_alpha_receipt_template
    released = scoped(current, candidate)
    expected = copy.deepcopy(current)
    expected["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = candidate["Resources"]["Pipeline"]["Properties"]["DefinitionString"]
    assert released == expected
    assert scoped(released, candidate) == released
    assert scoped(released, current) == current


@pytest.mark.parametrize("field", ["mapping", "condition", "other_choice", "portfolio_control"])
def test_alpha_receipt_scope_rejects_drift(field):
    current, candidate = _alpha_receipt_templates()
    properties = candidate["Resources"]["Pipeline"]["Properties"]
    definition = json.loads(properties["DefinitionString"])
    states = definition["States"]
    if field == "mapping":
        states["RunAlphaModel"]["ResultSelector"]["consumption_receipt_sha256.$"] = "$.Payload.output_sha256"
    elif field == "condition":
        states["CheckAlphaModelResult"]["Choices"][0]["Condition"] = "{% true %}"
    elif field == "other_choice":
        states["CheckAlphaModelResult"]["Choices"].append({"Condition": "{% true %}", "Next": "CheckPortfolioPublication"})
    else:
        states["CheckAlphaModelResult"]["Choices"][0]["Next"] = "RunPortfolioConstruction"
    properties["DefinitionString"] = json.dumps(definition)
    with pytest.raises(RuntimeError, match="Alpha receipt"):
        deploy_scoped_monthly.scoped_alpha_receipt_template(current, candidate)
