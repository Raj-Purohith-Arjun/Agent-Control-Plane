"""Create, list and revoke organization API keys in the Redis at REDIS_URL."""

import argparse
import asyncio
import os
import sys

from api.org_keys import OrgKeyStore
from contracts._types import SafeId
from pydantic import TypeAdapter, ValidationError
from redis.asyncio import Redis, from_url


def _org_id(value: str) -> str:
    try:
        return TypeAdapter(SafeId).validate_python(value)
    except ValidationError:
        raise argparse.ArgumentTypeError(
            "must be 1-64 letters, digits, '-' or '_'"
        ) from None


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="org_key.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("create", "print a new key; it cannot be shown again"),
        ("list", "show key ids and dates, never the keys"),
        ("revoke", "stop a key from working"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--org", required=True, type=_org_id)
        if name == "revoke":
            command.add_argument("--key-id", required=True, help="from `list`")
    return parser.parse_args(argv)


async def run(argv: list[str], redis: Redis) -> int:
    args = _parse(argv)
    store = OrgKeyStore(redis)
    if args.command == "create":
        key, record = await store.create(args.org)
        # Only the key goes to stdout, so it can be piped to a secret store.
        print(
            f"{record.key_id}: save this key now, it is not shown again",
            file=sys.stderr,
        )
        print(key)
    elif args.command == "list":
        for record in await store.list_keys(args.org):
            state = (
                f"revoked {record.revoked_at.isoformat()}"
                if record.revoked_at
                else "active"
            )
            print(f"{record.key_id}  created {record.created_at.isoformat()}  {state}")
    elif await store.revoke(args.org, args.key_id):
        print("revoked")
    else:
        # The value is not echoed: it may be a whole key pasted by mistake.
        print("no such key id in this organization; see `list`", file=sys.stderr)
        return 1
    return 0


async def _main() -> int:
    url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    redis = from_url(url, decode_responses=True)
    try:
        return await run(sys.argv[1:], redis)
    finally:
        await redis.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
