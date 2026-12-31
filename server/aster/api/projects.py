"""本地项目记忆。只保存主动填写的笔记，不自动提取聊天或任务。"""
import secrets
import sqlite3
import time

from fastapi import APIRouter, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from ..memory import projects

router = APIRouter(prefix="/projects", tags=["projects"])


class ProjectIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=60)


class NoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=projects.MAX_LENGTH)


@router.get("")
def list_projects():
    with projects.store() as db:
        if db is None:
            return []
        return [dict(r) for r in db.execute(
            "SELECT p.id,p.name,count(n.id) AS count FROM projects p LEFT JOIN notes n "
            "ON p.id=n.project_id GROUP BY p.id ORDER BY p.name")]


@router.post("")
def create_project(body: ProjectIn):
    # ID 不使用文件名或连续编号，测试和日常工作区不会因编号相同误读其他项目。
    pid = secrets.randbelow(2**52) + 1
    try:
        with projects.store(create=True) as db, db:
            db.execute("INSERT INTO projects(id,name) VALUES(?,?)", (pid, body.name))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "项目名称已存在") from None
    return {"id": pid, "name": body.name}


@router.get("/{pid}/notes")
def list_notes(pid: int):
    with projects.store() as db:
        return projects.notes(db, pid)


@router.post("/{pid}/notes")
def add_note(pid: int, body: NoteIn):
    with projects.store() as db:
        projects.require(db, pid)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if len(projects.notes(db, pid)) >= projects.MAX_NOTES:
                    raise HTTPException(409, f"每个项目最多 {projects.MAX_NOTES} 条笔记，请先整理")
                cur = db.execute("INSERT INTO notes(project_id,content,updated_at) VALUES(?,?,?)",
                                 (pid, body.content, int(time.time())))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "已保存相同的笔记") from None
        return {"id": cur.lastrowid}


@router.patch("/{pid}/notes/{nid}")
def edit_note(pid: int, body: NoteIn, nid: int = Path(gt=0, lt=2**63)):
    with projects.store() as db:
        projects.require(db, pid)
        try:
            with db:
                cur = db.execute("UPDATE notes SET content=?,updated_at=? WHERE project_id=? AND id=?",
                                 (body.content, int(time.time()), pid, nid))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "已保存相同的笔记") from None
        if not cur.rowcount:
            raise HTTPException(404, "笔记不存在")
    return {"ok": True}


@router.delete("/{pid}/notes/{nid}")
def remove_note(pid: int, nid: int = Path(gt=0, lt=2**63)):
    with projects.store() as db:
        projects.require(db, pid)
        with db:
            cur = db.execute("DELETE FROM notes WHERE project_id=? AND id=?", (pid, nid))
        if not cur.rowcount:
            raise HTTPException(404, "笔记不存在")
    return {"ok": True}
