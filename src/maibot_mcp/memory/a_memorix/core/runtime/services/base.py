from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

import asyncio

from ...storage import MetadataStore

if TYPE_CHECKING:
    from ..sdk_memory_kernel import SDKMemoryKernel


class KernelServiceBase:
    def __init__(self, kernel: SDKMemoryKernel) -> None:
        object.__setattr__(self, "_kernel", kernel)

    async def _run_store_sync(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        ms = self._kernel.metadata_store
        if (
            not isinstance(ms, MetadataStore)
            or ms._connection_override is not None
            or ms._connection_manager is None
        ):
            return func(*args, **kwargs)
        return await asyncio.to_thread(func, *args, **kwargs)

    def __getattribute__(self, name: str) -> Any:
        if name not in {"_kernel", "__class__", "__dict__", "__setattr__", "__getattr__", "__getattribute__"}:
            kernel = object.__getattribute__(self, "_kernel")
            kernel_attrs = getattr(kernel, "__dict__", {})
            if name in kernel_attrs:
                return kernel_attrs[name]
        return object.__getattribute__(self, name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._kernel, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_kernel":
            object.__setattr__(self, name, value)
            return
        setattr(self._kernel, name, value)

    def __delattr__(self, name: str) -> None:
        """撤销代理属性时与赋值保持对称，避免留下临时的内核覆盖。"""
        if name == "_kernel":
            object.__delattr__(self, name)
            return
        delattr(self._kernel, name)
