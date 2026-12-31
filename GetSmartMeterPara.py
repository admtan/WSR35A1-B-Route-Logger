#!/usr/bin/env python3
"""Discover the B Route PAN and save its settings to the INI file."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from broute import (
    BP35A1,
    BRouteError,
    ConfigurationError,
    load_config,
    open_serial,
    update_network_config,
)

LOGGER = logging.getLogger("b-route-scan")
DEFAULT_CONFIG = Path(__file__).resolve().with_name("SmartMeter.ini")


def parse_arguments() -> argparse.Namespace:
    """Parse command-line options for the PAN scan."""
    parser = argparse.ArgumentParser(
        description="BP35A1 で B ルート PAN を探索し、INI ファイルに保存します。"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=f"INI ファイル (既定: {DEFAULT_CONFIG})",
    )
    return parser.parse_args()


def main() -> int:
    """Run the PAN scan and return its CLI exit status."""
    args = parse_arguments()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config_path = args.config.resolve()
    try:
        config = load_config(config_path, require_network=False)
        serial_port = open_serial(config.serial_port)
        try:
            adapter = BP35A1(serial_port)
            adapter.clear_input()
            adapter.reset()
            stack_version, app_version = adapter.firmware_versions()
            LOGGER.info(
                "BP35A1 firmware: stack=%s, app=%s",
                stack_version,
                app_version,
            )
            adapter.set_credentials(config.broute_password, config.broute_id)
            LOGGER.info(
                "Scanning for the B Route PAN. This may take tens of seconds."
            )
            descriptor = adapter.scan(config.broute_id)
            address = adapter.convert_address(descriptor.address64)
        finally:
            serial_port.close()

        update_network_config(
            config_path,
            channel=descriptor.channel,
            pan_id=descriptor.pan_id,
            address=address,
        )
        LOGGER.info(
            "Updated INI file: channel=%s, panid=%s, address=%s, LQI=%02X",
            descriptor.channel,
            descriptor.pan_id,
            address,
            descriptor.lqi,
        )
        return 0
    except ConfigurationError as exc:
        LOGGER.error("Configuration error: %s", exc)
        return 2
    except (BRouteError, OSError) as exc:
        LOGGER.error("PAN scan failed: %s", exc)
        return 1
    except KeyboardInterrupt:
        LOGGER.info("PAN scan interrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
