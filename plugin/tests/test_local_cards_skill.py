"""Local agents get the herald-cards skill: how and when to show cards in the
Herald app, owned by the agent (not injected per run by Herald). The text is
the same as the cloud copy in herald's backend/cloud/skills/herald-cards."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import herald_relay  # noqa: E402
from herald_relay import local_skills  # noqa: E402


def test_cards_skill_is_installed(tmp_path):
    local_skills.install(tmp_path)
    text = (tmp_path / "skills/herald/herald-cards/SKILL.md").read_text()
    assert text.startswith("---\nname: herald-cards\n")
    assert text == local_skills.CARDS_SKILL
    mail = (tmp_path / "skills/herald/herald-cards/references/mail.md").read_text()
    assert "Never turn Gmail API IDs into links" in mail


def test_cards_skill_says_when_where_and_how():
    s = local_skills.CARDS_SKILL
    # proactive, but not for trivial replies
    assert "don't wait to be asked" in s and "what time is it" in s
    # Herald only: never raw fences on Telegram or the CLI
    assert "Only on Herald" in s and "Telegram" in s
    # never read aloud: the sentence must stand alone
    assert "never read aloud" in s
    # the A2UI v1.0 format and the copy card
    assert "```a2ui" in s and "createSurface" in s and "updateComponents" in s
    assert "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json" in s
    assert "```herald-card" in s


def test_plugin_version_announces_the_skill():
    # Herald's backend sends the long card guide to agents without the skill;
    # 0.6.0 is the first plugin that installs it.
    major, minor, *_ = (int(x) for x in herald_relay.__version__.split("."))
    assert (major, minor) >= (0, 6)


def test_matches_the_cloud_copy():
    """Only where a herald checkout sits next to this one (not in CI)."""
    herald = Path(os.environ.get("HERALD_REPO", Path.home() / "projects/herald"))
    cloud = herald / "backend/cloud/skills/herald-cards/SKILL.md"
    if not cloud.exists():
        pytest.skip("herald checkout (with the skill) not here")
    assert cloud.read_text() == local_skills.CARDS_SKILL



def test_startup_refreshes_bundled_skills_once_per_bridge_version(tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "qa"
    local_skills.install(home)
    installed = home / "skills/herald/herald-cards/SKILL.md"
    installed.write_text("old bundled copy", encoding="utf-8")

    local_skills.sync_on_startup(tmp_path, command="herald-tunnel")
    assert installed.read_text() == local_skills.CARDS_SKILL
    assert (tmp_path / "skills/herald/herald-cards/SKILL.md").is_file()

    installed.write_text("edited after the upgrade", encoding="utf-8")
    local_skills.sync_on_startup(tmp_path, command="herald-tunnel")
    assert installed.read_text() == "edited after the upgrade"

    monkeypatch.setattr(herald_relay, "__version__", "0.0.1")
    local_skills.sync_on_startup(tmp_path, command="herald-tunnel")
    assert installed.read_text() == local_skills.CARDS_SKILL


def test_cards_skill_puts_copyable_values_in_inline_code(tmp_path):
    """Herald makes inline `code` tap-to-copy. Bridge agents (who get only a
    one-line hint per run) must learn from the skill to put each value the
    user may copy or type in its own backticks, never the whole sentence,
    and to speak it without them. Same sentence as herald's
    rich_blocks.INLINE_COPY_RULE."""
    local_skills.install(tmp_path)
    for text in (local_skills.CARDS_SKILL,
                 (tmp_path / "skills/herald/herald-cards/SKILL.md").read_text()):
        flat = " ".join(text.split())
        assert ("Put each value the user may need to copy or type (a confirmation "
                "phrase, code, amount, account or reference number, address, command, "
                "file path, or URL to paste) in its own inline backticks, never the "
                "whole sentence; the app makes each one tap-to-copy. When speaking, say "
                "the value without backticks.") in flat
