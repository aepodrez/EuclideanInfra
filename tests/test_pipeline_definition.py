import json
import os
from pathlib import Path

import pytest


DEFINITION = Path(__file__).parents[1] / "infra" / "assets" / "pipeline_definition.json"
INFRA_STACK = (
    Path(__file__).parents[1] / "infra" / "stacks" / "euclidean_infra_stack.py"
)


def _definition():
    return json.loads(DEFINITION.read_text())


@pytest.mark.parametrize("migration", ["", "operprofrd-source-verified-clean-v5-november"])
def test_candidate_dispatch_passes_only_the_requested_quality_migration(migration):
    template_path = os.getenv("EUCLIDEAN_TEST_SYNTHESIZED_TEMPLATE")
    definition = _definition()
    if template_path:
        template = json.loads(Path(template_path).read_text())
        definition = json.loads(template["Resources"]["Pipeline"]["Properties"]["DefinitionString"])
        assert definition == _definition()

    states = definition["States"]
    monthly = states["ResolveMonthlyContext"]
    assert monthly["ResultPath"] == "$.monthly_context"
    assert monthly["ResultSelector"]["quality_migration.$"] == "$.Payload.quality_migration"
    template = states["FilterCompletedPredictors"]["Parameters"]["Payload"]
    context = {
        "monthly_context": {
            "as_of_month": 202611, "run_id": "fixture", "quality_migration": migration,
            "source_snapshot_key": "sources.json", "source_snapshot_sha256": "a" * 64,
        },
        "signal_master_result": {"Payload": {
            "signal_master_key": "master.parquet", "signal_master_sha256": "b" * 64,
        }},
        "predictors": [{"predictor": "OperProfRD"}],
    }

    def resolve(path):
        assert path.startswith("$.")
        value = context
        for field in path.removeprefix("$.").split("."):
            value = value[field]
        return value

    payload = {
        field.removesuffix(".$"): resolve(value) if field.endswith(".$") else value
        for field, value in template.items()
    }
    assert payload == {
        "mode": "dispatch", "as_of_month": 202611, "run_id": "fixture",
        "quality_migration": migration,
        "source_snapshot_key": "sources.json", "source_snapshot_sha256": "a" * 64,
        "signal_master_key": "master.parquet", "signal_master_sha256": "b" * 64,
        "expected": [{"predictor": "OperProfRD"}],
    }


def test_ibes_refresh_role_can_pass_the_scoped_refinitiv_runtime_role():
    source = INFRA_STACK.read_text()

    assert 'role_arn("euclidean-data-ingress-task-role-refinitiv-runtime")' in source


def test_ibes_schedule_waits_for_exact_crsp_and_rechecks_both_panels():
    definition = json.loads(DEFINITION.with_name("ibes_eps_refresh_definition.json").read_text())
    states = definition["States"]
    assert definition["StartAt"] == "CheckPublications"
    assert states["WaitForCrsp"]["Next"] == "CheckPublications"
    assert states["WaitForCrsp"]["Seconds"] == 900
    task = states["RefreshEps"]
    assert task["TimeoutSeconds"] == 3600
    assert task["Parameters"]["ClientToken.$"] == "States.Hash($.time, 'SHA-256')"
    assert task["Parameters"]["Overrides"]["ContainerOverrides"][0]["Environment"] == [{
        "Name": "IBES_EPS_EXPECTED_CRSP_SHA256",
        "Value.$": "$.refresh.publication.crsp_manifest_sha256",
    }]
    assert states["CheckTaskExit"]["Choices"][0]["Next"] == "VerifyPublications"
    assert states["CheckPublished"]["Choices"][0]["StringEquals"] == "already_published"


def test_predictor_map_uses_item_payload_path_and_collects_branch_failures():
    definition = _definition()
    processor = definition["States"]["RunPredictors"]["ItemProcessor"]["States"]
    invoke = processor["InvokePredictor"]

    assert invoke["Parameters"]["FunctionName"] == (
        "arn:aws:lambda:us-east-1:954976294836:function:euclidean-pred-worker"
    )
    item_selector = definition["States"]["RunPredictors"]["ItemSelector"]
    assert item_selector == {
        "as_of_month.$": "$.monthly_context.as_of_month",
        "preflight.$": "$.monthly_context.preflight",
        "predictor.$": "$$.Map.Item.Value.predictor",
        "quality_migration.$": "$.monthly_context.quality_migration",
        "run_id.$": "$.monthly_context.run_id",
        "signal_master_key.$": "$.signal_master_result.Payload.signal_master_key",
        "signal_master_sha256.$": "$.signal_master_result.Payload.signal_master_sha256",
        "source_snapshot_key.$": "$.monthly_context.source_snapshot_key",
        "source_snapshot_sha256.$": "$.monthly_context.source_snapshot_sha256",
    }
    assert invoke["Parameters"]["Payload"] == {
        "as_of_month.$": "$.as_of_month",
        "preflight.$": "$.preflight",
        "predictor.$": "$.predictor",
        "quality_migration.$": "$.quality_migration",
        "run_id.$": "$.run_id",
        "signal_master_key.$": "$.signal_master_key",
        "signal_master_sha256.$": "$.signal_master_sha256",
        "source_snapshot_key.$": "$.source_snapshot_key",
        "source_snapshot_sha256.$": "$.source_snapshot_sha256",
    }
    assert invoke["Catch"] == [{
        "ErrorEquals": ["States.ALL"],
        "Next": "RecordPredictorFailure",
        "ResultPath": "$.failure",
    }]
    assert processor["RecordPredictorFailure"]["Type"] == "Pass"
    assert definition["States"]["RunPredictors"]["Next"] == "SelectResourceRetries"
    retry = definition["States"]["RetryResourceFailures"]
    assert retry["Next"] == "InitializeRIVolStatus"
    assert retry["ItemSelector"] == item_selector
    assert retry["MaxConcurrency"] == 4
    worker = retry["ItemProcessor"]["States"]["RetryRunHighMemoryPredictor"]
    assert worker["TimeoutSeconds"] == 900 and "Retry" not in worker
    assert definition["States"]["RunPredictors"]["ItemsPath"] == (
        "$.predictor_dispatch.Payload.items"
    )
    assert definition["States"]["RunRIVolSpread"]["Parameters"]["Payload"][
        "source_snapshot_key.$"
    ] == "$.monthly_context.source_snapshot_key"
    assert definition["States"]["MarkRIVolFailed"]["Result"] == {
        "status": "failed",
        "predictor": "ZZ1_RIVolSpread",
    }


def test_high_memory_predictors_use_bounded_on_demand_task():
    top = _definition()["States"]
    assert top["FilterCompletedPredictors"]["Next"] == "CheckHighMemoryCanary"
    assert top["CheckHighMemoryCanary"]["Default"] == "RunPredictors"
    assert top["PrepareHighMemoryCanary"]["Parameters"]["preflight"] is True
    assert top["RunHighMemoryCanary"]["TimeoutSeconds"] == 900
    assert top["CheckHighMemoryCanaryExit"]["Default"] == "HighMemoryCanaryFailed"
    processor = _definition()["States"]["RunPredictors"]["ItemProcessor"]
    states = processor["States"]
    assert processor["StartAt"] == "ChoosePredictorRuntime"
    choice = states["ChoosePredictorRuntime"]
    assert choice["Default"] == "InvokePredictor"
    high_memory_predictors = [part["StringEquals"] for part in choice["Choices"][0]["Or"]]
    assert len(high_memory_predictors) == len(set(high_memory_predictors))
    assert set(high_memory_predictors) == {
        "AM", "AccrualsBM", "AdExp", "BM", "BMdec", "BookLeverage",
        "BrandInvest", "CF", "CashProd", "ChEQ", "ChForecastAccrual",
        "ChInv", "ChInvIA", "ChNNCOA", "ChNWC", "ChTax", "ConvDebt", "cfp",
        "CBOperProf", "EntMult", "EquityDuration", "ExchSwitch",
        "ChAssetTurnover", "Coskewness", "CustomerMomentum", "DelCOL",
        "DelDRC", "DivYieldST", "Frontier", "IndMom",
        "GrLTNOA", "GrSaleToGrInv", "HerfAsset", "Herf",
        "GrSaleToGrOverhead", "HerfBE", "Investment", "InvestPPEInv",
        "MomOffSeason", "MS", "MomVol", "OperProfRD", "OPLeverage",
        "OrderBacklog", "OrderBacklogChg", "PctAcc", "PctTotAcc",
        "OScore", "PS", "RDIPO", "realestate", "sfe", "sinAlgo",
        "SurpriseRD", "TotalAccruals", "VarCF", "XFIN",
        "ZZ1_AnalystValue_AOP_PredictedFE_IntrinsicValue", "ZZ1_EBM_BPEBM",
        "ZZ1_grcapx_grcapx1y_grcapx3y",
        "ZZ1_RIO_MB_RIO_Disp_RIO_Turnover_RIO_Volatility",
        "DebtIssuance", "DelCOA", "DelEqu", "DelFINL", "DelLTI", "DelNetFin",
        "EP", "EarningsConsistency", "GP", "GrAdExp", "Leverage", "NOA",
        "NetDebtFinance", "NetDebtPrice", "NetEquityFinance", "NetPayoutYield",
        "OperProf", "PayoutYield", "RD", "RDAbility", "RDS", "RDcap",
        "RoE", "SP", "ShareRepurchase", "Tax", "ZZ1_FR_FRbook",
        "ZZ1_IntanBM_IntanSP_IntanCFP_IntanEP", "ZZ1_OrgCap_OrgCapNoAdj",
        "ZZ2_IdioVolAHT", "ZZ2_PriceDelaySlope_PriceDelayRsq_PriceDelayTstat",
        "dNoa", "fgr5yrLag", "hire", "tang",
    }
    assert set(high_memory_predictors) <= {
        item["predictor"] for item in _definition()["States"]["PreparePredictors"]["Result"]
    }
    task = states["RunHighMemoryPredictor"]
    assert task["Resource"] == "arn:aws:states:::ecs:runTask.sync"
    assert task["Parameters"]["TaskDefinition"] == "euclidean-monthly-predictor-high-memory"
    assert task["Parameters"]["Overrides"]["ContainerOverrides"][0]["Environment"] == [
        {"Name": "PREDICTOR_EVENT_JSON", "Value.$": "States.JsonToString($)"}
    ]
    assert task["TimeoutSeconds"] == 900
    assert task["Catch"][0]["Next"] == "RecordHighMemoryTaskFailure"
    assert "Retry" not in task  # one bounded attempt; exact failed groups can be repaired later
    assert states["CheckHighMemoryPredictorExit"]["Choices"] == [{
        "Variable": "$.ecs_result.Containers[0].ExitCode",
        "NumericEquals": 0,
        "Next": "HighMemoryPredictorComplete",
    }]
    assert states["HighMemoryPredictorComplete"] == {
        "Type": "Pass",
        "Parameters": {
            "as_of_month.$": "$.as_of_month",
            "predictor.$": "$.predictor",
            "run_id.$": "$.run_id",
            "status": "success",
        },
        "End": True,
    }
    assert states["CheckHighMemoryPredictorExit"]["Default"] == "RecordHighMemoryPredictorFailure"
    assert states["InvokePredictor"]["Retry"][0]["ErrorEquals"] == [
        "Lambda.ServiceException", "Lambda.AWSLambdaException",
        "Lambda.SdkClientException", "Lambda.TooManyRequestsException",
    ]
    assert "task-definition/euclidean-monthly-predictor-high-memory:*" in INFRA_STACK.read_text()


def test_monthly_start_waits_for_exact_source_readiness_and_seals_dispatch():
    states = _definition()["States"]
    context = states["ResolveMonthlyContext"]
    assert context["Next"] == "CheckMonthlySourceReadiness"
    choice = states["CheckMonthlySourceReadiness"]["Choices"]
    assert choice == [
        {"Variable": "$.monthly_context.statusCode", "NumericEquals": 200,
         "Next": "RunSignalMaster"},
        {"Variable": "$.monthly_context.statusCode", "NumericEquals": 202,
         "Next": "WaitForMonthlySources"},
        {"Variable": "$.monthly_context.statusCode", "NumericEquals": 424,
         "Next": "MonthlySourceDeferred"},
    ]
    assert states["WaitForMonthlySources"] == {
        "Type": "Wait", "Seconds": 900, "Next": "ResolveMonthlyContext",
    }
    assert states["PreparePredictors"]["Next"] == "FilterCompletedPredictors"
    dispatch = states["FilterCompletedPredictors"]
    assert dispatch["Parameters"]["Payload"]["expected.$"] == "$.predictors"
    assert dispatch["Parameters"]["Payload"]["mode"] == "dispatch"
    assert dispatch["Next"] == "CheckHighMemoryCanary"


def test_availability_reconciliation_gates_alpha_on_potent_catalog():
    states = _definition()["States"]
    availability = states["BuildPredictorAvailability"]

    assert availability["Parameters"]["Payload"] == {
        "as_of_month.$": "$.monthly_context.as_of_month",
        "dispatch_index_key.$": "$.predictor_dispatch.Payload.dispatch_index_key",
        "dispatch_index_sha256.$": "$.predictor_dispatch.Payload.dispatch_index_sha256",
        "mode": "reconcile",
        "preflight.$": "$.monthly_context.preflight",
        "predictor_results.$": "$.predictor_results",
        "resource_retry_results.$": "$.resource_retry_results",
        "quality_migration.$": "$.monthly_context.quality_migration",
        "rivol_status.$": "$.rivol_status",
        "run_id.$": "$.monthly_context.run_id",
        "source_snapshot_key.$": "$.monthly_context.source_snapshot_key",
        "source_snapshot_sha256.$": "$.monthly_context.source_snapshot_sha256",
        "signal_master_sha256.$": "$.signal_master_result.Payload.signal_master_sha256",
        "signal_master_key.$": "$.signal_master_result.Payload.signal_master_key",
    }
    assert availability["Next"] == "CheckPredictorAvailability"
    gate = states["CheckPredictorAvailability"]
    success_choice = next(item for item in gate["Choices"] if "And" in item)
    variables = {
        condition["Variable"]
        for condition in success_choice["And"]
    }
    assert {
        "$.predictor_availability_result.Payload.states.failed_quality",
        "$.predictor_availability_result.Payload.states.active",
        "$.predictor_availability_result.Payload.row_count",
    } <= variables
    assert gate["Default"] == "PredictorAvailabilityFailed"
    numeric_equals = {
        (condition.get("Variable"), condition.get("NumericEquals"))
        for condition in success_choice["And"]
    }
    assert ("$.predictor_availability_result.Payload.row_count", 212) in numeric_equals
    assert gate["Choices"][:2] == [
        {
            "Variable": "$.predictor_availability_result.Payload.status",
            "StringEquals": "terminal_failure",
            "Next": "PredictorAvailabilityTerminalFailure",
        },
        {
            "Variable": "$.predictor_availability_result.Payload.status",
            "StringEquals": "deferred_dependency",
            "Next": "CheckPredictorReceiptDeadline",
        },
    ]
    service_errors = [
        "Lambda.ServiceException", "Lambda.AWSLambdaException",
        "Lambda.SdkClientException", "Lambda.TooManyRequestsException",
    ]
    assert availability["Retry"][0]["ErrorEquals"] == service_errors
    assert states["ResolveMonthlyContext"]["Retry"][0]["ErrorEquals"] == service_errors


def test_monthly_context_is_resolved_once_and_pins_alpha_catalog():
    definition = _definition()
    states = definition["States"]

    assert definition["StartAt"] == "ResolveMonthlyContext"
    assert states["ResolveMonthlyContext"]["Parameters"]["Payload"] == {
        "execution_id.$": "$$.Execution.Id",
        "mode": "context",
        "request.$": "$",
    }
    assert states["ResolveMonthlyContext"]["ResultSelector"]["quality_migration.$"] == (
        "$.Payload.quality_migration"
    )
    assert states["BuildPredictorAvailability"]["Parameters"]["Payload"][
        "predictor_results.$"
    ] == "$.predictor_results"
    alpha = states["RunAlphaModel"]["Parameters"]["Payload"]
    assert alpha["as_of_month.$"] == "$.monthly_context.as_of_month"
    assert alpha["classification_manifest_sha256.$"] == "$.signal_master_result.Payload.manifest_sha256"
    assert alpha["predictor_availability_manifest_sha256.$"] == "$.predictor_availability_result.Payload.manifest_sha256"
    assert alpha["classification_registry_key.$"] == (
        "$.signal_master_result.Payload.classification_registry_key"
    )
    assert alpha["predictor_availability_key.$"] == (
        "$.predictor_availability_result.Payload.output"
    )
    assert alpha["predictor_availability_sha256.$"] == (
        "$.predictor_availability_result.Payload.output_sha256"
    )
    assert alpha["output_key.$"].startswith("States.Format('alpha-model/runs/")
    assert alpha["universe_path.$"] == "$.monthly_context.portfolio_inputs.universe.key"
    assert alpha["universe_sha256.$"] == "$.monthly_context.portfolio_inputs.universe.sha256"


def _alpha_gate_fixture():
    return {
        "alpha_model_result": {
            "statusCode": 200, "used_fallback": False, "row_count": 3953,
            "as_of_month": 202610, "predictor_availability_sha256": "b" * 64,
            "output_sha256": "c" * 64,
            "consumption_receipt_key": "alpha-model/runs/example/consumption-receipt.json",
            "consumption_receipt_sha256": "a" * 64,
        },
        "monthly_context": {"as_of_month": 202610, "run_id": "example"},
        "predictor_availability_result": {"Payload": {"output_sha256": "b" * 64}},
    }


@pytest.mark.parametrize("field,value,remove,accepted", [
    (None, None, False, True),
    ("statusCode", 500, False, False),
    ("statusCode", "200", False, False),
    ("used_fallback", True, False, False),
    ("row_count", 0, False, False),
    ("row_count", "3953", False, False),
    ("as_of_month", 202609, False, False),
    ("predictor_availability_sha256", "d" * 64, False, False),
    ("output_sha256", None, True, False),
    ("consumption_receipt_key", None, True, False),
    ("consumption_receipt_key", "", False, False),
    ("consumption_receipt_key", 17, False, False),
    ("consumption_receipt_key", "alpha-model/runs/other/consumption-receipt.json", False, False),
    ("consumption_receipt_key", "alpha-model/runs/example/expected_returns.csv", False, False),
    ("consumption_receipt_sha256", None, True, False),
    ("consumption_receipt_sha256", None, False, False),
    ("consumption_receipt_sha256", "", False, False),
    ("consumption_receipt_sha256", 17, False, False),
    ("consumption_receipt_sha256", "a" * 63, False, False),
    ("consumption_receipt_sha256", "a" * 65, False, False),
    ("consumption_receipt_sha256", "a" * 64 + "\n", False, False),
    ("consumption_receipt_sha256", "g" * 64, False, False),
    ("consumption_receipt_sha256", "A" * 64, False, False),
])
def test_alpha_gate_requires_successful_exact_inputs_and_receipt(field, value, remove, accepted):
    from jsonata import Jsonata

    states = _definition()["States"]
    gate = states["CheckAlphaModelResult"]
    assert gate["QueryLanguage"] == "JSONata"
    assert gate["Default"] == "AlphaModelFailed"
    assert len(gate["Choices"]) == 1
    assert gate["Choices"][0]["Next"] == "CheckPortfolioPublication"
    condition = gate["Choices"][0]["Condition"]
    expression = Jsonata(condition.removeprefix("{%").removesuffix("%}").strip())
    fixture = _alpha_gate_fixture()
    if remove:
        fixture["alpha_model_result"].pop(field)
    elif field:
        fixture["alpha_model_result"][field] = value
    expression.assign("states", {"input": fixture})
    assert expression.evaluate({}) is accepted


def test_alpha_result_selector_keeps_both_receipt_identities():
    selector = _definition()["States"]["RunAlphaModel"]["ResultSelector"]
    for field in ("consumption_receipt_key", "consumption_receipt_sha256"):
        assert selector[f"{field}.$"] == f"$.Payload.{field}"


def test_signal_master_is_gated_before_predictors():
    states = _definition()["States"]
    assert states["ResolveMonthlyContext"]["ResultSelector"][
        "source_snapshot_key.$"
    ] == "$.Payload.source_snapshot_key"
    assert states["RunSignalMaster"]["Next"] == "CheckSignalMaster"
    assert states["RunSignalMaster"]["Parameters"]["Payload"]["preflight.$"] == (
        "$.monthly_context.preflight"
    )
    assert states["RunSignalMaster"]["Parameters"]["Payload"][
        "source_snapshot_sha256.$"
    ] == "$.monthly_context.source_snapshot_sha256"
    for state in ("RunSignalMaster", "BuildPredictorAvailability"):
        assert states[state]["Parameters"]["Payload"]["source_snapshot_key.$"] == (
            "$.monthly_context.source_snapshot_key"
        )
    assert states["CheckSignalMaster"]["Choices"][0]["Next"] == "PreparePredictors"
    assert states["CheckSignalMaster"]["Default"] == "SignalMasterFailed"


def test_preflight_stops_before_alpha_and_production_defaults_fail_closed():
    states = _definition()["States"]
    success = next(
        item for item in states["CheckPredictorAvailability"]["Choices"]
        if "And" in item
    )
    assert success["Next"] == "CheckPreflightComplete"
    assert states["CheckPreflightComplete"]["Choices"][0] == {
        "BooleanEquals": True,
        "Next": "PreflightComplete",
        "Variable": "$.monthly_context.preflight",
    }
    assert states["CheckPreflightComplete"]["Default"] == "RunAlphaModel"
    assert states["PreflightComplete"] == {"Type": "Succeed"}
    assert states["CheckAlphaModelResult"]["Choices"][0]["Next"] == "CheckPortfolioPublication"
    gate = states["CheckPortfolioPublication"]
    assert gate["Choices"][0] == {
        "BooleanEquals": True,
        "Next": "CheckPortfolioBrokerSnapshot",
        "Variable": "$.monthly_context.production_enabled",
    }
    assert gate["Default"] == "MonthlyProductionDisabled"


def test_shared_worker_receives_exact_case_sensitive_producers():
    states = _definition()["States"]
    items = states["PreparePredictors"]["Result"]

    assert len(items) == 185
    assert len({item["predictor"] for item in items}) == 185
    assert {item["function_name"] for item in items} == {
        "arn:aws:lambda:us-east-1:954976294836:function:euclidean-pred-worker"
    }
    assert "Accruals" in {item["predictor"] for item in items}
    assert "accruals" not in {item["predictor"] for item in items}
    assert states["RunRIVolSpread"]["Parameters"]["Payload"]["predictor"] == (
        "ZZ1_RIVolSpread"
    )


def test_portfolio_consumes_exact_alpha_and_catalog_lineage():
    portfolio = _definition()["States"]["RunPortfolioConstruction"]
    environment = {
        item["Name"]: item.get("Value.$", item.get("Value"))
        for item in portfolio["Parameters"]["Overrides"]["ContainerOverrides"][0]["Environment"]
    }

    assert environment["S3_EXPECTED_RETURNS_KEY"] == "$.alpha_model_result.s3_output_path"
    assert environment["S3_EXPECTED_RETURNS_SHA256"] == "$.alpha_model_result.output_sha256"
    assert environment["MONTHLY_RUN_ID"] == "$.monthly_context.run_id"
    assert environment["MONTHLY_SOURCE_SNAPSHOT_SHA256"] == (
        "$.monthly_context.source_snapshot_sha256"
    )
    assert environment["S3_CRSP_PARQUET_KEY"] == (
        "$.monthly_context.portfolio_inputs.daily_crsp.key"
    )
    assert environment["S3_CRSP_PARQUET_SHA256"] == (
        "$.monthly_context.portfolio_inputs.daily_crsp.sha256"
    )
    assert environment["S3_CLASSIFICATION_REGISTRY_KEY"] == (
        "$.signal_master_result.Payload.classification_registry_key"
    )
    assert environment["PREDICTOR_AVAILABILITY_KEY"] == (
        "$.predictor_availability_result.Payload.output"
    )
    assert environment["PREDICTOR_AVAILABILITY_SHA256"] == (
        "$.predictor_availability_result.Payload.output_sha256"
    )
    assert "portfolio-construction/runs/{}/" in environment["S3_OUTPUT_KEY"]


def test_portfolio_exit_and_no_trade_execution_are_verified_before_success():
    states = _definition()["States"]
    portfolio = states["RunPortfolioConstruction"]
    assert portfolio["Next"] == "CheckPortfolioTaskExit"
    assert "ResultSelector" not in portfolio
    assert states["CheckPortfolioTaskExit"]["Choices"] == [{
        "Variable": "$.portfolio_result.Containers[0].ExitCode",
        "NumericEquals": 0,
        "Next": "RunExecutionDryRun",
    }]
    assert states["CheckPortfolioTaskExit"]["Default"] == "PortfolioConstructionFailed"
    execution = states["RunExecutionDryRun"]["Parameters"]["Payload"]
    assert execution["dry_run"] is True
    assert execution["portfolio_weights_path.$"] == (
        "States.Format('portfolio-construction/runs/{}/optimal_portfolio.csv', $.monthly_context.run_id)"
    )
    assert execution["alpha_sha256.$"] == "$.alpha_model_result.output_sha256"
    assert "live_execution_approved" not in execution
    assert states["CheckExecutionDryRun"]["Choices"][0]["Next"] == "CheckNoOrderRehearsal"
    route = states["CheckNoOrderRehearsal"]
    assert route["Choices"][0]["Next"] == "NoOrderRehearsalComplete"
    assert route["Choices"][0]["And"][-1] == {
        "Variable": "$.rehearsal_no_orders", "BooleanEquals": True,
    }
    assert states["NoOrderRehearsalComplete"] == {"Type": "Succeed"}
    assert route["Default"] == "ResolveNextPaperOpen"
    assert states["WaitForNextPaperOpen"]["TimestampPath"] == (
        "$.paper_open_result.Payload.next_market_open"
    )
    submission = states["SubmitPaperOrders"]["Parameters"]["Payload"]
    assert submission["paper_execution_approved"] is True
    assert submission["dry_run"] is False
    assert submission["side"] == "all"
    assert states["CheckPaperReconciliation"]["Choices"][0]["Next"] == (
        "MonthlyProductionComplete"
    )
    assert states["CheckPaperReconciliation"]["Choices"][1]["Next"] == (
        "WaitForPaperFills"
    )


def test_deferred_predictor_receipts_reconcile_only_until_monthly_deadline():
    states = _definition()["States"]
    check = states["CheckPredictorReceiptDeadline"]
    assert check["Choices"] == [{
        "Variable": "$$.State.EnteredTime",
        "TimestampLessThanPath": "$.monthly_context.deadline",
        "Next": "WaitForPredictorReceipts",
    }]
    assert check["Default"] == "PredictorAvailabilityDeferred"
    assert states["WaitForPredictorReceipts"] == {
        "Type": "Wait", "Seconds": 900, "Next": "CheckPredictorReceiptResumeDeadline",
    }
    assert states["CheckPredictorReceiptResumeDeadline"]["Choices"] == [{
        "Variable": "$$.State.EnteredTime",
        "TimestampLessThanPath": "$.monthly_context.deadline",
        "Next": "BuildPredictorAvailability",
    }]
    assert states[check["Default"]]["CausePath"] == (
        "States.JsonToString($.predictor_availability_result.Payload)"
    )
