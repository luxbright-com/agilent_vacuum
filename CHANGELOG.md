# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.1.5] - 2026-12-03

### Fixed
- `SerialClient.send()` waited for the text `"/x03"` instead of the ETX byte, so every
  read ran until the timeout. It now reads until ETX and then the 2 checksum bytes.
  A gauge status + pressure read takes about 60 ms instead of about 460 ms (timeout 0.2 s).
- The reply checksum is now checked. A wrong checksum raises `ComError`.
- A reply that does not belong to the request now raises `ComError`: the reply window
  must match the command, and with an RS485 address (`addr != 0`) the address must match.
  A late reply, such as a gauge status `1`, can no longer be read as a pressure of 1 mbar.
  A read request that gets a short ACK reply also raises `ComError`.
- A garbled reply (no STX, too short, unknown result code, non-numeric window or bad
  read/write flag) raises `ComError` instead of `ValueError` or `IndexError`.
- `Response.write` was always `False`.
- Reading `AgilentDriver.on_connect` recursed forever, and `on_disconnect` returned the
  connect callbacks.
- After a serial port error the port stayed broken until restart. `SerialClient.send()` now
  closes the port on an error and opens it again on the next request. `SerialClient.open()`
  reopens a closed port, and `close()` is safe to call more than once.
  `termios.error` from pyserial is also turned into `ComError`.
- `get_pressure_unit()` raised `IndexError` for an unknown unit index (and read `-1` as the
  last unit). It now raises `ValueError`.
- Converting a `Response` without data (an ACK reply) to float, int or bool raised
  `TypeError`. It now raises `ValueError`.
- `IpcMiniDriver.read_pressure()` returned `None` when the window was disabled. It now
  returns NaN.

### Added
- A read request that gets a garbled, incomplete or mismatched reply is sent once more
  after 0.1 s (`AgilentDriver.read_retries`, `AgilentDriver.retry_delay`).
  Write requests are never repeated.
