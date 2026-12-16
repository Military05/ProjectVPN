from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from vpn_bridge.client import Endpoint

DEFAULT_BILLING_ZONE = ZoneInfo("Europe/Amsterdam")


@dataclass(frozen=True)
class Config:
    group: int
    agents: AbstractSet[int]
    topics: Mapping[str, int]
    names: Mapping[str, str]
    billing_timezone: ZoneInfo = DEFAULT_BILLING_ZONE
    billing_staff: AbstractSet[int] = frozenset()
    vpn: Endpoint | None = None
    vpn_checkout: Endpoint | None = None

    def __post_init__(self):
        if (
            self.group >= 0
            or not self.agents
            or min(self.agents) <= 0
            or set(self.names) != {"claude", "chatgpt", "vpn"}
            or self.names.keys() != self.topics.keys()
            or len(set(self.topics.values())) != len(self.names)
            or min(self.topics.values()) <= 0
        ):
            raise ValueError("Проверьте ID группы, сотрудников и трёх разных тем")
        if self.vpn_checkout and (
            self.vpn_checkout.mode != "pilot"
            or self.vpn and (self.vpn.training or set(self.vpn.members) & set(self.vpn_checkout.members))
        ):
            raise ValueError("Для тестовой покупки нужен отдельный список клиентов")

    @classmethod
    def from_env(cls, env, names):
        try:
            return cls(
                int(env["STAFF_GROUP_ID"]),
                frozenset(map(int, env["STAFF_IDS"].split(","))),
                {s: int(env[s.upper() + "_TOPIC"]) for s in names},
                names,
                ZoneInfo(env.get("BILLING_TIMEZONE", DEFAULT_BILLING_ZONE.key)),
                frozenset(
                    int(i)
                    for i in env.get("BILLING_STAFF_IDS", "").split(",")
                    if i.strip()
                ),
                vpn=Endpoint.load(env),
                vpn_checkout=Endpoint.load_pilot(env),
            )
        except KeyError as error:
            raise ValueError(f"В .env отсутствует {error.args[0]}") from None
