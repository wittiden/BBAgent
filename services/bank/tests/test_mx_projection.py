import json
from pathlib import Path

from lxml import etree

from mx_projection import Projection

ROOT = Path(__file__).resolve().parents[1]


def test_examples_validate_against_their_iso_schemas():
    for path in sorted((ROOT / "examples").glob("*.xml")):
        schema = etree.XMLSchema(
            etree.parse(str(ROOT / "app" / "mx_schemas" / f"{path.stem}.xsd"))
        )
        schema.assertValid(etree.parse(str(path)))
    assert len(list((ROOT / "examples").glob("*.xml"))) == 4


def test_projection_survives_restart_deduplicates_and_whitelists_facts(projection_db_url):
    examples = ROOT / "examples"
    event = json.loads(
        (examples / "bank-result-settled.json").read_text(encoding="utf-8")
    )
    expected = json.loads(
        (examples / "run-updated-settled.json").read_text(encoding="utf-8")
    )
    event["payload"]["otp"] = "6543"
    event["payload"]["raw_xml"] = "<secret/>"
    path = projection_db_url
    projection = Projection(path)
    assert projection.save(event)
    assert not projection.save(event)
    old = {
        **event,
        "event_id": "older",
        "payload": {**event["payload"], "state_version": 2, "status": "SIGNED"},
    }
    assert not projection.save(old)
    resumed = Projection(path)
    [(event_id, run_id, envelope)] = resumed.pending()
    assert run_id == "run_mx_example"
    assert json.loads(envelope) == expected
    assert "6543" not in envelope and "<secret/>" not in envelope
    assert expected["payload"]["bank_result"]["credited_at"] is None
    assert expected["payload"]["state"] == "PROCESSING"
    resumed.acknowledge(event_id)
    assert not Projection(path).pending()
