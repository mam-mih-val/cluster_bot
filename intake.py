"""Interpret one owner message. Keep this object local to the worker handling it.

Only literal owner text supplies permissions and write arguments. The selector
gets the remaining read choices and can interpret unfamiliar phrasing.
"""
from dataclasses import dataclass
from functools import cached_property

import investigation
import lorry
import planning
import production
import routing


@dataclass(frozen=True)
class Reads:
    role: str
    commands: tuple[str, ...]
    flo: routing.FloRead | None = None


@dataclass(frozen=True)
class Request:
    role: str | None
    text: str

    @classmethod
    def parse(cls, original):
        return cls(*routing.address(original))

    @cached_property
    def phrase(self):
        return routing.phrase(self.text)

    @cached_property
    def reads(self) -> Reads | None:
        """Only preload a complete set of independent reads for one specialist."""
        clauses = tuple(routing.parts(self.text))
        if len(clauses) > 3:
            return None
        role, flo = self.role, None
        commands = []
        for clause in clauses:
            phrase = self.phrase if len(clauses) == 1 else routing.phrase(clause)
            if direct := routing.read(role, phrase):
                role, command = direct
            elif role in (None, "Austin") and (target := routing.parse_flo(phrase, addressed=self.role == "Austin")):
                if self.build_project:
                    return None
                role, command, flo = "Austin", "/flo status", target
            else:
                return None
            commands.append(command)
        return Reads(role, tuple(commands), flo)

    @cached_property
    def jane(self):
        return routing.parse_jane(self.text)

    @cached_property
    def production_action(self):
        return not self.reads and production.normalize(self.text).split()[0] in production.ACTIONS

    def is_action(self, routed):
        if routed.startswith("/"):
            return routed.split()[0] in production.ACTIONS
        return routed == self.text and self.production_action

    @cached_property
    def build_project(self):
        return production.build_diagnosis_target(self.text)

    @cached_property
    def plan(self):
        return None if self.purchase else planning.parse(self.text)

    @cached_property
    def month_plan(self):
        return None if self.purchase else planning.month_request(self.text, literal=self.plan)

    @cached_property
    def ledger(self):
        return None if self.purchase else lorry.ledger_request(self.text)

    @cached_property
    def purchase(self):
        return lorry.parse_spending(self.text)

    @cached_property
    def filters(self):
        return investigation.constraints(self.text, self.purchase)
