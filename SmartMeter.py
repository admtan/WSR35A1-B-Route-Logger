#!/usr/bin/env python3
"""Collect instantaneous power and current over Wi-SUN B Route."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from broute import (
    BP35A1,
    BRouteError,
    CommandError,
    CommandTimeout,
    ConfigurationError,
    Measurement,
    MeasurementUnavailable,
    MeterConfig,
    POLL_INTERVAL_SECONDS,
    ProtocolError,
    ResponseTimeout,
    SessionLost,
    TidGenerator,
    TransmissionFailed,
    TransmissionRestricted,
    load_config,
    open_serial,
    write_measurement,
)

LOGGER = logging.getLogger("b-route")
DEFAULT_CONFIG = Path(__file__).resolve().with_name("SmartMeter.ini")
CONFIGURATION_EXIT_STATUS = 78
REQUEST_RETRY_DELAYS_SECONDS = (1.0, 3.0)
RETRYABLE_REQUEST_ERRORS = (
    CommandError,
    CommandTimeout,
    ProtocolError,
    ResponseTimeout,
    TransmissionFailed,
)


class MeasurementWriteError(Exception):
    """Report a write failure in single-measurement mode."""


def parse_arguments() -> argparse.Namespace:
    """Parse command-line options for the meter logger."""
    parser = argparse.ArgumentParser(
        description=(
            "BP35A1 を介してスマート メーターの"
            "瞬時電力と瞬時電流を取得します。"
        )
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=f"INI ファイル (既定: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="1 回だけ取得して終了します。",
    )
    return parser.parse_args()


def configure_adapter(adapter: BP35A1, config: MeterConfig) -> str:
    """Join the meter's network and return the adapter's IPv6 address."""
    adapter.clear_input()
    adapter.reset()
    stack_version, app_version = adapter.firmware_versions()
    LOGGER.info(
        "BP35A1 firmware: stack=%s, app=%s",
        stack_version,
        app_version,
    )
    if adapter.ensure_hex_udp_output():
        LOGGER.warning(
            "Changed ERXUDP output to hexadecimal ASCII with WOPT."
        )
    adapter.set_credentials(config.broute_password, config.broute_id)
    adapter.set_network(config.channel, config.pan_id)
    info = adapter.info()
    if info.channel != config.channel or info.pan_id != config.pan_id:
        raise BRouteError(
            "SKINFO reported an unexpected channel or PAN ID"
        )
    adapter.join(config.address)
    LOGGER.info("Established PANA session with %s", config.address)
    return info.ipv6_address


def request_measurement_with_retry(
    adapter: BP35A1,
    config: MeterConfig,
    local_address: str,
    transaction_ids: TidGenerator,
) -> Measurement:
    """Retry transient request errors within the current PANA session."""
    max_attempts = len(REQUEST_RETRY_DELAYS_SECONDS) + 1
    for attempt in range(1, max_attempts + 1):
        tid = transaction_ids.next()
        try:
            measurement = adapter.request_measurement(
                peer_address=config.address,
                local_address=local_address,
                tid=tid,
            )
        except RETRYABLE_REQUEST_ERRORS as exc:
            if attempt == max_attempts:
                raise SessionLost(
                    f"Measurement request failed {max_attempts} times: {exc}"
                ) from exc
            delay = REQUEST_RETRY_DELAYS_SECONDS[attempt - 1]
            LOGGER.warning(
                "Measurement request failed (%d/%d): %s. "
                "Retrying in %.0f s within the current PANA session.",
                attempt,
                max_attempts,
                exc,
                delay,
            )
            adapter.wait_while_idle(delay)
            continue
        if attempt > 1:
            LOGGER.info(
                "Measurement request succeeded on attempt %d "
                "within the current PANA session.",
                attempt,
            )
        return measurement
    raise AssertionError("Measurement request loop exhausted unexpectedly")


def run_session(
    config: MeterConfig, *, once: bool, transaction_ids: TidGenerator
) -> None:
    """Collect measurements and write them during one PANA session."""
    serial_port = open_serial(config.serial_port)
    try:
        adapter = BP35A1(serial_port)
        local_address = configure_adapter(adapter, config)
        while True:
            try:
                measurement = request_measurement_with_retry(
                    adapter,
                    config,
                    local_address,
                    transaction_ids,
                )
            except MeasurementUnavailable as exc:
                LOGGER.warning("Skipped measurement: %s", exc)
                if once:
                    raise
                adapter.wait_while_idle(POLL_INTERVAL_SECONDS)
                continue
            except TransmissionRestricted:
                LOGGER.warning(
                    "Transmission suspended until EVENT 33."
                )
                adapter.wait_for_transmission_release()
                LOGGER.info("Transmission resumed after EVENT 33.")
                if not once:
                    adapter.wait_while_idle(POLL_INTERVAL_SECONDS)
                continue
            try:
                write_measurement(config, measurement)
            except OSError as exc:
                if once:
                    LOGGER.error("Could not save measurement: %s", exc)
                    raise MeasurementWriteError from exc
                LOGGER.error(
                    "Could not save measurement: %s. "
                    "Continuing within the current PANA session.",
                    exc,
                )
                adapter.wait_while_idle(POLL_INTERVAL_SECONDS)
                continue
            t_text = (
                f"{measurement.current_t_text} A"
                if measurement.current_t_text
                else "unavailable"
            )
            LOGGER.info(
                "Instantaneous power=%d W, R phase current=%s A, "
                "T phase current=%s",
                measurement.power_w,
                measurement.current_r_text,
                t_text,
            )
            if once:
                return
            adapter.wait_while_idle(POLL_INTERVAL_SECONDS)
    finally:
        serial_port.close()


def run_logger(config: MeterConfig, *, once: bool) -> int:
    """Run the requested measurements, reconnecting in continuous mode."""
    transaction_ids = TidGenerator()
    while True:
        try:
            run_session(
                config,
                once=once,
                transaction_ids=transaction_ids,
            )
            return 0
        except (MeasurementWriteError, MeasurementUnavailable):
            return 1
        except ConfigurationError:
            raise
        except (BRouteError, OSError) as exc:
            if once:
                LOGGER.error("Measurement failed: %s", exc)
                return 1
            LOGGER.error(
                "Reconnecting in %.0f s: %s", POLL_INTERVAL_SECONDS, exc
            )
            time.sleep(POLL_INTERVAL_SECONDS)


def main() -> int:
    """Run the meter logger and return its CLI exit status."""
    args = parse_arguments()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        config = load_config(args.config.resolve())
        return run_logger(config, once=args.once)
    except ConfigurationError as exc:
        LOGGER.error("Configuration error: %s", exc)
        return CONFIGURATION_EXIT_STATUS
    except KeyboardInterrupt:
        LOGGER.info("Meter logger stopped.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
