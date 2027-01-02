"""Compilation and test gates for generated repairs."""
import os
import subprocess
import tempfile
import time
import zipfile
import io
import tokenize
from io import BytesIO
from typing import Dict

from ..process_env import resolve_command, restricted_env


class RepairVerifier:
    # Repository archives are untrusted input; bound both the compressed
    # payload and the expanded tree before extracting anything.
    MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
    MAX_ARCHIVE_MEMBERS = 20000
    MAX_MEMBER_BYTES = 64 * 1024 * 1024
    MAX_TOTAL_UNCOMPRESSED_BYTES = 512 * 1024 * 1024

    def __init__(
        self, test_command: str = "", timeout_seconds: int = 120,
        allow_untrusted: bool = True,
    ):
        self.test_command = test_command
        self.timeout_seconds = timeout_seconds
        # Configuring a test command has always meant "execute it"; keep that
        # behaviour by default.  The flag only lets an operator stop execution
        # without removing the command.
        self.allow_untrusted = bool(allow_untrusted)

    def verify_contents(self, files: Dict[str, str]) -> dict:
        started = time.monotonic()
        checks = []
        for path, content in files.items():
            if path.endswith(".py"):
                try:
                    compile(content, path, "exec")
                    checks.append({"name": "compile:%s" % path, "passed": True})
                    list(tokenize.generate_tokens(io.StringIO(content).readline))
                    checks.append({"name": "cst-tokenize:%s" % path, "passed": True})
                except SyntaxError as exc:
                    checks.append({
                        "name": "compile:%s" % path, "passed": False,
                        "detail": "%s:%s: %s" % (path, exc.lineno, exc.msg),
                    })
                except (tokenize.TokenError, IndentationError) as exc:
                    checks.append({
                        "name": "cst-tokenize:%s" % path, "passed": False,
                        "detail": str(exc)[:1000],
                    })
        return {
            "passed": all(item["passed"] for item in checks),
            "checks": checks,
            "duration_seconds": round(time.monotonic() - started, 4),
        }

    def verify_worktree(self, root: str) -> dict:
        if not self.test_command:
            return {"passed": True, "checks": [], "note": "No repository test command configured."}
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            raise ValueError("verification worktree does not exist")
        if not self.allow_untrusted:
            return {
                "passed": False, "checks": [], "skipped": True,
                "reason": "test execution is disabled by configuration",
            }
        try:
            command = resolve_command(self.test_command, root)
        except ValueError as exc:
            return {
                "passed": False,
                "checks": [{
                    "name": "repository-tests", "executed": False, "passed": False,
                    "detail": str(exc),
                }],
            }
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="evoagent-verify-") as temp:
            env = restricted_env()
            env["TMPDIR"] = temp
            try:
                result = subprocess.run(
                    command, cwd=root, env=env, text=True, capture_output=True,
                    timeout=self.timeout_seconds, check=False,
                )
                passed = result.returncode == 0
                detail = (result.stdout + "\n" + result.stderr)[-8000:]
            except subprocess.TimeoutExpired:
                passed = False
                detail = "verification exceeded %d seconds" % self.timeout_seconds
        return {
            "passed": passed,
            "checks": [{
                "name": "repository-tests", "executed": True,
                "passed": passed, "detail": detail,
            }],
            "duration_seconds": round(time.monotonic() - started, 4),
        }

    def verify_archive(self, archive: bytes, files: Dict[str, str]) -> dict:
        """Verify changed files inside an isolated copy of the complete repository."""
        if len(archive) > self.MAX_ARCHIVE_BYTES:
            raise ValueError("repository archive exceeds the size limit")
        with tempfile.TemporaryDirectory(prefix="evoagent-repair-") as root:
            with zipfile.ZipFile(BytesIO(archive)) as bundle:
                members = bundle.infolist()
                if len(members) > self.MAX_ARCHIVE_MEMBERS:
                    raise ValueError("repository archive contains too many files")
                total = 0
                for member in members:
                    if member.file_size > self.MAX_MEMBER_BYTES:
                        raise ValueError(
                            "repository archive contains an oversized file"
                        )
                    total += member.file_size
                    if total > self.MAX_TOTAL_UNCOMPRESSED_BYTES:
                        raise ValueError(
                            "repository archive expands beyond the size limit"
                        )
                    normalized = os.path.normpath(member.filename).replace("\\", "/")
                    if normalized.startswith("../") or normalized.startswith("/"):
                        raise ValueError("repository archive contains an unsafe path")
                    target = os.path.abspath(os.path.join(root, normalized))
                    if not target.startswith(os.path.abspath(root) + os.sep):
                        raise ValueError("repository archive escapes the sandbox")
                for member in members:
                    bundle.extract(member, root)
            entries = [item for item in os.scandir(root) if item.is_dir()]
            worktree = entries[0].path if len(entries) == 1 else root
            for path, content in files.items():
                target = os.path.abspath(os.path.join(worktree, path))
                if not target.startswith(os.path.abspath(worktree) + os.sep):
                    raise ValueError("repair path escapes the repository")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8", newline="") as handle:
                    handle.write(content)
            compile_result = self.verify_contents(files)
            if not compile_result["passed"]:
                return compile_result
            test_result = self.verify_worktree(worktree)
            checks = compile_result["checks"] + test_result["checks"]
            value = {
                "passed": compile_result["passed"] and test_result["passed"],
                "checks": checks,
                "duration_seconds": round(
                    compile_result.get("duration_seconds", 0)
                    + test_result.get("duration_seconds", 0), 4
                ),
            }
            if test_result.get("skipped"):
                value["skipped"] = True
                value["reason"] = test_result.get("reason", "")
            return value

    @staticmethod
    def compare(before: dict, after: dict) -> dict:
        before_tests = [
            item for item in before.get("checks", [])
            if item.get("name") == "repository-tests"
        ]
        after_tests = [
            item for item in after.get("checks", [])
            if item.get("name") == "repository-tests"
        ]
        passed = bool(
            before.get("passed") and after.get("passed")
            and before_tests and after_tests
            and all(item.get("passed") for item in after_tests)
        )
        return {
            "passed": passed,
            "baseline_passed": bool(before.get("passed")),
            "patched_passed": bool(after.get("passed")),
            "test_evidence_present": bool(before_tests and after_tests),
            "behavioral_regression_detected": bool(
                before.get("passed") and not after.get("passed")
            ),
        }
