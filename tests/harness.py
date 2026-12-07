"""Test helpers from whichever Home Assistant test harness is installed."""

try:
    from pytest_homeassistant.common import CLIENT_ID, async_fire_time_changed
except ImportError:  # HA floor leg: pytest-homeassistant-custom-component
    from pytest_homeassistant_custom_component.common import (
        CLIENT_ID,
        async_fire_time_changed,
    )

__all__ = ["CLIENT_ID", "async_fire_time_changed"]
