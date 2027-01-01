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
    def flo(self):
        """Bind run identifiers without selecting a tool or deciding intent."""
        refs = [routing.flo_reference(q) for part in routing.parts(self.text)
                if (q := routing.phrase(part)) and ("flo" in q.split() or "flo_env" in q.split()
                                                   or any(routing.RUN_ID.fullmatch(w) for w in q.split()))]
        if len(refs) > 1:
            return routing.FloRead(ambiguous=True)
        return refs[0] if refs else None

    @cached_property
    def jane(self):
        return routing.parse_jane(self.text)

    @cached_property
    def normalized(self):
        return production.normalize(self.text)

    @cached_property
    def project_check(self):
        if self.normalized.partition(" ")[0] in {"/gitstatus", "/buildlog"}:
            return self.normalized

    @cached_property
    def production_action(self):
        return not self.project_check and self.normalized.partition(" ")[0] in production.ACTIONS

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
