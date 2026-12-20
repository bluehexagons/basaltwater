"""Observe a GitHub PR with read-only gh calls. Never push, comment, rerun or merge."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from threading import Timer
import time
from urllib.parse import quote

MAX_BYTES = 4 * 1024 * 1024
PAGES = 5
FRESH = 6 * 3600
BASELINE_VERSION = 2
QUERY = """
query($owner:String!, $repo:String!, $number:Int!, $after:String) {
  rateLimit { remaining }
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      headRefOid baseRefOid baseRefName mergeStateStatus reviewDecision
      autoMergeRequest { enabledAt }
      isInMergeQueue
      baseRef { branchProtectionRule {
        requiresStatusChecks requiredStatusChecks { context app { databaseId } }
      } }
      reviewThreads(first:100, after:$after) {
        pageInfo { hasNextPage endCursor }
        nodes { id isResolved }
      }
    }
  }
}
"""


class Failure(Exception):
    def __init__(self, issue, message, code=1):
        self.issue, self.code = issue, code
        super().__init__(message)


def validate(args):
    # This file also runs in provider homes without a Basaltwater installation.
    args.host = args.host.lower()
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(args.host) > 253 or not re.fullmatch(rf"{label}(?:\.{label})*", args.host):
        raise Failure("invalid_input", "Invalid GitHub hostname.", 2)
    args.repo = args.repo.lower()
    if (not re.fullmatch(r"[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}/[a-z0-9_.-]{1,100}", args.repo)
            or args.repo.split("/")[1] in (".", "..") or not 1 <= args.pr <= 2147483647):
        raise Failure("invalid_input", "Expected OWNER/REPO and a positive PR number.", 2)
    if not 1 <= args.timeout <= 86400 or not 5 <= args.interval <= 3600:
        raise Failure("invalid_input", "Timeout must be 1–86400 seconds and interval 5–3600.", 2)
    if len(args.require_bot) > 20 or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}(?:\[bot\])?", bot)
                                         for bot in args.require_bot):
        raise Failure("invalid_input", "Expected up to 20 bot logins.", 2)
    if args.state_dir is None:
        base = os.getenv("LOCALAPPDATA") if os.name == "nt" else os.getenv("XDG_STATE_HOME")
        args.state_dir = (Path(base) if base else Path.home() / ".local/state") / "basaltwater/pr-watch"
    if not args.state_dir.is_absolute() or ".." in args.state_dir.parts:
        raise Failure("invalid_input", "Use an absolute, private state directory.", 2)


def digest(data):
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def check_path(path, *, directory=False):
    if directory:
        for parent in reversed(path.parents):
            if parent.is_symlink() or (parent.exists() and
                    getattr(parent.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise Failure("unsafe_state", "State directory must not traverse links.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            or (not directory and info.st_nlink != 1)
            or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
        raise Failure("unsafe_state", "Use a private state directory and files without links.")
    return True


@contextmanager
def writer(path):
    check_path(path.parent, directory=True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_path(path.parent, directory=True)
    lock = path.with_suffix(".lock")
    check_path(lock)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Failure("already_watched", "Another writer owns this PR.", 2) from None
        yield
    finally:
        os.close(fd)


def load(path):
    if not check_path(path.parent, directory=True) or not check_path(path):
        return {}
    with path.open("rb") as handle:
        data = handle.read(65537)
    if len(data) > 65536:
        raise Failure("invalid_state", "State is too large.")
    saved = json.loads(data)
    if saved.get("version") == BASELINE_VERSION and 0 <= time.time() - saved["time"] < FRESH:
        observations = saved["observations"]
        if not all(re.fullmatch("[0-9a-f]{64}", value) for value in observations.values()):
            raise Failure("invalid_state", "Invalid PR observation baseline.")
        return observations
    return {}


def save(path, observations):
    record = dict(version=BASELINE_VERSION, time=time.time(), observations=observations)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise Failure("wait_timeout", "Observation deadline reached.", 124)
    return seconds


def gh(host, deadline, endpoint, *fields):
    """Bound the pipe while reading. Never forward raw errors, bodies or credentials."""
    timeout = min(30, remaining(deadline))
    argv = ["gh", "api", "--hostname", host, endpoint, *fields]
    env = dict(os.environ, GH_PROMPT_DISABLED="1", NO_COLOR="1", GH_HOST=host, GH_NO_UPDATE_NOTIFIER="1")
    env.pop("GH_DEBUG", None)
    try:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=env)
    except FileNotFoundError:
        raise Failure("unavailable", "Install GitHub CLI on this host.") from None
    with child:
        timer = Timer(timeout, child.kill)
        timer.start()
        try:
            raw = child.stdout.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise Failure("response_too_large", "GitHub response exceeded 4 MiB.")
            code = child.wait()
        finally:
            timer.cancel()
            if child.poll() is None:
                child.kill()
    remaining(deadline)
    if code == 4:
        raise Failure("auth_required", "Check gh authentication for this host.")
    if code:
        raise Failure("unavailable", "GitHub request failed. Check access and rate limits.")
    return json.loads(raw)


class GitHub:
    def __init__(self, args, deadline):
        self.args = args
        self.deadline = deadline
        self.root = f"repos/{args.repo}/"
        self.truncated = False

    def api(self, path):
        return gh(self.args.host, self.deadline, self.root + path)

    def pages(self, path, key=None):
        entries = []
        for page in range(1, PAGES + 1):
            response = self.api(f"{path}?per_page=100&page={page}")
            items = response[key] if key else response
            if not isinstance(items, list):
                raise ValueError
            entries.extend(items)
            if key == "statuses" and response["sha"] not in path.split("/"):
                raise Failure("revision_changed", "Commit status belongs to another head.")
            if len(items) < 100:
                if key and response["total_count"] != len(entries):
                    self.truncated = True
                return entries
        self.truncated = True
        return entries

    def reviews(self, head, base, base_ref):
        owner, repo = self.args.repo.split("/")
        fields = ["-f", "query=" + QUERY, "-f", "owner=" + owner, "-f", "repo=" + repo,
                  "-F", f"number={self.args.pr}"]
        cursor = []
        resolutions = []
        for _ in range(PAGES):
            result = gh(self.args.host, self.deadline, "graphql", *fields, *cursor)
            if result.get("errors") or result["data"]["rateLimit"]["remaining"] < 100:
                raise Failure("unavailable", "GraphQL incomplete or rate reserve reached.")
            pr = result["data"]["repository"]["pullRequest"]
            if (pr["headRefOid"], pr["baseRefOid"], pr["baseRefName"]) != (head, base, base_ref):
                raise Failure("revision_changed", "PR changed during observation. Read again.")
            threads = pr["reviewThreads"]
            resolutions.extend((node["id"], node["isResolved"]) for node in threads["nodes"])
            if threads["pageInfo"]["hasNextPage"] is False:
                return pr, sorted(resolutions)
            cursor = ["-f", "after=" + threads["pageInfo"]["endCursor"]]
        self.truncated = True
        return pr, None

    def requirements(self, branch, graph):
        """Combine classic protection and applicable repository/organization rules."""
        rules = self.pages(f"rules/branches/{branch}")
        required = []
        for rule in rules:
            if rule["type"] == "required_status_checks":
                for item in rule["parameters"]["required_status_checks"]:
                    required.append((item["context"], item.get("integration_id")))
        if graph:
            protection = graph["baseRef"]["branchProtectionRule"]
            if protection and protection["requiresStatusChecks"]:
                for check in protection["requiredStatusChecks"]:
                    app = check["app"]
                    if app is not None and not app["databaseId"]:
                        return None
                    required.append((check["context"], app and app["databaseId"]))
        elif self.api(f"branches/{branch}")["protected"]:
            protection = self.api(f"branches/{branch}/protection")
            checks = protection.get("required_status_checks") or {}
            required.extend((name, None) for name in checks.get("contexts", []))
            required.extend((item["context"], item.get("app_id")) for item in checks.get("checks", []))
        return sorted(set(required), key=str)

    def checks(self, head, required):
        runs = self.pages(f"commits/{head}/check-runs", "check_runs")
        statuses = self.pages(f"commits/{head}/status", "statuses")
        observed = []
        for run in runs:
            if run["head_sha"] != head:
                raise Failure("revision_changed", "Check result belongs to another head.")
            outcome = run["conclusion"] if run["status"] == "completed" else "pending"
            observed.append((run["name"], (run["app"] or {}).get("id"), outcome, run["id"], run.get("completed_at")))
        observed.extend((s["context"], None, s["state"], s["id"], s.get("updated_at")) for s in statuses)
        targets = required or {(row[0], None) for row in observed}
        missing, failed, pending = set(), set(), set()
        for name, app in targets:
            outcomes = [state for key, source, state, *_ in observed
                        if name == key and (app in (None, -1) or source == app)]
            if not outcomes:
                missing.add(name)
            elif any(s in {"error", "failure", "cancelled", "timed_out", "action_required", "startup_failure"}
                     for s in outcomes):
                failed.add(name)
            elif not all(s in {"success", "neutral", "skipped"} for s in outcomes):
                pending.add(name)
        return dict(count=len(observed), missing=sorted(missing), failed=sorted(failed),
                    pending=sorted(pending), fingerprint=digest(sorted(observed, key=str)),
                    requirements=digest(required))

    def observe(self):
        self.truncated = False
        args = self.args
        path = f"pulls/{args.pr}"
        pr = self.api(path)
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (head, base)):
            raise ValueError
        base_ref = pr["base"]["ref"]
        branch = quote(base_ref, safe="")
        if branch in ("", ".", ".."):
            raise ValueError
        state = "merged" if pr["merged"] else pr["state"]
        viewer = gh(args.host, self.deadline, "user")["login"]
        metadata = dict(host=args.host, repo=args.repo, number=args.pr, head=head, base=base, state=state,
                        base_ref=base_ref, draft=pr["draft"], author=(pr["user"] or {}).get("login"), viewer=viewer)
        if state != "open":
            return dict(pr=metadata, truncated=False, green=False, ready=False, blockers=[state]), {}

        graph = resolutions = None
        if args.transport != "rest":
            try:
                graph, resolutions = self.reviews(head, base, base_ref)
            except Failure as exc:
                if args.transport == "graphql" or exc.issue != "unavailable":
                    raise
        try:
            required = self.requirements(branch, graph)
        except Failure as exc:
            if exc.issue != "unavailable":
                raise
            required = None
        checks = self.checks(head, required)
        try:
            behind = self.api(f"compare/{base}...{head}?per_page=1")["behind_by"]
        except Failure as exc:
            if exc.issue != "unavailable":
                raise
            behind = None
        merge = graph["mergeStateStatus"] if graph else pr["mergeable_state"].upper()
        decision = graph["reviewDecision"] if graph else None
        queued = graph["isInMergeQueue"] if graph else None
        auto_merge = pr["auto_merge"] is not None if "auto_merge" in pr else None
        if graph:
            auto_merge = graph["autoMergeRequest"] is not None
        unresolved = None
        feedback = {}
        if resolutions is not None:
            unresolved = sum(resolved is not True for _, resolved in resolutions)
            feedback["threads"] = digest([resolutions, decision])
        objections = set()
        bots = {name.lower(): None for name in args.require_bot}
        for group, endpoint in (("reviews", path + "/reviews"), ("inline", path + "/comments"),
                                ("comments", f"issues/{args.pr}/comments")):
            messages = self.pages(endpoint)
            for item in messages:
                login = (item["user"] or {}).get("login", "").lower()
                if group != "reviews":
                    continue
                if item["state"] == "CHANGES_REQUESTED":
                    objections.add(login)
                elif item["state"] == "APPROVED":
                    objections.discard(login)
                if login in bots and item["commit_id"] == head and item["state"] in (
                        "APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                    bots[login] = item["state"]
            feedback[group] = digest([(m["id"], m.get("state"), m.get("body"), m.get("updated_at"))
                                      for m in messages if (m["user"] or {}).get("login") != viewer])
        current = self.api(path)
        if (current["head"]["sha"], current["base"]["sha"], current["base"]["ref"],
                current["state"], current["draft"]) != (head, base, base_ref, state, pr["draft"]):
            raise Failure("revision_changed", "PR changed during observation. Read again.")
        if "auto_merge" in current and auto_merge != (current["auto_merge"] is not None):
            raise Failure("revision_changed", "Auto-merge changed during observation. Read again.")
        blockers = []
        if self.truncated:
            blockers.append("truncated")
        if required is None:
            blockers.append("unknown_requirements")
        if not checks["count"] and not args.allow_no_checks:
            blockers.append("no_checks")
        blockers.extend(key for key in ("missing", "failed", "pending") if checks[key])
        green = not blockers
        if auto_merge:
            blockers.append("auto_merge")
        if queued is None:
            blockers.append("unknown_landing")
        elif queued:
            blockers.append("merge_queue")
        if graph is None or unresolved is None:
            blockers.append("unknown_reviews")
        if unresolved:
            blockers.append("unresolved_threads")
        if objections:
            blockers.append("changes_requested")
        elif decision not in (None, "APPROVED"):
            blockers.append(decision.lower())
        if not all(state == "APPROVED" for state in bots.values()):
            blockers.append("bot_review")
        if behind is None:
            blockers.append("unknown_base")
        elif behind != 0:
            blockers.append("behind")
        if pr["draft"] is not False:
            blockers.append("draft")
        if merge != "CLEAN":
            blockers.append("merge_" + merge.lower())
        result = dict(pr=metadata, checks=checks, required_checks_known=required is not None,
                      auto_merge=auto_merge, in_merge_queue=queued,
                      unresolved_threads=unresolved, review_decision=decision, merge_state=merge,
                      behind_by=behind, bots=bots, truncated=self.truncated, green=green,
                      ready=not blockers, blockers=blockers)
        return result, feedback


def emit(args, result):
    if args.json or args.command == "snapshot":
        print(json.dumps(result), flush=True)
    elif result["kind"] == "event":
        print(f"Changed: {', '.join(result['events'])}", flush=True)
    else:
        # Plain text never interpolates remote messages or arbitrary check names.
        message = f"PR #{args.pr}: {result['outcome']}" if result["ok"] else result["error"]
        if args.command == "gate" and result.get("events"):
            message += " Changed: " + ", ".join(result["events"])
        if not result["ok"] and result.get("blockers"):
            reasons = [b for b in result["blockers"] if re.fullmatch("[a-z_]{1,40}", b)]
            if reasons:
                message += " Blockers: " + ", ".join(reasons)
        if args.command == "gate" and args.when == "any-change" and result.get("baseline_available") is False:
            message += " No fresh baseline. Seed with snapshot --advance-state."
        print(message, flush=True)


def run(args):
    validate(args)
    deadline = time.monotonic() + args.timeout
    client = GitHub(args, deadline)
    path = args.state_dir / (digest([args.host, args.repo, args.pr]) + ".json")
    watch = args.command == "watch"
    advance = watch or args.advance_state
    with writer(path) if advance else nullcontext():
        previous = load(path)
        last = None
        empty_since = None
        while True:
            try:
                result, feedback = client.observe()
            except Failure as exc:
                if not watch or exc.issue != "revision_changed":
                    raise
                last = None
                time.sleep(min(args.interval, remaining(deadline)))
                remaining(deadline)
                continue
            remaining(deadline)
            pr = result["pr"]
            state = pr["state"]
            observations = {name: digest(pr[name]) for name in ("head", "base", "base_ref", "draft", "state", "viewer")}
            if previous.get("viewer") != observations["viewer"]:
                previous = {}
            if state == "open" and not result["truncated"]:
                observations.update(feedback)
                observations["checks"] = result["checks"]["fingerprint"]
                if result["required_checks_known"]:
                    observations["requirements"] = result["checks"]["requirements"]
                if result["in_merge_queue"] is not None:
                    observations["landing"] = digest([result["auto_merge"], result["in_merge_queue"]])
                    observations["merge_state"] = digest(result["merge_state"])
            events = sorted(key for key, value in observations.items()
                            if key in previous and value != previous[key])
            sample = digest([result, feedback])
            # A one-shot command may confirm once. Only watch polls through churn.
            if not watch and result["green"] and last is None and args.when != "any-change":
                last = sample
                time.sleep(min(2, remaining(deadline)))
                remaining(deadline)
                continue
            stable = last == sample
            if last is not None and not stable and result["green"]:
                result["blockers"].append("unstable")
            last = sample
            for key in ("green", "ready"):
                result[key] = result[key] and stable
            blockers = set(result["blockers"])
            problem = blockers.intersection({"failed", "closed"})
            if args.when != "green":
                problem |= blockers.intersection({"merge_dirty", "changes_requested", "unresolved_threads",
                                                   "behind", "draft", "auto_merge", "merge_queue"})
                if "CHANGES_REQUESTED" in result.get("bots", {}).values():
                    problem.add("bot_review")
            if "no_checks" in blockers:
                if not previous or "head" in events or empty_since is None:
                    empty_since = time.monotonic()
                if time.monotonic() - empty_since >= 60:
                    problem.add("no_checks")
            else:
                empty_since = None
            merged = state == "merged"
            actionable = bool(merged or result["ready"] or problem or events)
            met = {"green": result["green"], "ready": result["ready"], "any-change": bool(events),
                   "actionable": actionable}[args.when]
            if watch and events:
                emit(args, dict(ok=True, schema_version=1, kind="event", events=events, pr=pr))
            result["baseline_available"] = bool(previous)
            # A temporary fallback must not erase or renew previously observed
            # thread and policy data. Keep it in memory until coverage returns.
            complete = state != "open" or previous.keys() <= observations.keys()
            result["baseline_advanced"] = advance and not result["truncated"] and complete
            if result["baseline_advanced"]:
                save(path, observations)
            previous = observations if complete else previous | observations
            success = args.command == "snapshot" or met or (watch and merged)
            unknown = "unknown_requirements" in blockers and args.when != "any-change"
            if args.when == "ready":
                unknown |= bool(blockers.intersection({"unknown_reviews", "unknown_base", "unknown_landing"}))
            if success or not watch or problem or result["truncated"] or unknown:
                outcome = args.when if met else "observed"
                result.update(ok=success, schema_version=1, kind="result", events=events, stable=stable,
                              milestone_met=met, actionable=actionable, outcome="merged" if merged else outcome)
                if not success:
                    issue = "action_required" if problem else "condition_unmet"
                    result.update(issue=issue, error="PR needs attention." if problem else "Condition not confirmed.")
                emit(args, result)
                return 0 if success else 1
            time.sleep(min(args.interval, remaining(deadline)))
            remaining(deadline)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, summary in (("snapshot", "Inspect once (JSON)"), ("gate", "Check a condition without writing"),
                             ("watch", "Wait for a milestone (text events or JSON lines)")):
        sub = commands.add_parser(command, help=summary, allow_abbrev=False)
        sub.add_argument("pr", type=int, metavar="NUMBER")
        sub.add_argument("--repo", required=True, metavar="OWNER/REPO")
        sub.add_argument("--host", default="github.com", help="GitHub Enterprise Server hostname")
        sub.add_argument("--transport", choices=("auto", "rest", "graphql"), default="auto",
                         help="review thread coverage (REST cannot establish readiness)")
        sub.add_argument("--require-bot", action="append", default=[], metavar="LOGIN",
                         help="require this bot's approval on this head (repeatable)")
        sub.add_argument("--allow-no-checks", action="store_true", help="permit known empty check requirements")
        sub.add_argument("--timeout", type=int, default=1800 if command == "watch" else 90, metavar="SECONDS")
        sub.add_argument("--state-dir", type=Path, help="absolute private directory for baselines")
        sub.add_argument("--json", action="store_true", help="JSON object (watch emits JSON lines)")
        sub.set_defaults(when="ready", interval=30, advance_state=False)
        if command == "snapshot":
            sub.add_argument("--advance-state", action="store_true", help="record this observation as baseline")
        elif command == "gate":
            sub.add_argument("--when", choices=("actionable", "ready", "green", "any-change"), default="actionable")
        else:
            sub.add_argument("--until", dest="when", choices=("ready", "green", "any-change"), default="ready")
            sub.add_argument("--interval", type=int, default=30, metavar="SECONDS")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Failure as exc:
        code, issue, message = exc.code, exc.issue, str(exc)
        if code == 124 and args.command != "watch":
            code = 1
    except KeyboardInterrupt:
        code, issue, message = 130, "interrupted", "Observation interrupted."
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        code, issue, message = 1, "unavailable", "Check GitHub access, response format and local baseline."
    emit(args, dict(schema_version=1, kind="result", ok=False, issue=issue, error=message))
    return code


if __name__ == "__main__":
    sys.exit(main())
