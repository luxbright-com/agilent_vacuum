import logging
import math
import termios

import pytest
import serial

import agilent_vacuum.ipc_mini as ipc
import agilent_vacuum.twis_torr_74 as tw
from agilent_vacuum import (
    AgilentDriver,
    Command,
    DataType,
    IpcMiniDriver,
    Response,
    ResultCode,
    SerialClient,
    TwisTorr74Driver,
    calc_checksum,
    validate_checksum,
)
from agilent_vacuum.exceptions import *

logger = logging.getLogger("test")


def reply(body: bytes) -> bytes:
    """
    Build a controller reply with STX, ETX and a valid checksum.

    :param body: reply content between STX and ETX, starting with the address byte
    :return: complete reply bytes
    """
    message = b"\x02" + body + b"\x03"
    return message + f"{calc_checksum(message):02X}".encode()


def test_calc_checksum():
    # test using example from start command in user guide
    test_str = b"\x8000011\x03"
    assert calc_checksum(test_str) == 0xB3

    # test that STX char at start is ignored
    test_str = b"\x02\x8000011\x03"
    assert calc_checksum(test_str) == 0xB3


def test_validate_checksum():
    test_str = b"\x8000011\x03B3"
    assert validate_checksum(test_str) is True

    test_str = b"\x8000011\x03AB"
    assert validate_checksum(test_str) is False


def test_parse_response():
    driver = AgilentDriver(None)
    # incomplete response
    with pytest.raises(EOFError):
        test_str = b"\x02\x80\x15"
        response = driver.parse_response(test_str)

    # ACK
    test_str = b"\x02\x80\x06\x03\x38\x35"
    assert validate_checksum(test_str) is True
    response = driver.parse_response(test_str)
    assert response.addr == 0
    assert response.result_code == ResultCode.ACK

    # pump status
    test_str = b"\x02\x83\x32\x30\x35\x30\x30\x30\x30\x30\x30\x30\x03\x38\x37"
    assert validate_checksum(test_str) is True
    response = driver.parse_response(test_str)
    assert response.addr == 3
    assert response.data == b"000000"
    assert response.win == 205
    assert response.write is False

    # read serial type
    test_str = b"\x02\x83\x35\x30\x34\x30\x31\x03\x42\x30"
    assert validate_checksum(test_str) is True
    response = driver.parse_response(test_str)
    assert response.addr == 3
    assert response.data == b"1"
    assert response.write is False

    with pytest.raises(NACK):
        driver.parse_response(reply(b"\x80\x15"))

    with pytest.raises(UnknownWindow):
        driver.parse_response(reply(b"\x80\x32"))

    with pytest.raises(DataTypeError):
        driver.parse_response(reply(b"\x80\x33"))

    with pytest.raises(OutOfRange):
        driver.parse_response(reply(b"\x80\x34"))

    with pytest.raises(WinDisabled):
        driver.parse_response(reply(b"\x80\x35"))


def test_command_encode():
    # use samples from TwissTorr 74 On-board controller
    status_cmd = Command(
        win=205, writable=False, datatype=DataType.NUMERIC, description="Pump Status"
    )
    with pytest.raises(WinDisabled):
        status_cmd.encode(addr=3, write=True, data=5)
    message = status_cmd.encode(addr=3)
    logger.debug(f"message {message}")
    assert validate_checksum(message) is True
    assert message == b"\x02\x83\x32\x30\x35\x30\x03\x38\x37"

    status_cmd = Command(
        win=0, datatype=DataType.LOGIC, writable=True, description="Start/Stop"
    )
    start_message = status_cmd.encode(addr=0, write=True, data=True)
    assert start_message == b"\x02\x80\x30\x30\x30\x31\x31\x03\x42\x33"

    stop_cmd = Command(
        win=0, datatype=DataType.LOGIC, writable=True, description="Start/Stop"
    )
    stop_message = stop_cmd.encode(addr=0, write=True, data=False)
    assert stop_message == b"\x02\x80\x30\x30\x30\x31\x30\x03\x42\x32"

    # numerical write
    unit_cmd = Command(
        win=163,
        datatype=DataType.NUMERIC,
        writable=True,
        description="Pressure unit of measure 0 = mBar 1 = Pa 2 = Torr",
    )
    unit_message = unit_cmd.encode(write=True, data=2)
    assert unit_message == b"\x02\x80\x31\x36\x33\x31000002\x0384"

    # text write
    label_cmd = Command(
        win=890,
        datatype=DataType.ALPHANUMERIC,
        writable=True,
        description="Label Max 10 char",
    )
    label_message = label_cmd.encode(write=True, data="Test")
    assert label_message == b"\x02\x80890\x31Test\x03B5"


# Replies captured from a TwisTorr 74 on RS232 (driver addr 0, controller answers 0x81)
PRESSURE_REPLY = b"\x02\x8122408.6E-03   \x03ED"
GAUGE_STATUS_REPLY = b"\x02\x812570000001\x0383"

PRESSURE_CMD = Command(
    win=224, writable=False, datatype=DataType.NUMERIC, description="Pressure"
)
START_CMD = Command(
    win=0, writable=True, datatype=DataType.LOGIC, description="Start/Stop"
)


class FakeSerial:
    """
    Stand-in for aioserial.AioSerial that serves one reply.
    """

    reply = b""
    #: number of writes that fail with SerialException
    fail_writes = 0
    #: number of opens that fail with SerialException
    fail_opens = 0
    #: fd is gone: reset raises termios.error and close fails like pyserial does
    bad_fd = False

    def __init__(self, **kwargs):
        self.read_until_expected: bytes | None = None
        self.pending = b""
        self.is_open = True
        self.open_count = 0

    def open(self) -> None:
        if self.is_open:
            raise serial.SerialException("Port is already open.")
        if FakeSerial.fail_opens:
            FakeSerial.fail_opens -= 1
            raise serial.SerialException("No such device")
        self.is_open = True
        self.open_count += 1

    def reset_input_buffer(self) -> None:
        if not self.is_open:
            raise serial.PortNotOpenError()
        if FakeSerial.bad_fd:
            raise termios.error(9, "Bad file descriptor")

    async def write_async(self, data: bytes) -> int:
        if FakeSerial.fail_writes:
            FakeSerial.fail_writes -= 1
            raise serial.SerialException("write failed: device disconnected")
        self.pending = self.reply
        return len(data)

    async def read_until_async(self, expected: bytes = b"\n") -> bytes:
        self.read_until_expected = expected
        end = self.pending.find(expected)
        if end == -1:
            data, self.pending = self.pending, b""
        else:
            data = self.pending[: end + len(expected)]
            self.pending = self.pending[end + len(expected) :]
        return data

    async def read_async(self, size: int = 1) -> bytes:
        data, self.pending = self.pending[:size], self.pending[size:]
        return data

    def close(self) -> None:
        if FakeSerial.bad_fd:
            FakeSerial.bad_fd = False
            raise OSError(9, "Bad file descriptor")  # pyserial leaves is_open True
        self.is_open = False


class FakeClient:
    """
    Stand-in for SerialClient that returns queued replies and records requests.
    """

    def __init__(self, *replies: bytes):
        self.replies = list(replies)
        self.requests: list[bytes] = []

    async def send(self, out_buff: bytes) -> bytes:
        self.requests.append(bytes(out_buff))
        return self.replies.pop(0)


def make_driver(*replies: bytes, addr: int = 0) -> AgilentDriver:
    driver = AgilentDriver(FakeClient(*replies), addr=addr)
    driver.is_connected = True
    driver.retry_delay = 0.0
    return driver


@pytest.fixture
def fake_serial(monkeypatch):
    monkeypatch.setattr("agilent_vacuum.communication.aioserial.AioSerial", FakeSerial)
    monkeypatch.setattr(FakeSerial, "fail_writes", 0)
    monkeypatch.setattr(FakeSerial, "fail_opens", 0)
    monkeypatch.setattr(FakeSerial, "bad_fd", False)
    return FakeSerial


async def test_send_reads_until_etx_and_checksum(fake_serial):
    fake_serial.reply = PRESSURE_REPLY + b"\x02junk"
    client = SerialClient("fake")
    in_buff = await client.send(PRESSURE_CMD.encode())
    assert client.serial.read_until_expected == b"\x03"
    assert in_buff == PRESSURE_REPLY


async def test_send_returns_partial_reply_on_timeout(fake_serial):
    fake_serial.reply = PRESSURE_REPLY[:8]
    client = SerialClient("fake")
    assert await client.send(PRESSURE_CMD.encode()) == PRESSURE_REPLY[:8]


def test_parse_response_validates_checksum():
    assert AgilentDriver.parse_response(PRESSURE_REPLY).data == b"8.6E-03   "
    with pytest.raises(ComError):
        AgilentDriver.parse_response(PRESSURE_REPLY[:-2] + b"EE")
    with pytest.raises(ComError):
        AgilentDriver.parse_response(PRESSURE_REPLY[:-2] + b"Z1")
    with pytest.raises(ComError):
        AgilentDriver.parse_response(PRESSURE_REPLY[:-1])
    with pytest.raises(ComError):
        AgilentDriver.parse_response(PRESSURE_REPLY[:-2])


@pytest.mark.parametrize(
    "buff",
    [
        reply(b"\x80\x41"),  # unknown result code
        reply(b"\x81\x32X40000001"),  # non-numeric window
        reply(b"\x81257"),  # too short for a data reply
        reply(b"\x81"),  # too short for any reply
        reply(b"\x812579000001"),  # invalid read/write flag
        PRESSURE_REPLY[1:],  # missing STX
        b"\x03\x30\x33",  # ETX first
    ],
)
def test_parse_response_garbled_gives_com_error(buff):
    with pytest.raises(ComError):
        AgilentDriver.parse_response(buff)


def test_parse_response_write_flag():
    assert AgilentDriver.parse_response(reply(b"\x812241ABC")).write is True
    assert AgilentDriver.parse_response(PRESSURE_REPLY).write is False


async def test_send_request_accepts_matching_reply():
    driver = make_driver(PRESSURE_REPLY)
    response = await driver.send_request(PRESSURE_CMD)
    assert response.win == 224
    assert float(response) == pytest.approx(8.6e-3)


async def test_late_gauge_status_is_not_read_as_pressure():
    driver = TwisTorr74Driver(FakeClient(GAUGE_STATUS_REPLY, GAUGE_STATUS_REPLY))
    driver.is_connected = True
    driver.retry_delay = 0.0
    with pytest.raises(ComError):
        await driver.read_pressure()
    assert len(driver.client.requests) == 2


async def test_read_is_retried_once_after_bad_reply():
    driver = make_driver(GAUGE_STATUS_REPLY, PRESSURE_REPLY)
    response = await driver.send_request(PRESSURE_CMD)
    assert response.win == 224
    assert len(driver.client.requests) == 2


async def test_read_retry_after_incomplete_reply():
    driver = make_driver(PRESSURE_REPLY[:8], PRESSURE_REPLY)
    response = await driver.send_request(PRESSURE_CMD)
    assert response.win == 224


async def test_write_is_not_retried():
    driver = make_driver(PRESSURE_REPLY, reply(b"\x80\x06"))
    with pytest.raises(ComError):
        await driver.send_request(START_CMD, write=True, data=True)
    assert len(driver.client.requests) == 1


async def test_write_accepts_ack():
    driver = make_driver(reply(b"\x80\x06"))
    response = await driver.send_request(START_CMD, write=True, data=True)
    assert response.result_code is ResultCode.ACK


async def test_read_rejects_ack():
    driver = make_driver(reply(b"\x80\x06"), reply(b"\x80\x06"))
    with pytest.raises(ComError):
        await driver.send_request(PRESSURE_CMD)


async def test_device_error_on_read_is_not_retried():
    driver = make_driver(reply(b"\x80\x32"), PRESSURE_REPLY)
    with pytest.raises(UnknownWindow):
        await driver.send_request(PRESSURE_CMD)
    assert len(driver.client.requests) == 1


async def test_address_checked_only_for_rs485_address():
    # RS232 (addr 0): the controller answers with its own address
    assert (await make_driver(PRESSURE_REPLY).send_request(PRESSURE_CMD)).addr == 1
    assert (
        await make_driver(PRESSURE_REPLY, addr=1).send_request(PRESSURE_CMD)
    ).addr == 1
    driver = make_driver(PRESSURE_REPLY, PRESSURE_REPLY, addr=3)
    with pytest.raises(ComError):
        await driver.send_request(PRESSURE_CMD)


def test_connect_callback_properties():
    driver = AgilentDriver(None)

    def on_connect() -> None:
        pass

    def on_disconnect() -> None:
        pass

    driver.on_connect = on_connect
    driver.on_disconnect = on_disconnect
    assert driver.on_connect == [on_connect]
    assert driver.on_disconnect == [on_disconnect]


async def test_send_reopens_port_after_serial_error(fake_serial):
    fake_serial.reply = PRESSURE_REPLY
    fake_serial.fail_writes = 1
    client = SerialClient("fake")
    with pytest.raises(ComError):
        await client.send(PRESSURE_CMD.encode())
    assert client.serial.is_open is False

    assert await client.send(PRESSURE_CMD.encode()) == PRESSURE_REPLY
    assert client.serial.is_open is True
    assert client.serial.open_count == 1


async def test_send_raises_com_error_when_port_cannot_reopen(fake_serial):
    fake_serial.reply = PRESSURE_REPLY
    client = SerialClient("fake")
    client.close()
    fake_serial.fail_opens = 1
    with pytest.raises(ComError):
        await client.send(PRESSURE_CMD.encode())
    assert await client.send(PRESSURE_CMD.encode()) == PRESSURE_REPLY


def test_open_and_close_are_safe_to_repeat(fake_serial):
    client = SerialClient("fake")
    client.open()
    assert client.serial.open_count == 0
    client.close()
    client.close()
    client.open()
    client.open()
    assert client.serial.open_count == 1


async def test_read_retry_recovers_from_serial_error(fake_serial):
    fake_serial.reply = PRESSURE_REPLY
    fake_serial.fail_writes = 1
    driver = AgilentDriver(SerialClient("fake"))
    driver.is_connected = True
    driver.retry_delay = 0.0
    assert (await driver.send_request(PRESSURE_CMD)).win == 224


@pytest.mark.parametrize("convert", [float, int, bool])
def test_response_without_data_gives_value_error(convert):
    with pytest.raises(ValueError):
        convert(Response(addr=0, result_code=ResultCode.ACK))


def data_reply(command: Command, data: bytes) -> bytes:
    return reply(b"\x81" + f"{command.win:03}0".encode() + data)


@pytest.mark.parametrize(
    ("driver_class", "command", "units"),
    [
        (TwisTorr74Driver, tw.PRESSURE_UNIT_CMD, tw.PRESSURE_UNITS),
        (IpcMiniDriver, ipc.UNIT_PRESSURE_CMD, ipc.PRESSURE_UNITS),
    ],
)
async def test_get_pressure_unit(driver_class, command, units):
    for index, unit in enumerate(units):
        driver = driver_class(FakeClient(data_reply(command, f"{index:06}".encode())))
        driver.is_connected = True
        assert await driver.get_pressure_unit() is unit

    for value in (b"000003", b"-00001"):
        driver = driver_class(FakeClient(data_reply(command, value)))
        driver.is_connected = True
        with pytest.raises(ValueError):
            await driver.get_pressure_unit()


async def test_ipc_mini_read_pressure():
    driver = IpcMiniDriver(FakeClient(data_reply(ipc.PRESSURE_CH1_CMD, b"5.0E-09")))
    driver.is_connected = True
    assert await driver.read_pressure() == pytest.approx(5.0e-9)


async def test_ipc_mini_read_pressure_win_disabled_gives_nan():
    driver = IpcMiniDriver(FakeClient(reply(b"\x80\x35")))
    driver.is_connected = True
    assert math.isnan(await driver.read_pressure())


async def test_send_recovers_from_bad_file_descriptor(fake_serial):
    fake_serial.reply = PRESSURE_REPLY
    client = SerialClient("fake")
    fake_serial.bad_fd = True
    with pytest.raises(ComError):
        await client.send(PRESSURE_CMD.encode())
    assert client.serial.is_open is False

    assert await client.send(PRESSURE_CMD.encode()) == PRESSURE_REPLY
    assert client.serial.open_count == 1
