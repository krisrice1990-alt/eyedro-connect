"""Serve and register the bundled Eyedro dashboard card.

The card JavaScript ships inside the integration (``www/eyedro-card.js``)
so installing the integration is all a user has to do: this module
serves that file on a static path and registers it with the frontend,
so "Eyedro" appears in the Add-card picker after a restart with no
manual Lovelace-resource step.

Registration prefers a Lovelace *resource* (storage-mode dashboards,
the default): Lovelace imports resources after the frontend has
finished booting, which is when custom elements must be defined.
If resources are unavailable (YAML-mode dashboards, or the lovelace
data is not ready), it falls back to ``add_extra_js_url``, which
loads the script on every frontend page. Either way the card file
itself guards against double definition.
"""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from .const import DOMAIN, VERSION

_LOGGER = logging.getLogger(__name__)

URL_BASE = "/eyedro-static"
CARD_FILENAME = "eyedro-card.js"
CARD_URL = f"{URL_BASE}/{CARD_FILENAME}?v={VERSION}"

_REGISTERED_KEY = f"{DOMAIN}_card_registered"


async def async_register_card(hass: HomeAssistant) -> None:
    """Serve www/ and register the card. Safe to call more than once."""
    if hass.data.get(_REGISTERED_KEY):
        return
    hass.data[_REGISTERED_KEY] = True

    www_dir = Path(__file__).parent / "www"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(URL_BASE, str(www_dir), cache_headers=False)]
    )

    if await _async_register_lovelace_resource(hass):
        _LOGGER.debug("Eyedro card registered as a Lovelace resource: %s", CARD_URL)
    else:
        # YAML-mode dashboards (or lovelace not ready): load the script
        # on every frontend page instead. The README documents the
        # manual resource step for YAML dashboards as a fallback.
        add_extra_js_url(hass, CARD_URL)
        _LOGGER.debug("Eyedro card registered via extra JS URL: %s", CARD_URL)


async def _async_register_lovelace_resource(hass: HomeAssistant) -> bool:
    """Keep exactly one Lovelace module resource for the card.

    Returns False when storage-mode resources are unavailable so the
    caller can fall back. Best-effort and defensive across Home
    Assistant versions: any failure here must never break setup of
    the integration itself.
    """
    try:
        lovelace = hass.data.get("lovelace")
        resources = getattr(lovelace, "resources", None)
        if resources is None:
            return False
        # YAML-mode dashboards expose a read-only resource collection.
        if getattr(resources, "async_create_item", None) is None:
            return False

        await resources.async_load()
        items = resources.async_items()
        ours = [
            item
            for item in items
            if str(item.get("url", "")).startswith(f"{URL_BASE}/{CARD_FILENAME}")
        ]
        if not ours:
            await resources.async_create_item(
                {"res_type": "module", "url": CARD_URL}
            )
            return True

        first, *extra = ours
        if first.get("url") != CARD_URL:
            await resources.async_update_item(
                first["id"], {"res_type": "module", "url": CARD_URL}
            )
        for item in extra:
            # A stale copy at an old version URL would load the card
            # twice into the same page; remove duplicates.
            await resources.async_delete_item(item["id"])
        return True
    except Exception:  # noqa: BLE001 - card registration is best-effort
        _LOGGER.debug(
            "Could not register Eyedro card as a Lovelace resource; "
            "falling back to extra JS URL",
            exc_info=True,
        )
        return False
