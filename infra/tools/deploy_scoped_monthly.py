"""Release an explicitly scoped monthly workflow without unrelated template drift.

This intentionally starts from the *deployed* CloudFormation template. The
CDK synthesis currently includes unrelated retention drift; copying its whole
template would release that drift alongside the predictor readiness change.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import subprocess
import time
from pathlib import Path

import boto3
from botocore.exceptions import ClientError


STACK = "euclidean-infra"
DEPLOY_BUCKET = "cdk-hnb659fds-assets-954976294836-us-east-1"
DEPLOY_ROLE = (
    "arn:aws:iam::954976294836:role/"
    "cdk-hnb659fds-deploy-role-954976294836-us-east-1"
)
FILE_PUBLISHING_ROLE = (
    "arn:aws:iam::954976294836:role/"
    "cdk-hnb659fds-file-publishing-role-954976294836-us-east-1"
)
RESOURCE_PROPERTIES = {
    "Pipeline": "DefinitionString",
    "StepFunctionRoleC4BAB6F8": "Policies",
}
PREDICTOR_DISPATCH_PROPERTIES = {"Pipeline": {"DefinitionString"}}
ALPHA_INPUT_PINNING_PROPERTIES = {"Pipeline": {"DefinitionString"}}
ALPHA_INPUT_PINNING_FIELDS = {
    "classification_manifest_sha256.$": "$.signal_master_result.Payload.manifest_sha256",
    "predictor_availability_manifest_sha256.$": "$.predictor_availability_result.Payload.manifest_sha256",
}
ALPHA_RECEIPT_PROPERTIES = {"Pipeline": {"DefinitionString"}}
ALPHA_RECEIPT_SELECTOR = {
    "consumption_receipt_key.$": "$.Payload.consumption_receipt_key",
    "consumption_receipt_sha256.$": "$.Payload.consumption_receipt_sha256",
}
ALPHA_RECEIPT_LEGACY_CONDITIONS = [
    {"NumericEquals": 200, "Variable": "$.alpha_model_result.statusCode"},
    {"BooleanEquals": False, "Variable": "$.alpha_model_result.used_fallback"},
    {"NumericGreaterThan": 0, "Variable": "$.alpha_model_result.row_count"},
    {"NumericEqualsPath": "$.monthly_context.as_of_month", "Variable": "$.alpha_model_result.as_of_month"},
    {"StringEqualsPath": "$.predictor_availability_result.Payload.output_sha256",
     "Variable": "$.alpha_model_result.predictor_availability_sha256"},
    {"IsPresent": True, "Variable": "$.alpha_model_result.output_sha256"},
]
ALPHA_RECEIPT_CONDITION = '''{% (
  $r := $states.input.alpha_model_result;
  $ctx := $states.input.monthly_context;
  $c := $states.input.predictor_availability_result.Payload;
  $type($r.statusCode) = "number" and $r.statusCode = 200 and
  $type($r.used_fallback) = "boolean" and $r.used_fallback = false and
  ($type($r.row_count) = "number" ? $r.row_count > 0 : false) and
  $type($r.as_of_month) = "number" and $type($ctx.as_of_month) = "number" and $r.as_of_month = $ctx.as_of_month and
  $type($r.predictor_availability_sha256) = "string" and $type($c.output_sha256) = "string" and $r.predictor_availability_sha256 = $c.output_sha256 and
  $exists($r.output_sha256) and
  ($type($ctx.run_id) = "string" ? $length($ctx.run_id) > 0 : false) and
  ($type($r.consumption_receipt_key) = "string" and $type($ctx.run_id) = "string" ? $r.consumption_receipt_key = ("alpha-model/runs/" & $ctx.run_id & "/consumption-receipt.json") : false) and
  ($type($r.consumption_receipt_sha256) = "string" ? $length($r.consumption_receipt_sha256) = 64 and $contains($r.consumption_receipt_sha256, /^[0-9a-f]{64}$/) : false)
) %}'''
DISPATCH_MIGRATION_FIELD = "quality_migration.$"
DISPATCH_MIGRATION_VALUE = "$.monthly_context.quality_migration"
IBES_PROPERTIES = {
    "IbesEpsRule": {"Description", "Targets"},
    "IbesEpsEventsRoleA176D860": {"Policies"},
    "IbesEpsRefresh": None,
    "IbesEpsRefreshRole78AA7412": None,
}
HIGH_MEMORY_TASK_ARN = (
    "arn:aws:ecs:us-east-1:954976294836:task-definition/"
    "euclidean-monthly-predictor-high-memory:*"
)


def _template(value: object) -> dict:
    return json.loads(value) if isinstance(value, str) else value


def _assumed_session(role_arn: str, session_name: str) -> boto3.Session:
    credentials = boto3.client("sts", region_name="us-east-1").assume_role(
        RoleArn=role_arn, RoleSessionName=session_name,
    )["Credentials"]
    return boto3.Session(
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
        region_name="us-east-1",
    )


def _deployment_session() -> boto3.Session:
    """Backward-compatible scoped-release entry point used by release tests."""
    return _assumed_session(DEPLOY_ROLE, "ScopedMonthlyRelease")


def _canonical_policies(policies: list[dict]) -> list[dict]:
    """Compare IAM permissions, not CloudFormation's ordering of their lists."""
    normalized = copy.deepcopy(policies)
    for policy in normalized:
        statements = policy["PolicyDocument"]["Statement"]
        for statement in statements:
            for field in ("Action", "Resource"):
                if isinstance(statement.get(field), list):
                    statement[field].sort()
        statements.sort(key=lambda item: json.dumps(item, sort_keys=True))
    return sorted(normalized, key=lambda item: item.get("PolicyName", ""))


def scoped_template(current: dict, synthesized: dict) -> dict:
    result = copy.deepcopy(current)
    old_policies = current["Resources"]["StepFunctionRoleC4BAB6F8"]["Properties"]["Policies"]
    synthesized_policies = copy.deepcopy(
        synthesized["Resources"]["StepFunctionRoleC4BAB6F8"]["Properties"]["Policies"]
    )
    new_policies = copy.deepcopy(synthesized_policies)
    replacements = 0
    for policy in new_policies:
        for statement in policy["PolicyDocument"]["Statement"]:
            resources = statement.get("Resource")
            if isinstance(resources, list) and HIGH_MEMORY_TASK_ARN in resources:
                if statement.get("Action") != "ecs:RunTask":
                    raise RuntimeError("High-memory task ARN appears outside RunTask permission")
                resources.remove(HIGH_MEMORY_TASK_ARN)
                replacements += 1
    already_authorized = _canonical_policies(synthesized_policies) == _canonical_policies(old_policies)
    only_expected_addition = (
        replacements == 1
        and _canonical_policies(new_policies) == _canonical_policies(old_policies)
    )
    if not (already_authorized or only_expected_addition):
        raise RuntimeError("Monthly release changes IAM beyond the exact high-memory task ARN")
    for resource, property_name in RESOURCE_PROPERTIES.items():
        old = current["Resources"][resource]
        new = synthesized["Resources"][resource]
        if old["Type"] != new["Type"]:
            raise RuntimeError(f"{resource} changes resource type")
        result["Resources"][resource]["Properties"][property_name] = copy.deepcopy(
            old_policies if resource == "StepFunctionRoleC4BAB6F8" and already_authorized
            else new["Properties"][property_name]
        )
    changed = {
        resource for resource in current["Resources"]
        if current["Resources"][resource] != result["Resources"][resource]
    }
    if not changed.issubset(RESOURCE_PROPERTIES):
        raise RuntimeError(f"Unexpected scoped resource changes: {sorted(changed)}")
    return result


def scoped_ibes_template(current: dict, synthesized: dict) -> dict:
    result = copy.deepcopy(current)
    for resource, properties in IBES_PROPERTIES.items():
        new = synthesized["Resources"][resource]
        if properties is None:
            result["Resources"][resource] = copy.deepcopy(new)
            continue
        existing = result["Resources"][resource]
        if new["Type"] != existing["Type"]:
            raise RuntimeError(f"{resource} changes resource type")
        for name in properties:
            existing["Properties"][name] = copy.deepcopy(new["Properties"][name])
    return result


def scoped_predictor_dispatch_template(current: dict, synthesized: dict) -> dict:
    """Allow only the dispatch migration binding, in either rollout direction."""
    old = current["Resources"]["Pipeline"]
    new = synthesized["Resources"]["Pipeline"]
    if old["Type"] != new["Type"] or old["Type"] != "AWS::StepFunctions::StateMachine":
        raise RuntimeError("Predictor dispatch release changes Pipeline resource type")
    old_definition = json.loads(old["Properties"]["DefinitionString"])
    new_definition = json.loads(new["Properties"]["DefinitionString"])

    def remove_reviewed_mapping(definition: dict) -> None:
        payload = definition["States"]["FilterCompletedPredictors"]["Parameters"]["Payload"]
        if DISPATCH_MIGRATION_FIELD in payload:
            if payload.pop(DISPATCH_MIGRATION_FIELD) != DISPATCH_MIGRATION_VALUE:
                raise RuntimeError("Unexpected predictor dispatch migration mapping")

    same_definition = old_definition == new_definition
    remove_reviewed_mapping(old_definition)
    remove_reviewed_mapping(new_definition)
    if old_definition != new_definition:
        raise RuntimeError("Predictor dispatch release changes ASL beyond its migration mapping")
    result = copy.deepcopy(current)
    if not same_definition:
        result["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = (
            new["Properties"]["DefinitionString"]
        )
    return result



def scoped_alpha_input_pinning_template(current: dict, synthesized: dict) -> dict:
    """Only propagate the two verified manifest hashes into the Alpha call."""
    old = current["Resources"]["Pipeline"]
    new = synthesized["Resources"]["Pipeline"]
    if old["Type"] != new["Type"] or old["Type"] != "AWS::StepFunctions::StateMachine":
        raise RuntimeError("Alpha input pinning changes Pipeline resource type")
    old_definition = json.loads(old["Properties"]["DefinitionString"])
    new_definition = json.loads(new["Properties"]["DefinitionString"])
    expected = copy.deepcopy(old_definition)
    payload = expected["States"]["RunAlphaModel"]["Parameters"]["Payload"]
    for field, value in ALPHA_INPUT_PINNING_FIELDS.items():
        if field in payload and payload[field] != value:
            raise RuntimeError("Unexpected existing Alpha manifest mapping")
        payload[field] = value
    if expected != new_definition:
        raise RuntimeError("Alpha input pinning release changes ASL beyond its two manifest mappings")
    result = copy.deepcopy(current)
    if expected != old_definition:
        result["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = new["Properties"]["DefinitionString"]
    return result



def scoped_alpha_receipt_template(current: dict, synthesized: dict) -> dict:
    """Only release or roll back the reviewed Alpha result selector and gate."""
    old = current["Resources"]["Pipeline"]
    new = synthesized["Resources"]["Pipeline"]
    if old["Type"] != new["Type"] or old["Type"] != "AWS::StepFunctions::StateMachine":
        raise RuntimeError("Alpha receipt release changes Pipeline resource type")
    old_definition = json.loads(old["Properties"]["DefinitionString"])
    new_definition = json.loads(new["Properties"]["DefinitionString"])

    def normalize(definition: dict) -> None:
        selectors = definition["States"]["RunAlphaModel"]["ResultSelector"]
        gate = definition["States"]["CheckAlphaModelResult"]
        choice = gate["Choices"][0]
        if len(gate["Choices"]) != 1:
            raise RuntimeError("Unexpected Alpha receipt gate choices")
        enabled = gate.get("QueryLanguage") == "JSONata"
        if enabled:
            if choice.get("Condition") != ALPHA_RECEIPT_CONDITION or "And" in choice:
                raise RuntimeError("Unexpected Alpha receipt condition")
            for field, value in ALPHA_RECEIPT_SELECTOR.items():
                if selectors.pop(field, None) != value:
                    raise RuntimeError("Unexpected Alpha receipt result mapping")
            gate.pop("QueryLanguage")
            choice.pop("Condition")
            choice["And"] = ALPHA_RECEIPT_LEGACY_CONDITIONS
        elif ("QueryLanguage" in gate or "Condition" in choice
              or choice.get("And") != ALPHA_RECEIPT_LEGACY_CONDITIONS
              or ALPHA_RECEIPT_SELECTOR.keys() & selectors.keys()):
            raise RuntimeError("Unexpected legacy Alpha result gate")

    same_definition = old_definition == new_definition
    normalize(old_definition)
    normalize(new_definition)
    if old_definition != new_definition:
        raise RuntimeError("Alpha receipt release changes ASL outside the reviewed receipt gate")
    result = copy.deepcopy(current)
    if not same_definition:
        result["Resources"]["Pipeline"]["Properties"]["DefinitionString"] = new["Properties"]["DefinitionString"]
    return result

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sha", required=True)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument(
        "--scope",
        choices=("monthly-readiness", "ibes-eps", "month-end-hardening", "predictor-dispatch", "alpha-input-pinning", "alpha-receipt"),
        default="monthly-readiness",
    )
    parser.add_argument(
        "--synthesized-template",
        type=Path,
        default=Path("cdk.out/EuclideanInfra.template.json"),
    )
    args = parser.parse_args()
    local_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if args.sha != local_sha or len(args.sha) != 40:
        raise RuntimeError("Release SHA must equal the exact local commit")
    if args.execute:
        remote_sha = subprocess.check_output(
            ["git", "ls-remote", "origin", "refs/heads/main"], text=True
        ).split()[0]
        if remote_sha != args.sha:
            raise RuntimeError("Scoped release requires the exact current origin/main SHA")

    deployment = _deployment_session()
    cfn = deployment.client("cloudformation")
    current = _template(cfn.get_template(StackName=STACK, TemplateStage="Processed")["TemplateBody"])
    synthesized = json.loads(args.synthesized_template.read_text(encoding="utf-8"))
    if args.scope == "predictor-dispatch":
        released = PREDICTOR_DISPATCH_PROPERTIES
        desired = scoped_predictor_dispatch_template(current, synthesized)
    elif args.scope == "alpha-input-pinning":
        released = ALPHA_INPUT_PINNING_PROPERTIES
        desired = scoped_alpha_input_pinning_template(current, synthesized)
    elif args.scope == "alpha-receipt":
        released = ALPHA_RECEIPT_PROPERTIES
        desired = scoped_alpha_receipt_template(current, synthesized)
    elif args.scope == "ibes-eps":
        released = IBES_PROPERTIES
        desired = scoped_ibes_template(current, synthesized)
    else:
        released = {key: {value} for key, value in RESOURCE_PROPERTIES.items()}
        desired = scoped_template(current, synthesized)
        if args.scope == "month-end-hardening":
            desired = scoped_ibes_template(desired, synthesized)
            released = {**released, **IBES_PROPERTIES}
    body = json.dumps(desired, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    print(f"Scoped {args.scope} template sha256={digest}; resources={sorted(released)}")
    if not args.execute:
        return

    key = f"scoped/{args.scope}/{args.sha}/{digest}.json"
    s3 = _assumed_session(FILE_PUBLISHING_ROLE, "ScopedMonthlyTemplate").client("s3")
    try:
        s3.put_object(
            Bucket=DEPLOY_BUCKET, Key=key, Body=body, ContentType="application/json",
            ServerSideEncryption="AES256", IfNoneMatch="*",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] not in {"PreconditionFailed", "412"}:
            raise
        existing = s3.get_object(Bucket=DEPLOY_BUCKET, Key=key)["Body"].read()
        if hashlib.sha256(existing).hexdigest() != digest:
            raise RuntimeError("Immutable deployment template collision") from error

    name = f"{args.scope}-{args.sha[:12]}-{int(time.time())}"
    url = f"https://{DEPLOY_BUCKET}.s3.us-east-1.amazonaws.com/{key}"
    response = cfn.create_change_set(
        StackName=STACK, ChangeSetName=name, ChangeSetType="UPDATE",
        TemplateURL=url, Capabilities=["CAPABILITY_NAMED_IAM"],
        Parameters=[{"ParameterKey": "BootstrapVersion", "UsePreviousValue": True}],
        Description=f"Scoped {args.scope} release from main {args.sha}",
    )
    change_set_id = response["Id"]
    while True:
        detail = cfn.describe_change_set(ChangeSetName=change_set_id, StackName=STACK)
        if detail["Status"] in {"CREATE_COMPLETE", "FAILED"}:
            break
        time.sleep(3)
    if detail["Status"] == "FAILED":
        if "didn't contain changes" in detail.get("StatusReason", ""):
            print("Scoped monthly release already complete")
            return
        raise RuntimeError(detail.get("StatusReason", "Change-set creation failed"))

    changes = detail.get("Changes", [])
    actual = {item["ResourceChange"]["LogicalResourceId"] for item in changes}
    expected = {
        resource for resource in released
        if current["Resources"].get(resource) != desired["Resources"][resource]
    }
    if actual != expected:
        raise RuntimeError(f"Refusing non-scoped CloudFormation changes: {sorted(actual)}")
    for item in changes:
        change = item["ResourceChange"]
        resource = change["LogicalResourceId"]
        allowed = released[resource]
        if resource not in current["Resources"] and allowed is None and change["Action"] == "Add":
            continue
        if change["Action"] != "Modify" or change.get("Replacement") not in {"False", False}:
            raise RuntimeError(f"Refusing replacement or non-modification: {change}")
        names = {
            entry.get("Target", {}).get("Name")
            for entry in change.get("Details", [])
            if entry.get("Target", {}).get("Attribute") == "Properties"
        }
        if names and allowed is not None and not names <= allowed:
            raise RuntimeError(f"Refusing unexpected {change['LogicalResourceId']} fields: {names}")

    print(f"Executing scoped change set {change_set_id}")
    cfn.execute_change_set(ChangeSetName=change_set_id, StackName=STACK)
    cfn.get_waiter("stack_update_complete").wait(StackName=STACK)
    live = _template(cfn.get_template(StackName=STACK, TemplateStage="Processed")["TemplateBody"])
    for resource, fields in released.items():
        actual_resource = live["Resources"][resource]
        desired_resource = desired["Resources"][resource]
        if fields is None:
            if actual_resource["Properties"] != desired_resource["Properties"]:
                raise RuntimeError(f"Post-deploy verification failed for {resource}")
            continue
        for field in fields:
            if actual_resource["Properties"][field] != desired_resource["Properties"][field]:
                raise RuntimeError(f"Post-deploy verification failed for {resource}.{field}")
    print(f"Scoped {args.scope} release complete from main {args.sha}")


if __name__ == "__main__":
    main()
