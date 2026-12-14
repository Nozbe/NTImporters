from datetime import UTC, date, datetime
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import httpx
import pytest
from dateutil.rrule import rrulestr
from todoist_api_python.models import Due

from ntimporters.nozbe import due_fields
from ntimporters.todoist import importer
from ntimporters.todoist.importer import parse_due
from ntimporters.todoist.recurrence import to_rrule


@pytest.mark.parametrize(
    "value, timezone, expected",
    [
        (date(2025, 3, 4), None, (1741046400000, True)),
        (datetime(2025, 3, 4, 15, 30), None, (1741098600000, False)),
        (datetime(2025, 3, 4, 15, 30), "UTC", (1741102200000, False)),
        (datetime(2025, 3, 4, 15, 30, tzinfo=UTC), "Asia/Tokyo", (1741102200000, False)),
    ],
)
def test_parse_due(value, timezone, expected):
    due = parse_due(Due(date=value, string="", timezone=timezone), "Europe/Warsaw")
    assert due_fields(due) == expected


def test_parse_due_empty():
    assert parse_due(None, "UTC") is None


@pytest.mark.parametrize(
    "text, rrule",
    [
        ("every! 3 days at 9am", None),  # after completion: no RRULE
        ("every other monday", "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO"),
        ("every mon, fri", "FREQ=WEEKLY;BYDAY=MO,FR"),
        ("every weekday", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"),
        ("every 1st, 15th", "FREQ=MONTHLY;BYMONTHDAY=1,15"),
        ("every 1, 15", "FREQ=MONTHLY;BYMONTHDAY=1,15"),
        ("every 1 and 15", "FREQ=MONTHLY;BYMONTHDAY=1,15"),
        ("every 15 30", "FREQ=MONTHLY;BYMONTHDAY=15,30"),
        ("every 2 weeks", "FREQ=WEEKLY;INTERVAL=2"),
        ("every 3 months", "FREQ=MONTHLY;INTERVAL=3"),
        ("every last day of the month", "FREQ=MONTHLY;BYMONTHDAY=-1"),
        ("every 3rd friday", "FREQ=MONTHLY;BYDAY=FR;BYSETPOS=3"),
        ("co 3 piątek", "FREQ=WEEKLY;INTERVAL=3;BYDAY=FR"),
        ("co trzeci piątek", "FREQ=WEEKLY;INTERVAL=3;BYDAY=FR"),
        ("co 1 piątek", "FREQ=WEEKLY;BYDAY=FR"),
        ("każda 1 środa sty, 3 czwartek lip", None),
        ("każdy 3 czwartek lip", None),
        ("every 2 friday", None),
        ("every year", "FREQ=YEARLY"),
        ("every 3 days ending 2029-01-19", "FREQ=DAILY;INTERVAL=3;UNTIL=20290119"),
        ("co tydzień o 12:45 koniec 2027-03-02", "FREQ=WEEKLY;UNTIL=20270302"),
        ("codziennie o 8:00", "FREQ=DAILY"),
        ("co 2 tygodnie", "FREQ=WEEKLY;INTERVAL=2"),
        ("w każdą środę", "FREQ=WEEKLY;BYDAY=WE"),
        ("w dni robocze", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"),
        ("co 3 dni robocze", None),
        ("every 14 weekdays", None),
        ("every 10 weekdays", "FREQ=WEEKLY;INTERVAL=2"),
        ("every 2 weeks on monday", "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO"),
        ("every month on the 5th", "FREQ=MONTHLY;BYMONTHDAY=5"),
        ("every quarter", "FREQ=MONTHLY;INTERVAL=3"),
        ("every morning", "FREQ=DAILY"),
        ("every jan 27", "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=27"),
        ("co 27 stycznia", "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=27"),
        # would be unbounded
        ("every day starting jan 1 until feb 28", None),
        ("every day for 3 weeks", None),
        ("every monday morning", None),
        ("every 2 hours", None),
        (None, None),
    ],
)
def test_to_rrule(text, rrule):
    assert to_rrule(text) == rrule
    if rrule:
        assert rrulestr(rrule, dtstart=datetime(2026, 1, 1))[1]


def test_to_rrule_other_language():
    assert to_rrule("jeden Montag", "de") is None
    assert to_rrule("every monday", "de") is None


def test_owner_and_time_zone_from_single_user_request():
    user = {"id": "u1", "tz_info": {"timezone": "Asia/Tokyo"}}
    project = NS(id="p", name="P", is_inbox_project=False, is_shared=True, is_favorite=False)
    todoist = MagicMock()
    todoist.get_projects.return_value = [[project]]
    todoist.get_collaborators.return_value = [[NS(id="u1", email="me@x.io")]]
    todoist.get_labels.return_value = todoist.get_sections.return_value = []
    todoist.get_tasks.return_value = []
    nz = MagicMock()
    with patch("requests.Session.get") as get, patch("requests.Session.post"):
        get.return_value.json.return_value = user
        importer._import_data(nz, todoist, "token")
    get.assert_called_once()
    nz.members.assert_called_once_with({"u1": "me@x.io"}, owner="u1")


def test_retry_transport(monkeypatch):
    """429/503 retried after Retry-After, else backoff; other statuses returned"""
    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(503),
            httpx.Response(200, json={"ok": 1}),
        ]
    )
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda self, request: next(responses)
    )
    monkeypatch.setattr(importer.time, "sleep", sleep := MagicMock())
    client = httpx.Client(transport=importer.RetryTransport())
    assert client.get("https://api.todoist.com/x").json() == {"ok": 1}
    assert [elt.args[0] for elt in sleep.call_args_list] == [7, 2]


def test_comments_one_sync_grouped():
    """Deleted notes skipped; incomplete tasks refetched per task"""
    note = {"content": "c", "posted_uid": "u", "posted_at": "2025-03-04T15:30:00Z"}
    sync = {
        "notes": [
            note | {"id": "1", "item_id": "t1", "file_attachment": {"file_name": "f"}},
            note | {"id": "2", "item_id": "t1", "is_deleted": True},
        ],
        "incomplete_item_ids": ["t2"],
    }
    with patch("requests.Session.post") as post:
        post.return_value.json.return_value = sync
        comments = importer._comments("token")
    assert {key: [elt.id for elt in value or []] for key, value in comments.items()} == {
        "t1": ["1"],
        "t2": [],
    }
    assert comments.get("t1")[0].attachment.file_name == "f"
    ctx = MagicMock(comments=comments)
    ctx.todoist.get_comments.return_value = [[]]
    for task_id in ("t1", "t2", "t3"):
        importer._import_comments(ctx, "nt", NS(id=task_id, description=""))
    ctx.todoist.get_comments.assert_called_once_with(task_id="t2")


def test_comments_bad_note_falls_back_per_task():
    """Unparseable note: None (comments fetched per task), no crash"""
    with patch("requests.Session.post") as post:
        post.return_value.json.return_value = {"notes": [{"id": "1", "item_id": "t1"}]}
        assert importer._comments("token") is None


def test_comment_bodies_as_earlier_imports():
    """Body: content as is (empty: '…' by nz.comment), unless link only; link not in
    content: own comment"""
    file = NS(file_url="https://x.io/f.png", file_name="f.png", title=None, url=None)
    link = NS(file_url=None, url="https://x.io/page")
    comments = [
        NS(content="", attachment=file, posted_at="1"),
        NS(content="see", attachment=link, posted_at="2"),
        NS(content="https://x.io/page", attachment=link, posted_at="3"),
        NS(content="", attachment=link, posted_at="4"),
    ]
    ctx = MagicMock(comments={"t": comments}, todoist_token="tok")
    importer._import_comments(ctx, "nt", NS(id="t", description=""))
    assert [elt.args[1:] for elt in ctx.nz.comment.call_args_list] == [
        ("", ("https://x.io/f.png", "f.png", None)),
        ("see", None),
        ("https://x.io/page",),
        ("https://x.io/page", None),
        ("https://x.io/page",),
    ]


def test_tree_subtasks_under_parent():
    tasks = [
        NS(id="b", parent_id=None, order=2),
        NS(id="b1", parent_id="b", order=1),
        NS(id="a", parent_id=None, order=1),
        NS(id="b2", parent_id="b", order=2),
        NS(id="b11", parent_id="b1", order=1),
        NS(id="x", parent_id="gone", order=3),
    ]
    assert [(depth, task.id) for depth, task in importer._tree(tasks)] == [
        (0, "a"),
        (0, "b"),
        (1, "b1"),
        (2, "b11"),
        (1, "b2"),
        (0, "x"),
    ]


@pytest.mark.parametrize("priority, tags", [(4, ["home", "P1"]), (1, ["home"])])
def test_priority_tag_and_subtask_prefix(priority, tags):
    ctx = MagicMock(tags={"home": "home"})
    ctx.nz.task.return_value = ("nt", True)
    ctx.nz.tags.side_effect = lambda labels: {name: name for name, _ in labels}
    task = NS(
        content="c", section_id=None, due=None, assignee_id=None, labels=["home"], priority=priority
    )
    with patch.object(importer, "_import_comments"):
        importer._import_task(ctx, task, "p", {}, {}, 1, 1)
    assert ctx.nz.task.call_args.args[1] == "⤷ c"
    assert ctx.nz.assign_tags.call_args.args == ("nt", tags, True)
