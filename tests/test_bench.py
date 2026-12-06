from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET

from bookmend.casework import load_bench
from bookmend.fitting.substitution import slots_for, solve
from bookmend.job import Job
from bookmend.worksheet import make_sheet, write_sheet


NS = {"svg": "http://www.w3.org/2000/svg"}


class BenchTests(unittest.TestCase):
    def setUp(self):
        catalog, surveys = load_bench()
        self.job = Job(surveys[0], catalog)

    def band_at(self, mm):
        return next(band for band in self.job.preview().bands if band.start <= mm < band.end)

    def change_first_guard(self, stock="kozo", lap=5, start=45):
        self.job.change_guard("G06", start, 69, 3, stock, lap)

    def test_original_reading_and_two_layer_overlap_in_trial(self):
        band = self.band_at(70)
        self.assertEqual((band.start, band.end), (67, 74))
        self.assertEqual((band.before_slack, band.slack), (-40, 30))
        self.assertEqual(band.part_keys, ("lining", "G06", "G19"))
        self.assertEqual(self.band_at(74).part_keys, ("lining", "G19"))
        self.assertTrue(self.job.preview().ready)

    def test_legal_cut_can_fail_assembly_only_in_overlap(self):
        self.change_first_guard("strong")
        fit = self.job.preview()
        guard = next(part for part in fit.parts if part.key == "G06")
        self.assertEqual(guard.problems, ())
        self.assertEqual(self.band_at(70).slack, -270)
        self.assertEqual(self.band_at(60).slack, 150)
        self.assertFalse(fit.ready)

    def test_grain_and_reversibility_affect_coverage(self):
        for stock, description in (("cross", "grain"), ("fixed", "released")):
            with self.subTest(stock=stock):
                self.change_first_guard(stock)
                fit = self.job.preview()
                self.assertEqual(fit.uncovered, ("G06",))
                self.assertNotIn("G06", self.band_at(70).part_keys)
                guard = next(part for part in fit.parts if part.key == "G06")
                self.assertIn(description, " ".join(guard.problems))
        self.job.configure("tissue", "normal", False)
        self.assertTrue(self.job.preview().ready)

    def test_tension_and_reading_revisions_hold_before_measurement(self):
        self.job.configure("tissue", "firm", True)
        self.assertEqual(self.band_at(70).slack, -20)
        self.assertFalse(self.job.preview().ready)
        self.job.change_trial_reading(1, 670)
        self.assertEqual(self.band_at(70).slack, 0)
        self.assertEqual(self.band_at(70).before_um, 160)
        self.assertEqual(self.job.original.readings[1].trial_um, 650)
        self.assertTrue(self.job.preview().ready)

    def test_insufficient_end_lap_does_not_silently_clip(self):
        self.change_first_guard(start=2)
        fit = self.job.preview()
        self.assertEqual(fit.uncovered, ("G06",))
        self.assertIn("Full end laps", fit.parts[1].problems[0])
        self.assertEqual(fit.parts[1].start, -3)

    def test_invalid_survey_edit_keeps_previous_draft(self):
        before = self.job.preview()
        with self.assertRaises(ValueError):
            self.change_first_guard("strong", start=80)
        with self.assertRaises(ValueError):
            self.job.change_trial_reading(1, -5)
        self.assertEqual(self.job.preview(), before)

    def test_svg_cut_geometry_follows_applied_lap(self):
        tree = ET.fromstring(make_sheet(self.job))
        self.assertTrue(tree.attrib["width"].endswith("mm"))
        guard = tree.find("svg:g[@id='G06']/svg:rect", NS)
        self.assertEqual((guard.attrib["width"], guard.attrib["height"]), ("8", "34"))
        self.change_first_guard(lap=3)
        tree = ET.fromstring(make_sheet(self.job))
        guard = tree.find("svg:g[@id='G06']/svg:rect", NS)
        self.assertEqual((guard.attrib["width"], guard.attrib["height"]), ("6", "30"))
        self.assertIsNotNone(tree.find("svg:g[@id='G06']/svg:path", NS))

    def test_blocked_export_does_not_replace_previous_sheet(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "bench.svg"
            write_sheet(self.job, path)
            previous = path.read_bytes()
            self.change_first_guard("strong")
            with self.assertRaisesRegex(ValueError, "trial conflicts"):
                write_sheet(self.job, path)
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(list(Path(directory).iterdir()), [path])


class SubstitutionTests(unittest.TestCase):
    def setUp(self):
        self.catalog, self.surveys = load_bench()
        self.job = Job(self.surveys[0], self.catalog)

    def swap_guard(self, stock, lap=5):
        self.job.change_guard("G06", 45, 69, 3, stock, lap)

    def test_planner_finds_a_set_and_leaves_the_trial_untouched(self):
        before = self.job.preview()
        self.swap_guard("strong")
        blocked = self.job.preview()
        solutions, obstructions = solve(blocked, self.catalog, self.job.tension, self.job.reversible)

        self.assertEqual(obstructions, ())
        self.assertTrue(solutions)
        best = solutions[0]
        self.assertTrue(best.fit.ready)
        self.assertEqual(best.stock_for("G06"), "kozo")
        self.assertEqual(best.least_slack, 30)
        self.assertEqual(best.tightest.part_keys, ("lining", "G06", "G19"))
        self.assertEqual(
            best.changes(slots_for(blocked)), (("G06", "strong", "kozo"),),
        )
        # Searching never rewrites the assembly the user is working on.
        self.assertEqual(self.job.preview(), blocked)
        self.assertEqual(before.survey, self.job.original)

    def test_each_slot_keeps_grain_tension_size_and_release(self):
        self.swap_guard("strong")
        fit = self.job.preview()
        slots = slots_for(fit)
        solutions, _ = solve(fit, self.catalog, self.job.tension, self.job.reversible)

        self.assertTrue(solutions)
        for slot in slots:
            chosen = self.catalog[dict(solutions[0].stocks)[slot.key]]
            self.assertEqual(chosen.role, slot.role)
            self.assertEqual(chosen.grain, "length")
            self.assertTrue(chosen.reversible)
            self.assertGreaterEqual(chosen.long_mm, slot.length)
            self.assertGreaterEqual(chosen.cross_mm, slot.width)
        # Under firm tension even the thinnest legal set cannot clear the
        # shared band, so the planner reports that overlap instead of a set.
        firm, blocked = solve(fit, self.catalog, "firm", True)
        self.assertEqual(firm, ())
        self.assertEqual(blocked[0].excess_um, -20)

    def test_locking_a_thick_stock_reports_one_shared_overlap(self):
        self.swap_guard("strong")
        fit = self.job.preview()
        solutions, obstructions = solve(fit, self.catalog, self.job.tension, self.job.reversible,
                                        locked={"G06": True})
        self.assertEqual(solutions, ())
        self.assertTrue(obstructions)
        obstruction = obstructions[0]
        self.assertEqual(obstruction.slots, ("lining", "G06", "G19"))
        self.assertEqual(obstruction.span, (67, 74))
        self.assertEqual(obstruction.stack_um, 720)
        self.assertEqual(obstruction.excess_um, -270)
        self.assertIn("67–74 mm", obstruction.note)

    def test_two_guards_meeting_at_the_same_position_are_a_shared_layer(self):
        # G19 at lap 5 starts exactly at G06's end; the trial band there is
        # physically shared, so the stack has to include both guards.
        self.job.change_guard("G19", 69, 98, 5, "kozo", 5)
        fit = self.job.preview()
        band = next(band for band in fit.bands if band.start <= 69 < band.end)
        self.assertEqual(band.part_keys, ("lining", "G06", "G19"))

    def test_no_legal_stock_is_named_as_dead_end(self):
        self.job.change_guard("G19", 72, 98, 30, "kozo", 5)
        fit = self.job.preview()
        solutions, obstructions = solve(fit, self.catalog, self.job.tension, self.job.reversible)
        self.assertEqual(solutions, ())
        self.assertEqual(len(obstructions), 1)
        self.assertEqual(obstructions[0].slots, ("G19",))
        self.assertIn("too small", obstructions[0].note)

    def test_geometry_problem_survives_any_substitution(self):
        self.change_first_guard(start=2)
        fit = self.job.preview()
        solutions, obstructions = solve(fit, self.catalog, self.job.tension, self.job.reversible)
        self.assertEqual(solutions, ())
        self.assertEqual(obstructions[0].slots, ("G06",))
        self.assertIn("Full end laps", obstructions[0].note)

    def change_first_guard(self, stock="kozo", lap=5, start=45):
        self.job.change_guard("G06", start, 69, 3, stock, lap)
