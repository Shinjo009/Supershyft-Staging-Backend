"""Internal averages are for the Metsights push only. Members must never see them as results."""

from modules.reports.blood_parameter_defaults import drop_internal_averages
from modules.reports.service import ReportsService


def test_average_is_left_out_when_the_lab_report_does_not_have_the_marker():
    flat = {"hdlc_value": 50.0, "hdlc_value_unit": "mg/dL", "alt_value": 20.0, "haemoglobin": 14.2}
    assert drop_internal_averages(flat, lab_keys={"haemoglobin"}) == {"haemoglobin": 14.2}


def test_lab_value_that_equals_an_average_is_kept():
    flat = {"hdlc_value": 50.0, "hdlc_value_unit": "mg/dL"}
    assert drop_internal_averages(flat, lab_keys={"hdlc_value", "haemoglobin"}) == flat


def test_single_match_without_a_lab_report_is_kept():
    flat = {"glycated_haemoglobin": 5.2, "haemoglobin": 13.1}
    assert drop_internal_averages(flat, lab_keys=()) == flat


def test_several_averages_without_a_lab_report_are_left_out():
    flat = {"hdlc_value": 50.0, "alt_value": 20.0, "platelets": 250.0, "thyroxine": 8.0, "haemoglobin": 13.1}
    assert drop_internal_averages(flat, lab_keys=()) == {"haemoglobin": 13.1}


def test_result_that_differs_from_the_average_is_kept():
    flat = {"hdlc_value": 57.1, "alt_value": 20.9}
    assert drop_internal_averages(flat, lab_keys={"haemoglobin"}) == flat


def test_history_keeps_lab_results_and_adds_only_real_answers():
    lab = {"haemoglobin": (14.2, "g/dL")}
    flat = drop_internal_averages({"platelets": 250.0, "ferritin": 31.0}, lab_keys=lab.keys())
    assert ReportsService._merge_questionnaire_into_value_map(dict(lab), flat) == {
        "haemoglobin": (14.2, "g/dL"),
        "ferritin": (31.0, None),
    }
