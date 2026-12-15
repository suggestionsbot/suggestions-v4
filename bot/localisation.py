from __future__ import annotations

import json
import logging
import typing
from pathlib import Path
from string import Template

import hikari
from lightbulb import DictLocalizationProvider

from bot.exceptions import MissingTranslation
from web.constants import SERVING_DOMAIN

if typing.TYPE_CHECKING:
    from shared.tables import GuildConfigs

logger = logging.getLogger(__name__)


class Localisation:
    def __init__(self, base_path: Path = Path()) -> None:
        self._file_to_locale: dict[Path, hikari.Locale] = {
            base_path / Path("locales/da.json"): hikari.Locale.DA,
            base_path / Path("locales/de.json"): hikari.Locale.DE,
            base_path / Path("locales/en_GB.json"): hikari.Locale.EN_GB,
            base_path / Path("locales/en_US.json"): hikari.Locale.EN_US,
            base_path / Path("locales/fr.json"): hikari.Locale.FR,
            base_path / Path("locales/pt_BR.json"): hikari.Locale.PT_BR,
            base_path / Path("locales/tr.json"): hikari.Locale.TR,
            base_path / Path("locales/es_ES.json"): hikari.Locale.ES_ES,
        }
        data: dict[hikari.Locale, dict[str, str]] = {}
        for k, v in self._file_to_locale.items():
            with Path(k.resolve()).open(encoding="utf-8") as f:
                as_dict = json.loads(f.read())
                data[v] = as_dict

        self.lightbulb_provider = DictLocalizationProvider(data)

    def get_locale(self, key: str, locale: hikari.Locale) -> str:
        try:
            return self.lightbulb_provider.localizations[locale][key]
        except KeyError as e:
            fallback_value = self.lightbulb_provider.localizations[
                hikari.Locale.EN_GB
            ].get(key, None)
            if fallback_value is None:
                logger.critical("Could not find base translation for %s", key)
                raise MissingTranslation(key) from e

            return fallback_value

    @staticmethod
    def inject_locale_values(
        content: str,
        *,
        extras: dict | None = None,
        guild_config: GuildConfigs | None = None,
    ) -> str:
        base_config = {}
        if extras is not None:
            base_config = {**base_config, **extras}

        if guild_config is not None:
            guild_data = {}
            for k, v in guild_config.to_dict().items():
                guild_data[f"GUILD_CONFIG_{k.upper()}"] = v

            base_config = {**base_config, **guild_data}

        base_config["DASHBOARD_URL"] = SERVING_DOMAIN
        return Template(content).safe_substitute(base_config)

    def get_localized_string(
        self,
        key: str,
        locale: hikari.Locale | str,
        *,
        extras: dict | None = None,
        guild_config: GuildConfigs | None = None,
    ) -> str:
        if not isinstance(locale, hikari.Locale):
            locale = hikari.Locale(locale)

        content = self.get_locale(key, locale)
        return self.inject_locale_values(
            content,
            guild_config=guild_config,
            extras=extras,
        )
