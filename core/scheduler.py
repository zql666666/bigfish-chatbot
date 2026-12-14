"""
定时任务调度：基于 APScheduler 的 AsyncIOScheduler。
任务在 config.yaml 的 scheduler.tasks 中声明，到点后 publish 到总线，
由 main.py 中的处理器转发到对应平台。
"""
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from typing import Any, Dict


class TaskScheduler:
    def __init__(self, config: Dict[str, Any], bus) -> None:
        self.config = config or {}
        self.bus = bus
        self.scheduler = AsyncIOScheduler()

    def setup(self) -> None:
        for task in self.config.get("tasks", []):
            trigger = CronTrigger.from_crontab(task["cron"])
            self.scheduler.add_job(
                self._fire,
                trigger,
                args=[task],
                id=task["name"],
                replace_existing=True,
            )

    async def _fire(self, task: Dict[str, Any]) -> None:
        await self.bus.publish("scheduled_task", task)

    def start(self) -> None:
        self.setup()
        self.scheduler.start()

    def shutdown(self) -> None:
        self.scheduler.shutdown()
