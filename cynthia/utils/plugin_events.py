"""Registry for plugin-owned Discord presentation of daemon notices."""


class NoticeHandlers(dict):
    """Prevent plugins from replacing each other's notice handlers."""

    def register(self, kind, handler):
        if kind in self:
            raise ValueError(f"A handler for {kind} is already registered.")
        self[kind] = handler

    def unregister(self, kind, handler):
        if self.get(kind) == handler:
            del self[kind]
