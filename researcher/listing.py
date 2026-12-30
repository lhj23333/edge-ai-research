from dataclasses import dataclass
from urllib.parse import urlencode

from . import db
from .service import KINDS, STATES


@dataclass(frozen=True)
class Pagination:
    path: str
    filters: dict
    total: int
    number: int
    size: int = 25

    @property
    def pages(self):
        return max(1, (self.total + self.size - 1) // self.size)

    @property
    def current(self):
        return min(self.pages, max(1, self.number))

    @property
    def params(self):
        return {"size": self.size, "offset": (self.current - 1) * self.size}

    def link(self, number=1, **changes):
        values = {**self.filters, **changes}
        if number > 1:
            values["p"] = number
        query = urlencode({key: value for key, value in values.items() if value})
        return self.path + ("?" + query if query else "")


def listing(path, number, filters, fields, source, params, order, *, size=25, prefix=""):
    with db.open_database() as connection:
        connection.execute("BEGIN")
        total = connection.execute(prefix + "SELECT count(*) " + source, params).fetchone()[0]
        pager = Pagination(path, filters, total, number, size)
        sql = prefix + f"SELECT {fields} {source} ORDER BY {order}"
        if isinstance(params, dict):
            rows = connection.execute(sql + " LIMIT :size OFFSET :offset", {**params, **pager.params})
        else:
            rows = connection.execute(sql + " LIMIT ? OFFSET ?", (*params, pager.size, pager.params["offset"]))
        return [dict(row) for row in rows], pager


def task_history(q, status, kind, number):
    params = {}
    source = "FROM tasks x LEFT JOIN topics t ON t.id=x.topic_id WHERE 1"
    if q:
        params["q"] = q.lower()
        params["id"] = q.removeprefix("#")
        source += """ AND (CAST(x.id AS TEXT)=:id OR instr(lower(x.prompt),:q)
                       OR instr(lower(t.title),:q) OR instr(lower(x.model),:q) OR instr(lower(x.provider),:q)
                       OR instr(lower(x.error),:q) OR EXISTS (
                           SELECT 1 FROM usage u WHERE u.task_id=x.id AND instr(lower(u.model),:q)))"""
    if kind:
        params["kind"] = kind
        source += " AND x.kind=:kind"
    with db.open_database() as connection:
        connection.execute("BEGIN")
        counts = dict(connection.execute("SELECT x.status,count(*) " + source + " GROUP BY x.status", params))
        counts[""] = sum(counts.values())
        counts["active"] = counts.get("running", 0) + counts.get("queued", 0)
        if status == "active":
            source += " AND x.status IN ('queued','running')"
        elif status:
            source += " AND x.status=:status"
            params["status"] = status
        pager = Pagination("/tasks", {"q": q, "status": status, "kind": kind}, counts.get(status, 0), number)
        tasks = [
            dict(row)
            for row in connection.execute(
                """
            SELECT x.id,x.kind,x.status,x.progress,x.created_at,x.model,x.provider,substr(x.prompt,1,90) AS prompt,
                   t.title AS topic_title,
                   (SELECT group_concat(DISTINCT u.model) FROM usage u WHERE u.task_id=x.id) AS used_models,
                   (SELECT count(*) FROM usage u WHERE u.task_id=x.id AND u.status NOT IN ('network_error','retry')) AS call_count
        """
                + source
                + " ORDER BY x.id DESC LIMIT :size OFFSET :offset",
                {**params, **pager.params},
            )
        ]
    for task in tasks:
        task["label"] = task["topic_title"] or task["prompt"] or KINDS.get(task["kind"], task["kind"])
    return {
        "tasks": tasks,
        "pager": pager,
        "q": q,
        "status": status,
        "kind": kind,
        "counts": counts,
        "statuses": {"": "全部", "active": "进行中", **STATES},
    }
