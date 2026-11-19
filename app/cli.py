"""Operator commands: `logmind <command>`.

generate-key    print a new CREDENTIALS_ENCRYPTION_KEYS entry
create-admin    create the first organization and its owner (prompts for the password)
link-code       print a one-time Telegram link code for a user
healthcheck     exit 0 if the given component is healthy (used by container health checks)
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
import uuid

import httpx2

from app.core.config import get_settings
from app.core.crypto import generate_key
from app.core.errors import AppError
from app.core.runtime import Runtime
from app.models.enums import UserRole
from app.repositories.users import UserRepository
from app.services.actor import Actor
from app.services.users import TelegramLinkService, bootstrap_owner

_MIN_PASSWORD = 12


def _read_password() -> str:
    password = os.environ.get("LOGMIND_ADMIN_PASSWORD") or getpass.getpass(
        "Owner password (min 12 chars): "
    )
    if len(password) < _MIN_PASSWORD:
        raise SystemExit("The password must be at least 12 characters.")
    return password


async def _create_admin(args: argparse.Namespace) -> None:
    password = _read_password()
    runtime = Runtime.create(get_settings())
    try:
        async with runtime.session_factory() as session:
            owner = await bootstrap_owner(
                session,
                organization_name=args.org_name,
                organization_slug=args.org_slug,
                email=args.email,
                display_name=args.name,
                password=password,
            )
            await session.commit()
            print(f"Created owner {owner.email} (id {owner.id}) in organization '{args.org_slug}'.")
            if args.telegram_link:
                code, expires_at = await TelegramLinkService(
                    session, runtime.redis, runtime.settings
                ).create_code(
                    Actor(
                        user_id=owner.id, organization_id=owner.organization_id, role=UserRole.OWNER
                    ),
                    owner.id,
                )
                await session.commit()
                print(
                    f"Telegram link code: {code} (send '/start {code}' to the bot before"
                    f" {expires_at:%H:%M} UTC)"
                )
    finally:
        await runtime.close()


async def _link_code(args: argparse.Namespace) -> None:
    runtime = Runtime.create(get_settings())
    try:
        async with runtime.session_factory() as session:
            user = await UserRepository(session).get_by_email(args.email)
            if user is None:
                raise SystemExit("No user with that email.")
            code, expires_at = await TelegramLinkService(
                session, runtime.redis, runtime.settings
            ).create_code(Actor.from_user(user), user.id)
            await session.commit()
            print(
                f"{code}  (expires {expires_at:%Y-%m-%d %H:%M} UTC; send '/start {code}' to"
                " the bot)"
            )
    finally:
        await runtime.close()


async def _healthcheck(args: argparse.Namespace) -> None:
    settings = get_settings()
    if args.component == "api":
        async with httpx2.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.get(f"http://127.0.0.1:{args.port}/health/ready")
        if response.status_code != 200:
            raise SystemExit(1)
        return
    runtime = Runtime.create(settings)
    try:
        # The bot refreshes a heartbeat key; arq refreshes its health-check key while alive.
        key = "logmind:bot:heartbeat" if args.component == "bot" else "arq:queue:health-check"
        if not await runtime.redis.exists(key):
            raise SystemExit(1)
    finally:
        await runtime.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="logmind", description="LogMind operator commands")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("generate-key", help="print a new encryption key entry")

    admin = commands.add_parser("create-admin", help="create the first organization and owner")
    admin.add_argument("--org-name", required=True)
    admin.add_argument("--org-slug", required=True)
    admin.add_argument("--email", required=True)
    admin.add_argument("--name", default="Owner")
    admin.add_argument(
        "--telegram-link", action="store_true", help="also print a Telegram link code"
    )

    link = commands.add_parser("link-code", help="print a Telegram link code for a user")
    link.add_argument("--email", required=True)

    health = commands.add_parser(
        "healthcheck", help="check a component (for container health checks)"
    )
    health.add_argument("component", choices=["api", "bot", "worker"])
    health.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)
    if args.command == "generate-key":
        print(f"{uuid.uuid4().hex[:8]}:{generate_key()}")
        return
    handlers = {"create-admin": _create_admin, "link-code": _link_code, "healthcheck": _healthcheck}
    try:
        asyncio.run(handlers[args.command](args))
    except AppError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
