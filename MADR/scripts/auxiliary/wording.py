"""Sentences of the system prompts that belong to an auxiliary component.

With a component on, each of its sentences replaces the one a model file carries in
its place. The model file's sentence must occur exactly once in the role's system
text. With every component off the model file's text is sent unchanged. The
replacement wording is that of the manuscript version of MADR.

step_rule does not rewrite a model file's text. Its sentences are sections of
prompts/framework.md and form a section of their own between the model file's system text
and the output contract.
stagnation_count uses the two places of stagnation, worded on the count instead of the label.
"""
from . import on

# (component, role, sentence in the model file, sentence with the component on), applied in order.
WORDING = (
    ("global_score", "leader",
     "Use mean station NSE and the station metrics;",
     "Use the configured global score and station NSE;"),
    ("stagnation", "leader",
     "Do not change stopping, phase lengths or inactive radius controls.",
     "After 3+ stagnant rounds, consider another legal parameter or direction within the scheduled phase. "
     "Do not change stopping, phase lengths or inactive radius controls."),
    ("stagnation_count", "leader",
     "Do not change stopping, phase lengths or inactive radius controls.",
     "After 3 or more rounds without improvement at a station, consider another legal parameter or "
     "direction within the scheduled phase. "
     "Do not change stopping, phase lengths or inactive radius controls."),
    ("rule_text", "leader",
     "## Interpret the supplied metrics",
     "## Interpret the supplied diagnostics"),
    ("rule_text", "leader",
     "## Network assessment and next-round guidance",
     "## Global diagnosis and next-round guidance"),
    ("rule_text", "leader",
     "Review the supplied measured history and observed response",
     "Review the supplied previous diagnosis and observed response"),
    ("rule_hints", "leader",
     "Use the measurements and supplied professional knowledge to form testable parameter hypotheses.",
     "Code suggestions may be accepted, rejected or revised."),
    ("rule_text", "worker",
     "evidence bound to the current measured proposal reference",
     "diagnosis bound to the current measured proposal reference"),
    ("stagnation", "worker",
     "Do not change the fixed schedule.",
     "If stagnant 3+ rounds, consider another legal parameter or perturbation within the current "
     "scheduled phase; do not change the fixed schedule."),
    ("stagnation_count", "worker",
     "Do not change the fixed schedule.",
     "After 3 or more rounds without improvement, consider another legal parameter or perturbation "
     "within the current scheduled phase; do not change the fixed schedule."),
)


# (component, role, section of framework.md): general rules, the same for every model file.
RULES = (
    ("step_rule", "leader", "aux_rule_step_leader"),
    ("step_rule", "worker", "aux_rule_step_worker"),
)


def framework_rules(role, prompt_source) -> str:
    """The rules of the active components for one role as a section of its own; '' when none is on."""
    lines = [prompt_source.get_text(section) for component, target, section in RULES
             if target == role and on(component)]
    return prompt_source.get_text("aux_rules_heading") + "\n" + " ".join(lines) if lines else ""


def system_text(role, text, prompt_source=None):
    """The role's system text with the wording of the active components."""
    for component, target, old, new in WORDING:
        if target != role or not on(component):
            continue
        if text.count(old) != 1:
            raise ValueError(f"auxiliary_information {component}: the {role} system text must contain "
                             f"exactly once: {old!r}. A model file or an ablation arm that rewrites this "
                             "sentence cannot be combined with the component.")
        text = text.replace(old, new, 1)
    return text
