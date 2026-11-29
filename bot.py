import asyncio
from copy import deepcopy
from collections import Counter
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from dotenv import load_dotenv

BRAND = "💀 ПГО КАРАТЕЛИ"
COLOR = 0x871C30
PROTECTED_RANK = "Заместитель основателя"
HIRE_DEPARTMENT = "Отдел логистики и снабжения"
ACTIONS = {
    "hire": ("🤝", "Принять"),
    "promote": ("📈", "Повышение"),
    "demote": ("📉", "Понижение"),
    "transfer": ("🔄", "Перевод"),
    "dismiss": ("🚪", "Уволить"),
    "blacklist": ("⛔", "Занести в чёрный список"),
    "unblacklist": ("✅", "Вынести из чёрного списка"),
    "grant": ("🎖️", "Назначить на должность"),
    "revoke": ("📌", "Снять с должности"),
}


STATUS_ACTIONS = {"dismiss": "Уволен", "blacklist": "Чёрный список", "unblacklist": "Чёрный список"}
BLACKLIST_TITLES = {
    "blacklist": "⛔ Занесён в чёрный список",
    "unblacklist": "✅ Вынесен из чёрного списка",
}


def blacklist_log_channel_id(config):
    channel_id = config.blacklist_channel
    if not channel_id or channel_id in (config.journal, config.panel):
        raise ValueError("Укажите отдельный канал для ЧС в blacklist_channel_id, не канал аудита или панели.")
    return channel_id


def action_log_channel_id(config, action):
    return blacklist_log_channel_id(config) if action in BLACKLIST_TITLES else config.journal


def snowflake(value):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdecimal():
        raise ValueError("Укажите числовые ID Discord без пробелов.")
    number = int(value)
    if not 0 < number < 2**63:
        raise ValueError("Некорректный ID Discord.")
    return number


def department_role_ids(value):
    values = value if isinstance(value, list) else [value]
    if not values:
        raise ValueError("У каждого отдела должна быть хотя бы одна роль Discord.")
    roles = tuple(snowflake(role) for role in values)
    if len(roles) != len(set(roles)):
        raise ValueError("Не повторяйте один ID внутри списка одного отдела.")
    return roles


def shared_department_roles(departments):
    counts = Counter(role for bundle in departments.values() for role in bundle)
    return {role for role, count in counts.items() if count > 1}


def member_department(config, current):
    shared = shared_department_roles(config.departments)
    markers = current - shared
    units = [unit for unit, bundle in config.departments.items() if markers.intersection(bundle)]
    if len(units) != 1:
        raise ValueError("Для перевода у участника должна быть уникальная роль ровно одного отдела.")
    return units[0]


@dataclass(frozen=True)
class Config:
    guild: int
    panel: int
    journal: int
    resignation_channel: int | None
    senior: int
    chief: int
    founder: int
    ranks: dict
    departments: dict
    statuses: dict
    extra_roles: dict
    position_selectors: dict
    department_tags: dict
    database: str
    blacklist_channel: int | None = None
    appointment_roles: dict = field(default_factory=dict)
    position_role_sets: dict = field(default_factory=dict)
    senior_department_prefixes: dict = field(default_factory=dict)
    revoke_rank: int | None = None
    department_head_rank: int | None = None
    family_deputy_roles: frozenset = field(default_factory=frozenset)

    @classmethod
    def load(cls, path):
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        groups = []
        for key in ("ranks", "departments", "dismissal_statuses", "extra_roles"):
            source = raw[key]
            minimum = 0 if key == "extra_roles" else 1
            if not isinstance(source, dict) or not minimum <= len(source) <= 25:
                raise ValueError(f"{key} должен содержать от {minimum} до 25 ролей.")
            if any(not 1 <= len(name.strip()) <= 100 for name in source):
                raise ValueError(f"Проверьте названия ролей в {key}.")
            if key == "departments":
                groups.append({name: department_role_ids(value) for name, value in source.items()})
            else:
                groups.append({name: snowflake(role) for name, role in source.items()})
        if not set(STATUS_ACTIONS.values()) <= groups[2].keys():
            raise ValueError("В dismissal_statuses нужны роли «Уволен» и «Чёрный список».")
        guild, panel, journal, senior = (snowflake(raw[k]) for k in (
            "guild_id", "panel_channel_id", "audit_channel_id", "senior_role_id"))
        resignation_value = raw.get("resignation_channel_id")
        resignation_channel = snowflake(resignation_value) if resignation_value else None
        chief = snowflake(raw["family_chief_role_id"])
        founder = snowflake(raw["founder_role_id"])
        if founder in (guild, senior):
            raise ValueError("Укажите отдельный ID роли Основателя.")
        if list(groups[0])[-1] != PROTECTED_RANK:
            raise ValueError(f"Последним в ranks укажите «{PROTECTED_RANK}».")
        ids = [role for index, group in enumerate(groups) if index != 1 for role in group.values()]
        department_roles = {role for bundle in groups[1].values() for role in bundle}
        shared = shared_department_roles(groups[1])
        for name, bundle in groups[1].items():
            if not set(bundle) - shared:
                raise ValueError(f"У отдела «{name}» должна быть хотя бы одна уникальная роль.")
        ids.extend(department_roles)
        if len(ids) != len(set(ids)) or guild in ids or {senior, chief, founder} & set(ids) or len({guild, senior, chief}) != 3:
            raise ValueError("ID ролей званий, отделов, статусов, Начальника семьи и старшего состава должны различаться.")
        if panel == journal or (resignation_channel is not None and resignation_channel in (panel, journal)):
            raise ValueError("Канал панели, кадрового журнала и рапортов на увольнение должны быть разными.")
        tags = raw.get("department_tags", {})
        if not isinstance(tags, dict) or any(not isinstance(tag, str) or not 1 <= len(tag.strip()) <= 10
                                             or not tag.replace(" ", "").isalnum() for tag in tags.values()):
            raise ValueError("В department_tags укажите короткие обозначения отделов без знаков.")
        protected = {guild, senior, chief, founder, groups[0][PROTECTED_RANK], *groups[2].values()}
        position_selectors_raw = raw.get("position_selectors", {})
        if not isinstance(position_selectors_raw, dict) or not {"Начальник отдела", "Зам. начальника отдела"} <= set(position_selectors_raw) or set(position_selectors_raw) - {"Начальник отдела", "Зам. начальника отдела", "Заместитель начальника семьи"}:
            raise ValueError("В position_selectors укажите селекторы начальника и заместителя отдела; роль заместителя семьи необязательна.")
        position_selectors = {name: snowflake(role) for name, role in position_selectors_raw.items() if role}
        if "Заместитель начальника семьи" in position_selectors_raw and not position_selectors_raw["Заместитель начальника семьи"]:
            raise ValueError("Укажите ID роли «Заместитель начальника семьи» в position_selectors.")
        if len(set(position_selectors.values())) != len(position_selectors):
            raise ValueError("В position_selectors должны быть разные ID ролей.")
        appointment_roles = load_appointment_roles(raw.get("appointment_roles", {}),
                                                   position_selectors, groups[1], protected)
        position_role_sets = load_position_role_sets(raw.get("position_role_sets", {}), groups[3], protected, senior)
        senior_prefixes = raw.get("senior_department_prefixes", {})
        revoke_rank_name = raw.get("revoke_rank")
        revoke_rank = None
        if revoke_rank_name is not None and revoke_rank_name != "":
            if (not isinstance(revoke_rank_name, str) or revoke_rank_name not in groups[0]
                    or revoke_rank_name == PROTECTED_RANK):
                raise ValueError("В revoke_rank укажите название обычного звания из ranks.")
            revoke_rank = groups[0][revoke_rank_name]
        head_rank_name = raw.get("department_head_rank")
        department_head_rank = None
        if head_rank_name is not None and head_rank_name != "":
            if (not isinstance(head_rank_name, str) or head_rank_name not in groups[0]
                    or head_rank_name == PROTECTED_RANK):
                raise ValueError("В department_head_rank укажите название обычного звания из ranks.")
            department_head_rank = groups[0][head_rank_name]
        if not isinstance(senior_prefixes, dict) or any(
            unit not in groups[1] or not isinstance(prefix, str)
            or not 1 <= len(prefix.strip()) <= 18 or "|" in prefix or not prefix.isprintable()
            for unit, prefix in senior_prefixes.items()
        ):
            raise ValueError("Проверьте названия отделов и приставки в senior_department_prefixes.")
        family_deputy_raw = raw.get("family_deputy_role_ids", [])
        if not isinstance(family_deputy_raw, list):
            raise ValueError("family_deputy_role_ids должен быть списком ID ролей.")
        family_deputy_roles = frozenset(snowflake(rid) for rid in family_deputy_raw)
        # Старший состав и Заместитель основателя намеренно выдаются заместителю семьи.
        allowed_family_roles = {senior, groups[0][PROTECTED_RANK]}
        if (family_deputy_roles & (protected - allowed_family_roles)
                or family_deputy_roles & set(position_selectors.values())):
            raise ValueError("В family_deputy_role_ids нельзя указывать системные роли или селекторы должностей, кроме настроенных ролей Старшего состава и Заместителя основателя.")
        return cls(guild, panel, journal, resignation_channel, senior, chief, founder, *groups, position_selectors, tags,
                   os.getenv("KADRO_DB", "karateli_kadro.sqlite3"),
                   snowflake(raw["blacklist_channel_id"]) if raw.get("blacklist_channel_id") else None,
                   appointment_roles, position_role_sets,
                   {unit: prefix.strip() for unit, prefix in senior_prefixes.items()},
                   revoke_rank, department_head_rank, family_deputy_roles)


REVOKE_ROLE_SET = "Снять с должности"


def load_position_role_sets(raw, positions, protected, senior):
    if not isinstance(raw, dict):
        raise ValueError("position_role_sets должен быть объектом со списками ID ролей.")
    rules = {}
    for name, values in raw.items():
        if name == REVOKE_ROLE_SET:
            continue  # Legacy setting: revocation now only removes leadership roles.
        if name not in positions or not isinstance(values, list):
            raise ValueError(f"Проверьте название и список ID в position_role_sets: «{name}».")
        ids = frozenset(snowflake(role) for role in values)
        if name in LEADERSHIP_PREFIXES:
            ids = ids - {senior}  # Already granted automatically for leadership appointments.
        if ids & protected:
            raise ValueError(f"В position_role_sets нельзя выдавать защищённые роли: «{name}».")
        rules[positions[name]] = ids
    return rules


def load_appointment_roles(raw, positions, departments, protected):
    if not isinstance(raw, dict):
        raise ValueError("appointment_roles должен быть объектом с названиями должностей.")
    rules = {}
    for position, units in raw.items():
        if position not in positions or not isinstance(units, dict):
            raise ValueError(f"Проверьте должность «{position}» в appointment_roles.")
        for unit, rule in units.items():
            if unit not in departments or not isinstance(rule, dict) or set(rule) != {"remove", "add"}:
                raise ValueError(f"Для «{position} / {unit}» укажите отдел из departments и два списка: remove и add.")
            if not all(isinstance(rule[key], list) for key in ("remove", "add")):
                raise ValueError(f"Для «{position} / {unit}» remove и add должны быть списками ID.")
            remove, add = (frozenset(snowflake(rid) for rid in rule[key]) for key in ("remove", "add"))
            if remove & add:
                raise ValueError(f"Для «{position} / {unit}» одна роль не может быть и в remove, и в add.")
            if (remove | add) & protected:
                raise ValueError(f"Для «{position} / {unit}» нельзя изменять защищённые роли через appointment_roles.")
            rules[positions[position], unit] = (remove, add)
    return rules


def can_grant_extra(config, actor_roles):
    return bool({config.founder, config.ranks[PROTECTED_RANK]} & actor_roles)


def department_head_unit(config, actor_roles):
    """Return the department whose configured head role the actor has."""
    head_position = config.position_selectors.get("Начальник отдела")
    for (position, unit), (_remove, add) in config.appointment_roles.items():
        if position == head_position and actor_roles.intersection(add):
            return unit
    # Backward compatibility for servers that use one shared head role.
    if head_position in actor_roles:
        try:
            return member_department(config, actor_roles)
        except ValueError:
            return None
    return None


def require_authorization(config, actor_roles, current, action, destination):
    if action == "grant":
        if can_grant_extra(config, actor_roles):
            return
        family_deputy = config.position_selectors.get("Заместитель начальника семьи")
        if config.chief in actor_roles and family_deputy == destination:
            return
        department_deputy = config.position_selectors.get("Зам. начальника отдела")
        head_unit = department_head_unit(config, actor_roles)
        if head_unit is not None and department_deputy == destination:
            try:
                if head_unit == member_department(config, current):
                    return
            except ValueError:
                pass
        raise ValueError("Назначать заместителя отдела может начальник своего отдела, заместителя семьи — Начальник семьи.")
    if action == "revoke":
        if can_grant_extra(config, actor_roles):
            if config.ranks[PROTECTED_RANK] in current and config.chief not in actor_roles:
                raise ValueError("Только Начальник семьи может снять роль «Заместитель основателя».")
            return
        # A department head may remove only the deputy of their own department.
        head_unit = department_head_unit(config, actor_roles)
        department_deputy = config.position_selectors.get("Зам. начальника отдела")
        deputy_rule = config.appointment_roles.get((department_deputy, head_unit)) if head_unit else None
        if deputy_rule is not None and current.intersection(deputy_rule[1]):
            try:
                if member_department(config, current) == head_unit:
                    return
            except ValueError:
                pass
        raise ValueError("Снимать заместителя отдела может только начальник своего отдела. Остальные должности снимают Основатель и Заместитель основателя.")
    if not {config.senior, config.chief} & actor_roles:
        raise ValueError("У вас нет роли старшего состава или Начальника семьи.")
    protected = config.ranks[PROTECTED_RANK]
    if config.chief not in actor_roles and (
        (action in ("promote", "demote") and destination == protected)
        or (action in ("promote", "demote", "dismiss", "blacklist") and protected in current)
    ):
        raise ValueError("Только Начальник семьи может выдать или снять роль «Заместитель основателя».")


def blacklist_days(value):
    text = value.strip().lower()
    if text == "бессрочно":
        return None
    if text.isascii() and text.isdecimal() and len(text) <= 4 and 1 <= int(text) <= 3650:
        return int(text)
    raise ValueError("Укажите срок от 1 до 3650 дней или «бессрочно».")


def family_role_id(config, guild_roles):
    configured = config.extra_roles.get("Сотрудник семьи")
    if configured is not None:
        return configured
    ids = [role.id for role in guild_roles
           if role.name == "Сотрудник семьи" and not role.managed and not role.is_default()]
    reserved = {config.chief, config.founder, config.senior, *config.ranks.values(),
                *config.statuses.values(), *config.extra_roles.values()}
    reserved.update(role_id for bundle in config.departments.values() for role_id in bundle)
    return ids[0] if len(ids) == 1 and ids[0] not in reserved else None


def require_dismissible(config, current, base_role=None):
    if config.statuses["Чёрный список"] in current:
        raise ValueError("Участник в чёрном списке. Сначала вынесите его из списка.")
    base_role = config.extra_roles.get("Сотрудник семьи", base_role)
    if base_role is None:
        raise ValueError("Укажите ID базовой роли «Сотрудник семьи» в extra_roles в config.json.")
    if base_role not in current:
        raise ValueError("⛔ **Увольнение недоступно**\n"
                         "У участника нет роли **«Сотрудник семьи»**.\n"
                         "Он уже считается уволенным.")
    return base_role


def replace_position_roles(config, current, managed_roles, desired):
    if current & set(config.statuses.values()):
        raise ValueError("Нельзя менять набор ролей у участника со статусом «Уволен» или «Чёрный список».")
    protected = {config.guild, config.senior, config.chief, config.founder, config.ranks[PROTECTED_RANK]}
    return (current & (protected | set(managed_roles))) | desired


def trainee_department_role_ids(config, guild_roles):
    configured = {role_id for bundle in config.departments.values() for role_id in bundle}
    return {role.id for role in guild_roles if role.id in configured and re.fullmatch(
        r"[^\w]*стаж[её]р\s+(?:подразделения|отдела)", role.name.strip(), re.IGNORECASE)}


def plan_roles(config, current, action, destination, department=None, *, managed_roles=(), base_role=None,
               trainee_department_roles=()):
    if config.statuses["Чёрный список"] in current and action in ("hire", "promote", "demote", "transfer", "grant"):
        raise ValueError("Сначала вынесите участника из чёрного списка.")
    if action == "hire":
        base_role = config.extra_roles.get("Сотрудник семьи", base_role)
        if base_role is None:
            raise ValueError("Укажите ID базовой роли «Сотрудник семьи» в extra_roles в config.json.")
        if base_role in current and config.statuses["Уволен"] not in current:
            raise ValueError("Участник уже принят: у него есть роль **«Сотрудник семьи»**.")
        trainee = config.ranks.get("Стажёр") or config.ranks.get("Стажер")
        ols_roles = set(config.departments.get(HIRE_DEPARTMENT, ()))
        if trainee is None or len(ols_roles) < 3:
            raise ValueError("Для приёма настройте звание «Стажёр» и три роли ОЛС в config.json.")
        other_ranks = set(config.ranks.values()) - {trainee}
        other_departments = {role for bundle in config.departments.values() for role in bundle} - ols_roles
        if current & (other_ranks | other_departments):
            raise ValueError("У участника уже есть другое звание или отдел. Используйте кадровый перевод или повышение.")
        return (current - {config.statuses["Уволен"]}) | {base_role, trainee} | ols_roles
    ranks = list(config.ranks.values())
    departments = {role for bundle in config.departments.values() for role in bundle}
    shared = shared_department_roles(config.departments)
    unique_department_roles = departments - shared
    active_ranks = current & set(ranks)
    if action in ("promote", "demote"):
        if len(active_ranks) != 1:
            raise ValueError("У участника должно быть ровно одно настроенное звание.")
        old = ranks.index(next(iter(active_ranks)))
        if destination not in ranks:
            raise ValueError("Это звание не настроено.")
        new = ranks.index(destination)
        if (action == "promote" and new <= old) or (action == "demote" and new >= old):
            raise ValueError("Новое звание должно соответствовать направлению операции.")
        updated = (current - active_ranks) | {destination}
        trainee_roles = set(trainee_department_roles)
        if not trainee_roles:
            return updated
        trainee_ranks = {config.ranks.get(name) for name in ("Стажёр", "Стажер", "Приближённый", "Приближенный")}
        if destination not in trainee_ranks:
            return updated - trainee_roles
        unit = member_department(config, current)
        unit_trainee_roles = trainee_roles & set(config.departments[unit])
        return (updated - trainee_roles) | unit_trainee_roles
    if action == "transfer":
        old_unit = member_department(config, current)
        if destination not in config.departments or destination == old_unit:
            raise ValueError("Выберите другой настроенный отдел.")
        updated = (current - unique_department_roles) | (set(config.departments[destination]) - shared)
        # Keep the same leadership position, but replace its department-specific Discord role.
        for position in config.position_selectors.values():
            old_rule = config.appointment_roles.get((position, old_unit))
            new_rule = config.appointment_roles.get((position, destination))
            if old_rule and new_rule:
                old_position_roles = set(old_rule[1])
                new_position_roles = set(new_rule[1])
                if current & old_position_roles:
                    updated -= old_position_roles
                    updated |= new_position_roles
        return updated
    if action == "revoke":
        positions = {config.position_selectors[key] for key in LEADERSHIP_PREFIXES if key in config.position_selectors}
        positions |= {role for _, add in config.appointment_roles.values() for role in add}
        if not current & positions:
            raise ValueError("У участника нет должности начальника или заместителя начальника отдела.")
        if config.revoke_rank is None:
            raise ValueError("Укажите звание после снятия с должности в revoke_rank в config.json.")
        return (current - positions - {config.senior} - set(config.ranks.values())
                - set(trainee_department_roles)) | {config.revoke_rank}
    if action == "grant":
        if destination not in config.position_selectors.values() and destination not in config.extra_roles.values():
            raise ValueError("Эта дополнительная роль не настроена.")
        family_deputy = config.position_selectors.get("Заместитель начальника семьи")
        if family_deputy is not None and destination == family_deputy:
            base_role = config.extra_roles.get("Сотрудник семьи")
            if base_role is None:
                raise ValueError("Укажите ID роли «Сотрудник семьи» в extra_roles в config.json.")
            # При назначении заместителем семьи очищаем обычные роли, оставляя базовую
            # роль семьи, весь настроенный набор заместителя и технические managed-роли.
            return ({base_role, family_deputy} | set(config.family_deputy_roles)
                    | set(managed_roles))
        try:
            current_department = member_department(config, current)
        except ValueError:
            raise ValueError("Для назначения на должность отдела у участника должна быть роль ровно одного отдела.") from None
        if department is not None and department != current_department:
            raise ValueError("Назначение не меняет отдел. Сначала оформите перевод.")
        department = current_department
        leadership = {config.position_selectors[key] for key in LEADERSHIP_PREFIXES if key in config.position_selectors}
        automatic = {config.senior} if destination in leadership else set()
        def finish(roles):
            roles |= automatic
            if destination not in leadership:
                return roles
            roles -= set(trainee_department_roles)
            if destination in {
                config.position_selectors.get("Начальник отдела"),
                config.position_selectors.get("Зам. начальника отдела"),
            } and config.ranks[PROTECTED_RANK] in current:
                raise ValueError("Сначала отдельно снимите защищённое звание «Заместитель основателя».")
            if destination == config.position_selectors.get("Начальник отдела") and config.department_head_rank is not None:
                return (roles - set(ranks)) | {config.department_head_rank}
            if destination == config.position_selectors.get("Зам. начальника отдела"):
                advisor_rank = config.ranks.get("Советник")
                if advisor_rank is None:
                    raise ValueError("Для должности заместителя начальника отдела настройте звание «Советник» в ranks.")
                return (roles - set(ranks)) | {advisor_rank}
            if not active_ranks:
                return roles
            old_index = max(ranks.index(role) for role in active_ranks)
            next_index = old_index + 1
            rank = ranks[old_index]
            if not current & leadership and next_index < len(ranks) and ranks[next_index] != config.ranks[PROTECTED_RANK]:
                rank = ranks[next_index]
            return (roles - set(ranks)) | {rank}

        if destination in config.position_role_sets:
            extras = config.position_role_sets[destination] - unique_department_roles - leadership
            desired = extras | (current & departments) | {destination}
            return finish(replace_position_roles(config, current, managed_roles, desired))
        rule = config.appointment_roles.get((destination, department))
        if rule is not None:
            remove, add = rule
            return finish((current - (remove - departments)) | (add - unique_department_roles))
        position_roles = {role for name, role in config.extra_roles.items() if name != "Сотрудник семьи"} | set(config.position_selectors.values())
        old_positions = position_roles if destination in position_roles else set()
        return finish((current - old_positions) | {destination})
    if action in STATUS_ACTIONS:
        status = config.statuses[STATUS_ACTIONS[action]]
        if action == "unblacklist":
            if status not in current:
                raise ValueError("Участник не в чёрном списке.")
            return (current - {status}) | {config.statuses["Уволен"]}
        remaining = (current & set(managed_roles)) | {status}
        if action == "dismiss":
            remaining.discard(require_dismissible(config, current, base_role))
        elif action == "blacklist":
            remaining.add(config.statuses["Уволен"])
        return remaining
    raise ValueError("Неизвестная операция.")


def department_tag(config, department_name):
    return config.department_tags.get(department_name) or "".join(
        word[0].upper() for word in department_name.split() if len(word) > 1)[:10] or "ОТДЕЛ"


LEADERSHIP_PREFIXES = {
    "Начальник отдела": "Нач",
    "Зам. начальника отдела": "Зам.Нач",
    "Заместитель начальника отдела": "Зам.Нач",
    "Заместитель начальника семьи": "Зам.Нач",
}
POSITION_TAGS = {"Начальник", "Зам", "Зам. начальника", "Зам. нач.", "Сотрудник",
                 "Стажёр", "Стажер", *LEADERSHIP_PREFIXES.values()}


def appointment_nick(config, destination, department, name):
    position = next((name for name, rid in config.position_selectors.items() if rid == destination), None)
    if position == "Заместитель начальника семьи":
        base = clean_member_name(config, name)
        nick = f"Зам.Нач семьи | {' '.join(base.split())}"
        if not base or len(nick) > 32:
            raise ValueError("Укажите имя короче: весь новый никнейм должен занимать не более 32 символов.")
        return nick
    unit = department if department in config.departments else None
    if not position or not unit:
        raise ValueError("Должность или отдел не настроены.")
    prefixes = {**LEADERSHIP_PREFIXES, "Сотрудник семьи": "Сотрудник"}
    prefix = prefixes.get(position, position)
    base = clean_member_name(config, name)
    nick = f"{prefix} {department_tag(config, unit)} | {' '.join(base.split())}"
    if not base or len(nick) > 32:
        raise ValueError("Укажите имя короче: весь новый никнейм должен занимать не более 32 символов.")
    return nick


def suggested_name(config, label):
    prefix, separator, name = label.partition(" | ")
    managed = POSITION_TAGS | set(config.extra_roles) | set(config.position_selectors)
    tags = {department_tag(config, unit) for unit in config.departments}
    return name if separator and prefix.casefold() in {f"{p} {t}".casefold() for p in managed for t in tags} else label


STATUS_NICK_PREFIX = re.compile(r"^(?:\[(?:ЧС\s*\+\s*УВОЛЕН|ЧС|УВОЛЕН)\]\s*|"
                                r"(?:ЧС\s*\+\s*УВОЛЕН|ЧС|УВОЛЕН)\s*\|\s*)",
                                re.IGNORECASE)


def clean_member_name(config, label):
    base = label.strip()
    tags = {department_tag(config, unit).casefold() for unit in config.departments}
    bracket_positions = {position.casefold() for position in POSITION_TAGS}
    while base:
        cleaned = suggested_name(config, STATUS_NICK_PREFIX.sub("", base, count=1)).strip()
        head, separator, rest = cleaned.partition(" | ")
        if separator and head.casefold() in {senior_prefix(config, unit).casefold()
                                             for unit in config.departments} | {"ст.опер"}:
            cleaned = rest.strip()
        tag, separator, rest = cleaned.partition("]")
        if separator and tag.startswith("["):
            position, _, unit = tag[1:].casefold().strip().rpartition(" ")
            if unit in tags and position in bracket_positions:
                cleaned = rest.strip()
        if cleaned == base:
            break
        base = cleaned
    return base


def status_nick(config, action, label, fallback):
    base = clean_member_name(config, label) or fallback.strip()
    prefix = {
        "blacklist": "[ЧС + УВОЛЕН] ",
        "hire": f"[Стажёр {department_tag(config, HIRE_DEPARTMENT)}] ",
    }.get(action, "[УВОЛЕН] ")
    return (prefix + base)[:32].rstrip()


def senior_prefix(config, unit):
    tag = department_tag(config, unit)
    return config.senior_department_prefixes.get(unit) or ("Ст.Опер" if tag.casefold() == "оо" else f"Ст.{tag}")


def revoke_department(config, roles, nick):
    try:
        return member_department(config, roles)
    except ValueError:
        head = nick.partition(" | ")[0] if " | " in nick else nick.partition("]")[0].lstrip("[")
        positions = POSITION_TAGS | set(config.extra_roles) | set(config.position_selectors)
        matched = [unit for unit in config.departments if head.casefold() in {
            f"{position} {department_tag(config, unit)}".casefold() for position in positions
        }]
        if len(matched) == 1:
            return matched[0]
        raise ValueError("Не удалось определить отдел по ролям или нику участника.")


def revoked_nick(config, unit, nick, fallback):
    name = clean_member_name(config, nick or fallback) or fallback
    return f"{senior_prefix(config, unit)} | {name}"[:32].rstrip()


def transfer_nick(config, old_unit, new_unit, label, fallback, roles):
    old_tag = re.escape(department_tag(config, old_unit))
    new_tag = department_tag(config, new_unit)
    head, separator, personal_name = label.partition(" | ")
    if separator and head.casefold() == senior_prefix(config, old_unit).casefold():
        return f"{senior_prefix(config, new_unit)} | {personal_name.strip() or fallback}"[:32].rstrip()
    positions = POSITION_TAGS | set(config.extra_roles) | set(config.position_selectors) | set(config.ranks)
    prefixes = "|".join(re.escape(p) for p in sorted(positions, key=len, reverse=True))
    for pattern, template in (
        (rf"^\[({prefixes})\s+{old_tag}\]\s*(.*)$", "[{position} {tag}] "),
        (rf"^({prefixes})\s+{old_tag}\s*\|\s*(.*)$", "{position} {tag} | "),
    ):
        match = re.match(pattern, label.strip(), re.IGNORECASE)
        if match:
            prefix = template.format(position=match[1], tag=new_tag)
            return (prefix + (match[2].strip() or fallback))[:32].rstrip()
    position = next((short for key, short in LEADERSHIP_PREFIXES.items()
                     if config.position_selectors.get(key) in roles), None)
    if position is None:
        trainee = config.ranks.get("Стажёр") or config.ranks.get("Стажер")
        position = "Стажёр" if trainee in roles else "Сотрудник"
    return (f"[{position} {new_tag}] " + (label.strip() or fallback))[:32].rstrip()


def embed(title, description=None):
    card = discord.Embed(title=title, description=description, color=COLOR,
                         timestamp=discord.utils.utcnow())
    card.set_footer(text=f"{BRAND} • Кадровый аудит")
    return card


async def send_personal_notice(target, actor, card, action, record):
    """Notify only the affected member, using text rather than server mentions."""
    notice = discord.Embed.from_dict(deepcopy(card.to_dict()))
    def role_name(match):
        role = target.guild.get_role(int(match[1]))
        return f"**{discord.utils.escape_markdown(role.name)}**" if role else "Роль недоступна"

    for index, field in enumerate(notice.fields):
        value = re.sub(r"<@&(\d+)>", role_name, field.value)
        if value != field.value:
            notice.set_field_at(index, name=field.name, value=value[:1024], inline=field.inline)
    notice.title = {
        "hire": "🤝 Тебя приняли на службу",
        "promote": "📈 Тебя повысили",
        "demote": "📉 Твоё звание изменено",
        "transfer": "🔄 Тебя перевели в другой отдел",
        "dismiss": "🚪 Ты уволен из состава",
        "blacklist": "⛔ Тебя внесли в чёрный список",
        "unblacklist": "✅ Тебя вынесли из чёрного списка",
        "grant": "🎖️ Тебя назначили на должность",
        "revoke": "📌 Тебя сняли с должности",
    }[action]
    notice.remove_field(0)  # The recipient already knows who they are.
    notice.set_field_at(0, name="Решение принял",
                        value=discord.utils.escape_markdown(actor.display_name), inline=False)
    notice.set_footer(text=BRAND + (f" • №{record}" if record else ""))
    try:
        await target.send(embed=notice, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        logging.info("Не удалось отправить ЛС участнику %s по записи %s", target.id, record)
        return False
    return True


async def reply(interaction, content):
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=True)
    else:
        await interaction.response.send_message(content, ephemeral=True)


class AuditClient(discord.Client):
    def __init__(self, config):
        super().__init__(intents=discord.Intents.default(),
                         allowed_mentions=discord.AllowedMentions.none())
        self.config = config
        self.tree = app_commands.CommandTree(self)
        self.lock = asyncio.Lock()
        self.expiry_task = None
        @app_commands.default_permissions(manage_guild=True)
        async def publish_command(interaction: discord.Interaction):
            await self.publish(interaction)

        self.tree.add_command(app_commands.Command(
            name="setup_kadro", description="Опубликовать панель кадрового аудита",
            callback=publish_command),
            guild=discord.Object(config.guild))

        @app_commands.default_permissions(manage_guild=True)
        async def publish_resignation_command(interaction: discord.Interaction):
            if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.manage_guild:
                return await reply(interaction, "Нужно право «Управление сервером».")
            if not isinstance(interaction.channel, discord.TextChannel):
                return await reply(interaction, "Используйте команду в текстовом канале.")
            card = embed("📄 РАПОРТ НА УВОЛЬНЕНИЕ")
            message = await interaction.channel.send(embed=card, view=ResignationPanel(self))
            await reply(interaction, f"✅ Панель опубликована. [Открыть]({message.jump_url})")

        self.tree.add_command(app_commands.Command(
            name="setup_resignation", description="Опубликовать отдельную панель рапорта на увольнение",
            callback=publish_resignation_command),
            guild=discord.Object(config.guild))

    async def setup_hook(self):
        with sqlite3.connect(self.config.database) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS journal (
                id INTEGER PRIMARY KEY, created TEXT NOT NULL, actor INTEGER NOT NULL,
                member INTEGER NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL,
                old_roles TEXT NOT NULL, new_roles TEXT NOT NULL, discord_message INTEGER
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS blacklist_expiry (
                member INTEGER PRIMARY KEY, expires INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS pending_resignations (
                message_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, member_id INTEGER NOT NULL
            )""")
            pending = db.execute("SELECT message_id, member_id FROM pending_resignations").fetchall()
        self.add_view(MainPanel(self))
        self.add_view(ResignationPanel(self))
        for message_id, member_id in pending:
            self.add_view(ResignationReviewView(self, member_id), message_id=message_id)
        await self.tree.sync(guild=discord.Object(self.config.guild))

    async def on_ready(self):
        logging.info("ПГО КАРАТЕЛИ подключён. Сервер %s", self.config.guild)
        if self.expiry_task is None or self.expiry_task.done():
            self.expiry_task = asyncio.create_task(self.expire_blacklist())

    async def expire_blacklist(self):
        conf = self.config
        while not self.is_closed():
            try:
                guild = self.get_guild(conf.guild)
                if guild is not None:
                    async with self.lock:
                        with sqlite3.connect(conf.database) as db:
                            due = db.execute("SELECT member FROM blacklist_expiry WHERE expires <= ?",
                                             (int(time.time()),)).fetchall()
                        for (member_id,) in due:
                            await self.expire_entry(guild, member_id)
            except Exception:
                logging.exception("Ошибка проверки сроков ЧС")
            await asyncio.sleep(60)

    async def expire_entry(self, guild, member_id):
        conf = self.config
        role = guild.get_role(conf.statuses["Чёрный список"])
        if role is None:
            return
        try:
            member = await guild.fetch_member(member_id)
            had_blacklist = role in member.roles
            if had_blacklist:
                dismissed = guild.get_role(conf.statuses["Уволен"])
                if dismissed is None:
                    logging.warning("Не найдена роль «Уволен» при снятии ЧС у %s", member_id)
                    return
                if dismissed not in member.roles:
                    await member.add_roles(dismissed, reason="Истёк срок чёрного списка")
                await member.remove_roles(role, reason="Истёк срок чёрного списка")
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logging.warning("Не удалось снять истёкший ЧС у %s, повторим позже", member_id)
            return
        else:
            if had_blacklist:
                new_nick = status_nick(conf, "unblacklist", member.display_name, member.name)
                try:
                    if new_nick != member.nick:
                        await member.edit(nick=new_nick, reason="Истёк срок чёрного списка")
                except discord.HTTPException:
                    logging.warning("ЧС снят, но не удалось изменить никнейм участника %s", member_id)
        with sqlite3.connect(conf.database) as db:
            db.execute("DELETE FROM blacklist_expiry WHERE member=?", (member_id,))
        if conf.blacklist_channel:
            try:
                card = embed(BLACKLIST_TITLES["unblacklist"])
                card.add_field(name="Участник", value=f"<@{member_id}> · `{member_id}`")
                card.add_field(name="Причина", value="Срок чёрного списка истёк.", inline=False)
                await self.channel(guild, blacklist_log_channel_id(conf)).send(embed=card)
            except (ValueError, discord.HTTPException):
                logging.warning("Не удалось опубликовать окончание ЧС у %s", member_id)

    def can_review(self, interaction, action=None):
        if interaction.guild_id != self.config.guild or not isinstance(interaction.user, discord.Member):
            return False
        actor_roles = {r.id for r in interaction.user.roles}
        # Основатель, Начальник семьи и Старший состав имеют доступ к рассмотрению рапортов.
        standard = bool({self.config.senior, self.config.chief, self.config.founder} & actor_roles)
        extra = can_grant_extra(self.config, actor_roles)
        department_head = department_head_unit(self.config, actor_roles) is not None
        if action == "grant":
            return extra or self.config.chief in actor_roles or department_head
        if action == "revoke":
            return extra or department_head
        return standard or extra or department_head

    def channel(self, guild, channel_id):
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or guild.me is None:
            raise ValueError("Канал панели или журнала не найден на сервере.")
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            raise ValueError("Бот должен видеть канал, отправлять сообщения и вставлять ссылки.")
        return channel

    async def publish(self, interaction: discord.Interaction):
        if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.manage_guild:
            return await reply(interaction, "Нужно право «Управление сервером».")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            guild = interaction.guild
            panel = self.channel(guild, self.config.panel)
            self.channel(guild, self.config.journal)
            if any(not guild.get_role(rid) for rid in (self.config.senior, self.config.chief, self.config.founder)):
                raise ValueError("Роль старшего состава, Начальника семьи или Основателя не найдена.")
            if not guild.me.guild_permissions.manage_roles:
                raise ValueError("Боту нужно право «Управлять ролями».")
            for group in (self.config.ranks, self.config.departments, self.config.statuses, self.config.extra_roles):
                for name, value in group.items():
                    for role_id in value if isinstance(value, tuple) else (value,):
                        role = guild.get_role(role_id)
                        if not role or not role.is_assignable():
                            raise ValueError(f"Роль «{name}» (ID {role_id}) не найдена или недоступна боту.")
            message = await panel.send(embed=embed(
                f"{BRAND} | КАДРОВЫЙ АУДИТ",
                "Нажмите **«Подать аудит»**, чтобы открыть личное меню кадровых действий.\n\n"
                "🤝 **Принять** оформляет стажёра в ОЛС и снимает «Уволен».\n"
                "📈 **Повышение** и 📉 **Понижение** меняют звание, сохраняя отдел.\n"
                "🔄 **Перевод** меняет отдел, сохраняя звание.\n"
                "🚪 **Уволить** снимает обычные роли и выдаёт «Уволен».\n"
                "⛔ **Занести в чёрный список** выдаёт «Уволен» и «Чёрный список».\n"
                "✅ **Вынести из чёрного списка** снимает ЧС и оставляет «Уволен».\n\n"
                "🎖️ **Назначить на должность**: заместителя отдела назначает начальник своего отдела, заместителя семьи — Начальник семьи; остальные назначения — Основатель и Заместитель основателя.\n"
                 "📌 **Снять с должности**: начальник отдела может снять заместителя своего отдела; остальные должности — Основатель и Заместитель основателя.\n\n"
                "🔒 Остальные действия доступны старшему составу и Начальнику семьи. "
                "Роль «Заместитель основателя» может выдать или снять только Начальник семьи."),
                view=MainPanel(self))
            await reply(interaction, f"✅ Панель опубликована. [Открыть]({message.jump_url})")
        except (ValueError, discord.HTTPException) as exc:
            logging.warning("Не удалось опубликовать панель: %s", exc)
            await reply(interaction, str(exc) if isinstance(exc, ValueError)
                        else "Не удалось опубликовать панель. Проверьте права бота и логи.")

    async def execute(self, interaction, action, member_id, destination, reason, department=None, name=None, days=None):
        if not self.can_review(interaction, action):
            return await reply(interaction, "У вас нет доступа к этому действию.")
        if member_id == interaction.user.id:
            return await reply(interaction, "Нельзя проводить кадровое действие над собой.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        conf = self.config
        is_blacklist_action = action in BLACKLIST_TITLES
        async with self.lock:
            try:
                channel = self.channel(guild, action_log_channel_id(conf, action))
                expires = int(time.time()) + days * 86400 if action == "blacklist" and days is not None else None
                target = await guild.fetch_member(member_id)
                actor = await guild.fetch_member(interaction.user.id)
                if target.bot or target.id == guild.owner_id or target.top_role >= guild.me.top_role:
                    raise ValueError("Бот не может менять роли этого участника из-за иерархии Discord.")
                if actor.id != guild.owner_id and target.top_role >= actor.top_role:
                    raise ValueError("Нельзя менять роли участника с равной или более высокой ролью.")
                if not guild.me.guild_permissions.manage_roles:
                    raise ValueError("Боту не хватает права «Управлять ролями».")
                current = {r.id for r in target.roles if not r.is_default()}
                require_authorization(conf, {r.id for r in actor.roles}, current, action, destination)
                new = plan_roles(conf, current, action, destination, department,
                                 managed_roles={r.id for r in target.roles if r.managed},
                                 base_role=family_role_id(conf, guild.roles) if action in ("hire", "dismiss") else None,
                                 trainee_department_roles=trainee_department_role_ids(conf, guild.roles)
                                 if action in ("grant", "revoke", "promote", "demote") else ())
                new_nick = None
                old_display_name = target.display_name
                if action == "grant":
                    if destination != conf.position_selectors.get("Заместитель начальника семьи"):
                        department = member_department(conf, current)
                    else:
                        department = "Семья"
                    if not guild.me.guild_permissions.manage_nicknames:
                        raise ValueError("Боту не хватает права «Управлять никнеймами».")
                    new_nick = appointment_nick(conf, destination, department, name or "")
                    if new == current and new_nick == target.nick:
                        raise ValueError("Участник уже на этой должности, никнейм совпадает.")
                elif action == "revoke":
                    revoke_unit = revoke_department(conf, current, old_display_name)
                    candidate = revoked_nick(conf, revoke_unit, old_display_name, target.name)
                    if candidate != target.nick:
                        if not guild.me.guild_permissions.manage_nicknames:
                            raise ValueError("Боту не хватает права «Управлять никнеймами» для смены приставки.")
                        new_nick = candidate
                elif action == "hire":
                    candidate = status_nick(conf, action, old_display_name, target.name)
                    if candidate != target.nick:
                        if not guild.me.guild_permissions.manage_nicknames:
                            raise ValueError("Боту не хватает права «Управлять никнеймами», чтобы поставить приставку стажёра.")
                        new_nick = candidate
                elif action == "transfer":
                    old_unit = member_department(conf, current)
                    candidate = transfer_nick(conf, old_unit, destination, old_display_name, target.name, current)
                    if candidate != target.nick:
                        if not guild.me.guild_permissions.manage_nicknames:
                            raise ValueError("Боту не хватает права «Управлять никнеймами» для перевода.")
                        new_nick = candidate
                elif action in STATUS_ACTIONS:
                    candidate = status_nick(conf, action, old_display_name, target.name)
                    if candidate != target.nick:
                        if not guild.me.guild_permissions.manage_nicknames:
                            raise ValueError("Боту не хватает права «Управлять никнеймами» для изменения статуса.")
                        new_nick = candidate
                    elif new == current:
                        raise ValueError("Этот статус уже установлен, никнейм совпадает.")
                changed = [guild.get_role(rid) for rid in current ^ new]
                if any(r is None or not r.is_assignable()
                       or (actor.id != guild.owner_id and r >= actor.top_role) for r in changed):
                    raise ValueError("Бот или кадровик не может управлять одной из этих ролей.")
                before = [r for r in target.roles if r.id in current - new]
                after = [r for r in guild.roles if r.id in new - current]
                audit_reason = f"ПГО КАРАТЕЛИ: {ACTIONS[action][1]} / {actor.id}"
                changes = {"roles": [r for r in guild.roles if r.id in new]} if new != current else {}
                if new_nick is not None:
                    changes["nick"] = new_nick
                await target.edit(**changes, reason=audit_reason)
            except (ValueError, discord.HTTPException) as exc:
                logging.warning("Кадровое действие не подтверждено: %s", exc)
                return await reply(interaction, str(exc) if isinstance(exc, ValueError)
                                   else "Discord не подтвердил изменение. Проверьте роли участника и права бота.")

            def names(roles):
                lines = []
                size = 0
                for role in roles:
                    line = f"• {role.mention}"
                    if size + len(line) + 1 > 1022:
                        lines.append("…")
                        break
                    lines.append(line)
                    size += len(line) + 1
                return "\n".join(lines) or "—"

            mark, label = ACTIONS[action]
            title = {"hire": "🤝 Принят на службу", "transfer": "🔄 Переведён в другой отдел",
                     "grant": "🎖️ Назначен на должность", "revoke": "📌 Снят с должности"}
            card = embed(title.get(action, BLACKLIST_TITLES.get(action, f"{mark} {label.upper()}")))
            card.add_field(name="Участник", value=f"{target.mention}\nID: `{target.id}`")
            card.add_field(name="Кадровик", value=f"{actor.mention}\n{discord.utils.escape_markdown(actor.display_name)}")
            fields = {
                "hire": ("Снятые роли", "Итоговый статус"),
                "promote": ("Было звание", "Стало звание"),
                "demote": ("Было звание", "Стало звание"),
                "transfer": ("Снятые роли", "Итоговый статус"),
                "dismiss": ("Снятые роли", "Итоговый статус"),
                "blacklist": ("Снятые роли", "Итоговый статус"),
                "unblacklist": ("Снятая роль", "Результат"),
                "grant": ("Снятые роли", "Должность"),
                "revoke": ("Снятые роли", "Итоговый статус"),
            }
            previous, updated = fields[action]
            rank_change = action in ("promote", "demote")
            if rank_change:
                rank_ids = set(conf.ranks.values())
                card.add_field(name=previous, value=names(r for r in before if r.id in rank_ids), inline=False)
            else:
                card.add_field(name=previous, value=names(before), inline=False)
            outcome = ("Принят на службу · Стажёр ОЛС" if action == "hire" else
                       "Снят с должности" if action == "revoke" else
                       f"Переведён · {department_tag(conf, destination)}" if action == "transfer" else
                       f"Исключён из чёрного списка. Роль <@&{conf.statuses['Уволен']}> остаётся." if action == "unblacklist" else
                       f"<@&{conf.statuses['Уволен']}>, <@&{conf.statuses['Чёрный список']}>" if action == "blacklist" else
                       f"<@&{conf.statuses[STATUS_ACTIONS[action]]}>" if action in STATUS_ACTIONS else
                       guild.get_role(destination).mention if action in ("promote", "demote") else names(after))
            card.add_field(name=updated, value=outcome, inline=False)
            if rank_change:
                if any(r.id not in rank_ids for r in before):
                    card.add_field(name="Снятые роли", value=names(r for r in before if r.id not in rank_ids), inline=False)
                if any(r.id not in rank_ids for r in after):
                    card.add_field(name="Выданные роли", value=names(r for r in after if r.id not in rank_ids), inline=False)
            if action == "transfer":
                card.add_field(name="Отдел", value=f"{old_unit} → {destination}", inline=False)
                card.add_field(name="Выданные роли", value=names(after), inline=False)
            if action in ("grant", "hire"):
                card.add_field(name="Отдел", value=HIRE_DEPARTMENT if action == "hire" else department, inline=False)
                card.add_field(name="Выданные роли", value=names(after), inline=False)
            if (action == "grant" and destination == conf.position_selectors.get("Начальник отдела")
                    and conf.department_head_rank is not None):
                card.add_field(name="Итоговое звание", value=f"<@&{conf.department_head_rank}>", inline=False)
            if action == "revoke":
                card.add_field(name="Отдел", value=revoke_unit, inline=False)
                card.add_field(name="Итоговое звание", value=guild.get_role(conf.revoke_rank).mention, inline=False)
            if new_nick is not None:
                card.add_field(name="Никнейм", value=f"{discord.utils.escape_markdown(old_display_name)} → "
                               f"{discord.utils.escape_markdown(new_nick)}", inline=False)
            card.add_field(name="Причина", value=reason, inline=False)
            if action == "blacklist":
                term = f"{days} дн. · до <t:{expires}:f>" if expires else "Бессрочно"
                card.add_field(name="Срок", value=term, inline=False)
            record = None
            expiry_saved = True
            if action in ("blacklist", "unblacklist"):
                try:
                    with sqlite3.connect(conf.database) as db:
                        if expires is None:
                            db.execute("DELETE FROM blacklist_expiry WHERE member=?", (member_id,))
                        else:
                            db.execute("INSERT OR REPLACE INTO blacklist_expiry VALUES (?, ?)", (member_id, expires))
                except sqlite3.Error:
                    logging.exception("Не удалось сохранить срок ЧС")
                    expiry_saved = False
            try:
                with sqlite3.connect(conf.database) as db:
                    record = db.execute(
                        """INSERT INTO journal(created, actor, member, action, reason, old_roles, new_roles)
                           VALUES(?, ?, ?, ?, ?, ?, ?)""",
                        (discord.utils.utcnow().isoformat(), actor.id, target.id, action,
                         reason, json.dumps(sorted(current)), json.dumps(sorted(new)))).lastrowid
                card.set_footer(text=f"{BRAND} • Кадровое действие №{record}")
            except sqlite3.Error:
                logging.exception("Не удалось сохранить кадровую запись")
            log = None
            try:
                log = await channel.send(embed=card, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                logging.exception("Роли изменены, но журнал Discord недоступен")
            if record and log:
                try:
                    with sqlite3.connect(conf.database) as db:
                        db.execute("UPDATE journal SET discord_message=? WHERE id=?", (log.id, record))
                except sqlite3.Error:
                    logging.exception("Не сохранён ID сообщения аудита")
            dm_sent = await send_personal_notice(target, actor, card, action, record)
            if log:
                label = "Запись в канале ЧС" if is_blacklist_action else "Запись в журнале"
                result = f"✅ Готово. [{label}]({log.jump_url})"
            else:
                backup = f" Запись №{record} сохранена в базе." if record else " Сохранить запись в базе также не удалось."
                label = "канал ЧС" if is_blacklist_action else "канал аудита"
                result = f"⚠️ Действие выполнено, но запись в {label} не отправилась." + backup
            result += "\n📩 Личное сообщение отправлено." if dm_sent else "\n⚠️ Не удалось отправить ЛС участнику."
            if not expiry_saved:
                result += "\n⚠️ Срок ЧС не сохранён. Проверьте базу и снимите ЧС вручную при необходимости."
            await reply(interaction, result)



class ResignationPanel(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Подать рапорт", emoji="📄", style=discord.ButtonStyle.danger,
                       custom_id="pgo:resignation:open")
    async def open_form(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.user, discord.Member):
            return await reply(interaction, "Подать рапорт можно только на сервере.")
        base_role = self.bot.config.extra_roles.get("Сотрудник семьи")
        if base_role is None or base_role not in {r.id for r in interaction.user.roles}:
            return await reply(interaction, "Подать рапорт могут только участники с ролью «Сотрудник семьи».")
        await interaction.response.send_modal(ResignationReasonForm(self.bot))


class ResignationReasonForm(discord.ui.Modal, title="Рапорт на увольнение"):
    reason = discord.ui.TextInput(label="Причина увольнения", style=discord.TextStyle.paragraph,
                                  min_length=3, max_length=700, required=True)

    def __init__(self, bot):
        super().__init__(timeout=300)
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        member = interaction.user
        if not isinstance(member, discord.Member):
            return await reply(interaction, "Форма доступна только на сервере.")
        conf = self.bot.config
        base_role = conf.extra_roles.get("Сотрудник семьи")
        if base_role is None or base_role not in {r.id for r in member.roles}:
            return await reply(interaction, "Подать рапорт могут только участники с ролью «Сотрудник семьи».")
        member_role_ids = {r.id for r in member.roles}
        # Роль «Основатель» хранится отдельно от обычных званий в founder_role_id.
        if conf.founder in member_role_ids:
            rank = "Основатель"
            rank_id = conf.founder
        else:
            rank = next((name for name, rid in conf.ranks.items() if rid in member_role_ids), "Не определено")
            rank_id = conf.ranks.get(rank)
        rank_text = f"<@&{rank_id}>" if rank_id else discord.utils.escape_markdown(rank)
        # Имя берём из серверного никнейма, убирая служебные приставки и статусы.
        member_full_name = clean_member_name(conf, member.display_name) or member.display_name or member.name
        member_full_name = discord.utils.escape_markdown(member_full_name)
        now = discord.utils.utcnow().astimezone(timezone(timedelta(hours=3)))
        date_text = now.strftime("%d.%m.%Y")
        reason = self.reason.value.strip()
        if not reason:
            return await reply(interaction, "Укажите причину увольнения.")
        card = discord.Embed(
            title="📄 РАПОРТ НА УВОЛЬНЕНИЕ",
            description=(
                "**Начальнику семьи «Каратели»**\n"
                f"Я, **{member_full_name}**, находящийся в специальном звании **«{discord.utils.escape_markdown(rank)}»**, "
                "прошу Вас освободить меня от занимаемой должности и уволить из состава семьи "
                f"**ПГО «КАРАТЕЛИ»** по причине: **{discord.utils.escape_markdown(reason)}**."
            ), color=COLOR, timestamp=discord.utils.utcnow())
        card.add_field(name="👤 Заявитель", value=f"{member_full_name}\n<@{member.id}>", inline=True)
        card.add_field(name="🎖️ Текущее звание", value=rank_text, inline=True)
        card.add_field(name="📝 Причина увольнения", value=discord.utils.escape_markdown(reason), inline=False)
        card.add_field(
            name="📋 Обязательства",
            value="Обязуюсь передать все дела и имущество, находящиеся в моём распоряжении, "
                  "а также выполнить необходимые процедуры при увольнении.", inline=False)
        card.add_field(name="📅 Дата", value=date_text, inline=True)
        card.add_field(name="✍️ Подпись", value=f"<@{member.id}>", inline=True)
        card.add_field(name="👔 Адресат", value=f"<@&{conf.chief}>", inline=False)
        card.set_footer(text=f"{BRAND} • Ожидает рассмотрения")
        if conf.resignation_channel is None:
            return await reply(interaction, "Канал рапортов на увольнение ещё не настроен. Укажите resignation_channel_id в config.json.")
        review = ResignationReviewView(self.bot, member.id)
        channel = self.bot.channel(interaction.guild, conf.resignation_channel)
        await channel.send(
            content=f"<@&{conf.senior}>",
            embed=card, view=review,
            allowed_mentions=discord.AllowedMentions(
                roles=[discord.Object(id=conf.senior), discord.Object(id=conf.chief)],
                users=[], everyone=False))
        await reply(interaction, "✅ Рапорт отправлен на рассмотрение старшему составу.")


class ResignationReviewView(discord.ui.View):
    def __init__(self, bot, member_id):
        super().__init__(timeout=None)
        self.bot = bot
        self.member_id = member_id
        self.add_item(discord.ui.Button(label="Одобрить", emoji="✅", style=discord.ButtonStyle.success,
                                        custom_id=f"pgo:resignation:approve:{member_id}"))
        self.add_item(discord.ui.Button(label="Отклонить", emoji="❌", style=discord.ButtonStyle.danger,
                                        custom_id=f"pgo:resignation:reject:{member_id}"))
        self.children[0].callback = self.approve
        self.children[1].callback = self.reject

    async def _authorized(self, interaction):
        return self.bot.can_review(interaction)

    async def approve(self, interaction: discord.Interaction):
        if not await self._authorized(interaction):
            return await reply(interaction, "Одобрять рапорты может только старший состав или Начальник семьи.")
        await interaction.response.send_modal(ResignationApproveForm(self.bot, self.member_id, interaction.message.id))

    async def reject(self, interaction: discord.Interaction):
        if not await self._authorized(interaction):
            return await reply(interaction, "Отклонять рапорты может только старший состав или Начальник семьи.")
        await interaction.response.send_modal(ResignationRejectForm(self.bot, self.member_id, interaction.message.id))


class ResignationApproveForm(discord.ui.Modal, title="Одобрение рапорта"):
    reason = discord.ui.TextInput(label="Причина одобрения", style=discord.TextStyle.paragraph,
                                  min_length=2, max_length=500, required=True)

    def __init__(self, bot, member_id, message_id):
        super().__init__(timeout=300)
        self.bot, self.member_id, self.message_id = bot, member_id, message_id

    async def on_submit(self, interaction: discord.Interaction):
        if not self.bot.can_review(interaction):
            return await reply(interaction, "У вас нет доступа к рассмотрению рапортов.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, conf = interaction.guild, self.bot.config
        try:
            member = await guild.fetch_member(self.member_id)
            dismissed = guild.get_role(conf.statuses["Уволен"])
            if dismissed is None or not dismissed.is_assignable():
                raise ValueError("Роль «Уволен» не найдена или недоступна боту.")
            removable = [r for r in member.roles if not r.is_default() and not r.managed and r != dismissed]
            removed_role_names = [r.name for r in removable]
            await member.remove_roles(*removable, reason=f"Увольнение одобрено: {interaction.user}")
            await member.add_roles(dismissed, reason=f"Увольнение одобрено: {interaction.user}")
            base = clean_member_name(conf, member.display_name) or member.name
            new_nick = f"[УВОЛЕН] {base}"[:32]
            await member.edit(nick=new_nick, reason="Рапорт на увольнение одобрен")
            msg = await interaction.channel.fetch_message(self.message_id)
            card = discord.Embed.from_dict(msg.embeds[0].to_dict())
            card.title = "✅ РАПОРТ НА УВОЛЬНЕНИЕ — ОДОБРЕНО"
            card.color = 0x27864A
            card.add_field(name="Причина одобрения", value=discord.utils.escape_markdown(self.reason.value.strip()), inline=False)
            card.add_field(name="Рассмотрел", value=f"<@{interaction.user.id}>", inline=False)
            card.set_footer(text=f"{BRAND} • Одобрено")
            await msg.edit(embed=card, view=None)
            with sqlite3.connect(conf.database) as db:
                db.execute("DELETE FROM pending_resignations WHERE message_id=?", (msg.id,))
            await reply(interaction, "✅ Рапорт одобрен, роли и ник участника обновлены.")
            try:
                actor_name = clean_member_name(conf, interaction.user.display_name) or interaction.user.display_name
                actor_name = discord.utils.escape_markdown(actor_name)
                removed_list = "\n".join(f"• {discord.utils.escape_markdown(name)}" for name in removed_role_names)
                if not removed_list:
                    removed_list = "• Снимаемых ролей не было"
                notice = discord.Embed(
                    title="🚪 Вы уволены из ПГО «КАРАТЕЛИ»",
                    description=(
                        f"Вас уволил: **{actor_name}**.\n\n"
                        "**Снятые роли:**\n" + removed_list +
                        "\n\nВам присвоен статус **«Уволен»**."
                    ),
                    color=0xB83232,
                    timestamp=discord.utils.utcnow(),
                )
                notice.set_footer(text=BRAND)
                await member.send(embed=notice)
            except discord.HTTPException:
                pass
        except (discord.NotFound, discord.HTTPException, ValueError) as exc:
            await reply(interaction, f"Не удалось завершить увольнение: {exc}")


class ResignationRejectForm(discord.ui.Modal, title="Отклонение рапорта"):
    reason = discord.ui.TextInput(label="Причина отказа", style=discord.TextStyle.paragraph,
                                  min_length=2, max_length=500, required=True)

    def __init__(self, bot, member_id, message_id):
        super().__init__(timeout=300)
        self.bot, self.member_id, self.message_id = bot, member_id, message_id

    async def on_submit(self, interaction: discord.Interaction):
        if not self.bot.can_review(interaction):
            return await reply(interaction, "У вас нет доступа к рассмотрению рапортов.")
        card = discord.Embed.from_dict(interaction.message.embeds[0].to_dict()) if interaction.message and interaction.message.embeds else None
        try:
            msg = await interaction.channel.fetch_message(self.message_id)
            card = discord.Embed.from_dict(msg.embeds[0].to_dict())
            card.title = "❌ РАПОРТ НА УВОЛЬНЕНИЕ — ОТКЛОНЁН"
            card.color = 0xB83232
            card.add_field(name="Рассмотрел", value=f"<@{interaction.user.id}>", inline=False)
            card.add_field(name="Причина отказа", value=discord.utils.escape_markdown(self.reason.value.strip()), inline=False)
            card.set_footer(text=f"{BRAND} • Отклонено")
            await msg.edit(embed=card, view=None)
            with sqlite3.connect(self.bot.config.database) as db:
                db.execute("DELETE FROM pending_resignations WHERE message_id=?", (msg.id,))
            try:
                member = await interaction.guild.fetch_member(self.member_id)
                await member.send(f"Ваш рапорт на увольнение отклонён. Причина: {self.reason.value.strip()}")
            except discord.HTTPException:
                pass
            await reply(interaction, "❌ Рапорт отклонён.")
        except (discord.NotFound, discord.HTTPException) as exc:
            await reply(interaction, f"Не удалось обновить рапорт: {exc}")


class StaffView(discord.ui.View):
    def __init__(self, bot, *, timeout=300):
        super().__init__(timeout=timeout)
        self.bot = bot

    async def interaction_check(self, interaction):
        if self.bot.can_review(interaction, getattr(self, "action", None)):
            return True
        await reply(interaction, "У вас нет доступа к этому действию.")
        return False


class MainPanel(StaffView):
    def __init__(self, bot):
        super().__init__(bot, timeout=None)

    @discord.ui.button(label="Подать аудит", emoji="📋", style=discord.ButtonStyle.danger,
                       custom_id="pgo:kadro:submit_audit")
    async def open_audit(self, interaction, button):
        await interaction.response.send_message(
            "**📋 Подача кадрового аудита**\nВыберите действие из списка.",
            view=ActionMenu(self.bot, interaction), ephemeral=True)


class ActionMenu(StaffView):
    def __init__(self, bot, interaction):
        super().__init__(bot)
        menu = discord.ui.Select(
            placeholder="Выберите кадровое действие",
            options=[discord.SelectOption(label=label, value=action, emoji=emoji)
                     for action, (emoji, label) in ACTIONS.items()
                     if bot.can_review(interaction, action)])

        async def callback(interaction):
            action = menu.values[0]
            if not bot.can_review(interaction, action):
                return await reply(interaction, "У вас нет доступа к этому действию.")
            await interaction.response.edit_message(
                content=f"**{ACTIONS[action][1]}** · выберите участника.",
                view=MemberStep(bot, action))
        menu.callback = callback
        self.add_item(menu)


class MemberStep(StaffView):
    def __init__(self, bot, action):
        super().__init__(bot)
        self.action = action

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Выберите участника")
    async def member(self, interaction, menu):
        member = menu.values[0]
        if self.action == "dismiss":
            if not isinstance(member, discord.Member) or interaction.guild is None:
                return await reply(interaction, "Выберите участника этого сервера.")
            config = self.bot.config
            try:
                require_dismissible(config, {role.id for role in member.roles},
                                    family_role_id(config, interaction.guild.roles))
            except ValueError as exc:
                return await reply(interaction, str(exc))
        if self.action == "hire":
            if not isinstance(member, discord.Member) or interaction.guild is None or member.bot:
                return await reply(interaction, "Выберите участника этого сервера, а не бота.")
            config = self.bot.config
            try:
                plan_roles(config, {role.id for role in member.roles}, "hire", None,
                           base_role=family_role_id(config, interaction.guild.roles))
            except ValueError as exc:
                return await reply(interaction, str(exc))
        if self.action == "blacklist":
            return await interaction.response.send_modal(BlacklistForm(self.bot, member.id))
        if self.action == "revoke":
            if not isinstance(member, discord.Member) or member.bot:
                return await reply(interaction, "Выберите участника этого сервера, а не бота.")
            try:
                plan_roles(self.bot.config, {role.id for role in member.roles}, "revoke", None)
            except ValueError as exc:
                return await reply(interaction, str(exc))
        if self.action in STATUS_ACTIONS or self.action in ("hire", "revoke"):
            return await interaction.response.send_modal(
                ReasonForm(self.bot, self.action, member.id, None))
        await interaction.response.edit_message(
            content=f"Участник {member.mention}. " + (
                "Выберите должность." if self.action == "grant" else "Выберите итоговую роль."),
            view=RoleStep(self.bot, self.action, member.id, {r.id for r in interaction.user.roles},
                          clean_member_name(self.bot.config, member.display_name) or member.name))


class RoleStep(StaffView):
    def __init__(self, bot, action, member_id, actor_roles, name=""):
        super().__init__(bot)
        self.action = action
        conf = bot.config
        roles = {"transfer": conf.departments,
                 "grant": conf.position_selectors}.get(action, conf.ranks)
        if action == "grant" and not can_grant_extra(conf, actor_roles) and conf.chief not in actor_roles:
            # Department heads may appoint only the deputy position, never family leadership.
            roles = {name: role for name, role in conf.position_selectors.items()
                     if name == "Зам. начальника отдела"}
        menu = discord.ui.Select(placeholder="Выберите должность" if action == "grant" else
                                 "Выберите итоговую роль", options=[
            discord.SelectOption(label=name, value=name if action == "transfer" else str(role))
            for name, role in roles.items()
            if role != conf.ranks[PROTECTED_RANK] or conf.chief in actor_roles
        ])

        async def callback(interaction):
            destination = menu.values[0] if action == "transfer" else int(menu.values[0])
            if action == "grant":
                return await interaction.response.send_modal(
                    AppointmentForm(bot, member_id, destination, None, name))
            await interaction.response.send_modal(ReasonForm(bot, action, member_id, destination))
        menu.callback = callback
        self.add_item(menu)


class AppointmentForm(discord.ui.Modal, title="Назначение на должность"):
    name = discord.ui.TextInput(label="Имя и фамилия без приставки", max_length=32)
    reason = discord.ui.TextInput(label="Причина назначения", max_length=700,
                                 style=discord.TextStyle.paragraph)

    def __init__(self, bot, member_id, destination, department, name):
        super().__init__(timeout=300)
        self.bot, self.member_id = bot, member_id
        self.destination, self.department = destination, department
        self.name.default = name[:32]

    async def on_submit(self, interaction):
        reason = self.reason.value.strip()
        if not reason:
            return await reply(interaction, "Укажите причину назначения.")
        await self.bot.execute(interaction, "grant", self.member_id, self.destination, reason,
                               department=self.department, name=self.name.value)


class BlacklistForm(discord.ui.Modal, title="Занесение в чёрный список"):
    duration = discord.ui.TextInput(label="Срок в днях или «бессрочно»", max_length=12)
    reason = discord.ui.TextInput(label="Причина", max_length=700, style=discord.TextStyle.paragraph)

    def __init__(self, bot, member_id):
        super().__init__(timeout=300)
        self.bot, self.member_id = bot, member_id

    async def on_submit(self, interaction):
        try:
            days = blacklist_days(self.duration.value)
            reason = self.reason.value.strip()
            if not reason:
                raise ValueError("Укажите причину.")
        except ValueError as exc:
            return await reply(interaction, str(exc))
        await self.bot.execute(interaction, "blacklist", self.member_id, None, reason, days=days)


class ReasonForm(discord.ui.Modal, title="Подтверждение кадрового действия"):
    reason = discord.ui.TextInput(label="Причина", max_length=700, required=True,
                                  style=discord.TextStyle.paragraph)

    def __init__(self, bot, action, member_id, destination):
        super().__init__(timeout=300)
        self.bot, self.action, self.member_id, self.destination = bot, action, member_id, destination

    async def on_submit(self, interaction):
        reason = self.reason.value.strip()
        if not reason:
            return await reply(interaction, "Укажите причину.")
        await self.bot.execute(interaction, self.action, self.member_id, self.destination, reason)

    async def on_error(self, interaction, error):
        logging.error("Кадровая форма: %s", error, exc_info=error)
        await reply(interaction, "Не удалось завершить обработку. Проверьте журнал и роли участника.")


if __name__ == "__main__":
    load_dotenv()
    token = (os.getenv("BOT_TOKEN") or os.getenv("DISCORD_TOKEN") or "").strip()
    if not token:
        raise SystemExit("Укажите BOT_TOKEN в настройках хостинга.")
    try:
        cfg = Config.load(os.getenv("KADRO_CONFIG") or Path(__file__).resolve().with_name("config.json"))
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise SystemExit(f"Заполните config.json по образцу. {error}") from error
    AuditClient(cfg).run(token)
