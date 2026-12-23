"""Step sizes for topping up a model that is already well trained."""
import math


def step_size(step, total, peak, warmup=0.1):
    """Ease in from almost nothing to `peak` over the first tenth, then fade back to almost nothing.
    The optimizer starts empty each run, and its first steps are its least reliable, so they are tiny;
    the fade lets the model settle instead of ending mid-wobble."""
    ramp = max(1, int(total * warmup))
    if step < ramp:
        return peak * (step + 1) / ramp
    return peak * 0.5 * (1 + math.cos(math.pi * (step - ramp) / max(1, total - ramp)))
