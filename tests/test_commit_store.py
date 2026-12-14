"""The plugin's store of commits: what it keeps, redacted, and the notes it gives the index. Every name
is made up."""

import json, logging
from datetime import datetime, timedelta, timezone

import pytest

from claude_code.commits import OVERLAP, CommitStore, decision_ids
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.gateway import PrivacyGateway

LOG = logging.getLogger("test")
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=timezone(timedelta(hours=10)))


def found(**changes):
    c = {"project": "render-box", "repo": "render-box", "hash": "a" * 40, "date": "2026-12-14T09:00:00+10:00",
         "subject": "Move backups off fileserver", "body": "Robin asked.\n\nDecision: 0003",
         "decisions": ["0003", "render-box/decisions/0004-keep-two-copies", "not a decision"]}
    return {**c, **changes}


@pytest.fixture
def gw(tmp_path):
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  host: [fileserver]\n  person: [Robin]")
    return PrivacyGateway(str(tmp_path / "private"))


def store(tmp_path, projects=("render-box",)):
    return CommitStore(str(tmp_path / "commits.json"), lambda: list(projects), LOG)


def test_commits_are_kept_redacted_and_given_as_notes_linked_to_their_decisions(tmp_path, gw):
    s = store(tmp_path)
    assert s.merge([found(), {"repo": "broken"}], gw, NOW) == 1
    kept = (tmp_path / "commits.json").read_text()
    assert "fileserver" not in kept and "Robin" not in kept and "<HOST-1>" in kept
    [item] = s.items()
    assert item.kind == "commit" and item.id == "commits/render-box/aaaaaaaaaaaa" and item.project == "render-box"
    assert item.title == "Move backups off <HOST-1>" and item.status == "render-box"
    assert item.body == "<PERSON-1> asked.\n\nDecision: 0003\n\nCommitted in render-box as aaaaaaaaaaaa."
    assert item.at == datetime(2026, 12, 14, 9, 0, tzinfo=timezone(timedelta(hours=10))).astimezone().replace(
        tzinfo=None).isoformat(timespec="minutes")
    assert item.links == ("render-box/decisions/0003", "render-box/decisions/0004-keep-two-copies")


def test_only_new_or_changed_commits_change_the_version(tmp_path, gw):
    s = store(tmp_path)
    s.merge([found()], gw, NOW)
    first = s.signature()
    assert s.merge([found()], gw, NOW) == 0 and s.signature() == first
    assert s.merge([found(subject="Reworded")], gw, NOW) == 1 and s.signature() != first
    again = store(tmp_path)  # read back
    assert again.signature() == s.signature() and again.since() == NOW - OVERLAP


def test_a_commit_in_a_project_the_notes_don_t_have_is_in_none(tmp_path, gw):
    s = store(tmp_path, projects=())
    s.merge([found(project=None, decisions=["0003"])], gw, NOW)
    [item] = s.items()
    assert item.project is None and item.links == ()  # a number alone needs the project


def test_nothing_is_kept_if_it_can_t_be_redacted(tmp_path, gw):
    s = store(tmp_path)

    class Broken:
        def redact_parts(self, *parts):
            raise PrivacyGatewayError("broken")
    with pytest.raises(PrivacyGatewayError):
        s.merge([found()], Broken(), NOW)  # pyright: ignore[reportArgumentType]
    assert s.commits == {} and not (tmp_path / "commits.json").exists()


def test_a_store_that_can_t_be_read_starts_again(tmp_path, caplog):
    (tmp_path / "commits.json").write_text("{not json")
    assert store(tmp_path).commits == {}
    assert "starting the commits again" in caplog.text


def test_what_was_committed_in_a_project_while_a_session_was_open(tmp_path, gw):
    s = store(tmp_path)
    s.merge([found(hash="b" * 40, date="2026-12-14T08:00:00+10:00", subject="Before"),
             found(hash="c" * 40, date="2026-12-14T10:00:00+10:00", subject="During"),
             found(hash="d" * 40, project="other", subject="Elsewhere")], gw, NOW)
    began = datetime.fromisoformat("2026-12-14T09:00:00+10:00").astimezone().replace(tzinfo=None)
    assert s.made("render-box", began) == [("render-box", "cccccccccccc", "During")]
    # In the same second as the session opened, though it opened partway through that second
    same = datetime.fromisoformat("2026-12-14T10:00:00.700000+10:00").astimezone().replace(tzinfo=None)
    assert s.made("render-box", same) == [("render-box", "cccccccccccc", "During")]


def test_decisions_are_named_by_id_or_number():
    assert decision_ids(["0003", "7", "homelab/decisions/0002-x.md", "homelab/decisions/0005", "Robin's idea"], "homelab") == (
        "homelab/decisions/0003", "homelab/decisions/0007", "homelab/decisions/0002-x", "homelab/decisions/0005")
    assert json.dumps(decision_ids(["0003"], None)) == "[]"