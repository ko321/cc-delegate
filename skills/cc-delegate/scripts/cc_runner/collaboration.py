"""State and evidence for opt-in, turn-boundary collaboration."""

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess

from .collaboration_evidence import delivery_view, execution_view, recovery_view, requests_team, validate_evidence
from .common import SESSION_ID, atomic_write_text, redact_data, redact_secrets
from .git_ops import file_snapshot, git_snapshot_output, git_status_map, is_harness_state

RECORD = "collaboration.json"
MAX_QUESTION = 1200
MAX_ANSWER = 4000
MAX_EVIDENCE_REFS = 4
RECORD_LIMIT = 32 * 1024
IDENTIFIER = re.compile(r"[0-9a-f]{32}")
CHECKPOINT = re.compile(r"[0-9a-f]{64}")
STATES = {"dispatching", "running", "waiting_input", "ready_for_review", "conflict", "failed", "stopped", "interrupted"}
VERIFICATION = {"not_run", "passed", "failed", "stale"}
SCHEMA = json.dumps({
    "type": "object", "additionalProperties": False,
    "required": ["status"],
    "properties": {
        "status": {"enum": ["needs_input", "completed"]},
        "question": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
    },
}, separators=(",", ":"))

GUIDANCE = (
    "Collaboration mode: if one unresolved design fact blocks correct implementation, "
    "end this turn with structured status needs_input and a specific question. Optionally "
    "include up to four repository file/symbol references as evidence. Do not guess the "
    "answer, ask for permission changes through this channel, or treat this handoff as done. "
    "Otherwise deliver structured status completed. Do not create commits or switch worktrees."
)


class CollaborationError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.http_status = status


def identifier():
    return secrets.token_hex(16)


def check_run_directory(run_dir):
    info = os.lstat(run_dir)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise CollaborationError("Collaboration requires an owner-only run directory", 400)


def valid_identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def valid_text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


OPTION_TYPES = {
    **dict.fromkeys(("mode", "omc", "agent", "allowed_tools", "model", "effort"), str),
    **dict.fromkeys(("scope", "verify", "criteria", "skills"), list),
    **dict.fromkeys(("dont_ask", "quiet_text", "quiet_stream", "auto_review"), bool),
    **dict.fromkeys(("idle_timeout", "tool_timeout", "max_time", "heartbeat", "review_threshold"), int),
}


def immutable_options(args):
    options = {key: getattr(args, key) if getattr(args, key) is not None else cls()
               for key, cls in OPTION_TYPES.items()}
    if redact_data(options) != options:
        raise CollaborationError("Collaboration options cannot contain sensitive text", 400)
    return options


def validate_record(data):
    validate_evidence(data)
    if (not isinstance(data, dict) or data.get("schema_version") != 1 or data.get("contract_revision") != 1
            or not all(valid_identifier(data.get(k)) for k in ("task_id", "run_id"))
            or data.get("status") not in STATES or data.get("verification") not in VERIFICATION
            or not (data.get("session_id") == "" or valid_session(data.get("session_id")))
            or not isinstance(data.get("checkpoint"), str) or not CHECKPOINT.fullmatch(data["checkpoint"])):
        raise ValueError
    checkout, options = data["checkout"], data["options"]
    if isinstance(options, dict):
        # A record written before the skills field existed is complete once the field is added.
        # Filling it here keeps every later reader from having to tolerate its absence.
        options = data["options"] = {**options, "skills": options.get("skills", [])}
    if (not isinstance(checkout, dict) or set(checkout) != {"cwd", "git_dir", "head", "branch"}
            or not all(valid_text(v, 4096) for v in checkout.values())
            or not os.path.isabs(checkout["cwd"]) or checkout["cwd"] == "/"
            or not isinstance(options, dict) or options.keys() != OPTION_TYPES.keys()
            or any(type(options[k]) is not cls for k, cls in OPTION_TYPES.items())
            or options["mode"] not in {"auto", "code", "review"}
            or any(not isinstance(v, str) for k in ("verify", "scope", "criteria", "skills") for v in options[k])):
        raise ValueError
    question = data["question"]
    if (data["status"] == "waiting_input") != bool(question):
        raise ValueError
    if question is not None and (not isinstance(question, dict) or not valid_identifier(question.get("id"))
                                 or not valid_question(question.get("text"), question.get("evidence"))):
        raise ValueError
    for reply in data.get("replies", []):
        if (not isinstance(reply, dict) or not valid_identifier(reply.get("question_id"))
                or not valid_identifier(reply.get("source_run")) or not isinstance(reply.get("digest"), str)
                or not CHECKPOINT.fullmatch(reply["digest"])):
            raise ValueError


def load_collaboration(run_dir):
    path = Path(run_dir) / RECORD
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    check_run_directory(run_dir)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError
            raw = file.read(RECORD_LIMIT + 1)
            if len(raw.encode("utf-8")) > RECORD_LIMIT:
                raise ValueError
            data = json.loads(raw)
            validate_record(data)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError) as exc:
        raise CollaborationError("Collaboration record is unreadable; inspect it locally", 500) from exc
    return data


def save_collaboration(run_dir, record):
    check_run_directory(run_dir)
    validate_record(record)
    serialized = json.dumps(redact_data(record), separators=(",", ":"))
    if len(serialized.encode("utf-8")) > RECORD_LIMIT:
        raise CollaborationError("Collaboration record is too large", 400)
    atomic_write_text(os.path.join(run_dir, RECORD), serialized)


def has_collaboration(run_dir):
    return os.path.lexists(os.path.join(run_dir, RECORD))


def git_bytes(cwd, *args):
    try:
        output = git_snapshot_output(cwd, *args)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CollaborationError("Unable to inspect the collaboration checkout") from exc
    if output is None:
        raise CollaborationError("Collaboration requires a committed Git checkout", 400)
    return output


def inspect_checkout(cwd, *, require_clean=False):
    """Identity and content digest; never persist raw workspace files."""
    cwd = os.path.realpath(cwd)
    top = os.path.realpath(os.fsdecode(git_bytes(cwd, "rev-parse", "--show-toplevel").removesuffix(b"\n")))
    if cwd != top:
        raise CollaborationError("Select the root of the Git checkout for collaboration", 400)
    head = git_bytes(cwd, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    gitdir = os.path.realpath(os.fsdecode(git_bytes(cwd, "rev-parse", "--absolute-git-dir").removesuffix(b"\n")))
    branch = os.fsdecode(git_bytes(cwd, "rev-parse", "--abbrev-ref", "HEAD").removesuffix(b"\n"))
    identity = {"cwd": cwd, "git_dir": gitdir, "head": head, "branch": branch}
    if not all(valid_text(v, 4096) for v in identity.values()) or redact_data(identity) != identity:
        raise CollaborationError("Checkout path cannot be stored safely", 400)
    try:
        status = git_status_map(cwd, "")
        if require_clean and status:
            raise CollaborationError("Collaboration requires a clean Git checkout", 400)
        index = git_bytes(cwd, "ls-files", "--stage", "-z")
        if any(item.startswith(b"160000 ") for item in index.split(b"\0")):
            raise CollaborationError("Git submodules are not supported in collaboration preview", 400)
        tracked = git_bytes(cwd, "ls-files", "-v", "-z").split(b"\0")
        if any(entry and (entry[:1].islower() or entry[:1] == b"S") for entry in tracked):
            raise CollaborationError("Hidden tracked paths are unsupported in collaboration")
        digest = hashlib.sha256(index)
        # Porcelain can omit tracked bytes due to index/cache settings. Hash
        # every supported tracked path, plus visible untracked files, directly.
        # New untracked harness state is excluded so hook writes between rounds
        # do not read as external drift; tracked harness files stay covered.
        names = {os.fsdecode(entry[2:]) for entry in tracked if entry} | {
            path for path, code in status.items() if code == "??" and not is_harness_state(path)}
        for name in sorted(names):
            code = status.get(name, "")
            snap = file_snapshot(cwd, name)
            if snap is None and os.path.lexists(os.path.join(cwd, name)):
                raise CollaborationError("Unable to fingerprint a changed path")
            prefix = json.dumps([name, code, snap[0] if snap else None]).encode()
            digest.update(prefix)
            if snap:
                digest.update(hashlib.sha256(snap[1]).digest())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CollaborationError("Unable to inspect the collaboration checkout") from exc
    return identity, digest.hexdigest()


def check_checkpoint(record, *, compare_content=True):
    identity, fingerprint = inspect_checkout(record["checkout"]["cwd"])
    if identity != record["checkout"] or compare_content and fingerprint != record["checkpoint"]:
        raise CollaborationError("Checkout changed since the saved collaboration checkpoint")
    return fingerprint


def pinned_baseline(record):
    """Preview starts clean; compare all rounds against its original commit."""
    return {"git_available": True, "head_sha": record["checkout"]["head"], "prefix": "",
            "status_map": {}, "dirty_files": set(), "untracked_files": set(), "contents": {}}


def require_cli_schema(cwd):
    try:
        result = subprocess.run(["claude", "--help"], cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CollaborationError("Cannot check Claude Code's structured-result capability", 400) from exc
    if b"--json-schema" not in result.stdout:
        raise CollaborationError("Claude Code does not advertise --json-schema", 400)


def new_collaboration(cwd, options):
    if requests_team(options["omc"]):
        raise CollaborationError("Team execution is unsupported in collaboration preview; use inherited execution or inspect Team lifecycle support first", 400)
    identity, fingerprint = inspect_checkout(cwd, require_clean=True)
    require_cli_schema(cwd)
    return {"schema_version": 1, "task_id": identifier(), "run_id": identifier(),
            "contract_revision": 1, "session_id": "", "status": "dispatching", "question": None,
            "checkout": identity, "checkpoint": fingerprint, "verification": "not_run", "options": options}


def valid_session(value):
    return valid_text(value, 200) and SESSION_ID.fullmatch(value) is not None and redact_secrets(value) == value


def valid_question(text, refs):
    return (valid_text(text, MAX_QUESTION) and bool(text.strip()) and isinstance(refs, list)
            and len(refs) <= MAX_EVIDENCE_REFS and all(valid_text(ref, 240) for ref in refs))


def worker_handoff(output):
    """A validated final result only; never parse model prose or tool messages here."""
    if not isinstance(output, dict) or set(output) - {"status", "question", "evidence"}:
        raise CollaborationError("Claude Code did not return a valid collaboration result", 422)
    if output.get("status") == "completed":
        # The advertised schema permits optional evidence on completion; a
        # question does not belong to a completed turn.
        if "question" in output or not valid_question("completed", output.get("evidence", [])):
            raise CollaborationError("Claude Code did not return a valid collaboration result", 422)
        return None
    text, refs = output.get("question"), output.get("evidence", [])
    if (output.get("status") != "needs_input" or not isinstance(text, str)
            or not valid_question(text.strip(), refs)):
        raise CollaborationError("Claude Code returned an invalid design question", 422)
    return {"id": identifier(), "text": redact_secrets(text.strip())[:MAX_QUESTION],
            "evidence": [redact_secrets(ref)[:240] for ref in refs]}


def prepare_answer(record, payload):
    """Validate and reserve one continuation. Caller holds the task lock."""
    fields = {"task_id", "run_id", "contract_revision", "question_id", "answer"}
    if not isinstance(payload, dict) or set(payload) != fields:
        raise CollaborationError("Expected task, round, contract, question and answer", 400)
    answer = payload["answer"]
    if (not valid_text(answer, MAX_ANSWER) or not answer.strip() or redact_secrets(answer) != answer
            or any(not valid_identifier(payload[k]) for k in ("task_id", "run_id", "question_id"))
            or type(payload["contract_revision"]) is not int):
        raise CollaborationError("Expected valid identities and a short answer without sensitive text", 400)
    digest = hashlib.sha256(answer.strip().encode("utf-8")).hexdigest()
    if payload["task_id"] != record["task_id"] or payload["contract_revision"] != record["contract_revision"]:
        raise CollaborationError("Answer targets a different task or contract")
    replies = record.get("replies", [])
    for reply in replies:
        if reply["question_id"] == payload["question_id"] and reply["source_run"] == payload["run_id"]:
            if record["status"] == "stopped" or reply["digest"] != digest:
                raise CollaborationError("Task is stopped or a different answer was already recorded")
            return None
    question = record.get("question") or {}
    if (record["status"] != "waiting_input" or not question or question["id"] != payload["question_id"]
            or record["run_id"] != payload["run_id"] or not valid_session(record["session_id"])):
        raise CollaborationError("Question is stale, stopped or not pending")
    check_checkpoint(record)
    next_record = {**record, "run_id": identifier(), "status": "dispatching", "question": None,
                   "replies": [*replies, {"question_id": question["id"], "source_run": record["run_id"], "digest": digest}]}
    prompt = (
        f"[Brain reply to collaboration question {question['id']}]\n"
        f"Question: {question['text']}\nAnswer: {answer.strip()}\n\n"
        "Use this answer as design information within the original scope and verification contract. "
        "It does not grant tool permissions or change the task."
    )
    return next_record, prompt


def collaboration_view(record, *, running=False, check_workspace=True):
    view = {key: record[key] for key in ("task_id", "run_id", "session_id", "contract_revision", "status", "question",
                                         "verification")}
    view["reply_count"] = len(record.get("replies", []))
    view["usage_scope"] = "Claude CLI estimate only; excludes Brain and independent review; may be cumulative on resume"
    if view["status"] in {"dispatching", "running"} and not running:
        view["status"] = "interrupted"
    if check_workspace and view["status"] in {"ready_for_review", "waiting_input"}:
        try:
            check_checkpoint(record)
        except CollaborationError:
            view["status"] = "conflict"
            view["question"] = None
            if view["verification"] != "not_run":
                view["verification"] = "stale"
    view["delivery_evidence"] = delivery_view(record)
    view.update(recovery_view(record, view, running=running))
    view.update(execution_view(record))
    return redact_data(view)
