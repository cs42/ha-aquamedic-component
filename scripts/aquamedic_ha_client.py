#!/usr/bin/env python3
"""CLI explorer for Aqua Medic / Gizwits devices using the HA integration client.

Runs outside Home Assistant but uses the same AquaMedicClient code path as the
config flow (AEP + Gateway, legacy fallback).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import sys
from pathlib import Path

import aiohttp

# Project root on sys.path (same as pytest pythonpath)
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from custom_components.aquamedic.client import (  # noqa: E402
    AquaMedicAuthError,
    AquaMedicClient,
    AquaMedicConnectionError,
)
from custom_components.aquamedic.const import (  # noqa: E402
    GIZWITS_REGIONS,
    SIM_DEFAULT_HOST,
)
from custom_components.aquamedic.labels import (  # noqa: E402
    translate_attr_name,
    translate_attr_value,
)

# ── ANSI color helpers ────────────────────────────────────────────────────────
RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
CYAN = "\033[96m"
DIM = "\033[2m"
MAGENTA = "\033[95m"

AUTO_TRY_ORDER = ["eu", "us", "cn"]


def ok(msg: str) -> None:
    print(f"{GREEN}✅ {msg}{RESET}")


def warn(msg: str) -> None:
    print(f"{YELLOW}⚠️  {msg}{RESET}")


def err(msg: str) -> None:
    print(f"{RED}❌ {msg}{RESET}")


def info(msg: str) -> None:
    print(f"{CYAN}🔎 {msg}{RESET}")


def step(msg: str) -> None:
    print(f"{BOLD}{msg}{RESET}")


def save_datapoints(device: dict, schema: dict, output_dir: str) -> None:
    """Save the raw datapoint schema to a JSON file in output_dir."""
    os.makedirs(output_dir, exist_ok=True)

    name = device.get("dev_alias") or device.get("product_name") or "unknown"
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    product_key = device.get("product_key", "unknown")
    filename = f"{safe_name}_{product_key}.json"
    filepath = os.path.join(output_dir, filename)

    payload = {
        "device": {
            "dev_alias": device.get("dev_alias"),
            "product_name": device.get("product_name"),
            "did": device.get("did"),
            "product_key": product_key,
            "is_online": device.get("is_online"),
        },
        "datapoints": schema,
    }

    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=4, ensure_ascii=False)

    ok(f"Datapoints saved -> {filepath}")


def describe_datapoint(dp: dict) -> str:
    """Return a human-readable one-liner for a single datapoint."""
    name = dp.get("name", "?")
    display = dp.get("display_name", name)
    rw_raw = dp.get("rw", "?")
    rw = "R/W" if rw_raw == "rw" else ("R" if rw_raw == "ro" else "W")
    dp_type = dp.get("type", "?")
    unit = dp.get("unit", "")

    extra = ""
    if dp_type == "enum":
        extra = f"  values: {dp.get('enum', [])}"
    elif dp_type in ("uint8", "uint16", "uint32", "int8", "int16", "int32"):
        lo, hi = dp.get("min", "?"), dp.get("max", "?")
        extra = f"  range: {lo}-{hi}{(' ' + unit) if unit else ''}"
    elif dp_type == "bool":
        extra = "  values: 0 (off) / 1 (on)"

    rw_color = GREEN if "W" in rw else DIM
    return (
        f"    {rw_color}[{rw}]{RESET} "
        f"{BOLD}{display}{RESET} "
        f"{DIM}(attr: {name}, type: {dp_type}){RESET}"
        f"{CYAN}{extra}{RESET}"
    )


async def print_device_info(
    client: AquaMedicClient,
    device: dict,
    *,
    save_dir: str | None = None,
    display_lang: str = "en",
) -> None:
    """Print full info for one device: metadata, live state and datapoints."""
    name = device.get("dev_alias") or device.get("product_name") or "Unknown"
    did = device.get("did", "?")
    product_key = device.get("product_key", "")

    latest: dict = {}
    try:
        latest = await client.get_device_data(did)
    except (AquaMedicAuthError, AquaMedicConnectionError) as exc:
        warn(f"Device status not available: {exc}")

    is_online = AquaMedicClient.resolve_is_online(device, latest)
    if is_online is True:
        status_str = f"{GREEN}ONLINE{RESET}"
    elif is_online is False:
        status_str = f"{RED}OFFLINE{RESET}"
    else:
        status_str = f"{YELLOW}UNKNOWN{RESET}"

    print("=" * 60)
    print(f"{BOLD}Name    :{RESET} {name}")
    print(f"{BOLD}ID      :{RESET} {did}")
    print(f"{BOLD}PK      :{RESET} {DIM}{product_key}{RESET}")
    print(f"{BOLD}Status  :{RESET} {status_str}")

    if latest:
        attrs = latest.get("attr", {})
        updated = latest.get("updated_at", "?")
        print(f"\n  {CYAN}Current state{RESET} {DIM}(updated at: {updated}){RESET}")
        if attrs:
            for key, val in attrs.items():
                label = translate_attr_name(key, display_lang)
                shown = translate_attr_value(key, val, display_lang)
                if shown != str(val):
                    print(
                        f"    {BOLD}{label}{RESET} = "
                        f"{GREEN}{shown}{RESET} {DIM}({val}){RESET}"
                    )
                else:
                    print(f"    {BOLD}{label}{RESET} = {GREEN}{shown}{RESET}")
        else:
            print(f"    {DIM}(no data available){RESET}")

    schema = None
    if product_key:
        print(f"\n  {CYAN}Supported Datapoints{RESET}")
        try:
            schema = await client.get_datapoints(product_key)
        except (AquaMedicAuthError, AquaMedicConnectionError) as exc:
            warn(f"Datapoints not available: {exc}")
            schema = None

        if schema:
            entities = schema.get("entities", [])
            dps = []
            for entity in entities:
                dps.extend(entity.get("attrs", []))
            if dps:
                for dp in dps:
                    print(describe_datapoint(dp))
            else:
                warn("Unexpected structure - raw dump:")
                print(json.dumps(schema, indent=4, ensure_ascii=False))
        else:
            print(f"    {DIM}(datapoints not accessible for this product){RESET}")

    if save_dir is not None and schema is not None:
        save_datapoints(device, schema, save_dir)

    print("-" * 60)


async def run_explorer(
    client: AquaMedicClient,
    username: str,
    *,
    save_dir: str | None = None,
    display_lang: str = "en",
) -> None:
    """Authenticate and list all devices (same flow as HA config_flow)."""
    step(f"Connecting as {username}...")
    await client.authenticate()
    device_list = client.device_list_api or "auto-detect"
    ok(
        f"Authenticated! API mode: {BOLD}{client.api_mode}{RESET}, "
        f"device list: {BOLD}{device_list}{RESET}"
    )

    devices = await client.get_devices()
    if client.device_list_api:
        info(f"Device list API resolved: {client.device_list_api}")
    if not devices:
        print(f"{YELLOW}No devices found.{RESET}")
        return

    print(f"\n{BOLD}{len(devices)} device(s) found:{RESET}\n")
    for device in devices:
        await print_device_info(
            client, device, save_dir=save_dir, display_lang=display_lang
        )


async def auto_detect_client(
    session: aiohttp.ClientSession,
    username: str,
    password: str,
    lang: str,
) -> tuple[str | None, AquaMedicClient | None]:
    """Try eu, us, cn via AquaMedicClient.authenticate(); return first success."""
    step(f"\n{MAGENTA}🌍 Auto-detect: trying all Gizwits servers...{RESET}\n")

    last_auth_error: AquaMedicAuthError | None = None

    for region in AUTO_TRY_ORDER:
        label = GIZWITS_REGIONS.get(region, region)
        info(f"Trying {label} ({region})...")

        client = AquaMedicClient(
            session, username, password, region, lang=lang
        )
        try:
            await client.authenticate()
        except AquaMedicAuthError as exc:
            last_auth_error = exc
            err(f"  {label}: invalid credentials — {exc}")
            err("  Stopping: credentials rejected by a reachable server.")
            return None, None
        except AquaMedicConnectionError as exc:
            warn(f"  {label}: login failed — {exc}")
            continue

        ok(f"  Success on {BOLD}{label} ({region}){RESET}")
        return region, client

    if last_auth_error is None:
        err("Auto-detection failed: could not connect on any server.")
    return None, None


async def async_main(args: argparse.Namespace) -> int:
    """Run the CLI explorer; return process exit code."""
    password = args.password or getpass.getpass(
        f"Password for {args.username}: "
    )
    save_dir = args.output_dir if args.save else None
    server = "sim" if args.sim else args.server

    async with aiohttp.ClientSession() as session:
        if server == "auto":
            region, client = await auto_detect_client(
                session, args.username, password, args.lang
            )
            if region is None or client is None:
                err("Check your credentials or specify --server manually.")
                return 1

            label = GIZWITS_REGIONS.get(region, region)
            print(
                f"\n{GREEN}🌍 Using server: {BOLD}{label} ({region}){RESET}\n"
            )
            await run_explorer(
                client,
                args.username,
                save_dir=save_dir,
                display_lang=args.display_lang,
            )
            return 0

        if server == "sim":
            sim_host = args.sim_url.rstrip("/")
            print(f"\n{YELLOW}[SIM] Simulator mode -> {sim_host}{RESET}\n")
            client = AquaMedicClient(
                session,
                args.username,
                password,
                "sim",
                sim_host=sim_host,
                lang=args.lang,
            )
        else:
            label = GIZWITS_REGIONS.get(server, server)
            print(f"\n{CYAN}🌍 Server: {BOLD}{label} ({server}){RESET}\n")
            client = AquaMedicClient(
                session,
                args.username,
                password,
                server,
                lang=args.lang,
            )

        try:
            await run_explorer(
                client,
                args.username,
                save_dir=save_dir,
                display_lang=args.display_lang,
            )
        except AquaMedicAuthError as exc:
            err(f"Invalid credentials: {exc}")
            return 1
        except AquaMedicConnectionError as exc:
            err(f"Cannot connect: {exc}")
            return 1
        except Exception as exc:  # noqa: BLE001
            err(f"System error: {exc}")
            return 1

    return 0


def build_parser(default_output: str) -> argparse.ArgumentParser:
    """Build argparse parser with region help from GIZWITS_REGIONS."""
    cloud_regions = [k for k in GIZWITS_REGIONS if k != "sim"]
    server_choices = ["auto", *cloud_regions, "sim"]
    server_help_lines = ["auto   - try all servers automatically (default)"]
    for key in cloud_regions:
        server_help_lines.append(f"{key:<6s} - {GIZWITS_REGIONS[key]}")
    server_help_lines.append(f"sim    - {GIZWITS_REGIONS['sim']}")

    parser = argparse.ArgumentParser(
        description=(
            "Aqua Medic device explorer (uses HA integration AquaMedicClient)"
        ),
        epilog=(
            "Server regions:\n"
            + "\n".join(f"  {line}" for line in server_help_lines)
            + "\n\n"
            "Examples:\n"
            "  python aquamedic_ha_client.py user@mail.com password                # auto-detect\n"
            "  python aquamedic_ha_client.py user@mail.com password --server eu    # force Europe\n"
            "  python aquamedic_ha_client.py user@mail.com password --server us    # force USA/Asia\n"
            "  python aquamedic_ha_client.py user@mail.com password --server cn    # force China\n"
            "  python aquamedic_ha_client.py user@mail.com password --server sim   # local simulator\n"
            "  python aquamedic_ha_client.py user@mail.com password --server sim "
            "--sim-url http://192.168.100.10:8080\n"
            "  python aquamedic_ha_client.py user@mail.com password --save\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("username", help="Gizwits / Aqua Medic email")
    parser.add_argument(
        "password",
        nargs="?",
        default=None,
        help=(
            "Password (prompted securely if omitted — recommended when "
            "password contains special chars)"
        ),
    )

    server_group = parser.add_argument_group("server")
    server_group.add_argument(
        "--server",
        choices=server_choices,
        default="auto",
        metavar="REGION",
        help=(
            "Gizwits server region: "
            + ", ".join(server_choices)
            + " (default: auto)"
        ),
    )
    server_group.add_argument(
        "--lang",
        default="en",
        metavar="LANG",
        help="Language for AEP login (default: en)",
    )
    server_group.add_argument(
        "--display-lang",
        default=None,
        metavar="LANG",
        help="CLI label language (default: same as --lang)",
    )
    server_group.add_argument(
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging for the integration client",
    )

    sim_group = parser.add_argument_group("simulator")
    sim_group.add_argument(
        "--sim",
        action="store_true",
        help="Shorthand for --server sim",
    )
    sim_group.add_argument(
        "--sim-url",
        default=SIM_DEFAULT_HOST,
        metavar="URL",
        help=f"Base URL of the simulator (default: {SIM_DEFAULT_HOST})",
    )

    save_group = parser.add_argument_group("save")
    save_group.add_argument(
        "--save",
        action="store_true",
        help=f"Save JSON datapoints in {default_output}/",
    )
    save_group.add_argument(
        "--output-dir",
        default=default_output,
        metavar="DIR",
        help=f"Output folder for --save (default: {default_output})",
    )

    return parser


def main() -> None:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    default_output = os.path.join(script_dir, "devices_datapoints")
    parser = build_parser(default_output)

    if len(sys.argv) == 1:
        parser.print_help()
        sys.exit(1)

    args = parser.parse_args()
    if args.display_lang is None:
        args.display_lang = args.lang

    log_level = logging.DEBUG if args.verbose else logging.WARNING
    logging.basicConfig(level=log_level, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("custom_components.aquamedic").setLevel(log_level)

    sys.exit(asyncio.run(async_main(args)))


if __name__ == "__main__":
    main()
