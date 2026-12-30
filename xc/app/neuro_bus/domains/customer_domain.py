"""
客户域（CustomerNeuroDomain）

客户领域事件：注册、登录、资料更新
"""


from app.neuro_bus.domains.customer_domain_handlers import register_customer_domain_handlers
from app.neuro_bus.domains.domains_base import BuiltinDomain, DomainChannel
from app.neuro_bus.events.events_base import EventPriority


class CustomerNeuroDomain(BuiltinDomain):
    """
    客户神经域

    事件：
    - customer.registered
    - customer.login
    - customer.logout
    - customer.profile_updated
    - customer.level_changed
    """

    domain_name = "customer"
    default_channel = DomainChannel.STANDARD

    def _setup_handlers(self):
        register_customer_domain_handlers(self)

    def emit_customer_registered(
        self,
        customer_id: str,
        name: str,
        phone: str,
        source: str = "",
    ) -> bool:
        return self.emit(
            "customer.registered",
            priority=EventPriority.NORMAL,
            payload={
                "customer_id": customer_id,
                "name": name,
                "phone": phone,
                "source": source,
            },
        )

    def emit_customer_login(
        self,
        customer_id: str,
        device: str = "",
        ip: str = "",
    ) -> bool:
        return self.emit(
            "customer.login",
            priority=EventPriority.HIGH,
            payload={
                "customer_id": customer_id,
                "device": device,
                "ip": ip,
                "timestamp": __import__("time").time(),
            },
        )


def get_customer_domain() -> CustomerNeuroDomain:
    return CustomerNeuroDomain.registered()
