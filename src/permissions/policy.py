"""Algebraic permission policy engine with linear-time ReDoS-proof glob matching."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import re
from typing import Literal

Effect = Literal["allow", "ask", "deny"]
_EFFECT_RANK: dict[Effect, int] = {"allow": 0, "ask": 1, "deny": 2}
EXPLICIT_ACTIONS = frozenset({"artifact_publish", "delete_node"})
PATH_ACTIONS = frozenset({"read", "edit", "write", "external_directory"})
_UNIVERSAL_RE = re.compile(r"^\*+(?: \*)?$")
_OPAQUE_SHELL_PATTERNS = (
    ("command-substitution", re.compile(r"\$\(|`")),
    ("dynamic-execution", re.compile(r"(?i)(?:^|[;&|\r\n]\s*)(?:eval|exec|source|\.|iex|invoke-expression)\s")),
    ("subshell-exec", re.compile(r"(?i)(?:^|[;&|\r\n]\s*)(?:(?:ba|z|da|a)?sh\s+-[a-z]*c\b|cmd(?:\.exe)?\s+/c\b|(?:pwsh|powershell)(?:\.exe)?\s+.*(?:-enc(?:odedcommand)?\b|-c(?:ommand)?\b))")),
    ("heredoc", re.compile(r"<<-?\s*\S")),
    ("process-substitution", re.compile(r"[<>]\(")),
)
_SHELL_CHAIN_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\r\n]+)")


class UnverifiableShellCommandError(PermissionError):
    """Raised when an opaque shell command cannot be verified against an active shell deny policy."""


def _match_glob_linear(pattern: str, text: str) -> bool:
    """Two-pointer O(N) wildcard match supporting '*' and '?'; 100% immune to regex ReDoS."""
    pi = ti = 0
    star_p = -1
    star_t = 0
    pn, tn = len(pattern), len(text)
    while ti < tn:
        if pi < pn and (pattern[pi] == "?" or pattern[pi] == text[ti]):
            pi += 1
            ti += 1
        elif pi < pn and pattern[pi] == "*":
            star_p = pi
            star_t = ti
            pi += 1
        elif star_p != -1:
            pi = star_p + 1
            star_t += 1
            ti = star_t
        else:
            return False
    while pi < pn and pattern[pi] == "*":
        pi += 1
    return pi == pn


def linear_wildcard_match(pattern: str, text: str, *, ignore_case: bool = False) -> bool:
    """Linear-time glob match with '\\'->'/' normalization and optional trailing ' *' args."""
    pat = str(pattern).replace("\\", "/")
    val = str(text).replace("\\", "/")
    if ignore_case:
        pat = pat.casefold()
        val = val.casefold()
    if _match_glob_linear(pat, val):
        return True
    # Trailing " *" matches bare command too (e.g., "git status *" matches "git status").
    if pat.endswith(" *"):
        return _match_glob_linear(pat[:-2], val)
    return False


def is_universal_pattern(pattern: str) -> bool:
    return bool(_UNIVERSAL_RE.match(pattern.strip()))


@dataclass(frozen=True)
class PolicyRule:
    action: str
    resource: str
    effect: Effect

    def matches(self, action: str, resource: str, *, ignore_case: bool = False) -> bool:
        if self.action == "*" and action in EXPLICIT_ACTIONS:
            return False
        if not linear_wildcard_match(self.action, action, ignore_case=True):
            return False
        return linear_wildcard_match(self.resource, resource, ignore_case=ignore_case)


@dataclass(frozen=True)
class PolicyDecision:
    action: str
    resource: str
    effect: Effect
    matched_rule: PolicyRule | None = None


class PermissionPolicy:
    """Base algebraic policy node supporting override (layering) and fallback (saved grants)."""

    def resolve(self, action: str, resource: str, *, ignore_case: bool = False) -> PolicyDecision | None:
        raise NotImplementedError

    def evaluate(self, action: str, resource: str, *, ignore_case: bool = False) -> PolicyDecision:
        hit = self.resolve(action, resource, ignore_case=ignore_case)
        if hit is not None:
            return hit
        return PolicyDecision(action=action, resource=resource, effect="ask", matched_rule=None)

    def evaluate_all(
        self,
        action: str,
        resources: Iterable[str],
        *,
        ignore_case: bool = False,
    ) -> PolicyDecision:
        """Multi-resource lattice: deny > ask > allow."""
        worst: PolicyDecision | None = None
        for res in resources:
            dec = self.evaluate(action, res, ignore_case=ignore_case)
            if worst is None or _EFFECT_RANK[dec.effect] > _EFFECT_RANK[worst.effect]:
                worst = dec
                if worst.effect == "deny":
                    return worst
        return worst or PolicyDecision(action=action, resource="*", effect="ask", matched_rule=None)

    def reachable_effects(self, action: str) -> frozenset[Effect]:
        raise NotImplementedError

    def is_action_denied(self, action: str) -> bool:
        return self.reachable_effects(action) == frozenset({"deny"})

    def has_deny(self, action: str) -> bool:
        return "deny" in self.reachable_effects(action)


@dataclass(frozen=True)
class RuleSet(PermissionPolicy):
    rules: tuple[PolicyRule, ...]

    def resolve(self, action: str, resource: str, *, ignore_case: bool = False) -> PolicyDecision | None:
        for rule in reversed(self.rules):
            if rule.matches(action, resource, ignore_case=ignore_case):
                return PolicyDecision(action=action, resource=resource, effect=rule.effect, matched_rule=rule)
        return None

    def reachable_effects(self, action: str) -> frozenset[Effect]:
        effects: set[Effect] = set()
        covered = False
        for rule in reversed(self.rules):
            if rule.action == "*" and action in EXPLICIT_ACTIONS:
                continue
            if not linear_wildcard_match(rule.action, action, ignore_case=True):
                continue
            effects.add(rule.effect)
            if is_universal_pattern(rule.resource):
                covered = True
                break
        if not covered:
            effects.add("ask")
        return frozenset(effects)


@dataclass(frozen=True)
class OverridePolicy(PermissionPolicy):
    """Last-match-wins config layering (e.g., defaults -> agent -> session)."""

    base: PermissionPolicy
    overlay: PermissionPolicy

    def resolve(self, action: str, resource: str, *, ignore_case: bool = False) -> PolicyDecision | None:
        top = self.overlay.resolve(action, resource, ignore_case=ignore_case)
        return top if top is not None else self.base.resolve(action, resource, ignore_case=ignore_case)

    def reachable_effects(self, action: str) -> frozenset[Effect]:
        overlay_eff = self.overlay.reachable_effects(action)
        if self.overlay.is_action_denied(action):
            return frozenset({"deny"})
        return overlay_eff | self.base.reachable_effects(action)


@dataclass(frozen=True)
class FallbackPolicy(PermissionPolicy):
    """Settles ONLY 'ask' via saved grants; mathematically NEVER overrides 'deny' or 'allow'."""

    base: PermissionPolicy
    saved: PermissionPolicy

    def resolve(self, action: str, resource: str, *, ignore_case: bool = False) -> PolicyDecision | None:
        primary = self.base.resolve(action, resource, ignore_case=ignore_case)
        if primary is not None and primary.effect != "ask":
            return primary
        secondary = self.saved.resolve(action, resource, ignore_case=ignore_case)
        if secondary is not None and secondary.effect == "allow":
            return secondary
        return primary

    def reachable_effects(self, action: str) -> frozenset[Effect]:
        base_eff = self.base.reachable_effects(action)
        if "ask" not in base_eff:
            return base_eff
        saved_eff = self.saved.reachable_effects(action)
        out = set(base_eff)
        if "allow" in saved_eff:
            out.add("allow")
        return frozenset(out)


def override(base: PermissionPolicy, overlay: PermissionPolicy) -> PermissionPolicy:
    return OverridePolicy(base=base, overlay=overlay)


def fallback(base: PermissionPolicy, saved: PermissionPolicy) -> PermissionPolicy:
    return FallbackPolicy(base=base, saved=saved)


def default_safe_policy() -> PermissionPolicy:
    """Safer default than OpenCode v2: external_directory and .env files default to 'ask'."""
    return RuleSet((
        PolicyRule("*", "*", "allow"),
        PolicyRule("external_directory", "*", "ask"),
        PolicyRule("read", "*.env", "ask"),
        PolicyRule("read", "*.env.*", "ask"),
        PolicyRule("read", "*.env.example", "allow"),
    ))


def detect_opaque_shell_reason(command: str) -> str | None:
    text = str(command or "").strip()
    if not text:
        return "empty-command"
    if len(text) > 65536:
        return "exceeds-max-length"
    for reason, pat in _OPAQUE_SHELL_PATTERNS:
        if pat.search(text):
            return reason
    return None


def _split_shell_segments(command: str) -> list[str]:
    """Split a shell command on unquoted chain operators (&&, ||, ;, |, newline)."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and quote != "'":
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if command[i : i + 2] in ("&&", "||"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 2
            continue
        if ch in (";", "|", "\n", "\r"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def evaluate_shell_command(
    policy: PermissionPolicy,
    command: str,
    *,
    unattended: bool = False,
    ignore_case: bool = False,
) -> PolicyDecision:
    """Evaluate a shell command with fail-closed opaque guard when any shell deny rule exists."""
    opaque_reason = detect_opaque_shell_reason(command)
    if opaque_reason is not None:
        if policy.has_deny("shell"):
            raise UnverifiableShellCommandError(
                f"Refusing opaque shell command ({opaque_reason}) while a shell deny rule is active."
            )
        effect: Effect = "deny" if unattended else "ask"
        return PolicyDecision(action="shell", resource=command, effect=effect, matched_rule=None)
    segments = _split_shell_segments(command.strip()) or [command.strip()]
    decision = policy.evaluate_all("shell", segments, ignore_case=ignore_case)
    if unattended and decision.effect == "ask":
        return PolicyDecision(action="shell", resource=decision.resource, effect="deny", matched_rule=decision.matched_rule)
    return decision


__all__ = [
    "EXPLICIT_ACTIONS",
    "Effect",
    "FallbackPolicy",
    "OverridePolicy",
    "PATH_ACTIONS",
    "PermissionPolicy",
    "PolicyDecision",
    "PolicyRule",
    "RuleSet",
    "UnverifiableShellCommandError",
    "default_safe_policy",
    "detect_opaque_shell_reason",
    "evaluate_shell_command",
    "fallback",
    "is_universal_pattern",
    "linear_wildcard_match",
    "override",
]
