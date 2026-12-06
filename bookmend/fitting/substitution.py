"""Search the whole volume for stock substitutions that fit as one assembly.

Each part keeps its paper grain, tension rating, blank size limit and
reversibility. An unlocked guard or the lining may take a different eligible
stock, while losses, laps, widths, tension and clearance readings stay
untouched. Every candidate set is evaluated in the real overlap bands of the
active assembly, including bands where two guards, or a guard and the lining,
share the same spine interval. This is a planning report only: it never edits
the bench's current trial and never changes a stock the user has locked.
"""

from dataclasses import dataclass
from itertools import product

from bookmend.case.survey import RESERVE_UM, Material, Survey
from bookmend.fabrication.cutting import Part, cut_guard, cut_lining
from bookmend.fitting.bench import Band, Fit, compare


STOCK_ISSUES = (
    "Stock is rated for a different kind of blank.",
    "Stock grain must run along the spine.",
    "Stock rating is below the selected tension.",
    "Stock cannot be released by the bench's reversible method.",
    "Blank exceeds the available stock dimensions.",
)
"""Only a different stock can resolve these; no cut geometry or reading changes can."""

GEOMETRY_ISSUES = (
    "Guard needs at least 3 mm of lap.",
    "Full end laps do not fit between head and tail.",
)
"""These survive any stock swap and must be fixed on the bench itself."""


@dataclass(frozen=True)
class Slot:
    key: str
    role: str
    start: int
    end: int
    width: int
    lap: int
    current: str
    locked: bool
    problems: tuple[str, ...]

    @property
    def label(self) -> str:
        return "Full-spine lining" if self.role == "lining" else self.key

    @property
    def length(self) -> int:
        return self.end - self.start

    @property
    def stock_problem(self) -> str | None:
        return next((issue for issue in self.problems if issue in STOCK_ISSUES), None)

    @property
    def geometry_problem(self) -> str | None:
        return next((issue for issue in self.problems if issue in GEOMETRY_ISSUES), None)


@dataclass(frozen=True)
class Solution:
    stocks: tuple[tuple[str, str], ...]
    parts: tuple[Part, ...]
    fit: Fit
    least_slack: int
    tightest: Band

    def stock_for(self, key: str) -> str:
        return dict(self.stocks)[key]

    def changes(self, slots: tuple[Slot, ...]) -> tuple[tuple[str, str, str], ...]:
        """``(part, previous stock, proposed stock)`` for every substituted slot."""
        return tuple(
            (slot.key, slot.current, stock)
            for slot, (_, stock) in zip(slots, self.stocks)
            if stock != slot.current
        )


@dataclass(frozen=True)
class Obstruction:
    slots: tuple[str, ...]
    span: tuple[int, int]
    stack_um: int
    available_um: int
    reserve_um: int
    note: str

    @property
    def excess_um(self) -> int:
        return self.available_um - self.reserve_um - self.stack_um


def slots_for(fit: Fit, locked: dict[str, bool] | None = None) -> tuple[Slot, ...]:
    """Describe every blank in the current assembly, noting whether a swap can help."""
    locked = locked or {}
    losses = {loss.key: loss for loss in fit.survey.losses}
    result = []
    for part in fit.parts:
        if part.key == "lining":
            lap = 0
        else:
            loss = losses[part.key]
            lap = (part.length - (loss.end - loss.start)) // 2
        result.append(Slot(
            part.key, part.role, part.start, part.end, part.width, lap,
            part.material.key, bool(locked.get(part.key)), part.problems,
        ))
    return tuple(result)


def eligible(slot: Slot, material: Material, tension: str, reversible: bool) -> bool:
    """A stock is usable for a slot only when every per-blank rule still holds."""
    if material.role != slot.role or material.grain != "length":
        return False
    if RESERVE_UM[material.rating] < RESERVE_UM[tension]:
        return False
    if reversible and not material.reversible:
        return False
    return slot.length <= material.long_mm and slot.width <= material.cross_mm


def _build(survey: Survey, slot: Slot, material: Material, tension: str, reversible: bool) -> Part:
    if slot.role == "lining":
        return cut_lining(survey, material, tension, reversible)
    loss = next(item for item in survey.losses if item.key == slot.key)
    return cut_guard(survey, loss, material, slot.lap, tension, reversible)


def options_for(slot: Slot, catalog: dict[str, Material], tension: str, reversible: bool):
    """Eligible stocks, thinnest first, keeping the current stock near the front on ties."""
    return tuple(sorted(
        (material for material in catalog.values()
         if eligible(slot, material, tension, reversible)),
        key=lambda material: (material.gauge_um, material.key != slot.current, material.key),
    ))


def solve(fit: Fit, catalog: dict[str, Material], tension: str, reversible: bool,
          locked: dict[str, bool] | None = None, limit: int = 5):
    """Return ``(solutions, obstructions)`` for the current assembly.

    A locked slot keeps its existing stock; every other slot may be swapped for
    any eligible stock. Solutions are ordered by the least slack anywhere in the
    assembly, so the first one leaves the most room. When nothing assembles,
    at least one obstruction is returned: a slot that no stock can serve, a
    locked stock with an existing defect, or the shared overlap band that no
    stock choice can clear.
    """
    survey = fit.survey
    slots = slots_for(fit, locked)
    intrinsic = [slot for slot in slots if slot.geometry_problem]
    if intrinsic:
        return (), tuple(_geometry_obstruction(slot) for slot in intrinsic)

    fixed = [slot for slot in slots if slot.locked and slot.stock_problem]
    if fixed:
        return (), tuple(_locked_obstruction(slot, catalog) for slot in fixed)

    choices = []
    empty = []
    for slot in slots:
        if slot.locked:
            choices.append((catalog[slot.current],))
            continue
        options = options_for(slot, catalog, tension, reversible)
        if not options:
            empty.append(slot)
            choices.append((catalog[slot.current],))
        else:
            choices.append(options)
    if empty:
        return (), tuple(_no_stock_obstruction(slot, catalog) for slot in empty)

    solutions = []
    for picked in product(*choices):
        parts = tuple(
            _build(survey, slot, material, tension, reversible)
            for slot, material in zip(slots, picked)
        )
        fitted = compare(survey, parts, tension)
        if not fitted.ready:
            continue
        tightest = min(fitted.bands, key=lambda band: (band.slack, band.start))
        solutions.append(Solution(
            tuple((slot.key, material.key) for slot, material in zip(slots, picked)),
            parts, fitted, tightest.slack, tightest,
        ))
    solutions.sort(key=lambda solution: (-solution.least_slack, solution.stocks))
    if solutions:
        return solutions[:limit], ()
    # The stack follows the overlapping footprint used by the fit itself, so
    # two guards that merely touch still count as one shared layer.
    return (), (_overlap_obstruction(fit, slots, choices, tension),)


def _thinnest(slot: Slot, options) -> int:
    return min(material.gauge_um for material in options)


def _overlap_obstruction(fit: Fit, slots: tuple[Slot, ...], choices, tension: str) -> Obstruction:
    """Report the shared band that stays thickest even at the thinnest legal set."""
    reserve = RESERVE_UM[tension]
    gauge = {slot.key: _thinnest(slot, options) for slot, options in zip(slots, choices)}
    shared = [band for band in fit.bands if len(band.part_keys) > 1] or list(fit.bands)
    worst = min(
        shared,
        key=lambda band: (
            band.trial_um - reserve - sum(gauge[key] for key in band.part_keys),
            band.start,
        ),
    )
    stack = sum(gauge[key] for key in worst.part_keys)
    parts = ", ".join(worst.part_keys)
    return Obstruction(
        worst.part_keys, (worst.start, worst.end), stack, worst.trial_um, reserve,
        f"No stock set clears {worst.start}–{worst.end} mm: with the thinnest permitted stock "
        f"the real stack {parts} totals {stack} µm against {worst.trial_um} µm trial clearance "
        f"and {reserve} µm reserve, leaving "
        f"{worst.trial_um - reserve - stack:+d} µm. Reduce the overlap here or "
        "measure a higher trial clearance.",
    )


def _geometry_obstruction(slot: Slot) -> Obstruction:
    return Obstruction(
        (slot.key,), (slot.start, slot.end), 0, 0, RESERVE_UM.get("normal", 0),
        f"{slot.label} cannot be cut at all: {slot.geometry_problem}",
    )


def _locked_obstruction(slot: Slot, catalog) -> Obstruction:
    return Obstruction(
        (slot.key,), (slot.start, slot.end), catalog[slot.current].gauge_um, 0, 0,
        f"{slot.label} is locked to {slot.current}: {slot.stock_problem}",
    )


def _no_stock_obstruction(slot: Slot, catalog) -> Obstruction:
    return Obstruction(
        (slot.key,), (slot.start, slot.end), 0, 0, 0,
        f"No stock serves {slot.label} ({slot.length} × {slot.width} mm): {_why(slot, catalog)}",
    )


def _why(slot: Slot, catalog) -> str:
    if not catalog:
        return "the catalog is empty."
    failures = []
    for issue in STOCK_ISSUES:
        possible = [
            material for material in catalog.values()
            if material.role == slot.role and material.grain == "length"
        ]
        if possible and all(issue in _field_problems(slot, material) for material in possible):
            failures.append(issue.rstrip(".").lower())
    size_fits = [
        material for material in catalog.values()
        if material.role == slot.role and material.grain == "length"
        and slot.length <= material.long_mm and slot.width <= material.cross_mm
    ]
    if failures:
        fit_note = "" if size_fits else " Every stock is also too small for this blank."
        return "every stock fails on " + ", ".join(failures) + "." + fit_note
    if not size_fits:
        return "no stock is large enough in the grain and across-grain directions."
    return "every stock fails its tension or release rule."


def _field_problems(slot: Slot, material: Material) -> tuple[str, ...]:
    issues = []
    if material.role != slot.role:
        issues.append(STOCK_ISSUES[0])
    if material.grain != "length":
        issues.append(STOCK_ISSUES[1])
    if slot.length > material.long_mm or slot.width > material.cross_mm:
        issues.append(STOCK_ISSUES[4])
    return tuple(issues)
