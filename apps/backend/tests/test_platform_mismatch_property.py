"""Property 11: platform filter and mismatch discard (pure).

**Validates: Requirements 7.2, 7.3**
"""

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.command_checks import executor_matches_platform

_WORD = st.text(alphabet="abcdefghij -_.", max_size=20)
_LINUX_EXEC = st.sampled_from(["sh", "bash", "SH", " Bash "])
_WINDOWS_EXEC = st.sampled_from(["powershell", "cmd", "command_prompt", "PowerShell"])
_DRIVE = st.sampled_from("CDEcde").map(lambda d: f"{d}:\\")
_POSIX = st.sampled_from(["/tmp/", "/bin/", "/etc/", "/usr/"])


@settings(max_examples=10, deadline=None)
@given(executor=_WINDOWS_EXEC, command=_WORD)
def test_windows_executor_rejected_on_linux(executor: str, command: str) -> None:
    assert executor_matches_platform(executor, command, "linux") is False


@settings(max_examples=10, deadline=None)
@given(executor=_LINUX_EXEC, command=_WORD)
def test_linux_executor_rejected_on_windows(executor: str, command: str) -> None:
    assert executor_matches_platform(executor, command, "windows") is False


@settings(max_examples=10, deadline=None)
@given(executor=_LINUX_EXEC, prefix=_WORD, drive=_DRIVE, suffix=_WORD)
def test_drive_path_rejected_on_linux_and_posix_path_on_windows(
    executor: str, prefix: str, drive: str, suffix: str
) -> None:
    assert executor_matches_platform(executor, f"{prefix} {drive}{suffix}", "linux") is False
    assert executor_matches_platform("powershell", f"{prefix} {drive}{suffix}", "linux") is False
    assert executor_matches_platform("cmd", f"{prefix} {suffix}", "windows") is True


@settings(max_examples=10, deadline=None)
@given(prefix=_WORD, path=_POSIX, suffix=_WORD)
def test_posix_path_rejected_on_windows(prefix: str, path: str, suffix: str) -> None:
    assert executor_matches_platform("powershell", f"{prefix} {path}{suffix}", "windows") is False


@settings(max_examples=10, deadline=None)
@given(command=_WORD)
def test_matching_executor_accepted(command: str) -> None:
    assert executor_matches_platform("bash", command, "linux") is True
    assert executor_matches_platform("powershell", command, "windows") is True
