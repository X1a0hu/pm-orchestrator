"""Host-side checks shared by lightweight and reviewed batches."""

import re
from typing import NamedTuple

from pm_orchestrator import models as m
from pm_orchestrator.interfaces import PolicyViolationError
from pm_orchestrator.policy import review_paths


def review_risks(paths: list[str], text: str = "") -> list[str]:
    roles = set(review_paths(paths).triggered_roles)
    risks = []
    if "security" in roles or re.search(r"权限|鉴权|访问控制|凭证|密钥|\b(?:rbac|authentication|authorization|permissions?)\b", text, re.I):
        risks.append("权限或安全")
    if any("migration" in p.lower() for p in paths) or re.search(r"数据(?:库)?迁移|\bmigrations?\b", text, re.I):
        risks.append("数据迁移")
    if "devops" in roles or re.search(r"生产发布|生产部署|部署到生产|上线生产|\bdeploy(?:ment)?\b", text, re.I):
        risks.append("发布或部署")
    return risks


def _mentions_refactor(text: str) -> bool:
    # A planning hint only. The actual review gate still uses the confirmed
    # change intent, the brief and the audited paths, not text classification.
    text = re.sub(r'(?:不(?:要|做|进行|涉及|需要)?|无需|避免|禁止|无需进行|非)\s*(?:任何|代码|整体|大规模)?重构'
                  r"|\b(?:no|without|avoid|not|never|don['’]t)(?:\s+\w+){0,2}\s+refactor(?:ing)?\b", '', text,
                  flags=re.IGNORECASE)
    return bool(re.search(r'重构|\brefactor(?:ing)?\b', text, re.IGNORECASE))


def _has_model_choices(config: m.ProjectHarnessConfig) -> bool:
    from pm_orchestrator.cross_review import model_key

    bindings = [config.default_binding(), *config.role_bindings.values(), *config.tier_bindings.values()]
    return len({model_key(b.model or '') for b in bindings} - {''}) >= 2


def plan_warnings(detail, flags) -> list[str]:
    plan = detail.workflow.plan
    prior = detail.brief if detail.workflow.mode == 'execute' and detail.dispatch_issue else None
    if not plan or (detail.workflow.mode != "plan" and not prior) or detail.mode != "live":
        return []
    warnings = []
    risks = review_risks(plan.write_scope, plan.content)
    if (detail.workflow.change_intent == m.ChangeIntent.REFACTOR or _mentions_refactor(plan.content)
            or prior and prior.change_intent == m.ChangeIntent.REFACTOR):
        risks.append("重构")
    elif prior and m.RiskCategory.CORE_FLOW in prior.risk_signals:
        risks.append("核心流程")
    if flags.lightweight_execution and flags.qa_enabled:
        warnings.append("QA 已开启，工单系统已关闭。本轮只做开发自测，不会派发独立 QA。")
    if risks and (flags.lightweight_execution or not flags.qa_enabled):
        warnings.append(f"计划涉及{'、'.join(risks)}。请开启工单和 QA，否则需要独立复核的改动无法验收。")
    if "权限或安全" in risks and not flags.security_enabled:
        warnings.append("安全审查角色已关闭，建议在开工前开启。")
    config = detail.harness_config
    if flags.work_orders_enabled or risks:
        from pm_orchestrator.cross_review import preview_has_reviewer

        if (preview := plan.dispatch_preview) and not getattr(detail, 'dispatch_issue', ''):
            if not preview_has_reviewer(config, preview):
                warnings.append("派工预览中尚未找到独立于全部写入成员的终审模型。请核对作者模型，"
                                "为 QA 或 PM 终审指定独立模型，并重新生成计划。")
        elif not _has_model_choices(config):
            warnings.append("独立复核需要与开发成员不同的模型。请在模型选择中为 QA 或代码终审指定另一个模型。")
    return warnings


def bind_checks(order: m.WorkOrder, records: list[m.CommandExecutionRecord], snapshot: str, policy,
                request: m.ApprovalRequest | None = None, *, live: bool) -> None:
    """Normalize trusted host receipts. An approval receipt never doubles as a check."""
    sensitive = getattr(policy, "is_sensitive_command", lambda *_: False)
    for command in records:
        if ((command.attempt_id and command.attempt_id != order.attempt_id)
                or set(command.criteria_ids) - set(order.criteria_ids)):
            raise PolicyViolationError("命令回执不属于本轮工单或验收项")
        if (command.environment != "isolated" or sensitive(command.command, command.environment)
                or (request and command.command == request.operation)
                or (live and command.exit_code == 0 and (not command.sandboxed or not command.attempt_id
                                                        or not command.snapshot_hash))):
            command.verification_eligible = False
        if not command.attempt_id:
            command.attempt_id = order.attempt_id
        if not command.snapshot_hash and not live:
            command.snapshot_hash = snapshot
        if not command.criteria_ids:
            command.criteria_ids = list(order.criteria_ids)


class _ShellToken(NamedTuple):
    kind: str  # "word" or "op"
    value: str
    quoted: bool = False
    has_expansion: bool = False
    has_glob: bool = False
    adjacent_redir: bool = False


_REDIR_OPS = {">", ">>", "<", ">&", "<&", "<>", ">|"}
_TWO_CHAR_OPS = ("&&", "||", ";;", ">>", "<<", ">&", "<&", "<>", ">|", ";&", ";|")
_SHELL_TOOLS = {"sh", "dash", "bash", "zsh", "ash", "ksh", "mksh"}
_FORBIDDEN_TOOLS = {
    "!", "exit", "return", "exec", "eval", ".", "source", "trap", "alias", "unalias",
    "function", "case", "if", "then", "else", "elif", "fi", "for", "in", "do", "done",
    "while", "until", "select", "break", "continue", "esac", "{", "}", "[[", "]]",
    "csh", "tcsh", "fish", "busybox",
}
_NOOP_TOOLS = {
    "", ":", "true", "false", "echo", "printf", "pwd", "cd", "ls", "cat", "head", "tail",
    "sleep", "export", "unset", "readonly", "local", "umask", "shift", "hash",
    "times", "wait", "type", "which",
}


def _starts_param_expansion(text: str, pos: int, *, allow_quotes: bool) -> bool:
    if pos + 1 >= len(text):
        return False
    nxt = text[pos + 1]
    specials = "{@*#?-$!'\"" if allow_quotes else "{@*#?-$!"
    return nxt in specials or nxt.isalnum() or nxt == "_"


def _tokenize_shell(command: str) -> list[_ShellToken] | None:
    """POSIX-oriented single-line tokenizer. Never expands or evaluates input."""
    text = command.strip()
    if not text or "\n" in text or "\r" in command or "\0" in command:
        return None
    tokens: list[_ShellToken] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i] in " \t":
            i += 1
        if i >= n:
            break
        if text[i] == "#":
            # Only an unquoted word-initial '#' starts a POSIX comment.
            break
        if text[i] in "();&|<>":
            if text[i] in "()":
                op = text[i]
            elif text[i:i + 2] in _TWO_CHAR_OPS:
                op = text[i:i + 2]
            else:
                op = text[i]
            tokens.append(_ShellToken("op", op))
            i += len(op)
            continue
        buf: list[str] = []
        quoted = False
        has_expansion = False
        has_glob = False
        while i < n and text[i] not in " \t();&|<>":
            c = text[i]
            if c == "'":
                quoted = True
                end = text.find("'", i + 1)
                if end == -1:
                    return None
                buf.append(text[i + 1:end])
                i = end + 1
            elif c == '"':
                quoted = True
                i += 1
                closed = False
                while i < n:
                    dc = text[i]
                    if dc == '"':
                        i += 1
                        closed = True
                        break
                    if dc == "\\":
                        if i + 1 >= n:
                            return None
                        nxt = text[i + 1]
                        if nxt in '$`"\\':
                            buf.append(nxt)
                        else:
                            buf.append("\\" + nxt)
                        i += 2
                    elif dc == "`":
                        return None
                    elif dc == "$":
                        if i + 1 < n and text[i + 1] == "(":
                            return None
                        if _starts_param_expansion(text, i, allow_quotes=False):
                            has_expansion = True
                        buf.append("$")
                        i += 1
                    else:
                        buf.append(dc)
                        i += 1
                if not closed:
                    return None
            elif c == "\\":
                quoted = True
                if i + 1 >= n:
                    return None
                buf.append(text[i + 1])
                i += 2
            elif c == "`":
                return None
            elif c == "$":
                if i + 1 < n and text[i + 1] == "(":
                    return None
                if _starts_param_expansion(text, i, allow_quotes=True):
                    has_expansion = True
                buf.append("$")
                i += 1
            else:
                if c in "*?[":
                    has_glob = True
                buf.append(c)
                i += 1
        adjacent_redir = i < n and text[i] in "<>"
        tokens.append(_ShellToken("word", "".join(buf), quoted, has_expansion, has_glob, adjacent_redir))
    return tokens


def _eval_segment(segment: list[_ShellToken], depth: int) -> bool | None:
    """Return True for a real check, False for a benign no-op, or None to reject."""
    idx = 0
    while idx < len(segment) and not segment[idx].quoted and re.match(r"^[A-Za-z_]\w*=", segment[idx].value):
        idx += 1
    if idx >= len(segment):
        return False
    while idx < len(segment):
        cmd = segment[idx]
        if cmd.has_expansion:
            return None
        if cmd.has_glob and cmd.value != "[":
            return None
        tool = cmd.value.rsplit("/", 1)[-1]
        if tool in _FORBIDDEN_TOOLS:
            return None
        if tool == "command":
            idx += 1
            lookup = False
            while idx < len(segment):
                arg = segment[idx]
                if arg.has_expansion:
                    return None
                if arg.value == "--":
                    idx += 1
                    break
                if arg.value.startswith("-") and len(arg.value) > 1:
                    if not re.fullmatch(r"-[pvV]+", arg.value):
                        return None
                    if "v" in arg.value or "V" in arg.value:
                        lookup = True
                    idx += 1
                    continue
                break
            if lookup or idx >= len(segment):
                return False
            continue
        if tool == "builtin":
            idx += 1
            if idx < len(segment):
                arg = segment[idx]
                if arg.has_expansion:
                    return None
                if arg.value == "--":
                    idx += 1
                elif arg.value.startswith("-") and len(arg.value) > 1:
                    return None
            if idx >= len(segment):
                return False
            continue
        if tool == "env":
            idx += 1
            options_done = False
            while idx < len(segment):
                arg = segment[idx]
                if arg.has_expansion:
                    return None
                if not options_done:
                    if arg.value == "--":
                        options_done = True
                        idx += 1
                        continue
                    if arg.value in {"-i", "-0", "--ignore-environment", "--null", "-"}:
                        idx += 1
                        continue
                    if arg.value in {"-u", "--unset", "-C", "--chdir"}:
                        if idx + 1 >= len(segment) or segment[idx + 1].has_expansion:
                            return None
                        idx += 2
                        continue
                    if arg.value.startswith(("--unset=", "--chdir=")) or (
                        arg.value.startswith(("-u", "-C")) and len(arg.value) > 2
                    ):
                        idx += 1
                        continue
                    if arg.value.startswith("-") and len(arg.value) > 1:
                        return None
                    options_done = True
                if re.match(r"^[A-Za-z_]\w*=", arg.value):
                    idx += 1
                    continue
                break
            if idx >= len(segment):
                return False
            continue
        if tool == "nohup":
            idx += 1
            if idx < len(segment):
                arg = segment[idx]
                if arg.has_expansion:
                    return None
                if arg.value == "--":
                    idx += 1
                elif arg.value.startswith("-") and len(arg.value) > 1:
                    return None
            if idx >= len(segment):
                return False
            continue
        if tool == "time":
            idx += 1
            while idx < len(segment):
                arg = segment[idx]
                if arg.has_expansion:
                    return None
                if arg.value == "--":
                    idx += 1
                    break
                if arg.value == "-p":
                    idx += 1
                    continue
                if arg.value.startswith("-") and len(arg.value) > 1:
                    return None
                break
            if idx >= len(segment):
                return False
            continue
        if tool == "nice":
            idx += 1
            while idx < len(segment):
                arg = segment[idx]
                if arg.has_expansion:
                    return None
                if arg.value == "--":
                    idx += 1
                    break
                if arg.value in {"-n", "--adjustment"}:
                    if idx + 1 >= len(segment) or segment[idx + 1].has_expansion:
                        return None
                    idx += 2
                    continue
                if arg.value.startswith("--adjustment=") or re.fullmatch(r"-n?\d+", arg.value):
                    idx += 1
                    continue
                if arg.value.startswith("-") and len(arg.value) > 1:
                    return None
                break
            if idx >= len(segment):
                return False
            continue
        if tool == "timeout":
            idx += 1
            while idx < len(segment):
                arg = segment[idx]
                if arg.has_expansion:
                    return None
                if arg.value == "--":
                    idx += 1
                    break
                if arg.value in {"--preserve-status", "--foreground", "-v", "--verbose"}:
                    idx += 1
                    continue
                if arg.value in {"-k", "--kill-after", "-s", "--signal"}:
                    if idx + 1 >= len(segment) or segment[idx + 1].has_expansion:
                        return None
                    idx += 2
                    continue
                if arg.value.startswith(("--kill-after=", "--signal=")) or (
                    arg.value.startswith(("-k", "-s")) and len(arg.value) > 2
                ):
                    idx += 1
                    continue
                if arg.value.startswith("-") and len(arg.value) > 1:
                    return None
                break
            if idx + 1 >= len(segment) or segment[idx].has_expansion:
                return None
            idx += 1
            continue
        if tool == "set":
            args = segment[idx + 1:]
            j = 0
            while j < len(args):
                arg = args[j]
                if arg.has_expansion:
                    return None
                if arg.value == "-o":
                    if (j + 1 >= len(args) or args[j + 1].has_expansion
                            or args[j + 1].value not in {"errexit", "nounset", "pipefail"}):
                        return None
                    j += 2
                    continue
                if re.fullmatch(r"-[euxfv]+", arg.value):
                    j += 1
                    continue
                return None
            return False
        if tool in _SHELL_TOOLS:
            args = segment[idx + 1:]
            j = 0
            has_c = False
            while j < len(args):
                arg = args[j]
                if arg.has_expansion:
                    return None
                if arg.value == "--":
                    j += 1
                    break
                if re.fullmatch(r"-[ceuxfv]+", arg.value):
                    has_c = has_c or ("c" in arg.value)
                    j += 1
                    continue
                if arg.value.startswith(("-", "+")) and len(arg.value) > 1:
                    return None
                break
            if not has_c or j >= len(args):
                return None
            script = args[j]
            if script.has_expansion or not _is_check(script.value, depth + 1):
                return None
            return True
        if tool in _NOOP_TOOLS:
            return False
        return True
    return False


def _is_check(command: str, depth: int = 0) -> bool:
    """Exclude empty, diagnostic and success-masking shell commands from positive proof.

    Tokenize only. Never expand or evaluate worker-supplied shell text here.
    This is a sanity check, not a claim that the command tests the stated behavior.
    """
    if depth > 3:
        return False
    tokens = _tokenize_shell(command)
    if not tokens:
        return False
    segment: list[_ShellToken] = []
    paren_depth = 0
    checked = False
    state = "start"
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if (tok.kind == "word" and not tok.quoted and tok.value.isdecimal() and tok.adjacent_redir
                and idx + 1 < len(tokens) and tokens[idx + 1].kind == "op" and tokens[idx + 1].value in _REDIR_OPS):
            if idx + 2 >= len(tokens) or tokens[idx + 2].kind != "word":
                return False
            if state == "start":
                state = "cmd"
            idx += 3
            continue
        if tok.kind == "op" and tok.value in _REDIR_OPS:
            if idx + 1 >= len(tokens) or tokens[idx + 1].kind != "word":
                return False
            if state == "start":
                state = "cmd"
            idx += 2
            continue
        if tok.kind == "word":
            if state == "after_close":
                return False
            segment.append(tok)
            state = "cmd"
            idx += 1
        elif tok.value == "(":
            if state != "start":
                return False
            paren_depth += 1
            state = "start"
            idx += 1
        elif tok.value == ")":
            if paren_depth == 0 or state == "start":
                return False
            if segment:
                res = _eval_segment(segment, depth)
                if res is None:
                    return False
                checked = checked or res
                segment = []
            paren_depth -= 1
            state = "after_close"
            idx += 1
        elif tok.value == "&&":
            if state == "start":
                return False
            if segment:
                res = _eval_segment(segment, depth)
                if res is None:
                    return False
                checked = checked or res
                segment = []
            state = "start"
            idx += 1
        else:
            # Reject pipelines, OR/sequential lists, backgrounding, heredocs, etc.
            return False
    if paren_depth != 0 or state == "start":
        return False
    if segment:
        res = _eval_segment(segment, depth)
        if res is None:
            return False
        checked = checked or res
    return checked


def latest_checks(commands: list[m.CommandExecutionRecord], criterion_id: str) -> list[m.CommandExecutionRecord]:
    """Retain the full receipt log on disk. Only the last matching attempt determines each outcome."""
    latest = {(c.command.strip(), c.environment): c for c in commands if c.verification_eligible
              and (not criterion_id or not c.criteria_ids or criterion_id in c.criteria_ids)}
    # A successful diagnostic on an older candidate neither proves nor invalidates a later test.
    # Failures still count, including those of a diagnostic, until that exact check succeeds.
    return [c for c in latest.values() if c.exit_code or _is_check(c.command)]


def command_result(commands: list[m.CommandExecutionRecord], snapshot: str, criterion_id: str = "") -> str:
    """Only a repeat of the same command on the same target can clear its failure."""
    if not criterion_id:
        criteria = {cid for c in commands if c.verification_eligible for cid in c.criteria_ids}
        if criteria:
            outcomes = {command_result(commands, snapshot, cid) for cid in criteria}
            return "failed" if "failed" in outcomes else "unverified" if "unverified" in outcomes else "verified"
    latest = latest_checks(commands, criterion_id)
    if any(c.exit_code != 0 for c in latest):
        return "failed"
    if not latest or any(c.snapshot_hash and c.snapshot_hash != snapshot for c in latest):
        return "unverified"
    return "verified"


def evidence_passed(evidence: m.VerificationEvidence, criterion_id: str, snapshot: str, *, refactor=False) -> bool:
    """Use the same item-level check for verification replies and final sign-off."""
    if (not evidence.passed or evidence.inconclusive or evidence.stale or criterion_id not in evidence.criteria_ids
            or evidence.snapshot_hash != snapshot or evidence.artifact_version != snapshot):
        return False
    if evidence.check_kind == "static_inspection":
        return not evidence.commands and not (refactor and evidence.role_id == "qa")
    return command_result(evidence.commands, snapshot, criterion_id) == "verified"


def saved_retest(job: m.WorkOrder, checks: list[m.CommandExecutionRecord], events: list[m.ProjectEvent],
                 grants: dict[str, m.TaskGrant]) -> list[m.CommandExecutionRecord]:
    """Restore a host retest on a read-only PM retry. Never revive its lease or rerun a command."""
    event = next((e for e in reversed(events) if e.event_type == "work.retested"
                  and e.payload.get("order_id") == job.order_id and e.payload.get("source_attempt") == job.attempt_id), None)
    if (not event or event.project_id != job.project_id or event.actor != job.instance_id
            or event.payload.get("snapshot") != job.base_snapshot):
        return []
    attempt = event.payload.get("attempt_id")
    grant = grants.get(attempt) if isinstance(attempt, str) else None
    if (not grant or not grant.revoked_at or grant.issued_snapshot != job.base_snapshot or attempt == job.attempt_id
            or any(getattr(job, k) != getattr(grant, k)
                   for k in (m.TaskGrant.model_fields.keys() & m.WorkOrder.model_fields.keys()) - {"attempt_id"})):
        return []
    try:
        receipts = [m.CommandExecutionRecord.model_validate(row, strict=True) for row in event.payload["commands"]]
    except (KeyError, TypeError, ValueError):
        return []
    interrupted = bool(event.payload.get("error"))
    if (not receipts or len(receipts) > len(checks) or (not interrupted and len(receipts) != len(checks))
            or grant.reason != ("blocked" if interrupted else "awaiting_review")
            or (interrupted and receipts[-1].exit_code != 125)):
        return []
    for index, receipt in enumerate(receipts):
        expected = checks[index]
        if (receipt.command != expected.command or receipt.criteria_ids != expected.criteria_ids
                or receipt.attempt_id != attempt or receipt.snapshot_hash != job.base_snapshot
                or receipt.environment != "isolated" or not receipt.verification_eligible
                or not receipt.sandboxed and not (interrupted and index == len(receipts) - 1)):
            return []
    return receipts


def self_check_authorized(criterion: m.AcceptanceCriterion, orders: list[m.WorkOrder]) -> bool:
    """Only a writer whose own results self_checks will validate may stand behind this claim."""
    name = criterion.verifiable_by.strip().casefold()
    active = [o for o in orders if not o.answer_for]
    named = [o for o in active if o.instance_id.casefold() == name]
    if len(named) > 1:
        return False
    candidates = named or [o for o in active if o.role_id.casefold() == name]
    return any(o.phase == m.Phase.EXECUTION and o.write_scope and criterion.id in o.criteria_ids
               for o in candidates)


def self_checks(orders, deliveries, criterion_id: str, snapshot: str) -> m.CriterionStatus:
    """An empty test list, a stale check or a missing claim never establishes success."""
    latest = {d.order_id: d for d in deliveries}
    assigned = [o for o in orders if criterion_id in o.criteria_ids and o.phase == m.Phase.EXECUTION
                and o.write_scope]
    result = m.CriterionStatus(criterion_id=criterion_id, status="unverified", notes="缺少当前版本的自测记录")
    for order in assigned:
        d = latest.get(order.order_id)
        if d and command_result(d.self_check_commands, snapshot, criterion_id) == "failed":
            return result.model_copy(update={"status": "failed", "notes": f"{order.instance_id} 的自测未通过"})
    if not assigned:
        return result
    for order in assigned:
        d = latest.get(order.order_id)
        if (not d or d.unresolved_issues or d.result_snapshot != snapshot or d.spec_version != order.spec_version
                or d.instance_id != order.instance_id or d.role_id != order.role_id
                or order.attempt_id and order.attempt_id != d.attempt_id):
            return result
        if not d.changed_files:
            result.notes = f"{order.instance_id} 未提交文件变更，需独立确认现状是否满足要求"
            return result
        if criterion_id not in d.criteria_claimed:
            result.notes = f"{order.instance_id} 未确认覆盖该验收项"
            return result
        if command_result(d.self_check_commands, snapshot, criterion_id) != "verified":
            return result
    return result.model_copy(update={"status": "verified", "assurance": "self_check",
                                     "notes": "已通过当前版本的开发自测，未经独立复核"})


def verifier_orders(criterion: m.AcceptanceCriterion, orders: list[m.WorkOrder], registry) -> list[m.WorkOrder]:
    """A named instance is binding. Only an installed role can refer to a verifier pool."""
    name = criterion.verifiable_by.strip().casefold()
    active = [o for o in orders if not o.answer_for]
    instances = [o for o in active if o.instance_id.casefold() == name]
    if instances:
        return instances if len(instances) == 1 else []
    if not registry.has(name):
        return []
    # Older plans sometimes name the executing role as the default verifier.
    # An assigned QA takes precedence for those generic role-based criteria.
    if m.Phase.VERIFICATION not in registry.get(name).phases and any(
            o.role_id == "qa" and criterion.id in o.criteria_ids for o in active):
        name = "qa"
    return [o for o in active if o.role_id == name]


def verified_by(criterion: m.AcceptanceCriterion, orders: list[m.WorkOrder], registry, checks):
    assigned = {(o.instance_id, o.role_id) for o in verifier_orders(criterion, orders, registry)}
    return [e for e in checks if (e.produced_by, e.role_id) in assigned]
