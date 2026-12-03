import unittest

from app.reporting import (
    build_sig_report,
    crew_performance_drop,
    driver_delayed_fronts,
    labor_without_progress,
    material_overrun,
    payroll_without_assignment,
    phase_gap,
)


class ReportingRulesTest(unittest.TestCase):
    def test_phase_gap_and_zero_denominator(self):
        self.assertIsNotNone(phase_gap({"id": 1, "progress_percent": 80, "progress_method": "value", "planned_value": 100, "executed_value": 50}))
        self.assertIsNone(phase_gap({"progress_percent": 80, "progress_method": "value", "planned_value": 0, "executed_value": 50}))

    def test_labor_growth_without_progress(self):
        self.assertIsNotNone(labor_without_progress({"id": 1, "labor_prior": 100, "labor_current": 130, "progress_percent": 20}))
        self.assertIsNone(labor_without_progress({"labor_prior": 0, "labor_current": 100, "progress_percent": 20}))

    def test_payroll_without_assignment(self):
        self.assertIsNotNone(payroll_without_assignment({"employee_id": 4, "active": 1}))
        self.assertIsNone(payroll_without_assignment({"employee_id": 4, "active": 1, "crew_id": 2}))

    def test_driver_delayed_fronts(self):
        self.assertIsNotNone(driver_delayed_fronts({"driver_id": 3, "delayed_fronts": 2}))
        self.assertIsNone(driver_delayed_fronts({"delayed_fronts": 1}))

    def test_material_and_crew_rules(self):
        self.assertIsNotNone(material_overrun({"phase_id": 1, "material_percent": 70, "progress_percent": 40}))
        self.assertIsNone(material_overrun({"material_percent": 0, "progress_percent": 0}))
        self.assertIsNotNone(crew_performance_drop({"crew_id": 1, "prior_score": 90, "current_score": 70}))
        self.assertIsNone(crew_performance_drop({"prior_score": 0, "current_score": 0}))

    def test_report_has_neutral_fallback(self):
        report = build_sig_report({"projects": [], "phases": [], "payroll": [], "drivers": [], "materials": [], "crews": []})
        self.assertEqual(report["findings"][0]["rule"], "normal")


if __name__ == "__main__":
    unittest.main()
