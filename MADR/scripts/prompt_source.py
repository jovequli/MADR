"""Static prompts from two Markdown files: the framework text and one model file.

Content fingerprints are recorded per run. Runtime snapshots protect an existing
run without binding a new basin or knowledge file to a previous release's hashes.

A sentence about a stage that a run may leave out stands between "<!-- IF stage -->"
and "<!-- END IF -->" in the prompt files and reaches the agents only when the run has
that stage. The only such stage is the initial exploration (activate()). The
fingerprints are those of the files as written; the system text an agent received is
hashed separately.
"""
from __future__ import annotations
import hashlib
import json
import re
from threading import RLock
from pathlib import Path

PROTOCOL = "minimal_static_sources_v1"
_CONSUMED = {}
_CONSUMED_LOCK = RLock()
CORE_ROOT = Path(__file__).resolve().parents[1]
FRAMEWORK_PATH = CORE_ROOT / "prompts/framework.md"
# Sections every model file supplies next to its model_spec: the expert knowledge of
# the two roles. All other sections are shared and live in the framework file.
MODEL_SECTIONS = ("refined_worker_system", "refined_leader_system")
_SECTION = re.compile(r"<!-- BEGIN STATIC: ([a-z][a-z0-9_.]*) -->\n(.*?)\n<!-- END STATIC: \1 -->", re.S)
_CONDITIONAL = re.compile(r"<!-- IF ([a-z_]+) -->(.*?)<!-- END IF -->", re.S)
# Optional stages of this process. Before activate() every stage counts as present.
_stages = {"exploration": True}


def activate(config):
    """Select the optional stages of this process from its team configuration."""
    _stages["exploration"] = bool(((config or {}).get("initial_exploration") or {}).get("enabled"))
    return dict(_stages)


def resolve_stages(text, stages=None):
    """The text with the sentences of absent stages removed, and without the markers."""
    stages = _stages if stages is None else stages

    def keep(match):
        name, body = match.groups()
        if name not in stages:
            raise ValueError("Unknown stage in a prompt file: " + name)
        return body if stages[name] else ""
    resolved = _CONDITIONAL.sub(keep, text)
    if "<!-- IF " in resolved or "<!-- END IF -->" in resolved:
        raise ValueError("Unpaired or nested stage marker in a prompt file")
    return resolved


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _content_sha(sections):
    return _sha(json.dumps(sections, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")).encode("utf-8"))


def parse_bundle(text):
    sections = {}
    for match in _SECTION.finditer(text):
        name, body = match.groups()
        if name in sections:
            raise ValueError(f"Duplicate static section: {name}")
        if not body.strip():
            raise ValueError(f"Empty static section: {name}")
        sections[name] = body
    if not sections or text.count("<!-- BEGIN STATIC:") != len(sections) or text.count("<!-- END STATIC:") != len(sections):
        raise ValueError("Malformed static bundle markers")
    return sections


def _normalize(protocol):
    from .execution_protocol import validate_static_input_protocol
    return validate_static_input_protocol(protocol)


def _model_file():
    from . import model_spec
    return model_spec.active().source


def bundle_files():
    """The two prompt files of the active run, relative to the package root where possible."""
    model = _model_file()
    try:
        shown = str(model.relative_to(CORE_ROOT))
    except ValueError:
        shown = str(model)
    return ["prompts/framework.md", shown]


def _validated_source():
    """Read the framework text and the active model's knowledge; compute their current identity."""
    data = FRAMEWORK_PATH.read_bytes()
    sections = parse_bundle(data.decode("utf-8"))
    clash = [name for name in MODEL_SECTIONS + ("model_spec",) if name in sections]
    if clash:
        raise ValueError("prompts/framework.md must not define model sections: " + ", ".join(clash))
    own = _model_file().read_bytes()
    model = parse_bundle(own.decode("utf-8"))
    extra = set(model) - set(MODEL_SECTIONS) - {"model_spec"}
    if extra or not set(MODEL_SECTIONS) <= set(model):
        raise ValueError(str(_model_file()) + " must define model_spec, " + ", ".join(MODEL_SECTIONS)
                         + (" and nothing else; found " + ", ".join(sorted(extra)) if extra else ""))
    sections.update({name: model[name] for name in MODEL_SECTIONS})
    data += own
    manifest = {"protocol": PROTOCOL, "bundle_sha256": _sha(data),
                "content_sha256": _content_sha(sections),
                "sections": {name: _sha(body.encode("utf-8")) for name, body in sections.items()}}
    return sections, manifest


def validate_static_source_equivalence():
    """Return the validated single-source inventory for runtime provenance."""
    sections, manifest = _validated_source()
    return {**manifest, "source_mode": "single_markdown", "validated": True,
            "section_count": len(sections),
            "consumed_files": bundle_files()}


class PromptSource:
    def __init__(self, protocol=None):
        self.protocol = _normalize(protocol)
        written, self.manifest = _validated_source()
        self.sections = {name: resolve_stages(body) for name, body in written.items()}
        self._used = set()

    def get_text(self, section):
        if section not in self.sections:
            raise ValueError(f"Required static section is missing: {section}")
        self._used.add(section)
        key = tuple(self.protocol[name] for name in ("protocol", "storage", "worker_content"))
        with _CONSUMED_LOCK:
            _CONSUMED.setdefault(key, set()).add(section)
        return self.sections[section]

    def render_static(self, section, **values):
        return self.get_text(section).format(**values)

    def worker_system(self):
        return self.get_text("refined_worker_system")

    def leader_system(self):
        return self.get_text("refined_leader_system")

    def provenance_metadata(self, *, system=None, user_template=None):
        key = tuple(self.protocol[name] for name in ("protocol", "storage", "worker_content"))
        with _CONSUMED_LOCK:
            cumulative = sorted(_CONSUMED.get(key, set()))
        metadata = {**self.protocol, "content_sha256": self.manifest["content_sha256"],
                "bundle_sha256": self.manifest["bundle_sha256"],
                "section_sha256": {name: self.manifest["sections"][name] for name in sorted(self._used)},
                "cumulative_consumed_section_sha256": {name: self.manifest["sections"][name] for name in cumulative},
                "consumption_scope": "section_sha256: this PromptSource instance; cumulative: this method module/process and exact protocol tuple, not a role-exclusive or per-request inventory",
                "consumed_files": bundle_files()}
        if system is not None:
            metadata["system_sha256"] = _sha(system.encode("utf-8"))
        if user_template is not None:
            metadata["user_template_sha256"] = _sha(user_template.encode("utf-8"))
        return metadata


def get_text(section, protocol=None):
    return PromptSource(protocol).get_text(section)


MC_PREFIX = "graph_mc_"


def mc_strategies(sections=None):
    """Proposal strategies of a multi-candidate round, in the order the prompt file lists them.

    Every section named graph_mc_<strategy> defines one strategy; its text is the
    instruction a Worker receives for that candidate slot. A multi-candidate round
    with n candidates uses the first n. Adding a section adds a strategy.
    """
    if sections is None:
        sections, _ = _validated_source()
    return tuple(name[len(MC_PREFIX):] for name in sections
                 if name.startswith(MC_PREFIX) and name != MC_PREFIX + "strategy")


def render_static(section, protocol=None, **values):
    return PromptSource(protocol).render_static(section, **values)
