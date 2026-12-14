"""Todoist -> Nozbe importer"""

import itertools
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime
from operator import attrgetter
from pathlib import Path

import httpx
import requests
from dataclass_wizard.errors import JSONWizardError
from more_itertools import iterate, map_reduce
from todoist_api_python.api import TodoistAPI
from todoist_api_python.models import Attachment, Comment, Due, Project, Task

from ntimporters.nozbe import File, NozbeImport, run_safely
from ntimporters.todoist.recurrence import to_rrule
from ntimporters.utils import dig, log, on_host, session, zone

SPEC = {
    "code": "todoist",
    "name": "Todoist",
    "url": "https://nozbe.help/advancedfeatures/importers/#todoist",
    "input_fields": ("nt_auth_token", "auth_token", "team_id"),
}
IMPORT_NAME = "Imported from Todoist"
API_URL = "https://api.todoist.com/api/v1"
RETRIES = 10
MAX_WAIT = 300  # s; worst case ~50 min/request
PRIORITY_COLORS = ("red", "orange", "blue")  # P1..P3; API priority = 5 - P


class RetryTransport(httpx.HTTPTransport):
    """429/503: retry <= RETRIES; sleep Retry-After s (<= MAX_WAIT), else 1, 2, 4 .. 60 s"""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        for attempt in range(RETRIES):
            response = super().handle_request(request)
            if response.status_code not in (429, 503):
                return response
            response.close()
            after = response.headers.get("Retry-After", "")
            time.sleep(min(int(after), MAX_WAIT) if after.isdigit() else min(2**attempt, 60))
        return super().handle_request(request)


def unpack(paginator) -> list:
    """paginator -> flat list"""
    return list(itertools.chain.from_iterable(paginator))


@dataclass(frozen=True)
class Ctx:
    """import-wide state; comments: see _comments"""

    nz: NozbeImport
    todoist: TodoistAPI
    todoist_token: str
    owner: str | None
    time_zone: str
    tags: dict[str, str]
    comments: dict[str, list[Comment] | None] | None


# Nozbe app entry point
def run_import(nt_auth_token: str, auth_token: str, team_id: str) -> Exception | str | None:
    """Todoist -> Nozbe"""
    return run_safely(
        lambda: _import_data(
            NozbeImport(nt_auth_token, team_id, IMPORT_NAME, with_single_tasks=True),
            TodoistAPI(auth_token, client=httpx.Client(transport=RetryTransport(retries=3))),
            auth_token,
        ),
        nt_auth_token=nt_auth_token,
        auth_token=auth_token,
    )


def _import_data(nz: NozbeImport, todoist, todoist_token: str):
    """projects, labels, comments, tasks"""
    projects = unpack(todoist.get_projects())
    nz.check_group(any(not project.is_inbox_project for project in projects))
    user = _todoist_user(todoist_token)
    ctx = Ctx(
        nz=nz,
        todoist=todoist,
        todoist_token=todoist_token,
        owner=user.get("id"),
        time_zone=dig(user, "tz_info.timezone") or nz.time_zone,
        tags=nz.tags((label.name, label.color) for label in unpack(todoist.get_labels())),
        comments=_comments(todoist_token),
    )
    for project in projects:
        _import_project(ctx, project)


def _todoist_user(token: str) -> dict:
    """token owner; {}: request failed"""
    with suppress(requests.RequestException):
        response = session({"Authorization": f"Bearer {token}"}).get(f"{API_URL}/user", timeout=30)
        response.raise_for_status()
        return response.json()
    return {}


def _comments(token: str) -> dict[str, list[Comment] | None] | None:
    """task id -> live comments, one notes sync; value None: incomplete; None: sync failed"""
    try:
        response = session({"Authorization": f"Bearer {token}"}).post(
            f"{API_URL}/sync", data={"sync_token": "*", "resource_types": '["notes"]'}, timeout=60
        )
        response.raise_for_status()
        sync = response.json()
        comments = map_reduce(
            (note for note in sync.get("notes") or [] if not note.get("is_deleted")),
            lambda note: note.get("item_id"),
            Comment.from_dict,
        )
    except (requests.RequestException, JSONWizardError, ValueError, TypeError, KeyError) as exc:
        log.warning("Todoist comments sync failed, fetching per task: %s", exc)
        return None
    return comments | dict.fromkeys(sync.get("incomplete_item_ids") or [])


def _import_project(ctx: Ctx, project: Project):
    """project, sections, tasks; Inbox -> Single Tasks"""
    if project.is_inbox_project:
        nt_project_id, sections = ctx.nz.single_tasks_id, {}
    elif nt_project_id := ctx.nz.project(project.name, is_favorite=project.is_favorite):
        sections = {
            section.id: section_id
            for section in unpack(ctx.todoist.get_sections(project_id=project.id))
            if (section_id := ctx.nz.section(nt_project_id, section.name, section.order))
        }
    if not nt_project_id:
        return
    assignees = _assignees(ctx, project)
    for position, (depth, task) in enumerate(
        _tree(unpack(ctx.todoist.get_tasks(project_id=project.id))), 1
    ):
        _import_task(ctx, task, nt_project_id, sections, assignees, position, depth)


def _tree(tasks: list[Task]) -> list[tuple[int, Task]]:
    """(depth, task), depth-first by order; parent not listed: root"""
    by_id = {task.id: task for task in tasks}
    return [
        (len(path) - 1, path[0])
        for path in sorted(
            (
                [*itertools.takewhile(bool, iterate(lambda elt: by_id.get(elt.parent_id), task))]
                for task in tasks
            ),
            key=lambda path: [(elt.order, elt.id) for elt in reversed(path)],
        )
    ]


def _assignees(ctx: Ctx, project: Project) -> dict[str, str]:
    """collaborator id -> NT member id; {}: not shared"""
    if not project.is_shared:
        return {}
    collaborators = unpack(ctx.todoist.get_collaborators(project_id=project.id))
    return ctx.nz.members({elt.id: elt.email for elt in collaborators}, owner=ctx.owner)


def parse_due(due: Due | None, time_zone: str) -> date | datetime | None:
    """date | aware datetime; floating -> due zone, else user zone"""
    match due and due.date:
        case datetime() as moment if not moment.tzinfo:
            return moment.replace(tzinfo=zone(due.timezone or time_zone))
        case date() as value:  # date | aware datetime
            return value
    return None


def _import_task(
    ctx: Ctx,
    task: Task,
    nt_project_id: str,
    sections: dict,
    assignees: dict,
    position: int,
    depth: int,
):
    """task, comments, tags, recurrence; subtask name: '⤷ ' per depth"""
    nt_task_id, is_new = ctx.nz.task(
        nt_project_id,
        "⤷ " * depth + task.content,
        section_id=sections.get(task.section_id),
        position=position,
        due=parse_due(task.due, ctx.time_zone),
        responsible_id=assignees.get(task.assignee_id),
        assigned=bool(task.assignee_id),
        recurrence=(
            (to_rrule(task.due.string, task.due.lang), f"Todoist: {task.due.string}")
            if task.due and task.due.is_recurring
            else None
        ),
    )
    if not nt_task_id:
        return
    _import_comments(ctx, nt_task_id, task)
    p = 5 - task.priority
    ctx.nz.assign_tags(
        nt_task_id,
        [
            *map(ctx.tags.get, task.labels or []),
            *(ctx.nz.tags([(f"P{p}", PRIORITY_COLORS[p - 1])]) if p <= 3 else {}).values(),
        ],
        is_new,
    )


def _import_comments(ctx: Ctx, nt_task_id: str, task: Task):
    """description, comments by posted_at, attachments; per-task fetch if not synced"""
    if task.description:
        ctx.nz.comment(nt_task_id, task.description)
    comments = None if ctx.comments is None else ctx.comments.get(task.id, [])
    if comments is None:
        comments = unpack(ctx.todoist.get_comments(task_id=task.id))
    for comment in sorted(comments, key=attrgetter("posted_at")):
        attachment, file = comment.attachment, _file(ctx, comment.attachment)
        url = attachment and not attachment.file_url and attachment.url
        if comment.content or file or not url:
            # body as earlier imports ('…' if empty), so re-runs match them
            ctx.nz.comment(nt_task_id, comment.content, file)
        if url and url not in (comment.content or ""):
            ctx.nz.comment(nt_task_id, url)


def _file(ctx: Ctx, attachment: Attachment | None) -> File | None:
    """(url, name, headers); token only to *.todoist.com"""
    if not (attachment and attachment.file_url):
        return None
    name = Path(attachment.file_name or attachment.title or "attachment").name
    if "." not in name and attachment.resource_type == "audio":
        name += ".webm"  # voice note "blob": WebM, though typed audio/wav
    return (
        attachment.file_url,
        name,
        {"Authorization": f"Bearer {ctx.todoist_token}"}
        if on_host(attachment.file_url, "todoist.com")
        else None,
    )
