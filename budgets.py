"""Context and generation policy for local specialist calls."""
from dataclasses import dataclass
import os


# Targets for reviewed calls at 16K and 32K. Long contexts need not imply
# long routing decisions. A fast retry has its own smaller upper bound.
TARGETS = {
    "route": (128, 128),
    "intent": (256, 256),
    "progress": (128, 128),
    "access": (384, 512),
    "goal": (1536, 2048),
    "select": (2048, 2048),
    "bind": (384, 512),
    "assistant": (512, 1024),
    "verify": (2048, 4096),
    "answer": (3072, 4096),
    "final": (1536, 3072),
    "team": (3072, 3072),
}
FAST = {"goal": 1024, "select": 512, "verify": 768, "final": 512}


def setting(name, *, allow_zero=False):
    raw = os.getenv(name, "auto").strip().lower()
    if raw == "auto":
        return None
    if not raw.isdecimal() or not allow_zero and int(raw) == 0:
        raise ValueError(f"{name} must be auto or an integer >= {int(not allow_zero)}.")
    return int(raw)


def context_size():
    # A smaller general chat default should not shrink specialist windows.
    return setting("AGENT_CONTEXT_SIZE") or max(16384, int(os.getenv("CONTEXT_SIZE", "4096")))


OVERRIDES = {stage: setting(f"AGENT_{stage.upper()}_TOKENS") for stage in TARGETS}
HISTORY = setting("AGENT_HISTORY_TOKENS", allow_zero=True)


@dataclass(frozen=True)
class Budget:
    window: int
    ceiling: int | None

    def limit(self, stage, *, think=True, reviewed=True, structured=False):
        """Resolve a stage target without ever overriding an explicit global cap."""
        if stage is None:
            target = 3072 if think else 1024 if structured else 512
        else:
            low, high = TARGETS[stage]
            extra = min(16384, max(0, self.window - 16384))
            target = OVERRIDES[stage] or low + (high - low) * extra // 16384
            if stage == "answer" and not reviewed:
                target = min(target, low)
            if not think and stage in FAST:
                target = min(target, FAST[stage])
        return min(target, self.ceiling or target, max(1, self.window // 2))

    def history(self):
        usable = max(0, self.window - self.limit("answer") - 256)
        return usable // 4 if HISTORY is None else min(HISTORY, usable // 2)

    def review_capacity(self):
        # Preflight the writer and judge against the same evidence. Each
        # transport call can then spend any unused input space up to its target.
        return self.window - max(reserve(self.limit(stage)) for stage in ("answer", "verify"))


def reserve(target):
    """Minimum useful generation room when evidence needs some of the target."""
    return min(target, max(512, min(1024, target // 2)))
