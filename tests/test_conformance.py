"""The simulator, held to Microsoft's published contracts (contracts/azure).

scripts/conformance builds every request from the vendored documents and judges
every reply against them. A deviation that contracts/azure/deviations.yml or a
recording of the live service accounts for is an expected failure; any other
fails, and so does an explanation that no longer describes anything.
"""

from __future__ import annotations

import functools
import hashlib
import json

import pytest

from scripts.conformance import recordings, report, samples, suite, verdicts
from scripts.conformance.contract import AZURE, contract
from scripts.conformance.operations import SURFACES
from scripts.conformance.suite import Area
from scripts.conformance.verdicts import Result

REFRESH = "run `make conformance`"


@functools.cache
def results() -> dict[tuple[str, str], Result]:
    return {(result.contract, result.operation): result for result in report.run()}


@pytest.mark.contract("AZURE-PUBLISHED-CONTRACT-CONFORMANCE")
@pytest.mark.parametrize(("name", "key"), suite.implemented())
def test_an_implemented_operation_keeps_its_published_contract(name, key):
    result = results()[name, key]
    assert result.checks
    news = verdicts.unexplained(name, key, result.findings)
    assert not news, f"mend the simulator, or explain in contracts/azure/deviations.yml: {news}"
    if result.findings:
        kinds = sorted({found.kind for line in result.findings if (found := verdicts.verdict(name, key, line))})
        pytest.xfail(f"{len(result.findings)} known deviations ({', '.join(kinds)}): see CONFORMANCE.md")


@pytest.mark.contract("AZURE-PUBLISHED-CONTRACT-CONFORMANCE")
def test_an_operation_that_is_not_implemented_is_refused():
    with report.simulator() as client:
        answered = {
            f"{name} {key}": status
            for name, key in suite.not_implemented()
            if not 400 <= (status := suite.probe(client, name, key)) < 500
        }
    assert not answered


@pytest.mark.contract("AZURE-PUBLISHED-CONTRACT-CONFORMANCE")
def test_an_operation_the_simulator_serves_is_held_to_its_contract():
    refused = [(note["contract"], note["paths"]) for note in verdicts.refused_as_recorded()]
    with report.simulator() as client:
        unlisted = [
            f"{name} {key}"
            for name, key in suite.not_implemented()
            if suite.served(client, name, key)
            and not any(name == contract_name and paths in key for contract_name, paths in refused)
        ]
        unserved = [f"{name} {key}" for name, key in suite.implemented() if not suite.served(client, name, key)]
    assert not unlisted, "a route serves these: add them to CALLS in scripts/conformance/operations.py"
    assert not unserved


def test_every_enum_value_is_sent_at_any_depth():
    document = contract("foundry-project-v1")
    fields = document.properties(document.request(document.operations["POST /openai/v1/responses"]) or {})
    efforts = dict(samples.variants(document, fields["reasoning"], {"effort": "low"}))
    assert efforts["effort 'high'"] == {"effort": "high"} and "effort 'low'" not in efforts
    kinds = dict(samples.variants(document, fields["include"], ["reasoning.encrypted_content"]))
    assert kinds["'web_search_call.results'"] == ["web_search_call.results"]


def test_an_explanation_for_any_value_keeps_the_rest_of_the_finding():
    refused = "field 'tools' as type 'shell': refused"
    found = {f"{refused} (400)", f"{refused} (500)"}
    assert verdicts.unexplained("openai-v1", "POST /responses", found) == [f"{refused} (500)"]


def test_every_explanation_still_describes_something():
    assert not verdicts.stale(results().values())


def test_every_gap_has_a_priority_and_a_source():
    for entry in verdicts.register():
        assert entry.kind in report.KINDS
        assert entry.kind != "gap" or (entry.priority and entry.source), entry.id
        if entry.source.startswith("#/"):
            assert all(contract(name).resolve({"$ref": entry.source}) for name in entry.contracts), entry.id


def test_an_operation_refused_as_recorded_was_recorded_refused():
    for note in verdicts.refused_as_recorded():
        file, _, name = note["recording"].partition(" ")
        seen = json.loads((recordings.FIXTURES / file).read_text(encoding="utf-8"))[name]
        assert seen["status"] == 404
        absent = [key for name, key in suite.not_implemented() if name == note["contract"]]
        assert any(note["paths"] in key for key in absent)


def test_the_scorecard_is_current():
    for path, text in report.rendered(report.scorecard(results().values())).items():
        assert path.read_text(encoding="utf-8") == text, f"{path.name} is out of date: {REFRESH}"


def test_the_vendored_documents_are_the_ones_the_manifest_names():
    files = {f"{spec['name']}.json": spec["sha256"] for spec in report.MANIFEST["specs"]}
    files["LICENSE"] = report.MANIFEST["licence"]["sha256"]
    held = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in (AZURE / "specs").iterdir()}
    assert held == files
    assert {spec["name"] for spec in report.MANIFEST["specs"]} == set(SURFACES)


# --- The judge itself -------------------------------------------------------

SAFETY, ANALYZE = "content-safety-2024-09-01", "POST /text:analyze"


def judged(value: object) -> set[str]:
    """What the suite says of ``value`` as the reply to an analyze call."""
    document = contract(SAFETY)
    schema = document.body(document.success(document.operations[ANALYZE])[200])
    area = Area(SAFETY, ANALYZE, "judge")
    assert schema
    area.check(*document.problems(schema, value), *document.undocumented(schema, value))
    return area.findings


@pytest.mark.parametrize(
    ("change", "finding"),
    [
        ({}, None),
        ({"categoriesAnalysis": None}, "/categoriesAnalysis: null where the contract has array"),
        ({"categoriesAnalysis": [{"severity": 0}]}, "/categoriesAnalysis/*: missing 'category'"),
        ({"categoriesAnalysis": [{"category": "Hate", "severity": "0"}]}, "string where the contract has integer"),
        ({"extra": 1}, "/: undocumented field 'extra'"),
    ],
)
def test_the_judge_finds_what_is_wrong_with_a_reply(change, finding):
    found = judged({"blocklistsMatch": [], "categoriesAnalysis": [{"category": "Hate", "severity": 0}], **change})
    assert found == set() if finding is None else any(finding in line for line in found), found
