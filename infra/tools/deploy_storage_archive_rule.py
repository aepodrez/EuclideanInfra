"""Add the scoped, nonexpiring historical-evidence lifecycle rules."""
from __future__ import annotations

import boto3

BUCKET = "euclidean-pipeline-954976294836"
RULE = {
    "ID": "archive-predictor-correction-evidence-60d",
    "Status": "Enabled",
    "Filter": {"And": {
        "Prefix": "pyData/Predictors/_correction_plans/",
        "ObjectSizeGreaterThan": 131072,
    }},
    "Transitions": [{"Days": 60, "StorageClass": "GLACIER_IR"}],
}


EDGAR_RULE = {
    "ID": "archive-edgar-aggregation-checkpoints-60d",
    "Status": "Enabled",
    "Filter": {"And": {
        "Prefix": "data-ingress/filings/_aggregation_checkpoints/",
        "ObjectSizeGreaterThan": 131072,
    }},
    "Transitions": [{"Days": 60, "StorageClass": "GLACIER_IR"}],
}

def _configuration(s3):
    response = s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)
    return response["Rules"], response["TransitionDefaultMinimumObjectSize"]


def apply_rule(s3, rule=RULE):
    rules, minimum = _configuration(s3)
    existing = [item for item in rules if item["ID"] == rule["ID"]]
    if existing:
        if existing != [rule]:
            raise RuntimeError("Evidence archive rule already exists with unexpected settings")
        return "already configured"
    # Preserve every current rule and the bucket's transition-size default.
    # Abort if another release changed the configuration during preflight.
    if _configuration(s3) != (rules, minimum):
        raise RuntimeError("Bucket lifecycle configuration changed during preflight")
    expected = [*rules, rule]
    s3.put_bucket_lifecycle_configuration(
        Bucket=BUCKET, LifecycleConfiguration={"Rules": expected},
        TransitionDefaultMinimumObjectSize=minimum,
    )
    actual, actual_minimum = _configuration(s3)
    if ({rule["ID"]: rule for rule in actual} != {rule["ID"]: rule for rule in expected}
            or actual_minimum != minimum):
        raise RuntimeError("Live bucket lifecycle differs from scoped expected configuration")
    return "configured"


if __name__ == "__main__":
    s3 = boto3.client("s3", region_name="us-east-1")
    for rule in (RULE, EDGAR_RULE):
        print(rule["ID"], apply_rule(s3, rule))
