"""Участники: вход, приглашения, роли, сессии. См. docs/anonymity-model.md."""

import hashlib
import hmac
import secrets
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import config
from store import connection


SESSION_TTL_SECONDS = 30 * 86400  # 30 days, matches the auth cookie max_age


def _user_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Актор в том виде, в каком его знает система.

    Ни email, ни имени из Google, ни аватара: их здесь больше не хранят
    (docs/anonymity-model.md). Человека представляет выбранный им псевдоним,
    и он же виден в истории правок."""
    return {
        "id": row["id"],
        "kind": row["kind"],
        "displayName": row["display_name"],
        "role": row["role"],
        "createdAt": row["created_at"],
        "lastLoginAt": row["last_login_at"],
    }


def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_row_to_dict(row) if row else None


def list_users(limit: int = 200) -> List[Dict[str, Any]]:
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            "SELECT * FROM users ORDER BY id LIMIT ?", (limit,)
        ).fetchall()
    return [_user_row_to_dict(row) for row in rows]


# ===== Identity: хеш субъекта и приглашения =====


class IdentityError(RuntimeError):
    """Опознание невозможно настроенным образом."""


def hash_subject(sub: str) -> str:
    """HMAC-SHA256(перец, google_sub) — единственное, что мы знаем о человеке.

    Перец живёт только в окружении сервера и не попадает ни в БД, ни в её
    бэкапы. Пустой перец — это не «выключено», а ошибка: без него хеш
    вырождается в обычный sha256 от `sub`, то есть считается кем угодно, у кого
    оказался чужой `sub`."""
    if not config.IDENTITY_PEPPER:
        raise IdentityError("IDENTITY_PEPPER is not configured")
    return hmac.new(
        config.IDENTITY_PEPPER.encode("utf-8"),
        sub.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def hash_invite_code(code: str) -> str:
    """Код приглашения хранится хешем: БД не должна содержать живых ключей."""
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def generate_invite_code() -> str:
    """Код передаётся человеку вне системы, поэтому он должен читаться вслух."""
    return "-".join(secrets.token_hex(2) for _ in range(4))


def create_invite(role: str = "editor", note: Optional[str] = None,
                  created_by: Optional[int] = None,
                  expires_at: Optional[str] = None,
                  code: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    """Завести приглашение. Возвращает (код, запись).

    Код возвращается ровно один раз — в БД лежит только его хеш. Потерянный код
    не восстанавливается, выписывается новый."""
    if role not in ("viewer", "editor", "admin"):
        raise ValueError(f"unknown role {role!r}")
    code = code or generate_invite_code()
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        conn.execute(
            """
            INSERT INTO invites (code_hash, role, note, created_by, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (hash_invite_code(code), role, note, created_by, now, expires_at),
        )
        conn.commit()
    return code, {"role": role, "note": note, "createdAt": now, "expiresAt": expires_at}


def _invite_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "codeHash": row["code_hash"],
        "role": row["role"],
        "note": row["note"],
        "createdBy": row["created_by"],
        "createdAt": row["created_at"],
        "expiresAt": row["expires_at"],
        "usedAt": row["used_at"],
        "usedBy": row["used_by"],
    }


def list_invites() -> List[Dict[str, Any]]:
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            "SELECT * FROM invites ORDER BY created_at DESC, code_hash"
        ).fetchall()
    return [_invite_row_to_dict(row) for row in rows]


def revoke_invite(code_hash: str) -> bool:
    conn = connection.get_connection()
    with connection.lock:
        cur = conn.execute(
            "DELETE FROM invites WHERE code_hash = ? AND used_at IS NULL", (code_hash,)
        )
        conn.commit()
    return cur.rowcount > 0


def _claim_invite(conn: sqlite3.Connection, code: str, now: str) -> Optional[str]:
    """Погасить приглашение и вернуть выданную им роль. Вызывается под lock."""
    row = conn.execute(
        "SELECT * FROM invites WHERE code_hash = ?", (hash_invite_code(code),)
    ).fetchone()
    if row is None or row["used_at"] is not None:
        return None
    if row["expires_at"] and row["expires_at"] < now:
        return None
    return row["role"]


def login_with_google_sub(sub: str, invite_code: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Опознать участника по Google `sub`, при первом входе — по приглашению.

    Возвращает None, если такого участника нет и приглашение не подошло. Это не
    «неверный пароль», а «доступ не выдан»: круг участников закрыт, и вход в
    него происходит только по коду, переданному вне системы.

    Из токена Google берётся ровно `sub`. Email, имя и аватар не читаются и не
    сохраняются — так у изъятого сервера нечего забрать."""
    sub_hash = hash_subject(sub)
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        row = conn.execute("SELECT * FROM users WHERE sub_hash = ?", (sub_hash,)).fetchone()
        if row is not None:
            conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"]))
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return _user_row_to_dict(row)

        if not invite_code:
            return None
        role = _claim_invite(conn, invite_code, now)
        if role is None:
            return None
        cur = conn.execute(
            """
            INSERT INTO users (role, created_at, last_login_at, kind, sub_hash)
            VALUES (?, ?, ?, 'human', ?)
            """,
            (role, now, now, sub_hash),
        )
        user_id = cur.lastrowid
        conn.execute(
            "UPDATE invites SET used_at = ?, used_by = ? WHERE code_hash = ?",
            (now, user_id, hash_invite_code(invite_code)),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_row_to_dict(row)


def set_display_name(user_id: int, display_name: Optional[str]) -> Optional[Dict[str, Any]]:
    """Псевдоним выбирает сам участник; он же виден в истории правок."""
    name = (display_name or "").strip() or None
    conn = connection.get_connection()
    with connection.lock:
        conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (name, user_id))
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_row_to_dict(row) if row else None


def set_user_role(user_id: int, role: str) -> Optional[Dict[str, Any]]:
    if role not in ("viewer", "editor", "admin"):
        raise ValueError(f"unknown role {role!r}")
    conn = connection.get_connection()
    with connection.lock:
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_row_to_dict(row) if row else None


def retire_user(user_id: int) -> Optional[Dict[str, Any]]:
    """«Уйти по-тихому»: отвязать аккаунт, сохранив связность истории.

    Хеш субъекта и псевдоним стираются, сессии убиваются, роль падает до
    viewer. Ревизии сохраняют author_id, поэтому история остаётся целой — но
    соотнести её с чьим-либо аккаунтом больше нельзя."""
    conn = connection.get_connection()
    with connection.lock:
        conn.execute(
            "UPDATE users SET sub_hash = NULL, display_name = ?, role = 'viewer' WHERE id = ?",
            (f"Участник №{user_id}", user_id),
        )
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_row_to_dict(row) if row else None


def get_or_create_agent_actor(name: str) -> Dict[str, Any]:
    """Актор-агент по имени токена. Роль берётся из конфигурации токена.

    Раньше этот путь заводил пользователя с синтетическим email `token:<имя>` и
    жёстко прошитой ролью editor. Email больше нет, а вид актора теперь честно
    называется агентом — за его правками стоят прогоны (agent_runs)."""
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        row = conn.execute(
            "SELECT * FROM users WHERE kind = 'agent' AND display_name = ?", (name,)
        ).fetchone()
        if row is None:
            cur = conn.execute(
                """
                INSERT INTO users (role, created_at, last_login_at, kind, display_name)
                VALUES ('editor', ?, ?, 'agent', ?)
                """,
                (now, now, name),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        else:
            conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"]))
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
    return _user_row_to_dict(row)


def ensure_bootstrap_invite() -> None:
    """Выписать admin-приглашение из BOOTSTRAP_INVITE_CODE, пока админов нет.

    Заменяет ADMIN_EMAILS: тот хранил бы личности открытым текстом в окружении
    прода, рядом с бэкапами БД. Код одноразовый и гасится при первом входе; пока
    в системе есть хоть один админ, переменная не делает ничего."""
    if not config.BOOTSTRAP_INVITE_CODE:
        return
    conn = connection.get_connection()
    with connection.lock:
        if conn.execute("SELECT 1 FROM users WHERE role = 'admin' LIMIT 1").fetchone():
            return
        code_hash = hash_invite_code(config.BOOTSTRAP_INVITE_CODE)
        if conn.execute("SELECT 1 FROM invites WHERE code_hash = ?", (code_hash,)).fetchone():
            return
        conn.execute(
            """
            INSERT INTO invites (code_hash, role, note, created_by, created_at)
            VALUES (?, 'admin', 'bootstrap', NULL, ?)
            """,
            (code_hash, connection.now_iso()),
        )
        conn.commit()


def create_session(user_id: int) -> str:
    conn = connection.get_connection()
    session_id = secrets.token_hex(32)
    now = datetime.utcnow()
    expires_at = now + timedelta(seconds=SESSION_TTL_SECONDS)
    with connection.lock:
        conn.execute(
            "INSERT INTO sessions (id, user_id, csrf, created_at, expires_at) VALUES (?, ?, NULL, ?, ?)",
            (session_id, user_id, now.isoformat(), expires_at.isoformat()),
        )
        conn.commit()
    return session_id


def get_session(session_id: str) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Return (session, user) if the session exists and hasn't expired, else None.

    Expired sessions are deleted as a side effect of the lookup.
    """
    if not session_id:
        return None
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        try:
            expired = datetime.fromisoformat(row["expires_at"]) < datetime.utcnow()
        except ValueError:
            expired = True
        if expired:
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            conn.commit()
            return None
        user_row = conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
    if user_row is None:
        delete_session(session_id)
        return None
    session = {
        "id": row["id"],
        "userId": row["user_id"],
        "csrf": row["csrf"],
        "createdAt": row["created_at"],
        "expiresAt": row["expires_at"],
    }
    return session, _user_row_to_dict(user_row)


def delete_session(session_id: str) -> None:
    conn = connection.get_connection()
    with connection.lock:
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        conn.commit()


def set_session_csrf(session_id: str, token: str) -> None:
    conn = connection.get_connection()
    with connection.lock:
        conn.execute("UPDATE sessions SET csrf = ? WHERE id = ?", (token, session_id))
        conn.commit()
