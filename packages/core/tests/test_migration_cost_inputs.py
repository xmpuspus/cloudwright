"""Migration economics input provenance."""

from cloudwright.migration import MigrationPlanner, MigrationProject, load_demo


def test_cost_assumptions_survive_exports_without_changing_closure_identity():
    project, evidence = load_demo()
    planner = MigrationPlanner()
    assert planner.plan(project).assessment_id == evidence.assessment_id
    data = project.as_dict()
    asset = data["estate"]["assets"][0]
    mapping = data["target"]["mappings"][0]
    del asset["current_monthly_cost"]
    for field in ("one_time_cost", "target_monthly_cost", "dual_run_months"):
        del mapping[field]
    partial = MigrationProject.model_validate(data)
    assert partial.as_dict() == data
    plan = planner.plan(MigrationProject.from_yaml(partial.to_yaml()))
    assert plan.transition.warnings == [
        "Conditional estimates: missing inputs treated as zero for dc-platform: "
        "current_monthly_cost, one_time_cost, target_monthly_cost, dual_run_months"
    ]
    asset["current_monthly_cost"] = 0
    mapping.update(one_time_cost=0, target_monthly_cost=0, dual_run_months=0)
    explicit = planner.plan(MigrationProject.model_validate(data))
    assert explicit.transition.warnings == []
    assert plan.transition.economics == explicit.transition.economics
    assert plan.assessment_id == explicit.assessment_id
    assert plan.transition.complete


def test_retirement_and_retention_exclude_inapplicable_inputs():
    project, _ = load_demo()
    data = project.as_dict()
    mapping = data["target"]["mappings"][-1]
    assert mapping["disposition"] == "retire"
    del mapping["one_time_cost"]
    assert MigrationProject.model_validate(data).omitted_cost_inputs() == {"legacy-monitor": ["one_time_cost"]}
    mapping.clear()
    mapping.update(source_asset_id="legacy-monitor", disposition="retain")
    assert not MigrationProject.model_validate(data).omitted_cost_inputs()
