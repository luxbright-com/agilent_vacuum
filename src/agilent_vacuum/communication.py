import asyncio
import logging
import typing
from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum, IntEnum

import aioserial
import serial

from .exceptions import (
    NACK,
    ComError,
    DataTypeError,
    OutOfRange,
    UnknownWindow,
    WinDisabled,
)

logger = logging.getLogger("vacuum")

try:
    from termios import error as TermiosError
except ImportError:  # not available on Windows
    SERIAL_ERRORS: tuple[type[Exception], ...] = (serial.SerialException, OSError)
else:
    # pyserial lets termios.error through, e.g. from reset_input_buffer on a lost port
    SERIAL_ERRORS = (serial.SerialException, OSError, TermiosError)

STX = b"\x02"
ETX = b"\x03"
CHECKSUM_LEN = 2
HEX_DIGITS = b"0123456789ABCDEFabcdef"
# <STX><ADDR><RESULT>, the shortest reply before ETX
RESULT_REPLY_LEN = 3
# <STX><ADDR><WIN><RW>, the shortest data reply before ETX
DATA_REPLY_MIN_LEN = 6


class PressureUnit(Enum):
    """
    Pressure Unit
    REMARK: the numerical encoding is NOT consistent among Agilent devices. Don't use this to decode request/response
    """

    unknown = 1000
    mBar = 1001
    Pa = 1002
    Torr = 1003


class ResultCode(IntEnum):
    """
    Result codes used in response messages
    """

    ACK = 0x06
    NACK = 0x15
    UNKNOWN_WINDOW = 0x32
    DATA_TYPE_ERROR = 0x33
    OUT_OF_RANGE = 0x34
    WIN_DISABLED = 0x35


@dataclass()
class Response:
    """
    Parsed response from controller
    """

    addr: int
    data: bytes | None = None
    result_code: ResultCode | None = None
    write: bool = False
    win: int | None = None

    def _require_data(self) -> bytes:
        """
        Return the data of a data reply.

        :return: response data
        :raises ValueError: if the response has no data (ACK/NACK reply)
        """
        if self.data is None:
            raise ValueError("Response has no data")
        return self.data

    def __float__(self) -> float:
        return float(self._require_data())

    def __int__(self) -> int:
        return int(self._require_data())

    def __str__(self) -> str:
        return str(self.data)

    def __bool__(self) -> bool:
        result = int(self._require_data())
        if result == 1:
            return True
        elif result == 0:
            return False
        else:
            raise ValueError("data is not 0 or 1")


class DataType(Enum):
    """
    Agilent Window Protocol Datatypes
    """

    LOGIC = 1
    NUMERIC = 2
    ALPHANUMERIC = 3


@dataclass(order=True, frozen=True)
class Command:
    """
    Agilent Window Protocol Command
    """

    win: int
    writable: bool
    datatype: DataType
    description: str

    @staticmethod
    def bool_str(data: bool | int) -> str:
        if isinstance(data, bool):
            return "1" if data is True else "0"
        elif isinstance(data, int):
            if data == 0:
                return "0"
            elif data == 1:
                return "1"
            else:
                raise OutOfRange("data value must be bool, 0 or 1")
        else:
            raise DataTypeError("data must be bool or int type")

    @staticmethod
    def num_str(data: str | float) -> str:
        """
        Encode numeric data as string
        :param data: data value to encode
        :return:
        """
        match data:
            case int():
                return f"{data:06}"
            case float():
                return f"{data:.1E}"
            case str():
                return data
            case _:
                raise DataTypeError("data must be int, float or str type")

    def encode(
        self,
        data: bool | str | float | None = None,
        addr: int = 0,
        write: bool = False,
    ) -> bytearray:
        """
        Encode message string including STX, ETX and checksum
        :param data: optional data to send
        :param addr: device address, only used for RS485, leave 0 for RS232
        :param write: write flag, Write = True, Read = False
        :return: encodes message string
        """
        addr_val = chr(addr + 0x80)
        if write is True:
            if self.writable is False:
                raise WinDisabled("Tried to write to e read only command")

            if data is None:
                raise DataTypeError(f"data was None but {self.datatype} was expected")

            if self.datatype is DataType.LOGIC:
                data_str = self.bool_str(data)
            elif self.datatype is DataType.NUMERIC:
                data_str = self.num_str(data)
            elif self.datatype is DataType.ALPHANUMERIC:
                data_str = str(data)
            else:
                raise DataTypeError()

            # <STX><ADDR><WIN><RW><DATA><ETX>
            message = f"\x02{addr_val}{self.win:03}1{data_str}\x03"
        else:
            # <STX><ADDR><WIN><RW><ETX>
            message = f"\x02{addr_val}{self.win:03}0\x03"

        # we must encode as 8 bit ascii to support the address parameter
        out_buff = bytearray(message.encode("iso-8859-1"))
        checksum = f"{calc_checksum(out_buff):x}".upper().encode("iso-8859-1")
        # logger.debug(f"message {out_buff} checksum {checksum}")
        out_buff.extend(checksum)
        return out_buff


class SerialClient:
    """
    RS232 and RS485 client for communication with Pump Controllers
    """

    def __init__(self, com_port: str, baudrate: int = 9600, timeout: float = 0.1):
        """
        Initialize
        :param com_port: communication port
        :param baudrate: communication speed (default 9600)
        :param timeout: read/write timeout
        """
        self.port = com_port
        try:
            self.serial = aioserial.AioSerial(
                port=com_port,
                baudrate=baudrate,
                stopbits=serial.STOPBITS_ONE,
                timeout=timeout,
                write_timeout=timeout,
            )
        except serial.SerialException as e:
            logger.error(f"Could not open serial port {e}")
            raise ComError(f"Could not open serial port {e}")
        self.lock = asyncio.Lock()  # restrict to one reply request at a time
        logger.info(f"Serial port {com_port}")

    def open(self) -> None:
        """
        Open the serial port again if it is closed.

        :raises ComError: if the port cannot be opened
        """
        if self.serial.is_open:
            return
        try:
            self.serial.open()
        except SERIAL_ERRORS as e:
            raise ComError(f"Could not open serial port {self.port}. {e}") from e
        logger.info(f"Serial port {self.port} opened again")

    async def send(self, out_buff: bytes) -> bytes:
        """
        Send request and wait for reply.

        Opens the port again if an earlier error closed it.
        Reads until ETX and then the 2 checksum bytes that follow it.
        On timeout the incomplete reply is returned as it is.

        :param out_buff: 8 bit ascii encoded message string including STX, ETX and checksum
        :return: response message. 8-bit ascii encoding including STX, ETX and checksum
        :raises ComError: if the serial port fails. The port is then closed, and the
            next call opens it again.
        """
        async with self.lock:
            self.open()
            try:
                self.serial.reset_input_buffer()
                await self.serial.write_async(out_buff)
                in_buff = await self.serial.read_until_async(expected=ETX)
                if in_buff.endswith(ETX):
                    in_buff += await self.serial.read_async(CHECKSUM_LEN)
                return in_buff
            except SERIAL_ERRORS as e:
                self.close()
                raise ComError(f"Serial exception in send. {e}") from e

    def close(self) -> None:
        """
        Close the serial port. Safe to call more than once.

        :return: None
        """
        port = getattr(self, "serial", None)
        if port is None or not port.is_open:
            return
        try:
            port.close()
        except SERIAL_ERRORS as e:
            logger.warning(f"Could not close serial port {self.port}. {e}")
            # pyserial stops before clearing is_open, so open() would never retry
            port.is_open = False

    def __del__(self):
        self.close()


class AgilentDriver:
    """
    Base class for Agilent drivers
    """

    #: Extra attempts for a read request that got a garbled, incomplete or mismatched reply
    read_retries: int = 1
    #: Seconds to wait before a retry, so that a late reply has passed
    retry_delay: float = 0.1

    def __init__(self, client: SerialClient | None, addr: int = 0, **kwargs):
        """
        Initialize driver
        :param addr: controller device address for RS485 communication (default 0)
        """
        self.client = client
        self.addr = addr
        self.is_connected: bool = False
        self._on_connect: list[typing.Callable] = []
        self._on_disconnect: list[typing.Callable] = []

    async def connect(self, max_retries: int = 1) -> None:
        """
        Initialize communication and set device in known state.
        Must call self.on_connect callbacks to notify instance users
        :return:
        """

    @property
    def on_connect(self) -> list:
        return self._on_connect

    @on_connect.setter
    def on_connect(self, cb: callable):
        if callable(cb):
            self._on_connect.append(cb)
        else:
            raise TypeError("on connect cb must ba a callable")

    @property
    def on_disconnect(self) -> list:
        return self._on_disconnect

    @on_disconnect.setter
    def on_disconnect(self, cb: callable):
        if callable(cb):
            self._on_disconnect.append(cb)
        else:
            raise TypeError("on connect cb must ba a callable")

    @staticmethod
    def parse_response(buff: bytes) -> Response:
        """
        Parse response message string to extract address and data attributes
        :param buff: response message string including STX, ETX and checksum
        :return: parsed response
        :raises EOFError: if the response is empty or has no ETX (incomplete)
        :raises ComError: if the response is garbled or has a wrong checksum
        :raises NACK: if command result was negative
        :raises UnknownWindow: if the window specified in the command is not a valid window.
        :raises DataTypeError: if the datatype does not match window requirement
        :raises OutOfRange: if the value expressed during a write command is not within the range value for the window.
        :raises WinDisabled: if the window specified is Read Only or is temporarily disabled.
        """
        if not buff:
            raise EOFError("Buff is empty")
        end_pos = buff.find(ETX)
        if end_pos == -1:
            raise EOFError("Missing ETX, response message is not complete.")
        if not buff.startswith(STX):
            raise ComError(f"Response does not start with STX. {buff!r}")
        checksum = buff[end_pos + 1 : end_pos + 1 + CHECKSUM_LEN]
        if (
            len(checksum) != CHECKSUM_LEN
            or any(char not in HEX_DIGITS for char in checksum)
            or not validate_checksum(buff[: end_pos + 1 + CHECKSUM_LEN])
        ):
            raise ComError(f"Response checksum is wrong. {buff!r}")

        message = buff[0:end_pos]
        if len(message) < RESULT_REPLY_LEN:
            raise ComError(f"Response is too short. {buff!r}")
        addr = message[1] - 0x80

        if len(message) == RESULT_REPLY_LEN:
            # ACK / NACK / ERROR
            try:
                result_code = ResultCode(message[2])
            except ValueError:
                raise ComError(f"Unknown result code in response. {buff!r}")
            response = Response(addr=addr, write=True, result_code=result_code)
            # test response codes and raise corresponding exceptions
            if response.result_code is ResultCode.NACK:
                raise NACK
            if response.result_code is ResultCode.UNKNOWN_WINDOW:
                raise UnknownWindow
            if response.result_code is ResultCode.DATA_TYPE_ERROR:
                raise DataTypeError
            if response.result_code is ResultCode.OUT_OF_RANGE:
                raise OutOfRange
            if response.result_code is ResultCode.WIN_DISABLED:
                raise WinDisabled
            return response

        # arbitrary length data: <STX><ADDR><WIN><RW><DATA>
        if len(message) < DATA_REPLY_MIN_LEN:
            raise ComError(f"Response is too short. {buff!r}")
        win = message[2:5]
        if not win.isdigit():
            raise ComError(f"Response window is not numeric. {buff!r}")
        write_flag = message[5]
        if write_flag not in b"01":
            raise ComError(f"Response read/write flag is not 0 or 1. {buff!r}")
        return Response(
            addr=addr, win=int(win), write=write_flag == ord("1"), data=message[6:]
        )

    @abstractmethod
    async def read_pressure(self) -> float:
        """
        Read pressure value (in configured unit)
        Must be implemented in concrete subclasses.
        :return: pressure value
        """

    @abstractmethod
    async def get_pressure_unit(self) -> PressureUnit:
        """
        Request pressure unit.
        Must be implemented in concrete subclasses.
        :return: PressureUnit enum
        """

    async def send_request(
        self,
        command: Command,
        data: bool | int | str | None = None,
        write: bool = False,
        force: bool = False,
    ) -> Response:
        """
        Send request to the controller and return a parsed response instance.

        A read request that gets a garbled, incomplete or mismatched reply is sent
        again up to :attr:`read_retries` times. Write requests are never repeated.

        :param command: Command instance
        :param data: data to send
        :param write: read/write command
        :param force: force a send command when self.is_connected is False
        :raises ComError: if communication with Pump Controller fails.
        :return: A parsed response encoded as a Response instance
        """
        if not (self.is_connected or force):
            raise ComError("Pump controller is not connected.")

        out_buff = command.encode(data=data, addr=self.addr, write=write)
        attempts = 1 if write else 1 + self.read_retries
        for attempt in range(1, attempts + 1):
            try:
                response = self.parse_response(await self.client.send(out_buff))
                self.check_response(command, response, write)
                return response
            except (EOFError, ComError) as e:
                if attempt == attempts:
                    raise ComError(f"Failed to execute command. {e}") from e
                logger.warning(
                    f"Request for window {command.win} failed, retrying. {e}"
                )
                await asyncio.sleep(self.retry_delay)

    def check_response(self, command: Command, response: Response, write: bool) -> None:
        """
        Check that a reply belongs to the request.

        A data reply must have the window of the command. The address is checked
        only for RS485 (addr != 0); on RS232 the controller answers with its own address.
        A short ACK reply has no window and is accepted for write requests only.

        :param command: the command that was sent
        :param response: the parsed reply
        :param write: True if the request was a write
        :raises ComError: if the reply does not belong to the request
        """
        if response.win is None:
            if not write:
                raise ComError(
                    f"Got {response.result_code!r} to read of window {command.win}"
                )
            return
        if response.win != command.win:
            raise ComError(f"Reply window {response.win} does not match {command.win}")
        if self.addr != 0 and response.addr != self.addr:
            raise ComError(f"Reply address {response.addr} does not match {self.addr}")


def pressure_unit(units: Sequence[PressureUnit], index: int) -> PressureUnit:
    """
    Look up the pressure unit for a device's unit index.

    :param units: the device's pressure units in index order
    :param index: unit index read from the device
    :return: pressure unit
    :raises ValueError: if the index is not a known unit
    """
    if not 0 <= index < len(units):
        raise ValueError(f"Unknown pressure unit index {index}")
    return units[index]


def calc_checksum(message: bytes) -> int:
    """
    Calculates XOR CRC
    :param message: ascii message as bytes
    :return: checksum as int
    """
    result = 0
    # remove STX
    if message[0] == 0x02:
        message = message[1:]
    for char in message:
        result = result ^ char
    return result


def validate_checksum(message: bytes) -> bool:
    """
    Validate message with XOR CRC checksum
    :param message: ascii message bytes including 2 trailing checksum bytes
    :return: True if checksum is valid
    """
    checksum = int(message[-2:], 16)
    return calc_checksum(message[0:-2]) == checksum
