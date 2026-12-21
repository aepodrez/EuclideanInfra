import sys
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Template


INFRA = Path(__file__).parents[1] / "infra"
sys.path.insert(0, str(INFRA))

from stacks.euclidean_infra_stack import EuclideanInfraStack  # noqa: E402


def _template(*, stage=None):
    context = {"storageRetentionStage": stage} if stage else None
    app = cdk.App(context=context)
    stack = EuclideanInfraStack(
        app, "Test", env=cdk.Environment(account="954976294836", region="us-east-1")
    )
    return Template.from_stack(stack).to_json()


def test_cleanup_lifecycle_rules_are_enabled_by_default_for_production():
    template = _template()
    bucket = next(
        resource for resource in template["Resources"].values()
        if resource["Type"] == "AWS::S3::Bucket"
        and resource["Properties"].get("BucketName") == "euclidean-pipeline-954976294836"
    )
    rules = {row["Id"]: row for row in bucket["Properties"]["LifecycleConfiguration"]["Rules"]}

    assert rules["retain-noncurrent-versions-for-30-days"]["Status"] == "Enabled"
    assert rules["remove-expired-delete-markers"]["Status"] == "Enabled"
    assert rules["expire-xbrl-spill-cache-7d"] == {
        "ExpirationInDays": 7,
        "Id": "expire-xbrl-spill-cache-7d",
        "Prefix": "data-ingress/cache/",
        "Status": "Enabled",
    }
    assert rules["archive-published-history-glacier-instant"]["Status"] == "Enabled"
    assert rules["archive-published-history-glacier-instant"]["ObjectSizeGreaterThan"] == 131072
    assert rules["archive-published-history-glacier-instant"]["Transitions"] == [{
        "StorageClass": "GLACIER_IR", "TransitionInDays": 30,
    }]
    evidence_rule = rules["archive-predictor-correction-evidence-60d"]
    assert evidence_rule == {
        "Id": "archive-predictor-correction-evidence-60d", "Status": "Enabled",
        "Prefix": "pyData/Predictors/_correction_plans/", "ObjectSizeGreaterThan": 131072,
        "Transitions": [{"StorageClass": "GLACIER_IR", "TransitionInDays": 60}],
    }
    assert rules["archive-edgar-aggregation-checkpoints-60d"] == {
        "Id": "archive-edgar-aggregation-checkpoints-60d", "Status": "Enabled",
        "Prefix": "data-ingress/filings/_aggregation_checkpoints/", "ObjectSizeGreaterThan": 131072,
        "Transitions": [{"StorageClass": "GLACIER_IR", "TransitionInDays": 60}],
    }
    assert rules["archive-pit-raw-30d"]["Transitions"] == [{
        "StorageClass": "GLACIER", "TransitionInDays": 30,
    }]
    assert "data-ingress/filings/" not in {row.get("Prefix") for row in rules.values()}


def test_tagging_stage_keeps_destructive_lifecycle_rules_disabled():
    template = _template(stage="tagging")
    bucket = next(
        resource for resource in template["Resources"].values()
        if resource["Type"] == "AWS::S3::Bucket"
        and resource["Properties"].get("BucketName") == "euclidean-pipeline-954976294836"
    )
    rules = bucket["Properties"]["LifecycleConfiguration"]["Rules"]
    staged = [rule for rule in rules if rule["Id"] not in {
        "retain-noncurrent-versions-for-30-days", "remove-expired-delete-markers",
    }]
    assert staged and all(rule["Status"] == "Disabled" for rule in staged)


def test_reconciler_applies_tags_and_has_no_delete_permission():
    template = _template()
    function = next(
        resource for resource in template["Resources"].values()
        if resource["Type"] == "AWS::Lambda::Function"
        and resource["Properties"].get("FunctionName") == "euclidean-storage-retention-reconciler"
    )
    assert function["Properties"]["Environment"]["Variables"]["RETENTION_MODE"] == "apply"
    assert function["Properties"]["ReservedConcurrentExecutions"] == 1

    actions = []
    for resource in template["Resources"].values():
        if resource["Type"] != "AWS::IAM::Policy":
            continue
        for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
            value = statement.get("Action", [])
            actions.extend(value if isinstance(value, list) else [value])
    assert "s3:DeleteObject" not in actions
    assert "s3:PutObjectTagging" in actions


def test_weekly_schedules_reporter_bounds_and_permissions():
    template = _template()
    rules = {
        resource["Properties"].get("Name"): resource
        for resource in template["Resources"].values()
        if resource["Type"] == "AWS::Events::Rule"
    }
    assert rules["euclidean-storage-retention-reconciler-weekly"]["Properties"]["ScheduleExpression"] == "cron(15 7 ? * SUN *)"
    assert rules["euclidean-storage-footprint-reporter-weekly"]["Properties"]["ScheduleExpression"] == "cron(0 8 ? * SUN *)"
    footprint_target = rules[
        "euclidean-storage-footprint-reporter-weekly"
    ]["Properties"]["Targets"][0]
    assert footprint_target["RetryPolicy"] == {
        "MaximumEventAgeInSeconds": 3600,
        "MaximumRetryAttempts": 0,
    }

    function = next(
        resource for resource in template["Resources"].values()
        if resource["Type"] == "AWS::Lambda::Function"
        and resource["Properties"].get("FunctionName") == "euclidean-storage-footprint-reporter"
    )
    assert function["Properties"]["MemorySize"] == 1536
    assert function["Properties"]["ReservedConcurrentExecutions"] == 1
    assert function["Properties"]["Environment"]["Variables"]["MAX_OBJECTS"] == "5000000"
    assert function["Properties"]["Environment"]["Variables"]["MAX_LIST_REQUESTS"] == "6000"

    actions = []
    report_put_scoped = False
    for resource in template["Resources"].values():
        if resource["Type"] != "AWS::IAM::Policy":
            continue
        for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
            value = statement.get("Action", [])
            values = value if isinstance(value, list) else [value]
            actions.extend(values)
            resources = statement.get("Resource", [])
            resources = resources if isinstance(resources, list) else [resources]
            if "s3:PutObject" in values and any("control-plane/storage-footprint/*" in str(item) for item in resources):
                report_put_scoped = True
    assert report_put_scoped
    assert "s3:DeleteObject" not in actions

    custom_resources = [
        resource for resource in template["Resources"].values()
        if resource["Type"] == "Custom::AWS"
    ]
    calls = [resource["Properties"].get("Create") for resource in custom_resources]
    serialized = " ".join(str(value) for value in calls)
    assert "removeTargets" in serialized
    assert "deleteRule" in serialized
    assert "euclidean-storage-retention-reconciler-daily" in serialized


def test_raw_archive_lifecycle_uses_30_days_and_glacier_flexible():
    template = _template()
    bucket = next(resource for resource in template["Resources"].values()
                  if resource["Type"] == "AWS::S3::Bucket")
    rules = {row["Id"]: row for row in bucket["Properties"]["LifecycleConfiguration"]["Rules"]}
    assert rules["expire-storage-footprint-reports-90d"]["ExpirationInDays"] == 90
    expected = {
        "archive-pit-raw-30d": "data-ingress/pit/",
        "archive-company-web-direct-raw-30d": "alternative-data/company-web/direct/raw/",
        "archive-company-web-common-crawl-raw-30d": "alternative-data/company-web/archive/raw/",
        "archive-gdelt-raw-30d": "alternative-data/gdelt/raw/",
        "archive-ats-raw-30d": "alternative-data/ats/raw/",
        "archive-youtube-raw-30d": "alternative-data/youtube/raw/",
        "archive-common-crawl-raw-30d": "alternative-data/common-crawl/raw/",
    }
    for rule_id, prefix in expected.items():
        assert rules[rule_id]["Prefix"] == prefix
        assert rules[rule_id]["ObjectSizeGreaterThan"] == 131072
        assert rules[rule_id]["Transitions"] == [{
            "StorageClass": "GLACIER", "TransitionInDays": 30,
        }]


def test_scoped_archive_rule_preserves_all_live_lifecycle_settings():
    from tools.deploy_storage_archive_rule import EDGAR_RULE, RULE, apply_rule

    class S3:
        rules = [{"ID": "existing", "Status": "Enabled", "Filter": {"Prefix": "old/"},
                  "Expiration": {"Days": 90}}]
        puts = 0
        def get_bucket_lifecycle_configuration(self, **kwargs):
            return {"Rules": self.rules, "TransitionDefaultMinimumObjectSize": "all_storage_classes_128K"}
        def put_bucket_lifecycle_configuration(self, **kwargs):
            assert kwargs["TransitionDefaultMinimumObjectSize"] == "all_storage_classes_128K"
            self.puts += 1
            self.rules = kwargs["LifecycleConfiguration"]["Rules"]

    s3 = S3()
    original = s3.rules[0].copy()
    assert apply_rule(s3) == "configured"
    assert s3.rules == [original, RULE]
    assert "Expiration" not in RULE
    assert apply_rule(s3) == "already configured"
    assert s3.puts == 1
    assert apply_rule(s3, EDGAR_RULE) == "configured"
    assert s3.rules == [original, RULE, EDGAR_RULE]
    assert "Expiration" not in EDGAR_RULE
    assert apply_rule(s3, EDGAR_RULE) == "already configured"
    assert s3.puts == 2
