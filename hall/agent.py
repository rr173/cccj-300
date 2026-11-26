"""本地屏幕代理：模拟预载与正式显示，不做任何视频渲染。

每个代理只做三件事：

1. 从控台取自己的 mission（重连时也只取最新正式配置）。
2. 把素材\"预载\"到本地缓存（这里只是记一份元数据），并回执。预载不改
   当前画面。
3. 收到正式配置且与本地缓存匹配时\"上屏\"（记录 current_display），并回执。

离线由演示脚本控制：离线期间不轮询、不回执；恢复后只按最新的 mission
重新同步。代理没有持久化任务队列，因此不会重放旧的正式场景或草稿。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx


@dataclass
class ManagedScreen:
    screen_id: str
    binding_gen: int


@dataclass
class LocalAgent:
    agent_id: str
    token: str
    base_url: str
    state_path: Path
    online: bool = True
    cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    current_display: dict[str, dict[str, Any]] = field(default_factory=dict)
    screens: dict[str, ManagedScreen] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._client = httpx.Client(
            base_url=self.base_url, timeout=10.0, headers=self._headers()
        )

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def close(self) -> None:
        self._client.close()

    # -- 持久化：令牌落盘，便于代理进程/演示重启后继续使用 ---------------

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(
                {
                    "agent_id": self.agent_id,
                    "token": self.token,
                    "cache": self.cache,
                    "current_display": self.current_display,
                    "screens": {
                        k: {"screen_id": v.screen_id, "binding_gen": v.binding_gen}
                        for k, v in self.screens.items()
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    @classmethod
    def load_state(
        cls, base_url: str, state_path: Path
    ) -> "LocalAgent | None":
        if not state_path.exists():
            return None
        data = json.loads(state_path.read_text(encoding="utf-8"))
        agent = cls(
            agent_id=data["agent_id"],
            token=data["token"],
            base_url=base_url,
            state_path=state_path,
            cache=data.get("cache", {}),
            current_display=data.get("current_display", {}),
        )
        for sid, info in data.get("screens", {}).items():
            agent.screens[sid] = ManagedScreen(info["screen_id"], info["binding_gen"])
        return agent

    # -- 与控台的交互 ----------------------------------------------------

    def _note(self, message: str) -> None:
        self.log.append(f"[{self.agent_id}] {message}")

    def fetch_mission(self, show_id: str | None = None) -> dict[str, Any]:
        if not self.online:
            raise RuntimeError(f"{self.agent_id} 处于离线状态，不能访问控台")
        params = {"show_id": show_id} if show_id else {}
        response = self._client.get("/api/agent/mission", params=params)
        response.raise_for_status()
        data = response.json()
        for item in data["display"]["screens"]:
            self.screens[item["screen_id"]] = ManagedScreen(
                item["screen_id"], item["binding_gen"]
            )
        return data

    def prepare(self, show_id: str) -> list[dict[str, Any]]:
        """查询草稿任务并按最新版本预载、回执。不改变当前画面。"""
        if not self.online:
            raise RuntimeError("离线代理不能预载")
        mission = self.fetch_mission(show_id=show_id)
        prep = mission.get("prep")
        if prep is None:
            return []
        results = []
        for item in prep["screens"]:
            key = (item["screen_id"], item["asset_id"], item["selection_version"])
            self.cache[item["asset_id"]] = {
                "screen_id": item["screen_id"],
                "selection_version": item["selection_version"],
                "payload": item["payload"],
                "show_id": show_id,
            }
            self._note(
                f"预载 {item['asset_id']}（show={show_id}，selection_version="
                f"{item['selection_version']}，binding_gen={item['binding_gen']}）"
            )
            body = {
                "show_id": show_id,
                "screen_id": item["screen_id"],
                "asset_id": item["asset_id"],
                "binding_gen": item["binding_gen"],
                "selection_version": item["selection_version"],
            }
            response = self._client.post("/api/agent/prep-acks", json=body)
            results.append(
                {
                    "screen_id": item["screen_id"],
                    "asset_id": item["asset_id"],
                    "status": response.status_code,
                    "body": response.json(),
                    "_key": key,
                }
            )
        self.save_state()
        return results

    def send_prep_ack_raw(self, body: dict[str, Any]) -> dict[str, Any]:
        """演示用：伪造/重放一条（往往是过期的）预载回执。"""
        response = self._client.post("/api/agent/prep-acks", json=body)
        return {"status": response.status_code, "body": response.json()}

    def send_applied_ack_raw(self, body: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/api/agent/applied-acks", json=body)
        return {"status": response.status_code, "body": response.json()}

    def sync_display(self) -> list[dict[str, Any]]:
        """重连/轮询：只拿最新正式配置；有缓存就上屏并回执。

        注意永远不会读取草稿或已被取代的幕。上一次切场未完成也没关系：
        这里只认当前 live_config 的 config_version。
        """
        if not self.online:
            raise RuntimeError("离线代理不能同步")
        mission = self.fetch_mission()
        results = []
        for item in mission["display"]["screens"]:
            disp = item["display"]
            screen_id = item["screen_id"]
            if disp is None:
                results.append(
                    {"screen_id": screen_id, "action": "no_published_config"}
                )
                continue
            asset_id = disp["asset_id"]
            cached = self.cache.get(asset_id)
            same_binding = (
                cached is not None
                and cached.get("screen_id") == screen_id
            )
            if not same_binding:
                # 没有本地素材：真实环境里这里会下载/读取本地文件。本演示直接
                # 记录为已缓存，因为素材是本地编号，预载只是校验。
                self.cache[asset_id] = {
                    "screen_id": screen_id,
                    "selection_version": None,
                    "payload": disp["payload"],
                    "show_id": disp["show_id"],
                }
            self.current_display[screen_id] = {
                "asset_id": asset_id,
                "config_version": disp["config_version"],
                "show_id": disp["show_id"],
                "cutover_id": disp["cutover_id"],
            }
            self._note(
                f"上屏 {asset_id}（config_version={disp['config_version']}，"
                f"binding_gen={item['binding_gen']}）"
            )
            body = {
                "screen_id": screen_id,
                "asset_id": asset_id,
                "config_version": disp["config_version"],
                "binding_gen": item["binding_gen"],
            }
            response = self._client.post("/api/agent/applied-acks", json=body)
            results.append(
                {
                    "screen_id": screen_id,
                    "asset_id": asset_id,
                    "config_version": disp["config_version"],
                    "status": response.status_code,
                    "body": response.json(),
                }
            )
        self.save_state()
        return results

    def snapshot(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "online": self.online,
            "current_display": self.current_display,
            "cached_assets": sorted(self.cache),
            "screens": {
                k: {"binding_gen": v.binding_gen} for k, v in self.screens.items()
            },
        }
