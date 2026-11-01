"""Notification text must not mention euros: the store sells in SYP and USD."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEXT_FILES = sorted((ROOT / "app" / "modules" / "notifications").rglob("*.py"))
EURO_MARKERS = ("€", "EUR")


def test_notification_texts_do_not_mention_euros() -> None:
    assert TEXT_FILES
    failures: list[str] = []
    for path in TEXT_FILES:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if any(marker in line for marker in EURO_MARKERS):
                failures.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    assert not failures, "euro references in notification code:\n" + "\n".join(failures)
