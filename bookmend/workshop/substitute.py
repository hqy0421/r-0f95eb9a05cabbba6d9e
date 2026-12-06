"""Plan a whole-volume stock substitution without touching the open trial."""

import tkinter as tk
from tkinter import ttk

from bookmend.fitting.substitution import slots_for, solve
from bookmend.workshop.panes import Pane


class SubstitutePane(Pane):
    """List the usable stock sets, each checked in the real overlapping bands.

    The pane opens against a snapshot of the current assembly. Locking a part
    pins its present stock; unlocking it lets the search swap that slot again.
    Selecting a row only displays it — applying remains an explicit bench action.
    """

    def __init__(self, owner, fit, catalog, tension, reversible):
        super().__init__(owner, "Stock substitution plan",
                         "Keep every blank's grain, tension, cut size and release rule; try other stocks "
                         "for the whole assembly, including guards that share a spine interval. "
                         "The open trial and its current trial fit stay as they are.", "1030x745")
        self.catalog = dict(catalog)
        self.tension = tension
        self.reversible = reversible
        self.fit = fit
        self.locks = {key: False for key in fit.survey.losses}
        self.locks["lining"] = False
        self.solutions = ()
        self.obstructions = ()

        lock_bar = ttk.Frame(self.surface)
        lock_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(lock_bar, text="Lock stock", style="Field.TLabel").pack(side="left", padx=(0, 8))
        self.lock_vars = {}
        for slot in slots_for(fit):
            variable = tk.BooleanVar(value=False)
            box = ttk.Checkbutton(lock_bar, text=slot.label, variable=variable,
                                  command=lambda key=slot.key: self.toggle(key))
            box.pack(side="left", padx=(0, 7))
            self.lock_vars[slot.key] = variable
        self.button(lock_bar, "Search again", self.search, "Export.TButton")

        controls = ttk.Frame(self.surface)
        controls.pack(fill="x", pady=(0, 4))
        self.result = tk.StringVar()
        ttk.Label(controls, textvariable=self.result, style="Section.TLabel").pack(side="left")
        self.button(controls, "Show proposed set", self.show_set)
        self.detail = tk.StringVar()
        ttk.Label(self.surface, textvariable=self.detail, style="Field.TLabel",
                  wraplength=860, justify="left").pack(anchor="w", pady=(0, 5))

        self.plans = self.tree(self.surface, (
            ("Rank", 42), ("Proposed stocks", 250), ("Changes", 210),
            ("Least margin µm", 100), ("Tight band", 105), ("Status", 300),
        ), 6)
        self.plans.bind("<<TreeviewSelect>>", lambda event: self.describe())
        ttk.Label(self.surface, text="Shared interval detail for the shown set", style="Field.TLabel").pack(anchor="w")
        self.stack = self.tree(self.surface, (
            ("Start mm", 70), ("End mm", 70), ("Trial µm", 80), ("Reserve µm", 85),
            ("Layers µm", 85), ("Margin µm", 85), ("Parts in band", 250),
        ), 6)
        self.search()

    def toggle(self, key):
        self.locks[key] = self.lock_vars[key].get()
        self.command(self.search)

    def search(self):
        locked = {key: value for key, value in self.locks.items() if value}
        self.slots = slots_for(self.fit, locked)
        self.solutions, self.obstructions = solve(
            self.fit, self.catalog, self.tension, self.reversible, locked,
        )
        rows = []
        for number, solution in enumerate(self.solutions, 1):
            changes = solution.changes(self.slots)
            label = "no stock change" if not changes else ", ".join(
                f"{key} {old}→{new}" for key, old, new in changes
            )
            band = solution.tightest
            rows.append((str(number), (
                number,
                " · ".join(f"{key}:{stock}" for key, stock in solution.stocks),
                label, f"{solution.least_slack:+d}",
                f"{band.start}–{band.end}", "Assembles within the trial clearance",
            )))
        for number, obstruction in enumerate(self.obstructions, 1):
            rows.append((f"b{number}", (
                "—", "no assembling set", ", ".join(obstruction.slots),
                "—", f"{obstruction.span[0]}–{obstruction.span[1]}", obstruction.note,
            )))
        self.paint_rows(self.plans, rows)
        if self.solutions:
            self.plans.selection_set("1")
            self.result.set(f"{len(self.solutions)} usable stock set(s)")
            self.detail.set(self._summary(self.solutions[0]))
            self.describe()
        elif self.obstructions:
            self.result.set("No stock set assembles the whole volume")
            self.detail.set("· ".join(item.note for item in self.obstructions[:2]))
            self.paint_rows(self.stack, [])
        else:
            self.result.set("No result")
            self.detail.set("Adjust the locks and search again.")
            self.paint_rows(self.stack, [])

    def _chosen(self):
        selected = self.plans.selection()
        if not selected:
            return None
        key = selected[0]
        if key.startswith("b"):
            return None
        return self.solutions[int(key) - 1]

    def _summary(self, solution):
        changes = solution.changes(self.slots)
        if not changes:
            text = "This set keeps every current stock."
        else:
            text = "Substitutes " + "; ".join(f"{key}: {old} → {new}" for key, old, new in changes) + "."
        return text + f" Least margin {solution.least_slack:+d} µm in {solution.tightest.start}–{solution.tightest.end} mm."

    def describe(self):
        solution = self._chosen()
        if solution is None:
            self.paint_rows(self.stack, [])
            return
        self.detail.set(self._summary(solution))
        rows = []
        for band in solution.fit.bands:
            if len(band.part_keys) <= 1:
                continue
            rows.append((str(band.start), (
                band.start, band.end, band.trial_um, band.reserve_um, band.stack_um,
                f"{band.slack:+d}", ", ".join(band.part_keys),
            )))
        self.paint_rows(self.stack, rows)

    def show_set(self):
        solution = self._chosen()
        if solution is None:
            raise ValueError("Choose an assembling stock set to display.")
        lines = [
            f"{part.key} {part.material.key} {part.width}×{part.length} mm "
            f"@ {part.start}–{part.end} mm"
            for part in solution.parts
        ]
        self.detail.set("Proposed blanks, shown only and not applied: " + " · ".join(lines))
