"""受信任的桌面委托入口。凭据由各来源保管，应用只保存最小观察结果。"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from .gmail import GmailError, GmailProvider
from .qqmail import QQMailProvider
from .qqmail_auth import Login
from .store import ConnectorError, ConnectorStore, ReadGuard, now
from .workspace import normalize_target, observe_file, workspace_identity

_MAIL_NAMES = {"gmail": "Gmail", "qqmail": "QQ 邮箱"}


class Selection:
    """单窗口、单账号的一次性候选。不保留标题、地址或原始响应。"""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[str, str]] = {}
        self.timer: asyncio.TimerHandle | None = None
        self.expires_at = now() + timedelta(minutes=3)


class ConnectorService:
    def __init__(
        self,
        database: Path,
        root: Path,
        *,
        gmail: GmailProvider | None = None,
        qqmail: QQMailProvider | None = None,
    ) -> None:
        self.store = ConnectorStore(database)
        self.root = root
        self.gmail = gmail or GmailProvider()
        self.qqmail = qqmail or QQMailProvider()
        self._selections: dict[tuple[str, str], Selection] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _mail(self, provider: str) -> GmailProvider | QQMailProvider:
        if provider == "gmail":
            return self.gmail
        if provider == "qqmail":
            return self.qqmail
        raise ConnectorError("不支持这个来源。")

    async def initialize(self) -> None:
        await self.store.initialize()

    def clear(self, session: str, cid: str) -> None:
        pending = self._selections.pop((session, cid), None)
        if pending is not None:
            if pending.timer:
                pending.timer.cancel()
            pending.objects.clear()

    def clear_session(self, session: str) -> None:
        for key in list(self._selections):
            if key[0] == session:
                self.clear(*key)

    def _forget(self, cid: str) -> None:
        for key in list(self._selections):
            if key[1] == cid:
                self.clear(*key)

    def close(self) -> None:
        for key in list(self._selections):
            self.clear(*key)

    async def overview(self) -> dict[str, Any]:
        connections = await self.store.list_connections()
        for item in connections:
            identity = item.pop("identity")
            if item["provider"] == "workspace" and item["status"] == "connected":
                try:
                    current = await asyncio.to_thread(workspace_identity, self.root)
                except (ValueError, OSError):
                    item["status"] = "unavailable"
                    continue
                if current != identity:
                    item["status"] = "reauth"
                    continue
                # 仅本机主窗口可用，供原生文件选择框定位。不写入授权或结果。
                item["workspace_root"] = str(self.root)
        # 待绑定凭据只供首次连接使用，已有账号直接使用各自的凭据。
        qq: dict[str, Any] = {
            "id": "qqmail",
            "name": _MAIL_NAMES["qqmail"],
            "unavailable_reason": None,
        }
        if not any(item["provider"] == "qqmail" for item in connections):
            qq["unavailable_reason"] = self.qqmail.unavailable_reason
            try:
                if not qq["unavailable_reason"] and self.qqmail.needs_setup:
                    qq["needs_setup"] = True
            except GmailError:
                qq["unavailable_reason"] = "无法访问 Windows 凭据管理器"
        return {
            "providers": [
                {"id": "workspace", "name": "工作区文件", "unavailable_reason": None},
                {
                    "id": "gmail",
                    "name": _MAIL_NAMES["gmail"],
                    "unavailable_reason": self.gmail.unavailable_reason,
                },
                qq,
            ],
            "connections": connections,
        }

    async def start(self, provider: str) -> str:
        if provider == "workspace":
            cid = uuid4().hex
            try:
                identity = await asyncio.to_thread(workspace_identity, self.root)
            except (OSError, ValueError):
                raise ConnectorError("工作区不可用，请检查目录和访问权限。") from None
            await self.store.add(
                cid, provider, self.root.name or "工作区", identity, "connected"
            )
            return cid
        return await self._connect_mail(provider)

    async def bind_qq(self, account: str, code: str) -> str:
        address = account.strip().lower()
        if address.isdigit():
            address += "@qq.com"
        login = Login(address, code.strip().replace(" ", ""))
        return await self._connect_mail("qqmail", login)

    async def _connect_mail(self, provider: str, login: Login | None = None) -> str:
        cid = uuid4().hex
        mail = self._mail(provider)
        if reason := mail.unavailable_reason:
            raise ConnectorError(reason)
        await self.store.add(cid, provider, _MAIL_NAMES[provider], cid, "authorizing")
        try:
            if login is None:
                account = await mail.authorize(cid)
            else:
                account = await self.qqmail.authorize(cid, login=login)
            await self.store.activate_mail(cid, account)
        except (Exception, asyncio.CancelledError):
            await self.disconnect(cid)
            raise
        return cid

    async def disconnect(self, cid: str) -> None:
        account = await self.store.connection(cid)
        await self.store.disable(cid)
        self._forget(cid)
        # 先使读授权失效，再等待进行中的刷新退出，避免重新写入已删凭据。
        async with self._locks[cid]:
            if account["provider"] != "workspace":
                await self._mail(account["provider"]).disconnect(cid)
            await self.store.remove(cid)
        self._locks.pop(cid, None)

    async def _failed(self, cid: str, error: GmailError) -> None:
        if error.reauth:
            self._forget(cid)
            await self.store.disable(cid, reauth=True)

    async def recent(self, session: str, cid: str) -> list[dict[str, str]]:
        self.clear(session, cid)
        pending = Selection()
        self._selections[session, cid] = pending

        async def guard() -> None:
            row = await self.store.connection(cid)
            if (
                row["provider"] not in _MAIL_NAMES
                or row["status"] != "connected"
                or pending.expires_at <= now()
                or self._selections.get((session, cid)) is not pending
            ):
                raise ConnectorError("本次邮件选择已经结束。")

        try:
            async with self._locks[cid]:
                await guard()
                account = await self.store.connection(cid)
                mail = self._mail(account["provider"])
                rows = await mail.recent(cid, account["account"], guard)
                await guard()
            result = []
            for item in rows[:10]:
                sid = uuid4().hex
                pending.objects[sid] = (item["thread_id"], item["message_id"])
                result.append(
                    {
                        "selection_id": sid,
                        "title": item["title"],
                        "sender": item["sender"],
                        "received_at": item["received_at"],
                    }
                )
            pending.timer = asyncio.get_running_loop().call_later(
                (pending.expires_at - now()).total_seconds(), self.clear, session, cid
            )
            return result
        except GmailError as exc:
            await self._failed(cid, exc)
            raise
        finally:
            if not pending.timer and self._selections.get((session, cid)) is pending:
                self.clear(session, cid)

    async def create_grant(
        self,
        session: str,
        cid: str,
        *,
        expires_at: datetime,
        background: bool,
        path: str | None = None,
        selection_id: str | None = None,
    ) -> str:
        account = await self.store.connection(cid)
        if account["status"] != "connected":
            raise ConnectorError("连接已失效，请重新连接。")
        if expires_at.tzinfo is None or not (
            now() < expires_at <= now() + timedelta(days=30)
        ):
            raise ConnectorError("请选择未来 30 天内带时区的到期时间。")
        anchor = None
        if account["provider"] == "workspace":
            if not path or selection_id is not None:
                raise ConnectorError("请指定工作区内一个文件的相对路径。")
            try:
                label = target = normalize_target(path)
                identity = await asyncio.to_thread(workspace_identity, self.root)
            except (OSError, ValueError):
                raise ConnectorError("工作区不可用或文件相对路径无效。") from None
            if identity != account["identity"]:
                raise ConnectorError("工作区已更换，请断开后重新连接。")
        else:
            selection = self._selections.get((session, cid))
            if path is not None or not selection_id or not selection:
                raise ConnectorError("请先选择此账号中的一封邮件。")
            if selection.expires_at <= now():
                self.clear(session, cid)
                raise ConnectorError("选信已超时，请重新选择。")
            resource = selection.objects.get(selection_id)
            if resource is None:
                raise ConnectorError("选项已失效，请重新选择。")
            target, anchor = resource
            label = f"所选邮件 · {anchor[-6:]}"
            self.clear(session, cid)
        gid = uuid4().hex
        return await self.store.grant(
            gid, cid, label, target, anchor, expires_at.astimezone(UTC), background
        )

    async def revoke(self, gid: str) -> None:
        await self.store.revoke(gid)

    async def observe(
        self, gid: str, *, background: bool, check: ReadGuard | None = None
    ) -> dict[str, Any]:
        grant = await self.store.require_grant(gid, background, check=check)
        cid = grant["connection_id"]

        async def guard() -> None:
            await self.store.require_grant(gid, background, check=check)

        async with self._locks[cid]:
            await guard()
            if grant["provider"] == "workspace":
                facts = await observe_file(
                    self.root, grant["identity"], grant["target"], guard=guard
                )
            else:
                try:
                    mail = self._mail(grant["provider"])
                    facts = await mail.observe(
                        cid, grant["account"], grant["target"], grant["anchor"], guard
                    )
                except GmailError as exc:
                    await self._failed(cid, exc)
                    if exc.reauth:
                        raise
                    facts = {"status": "unknown", "reason": str(exc)}
            # 显式选择可持久化字段，拒绝保存原始邮件、绝对路径和令牌。
            observation = {
                "status": facts["status"],
                "reason": facts["reason"],
                "observed_at": now().isoformat(),
                "source_at": facts.get("source_at") or facts.get("modified_at"),
                "size_bytes": facts.get("size_bytes"),
            }
            await self.store.save(gid, cid, observation, check=check)
            return observation
