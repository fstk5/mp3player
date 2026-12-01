from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path
from traceback import print_exception

import gpiod
import smbus2
from gpiod.line import Bias, Direction, Edge, Value
from PIL import Image, ImageDraw, ImageFont

from tlv320 import TLV320Headphone

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Buttons are wired directly to BCM GPIO numbers (not physical header pins).
BUTTON_PIN_CENTER = 26
BUTTON_PIN_UP = 13
BUTTON_PIN_LEFT = 5
BUTTON_PIN_DOWN = 6
BUTTON_PIN_RIGHT = 12

# Boost-converter enable line.  Driving it low removes power after the halt.
POWER_EN_PIN = 27

GPIO_CHIP = "/dev/gpiochip0"

BUTTON_HOLD_THRESHOLD_DEFAULT_NS = 750_000_000
BUTTON_HOLD_THRESHOLD_POWER_NS = 1_500_000_000
BUTTON_DEBOUNCE_NS = 50_000_000

VOLTAGE_DIVIDER_RATIO = 2.0
ADC_MAX_VALUE = 65535
ADC_REF_VOLTAGE = 3.3

ATTINY_I2C_ADDRESS = 0x49
ATTINY_ADC_BASE = 0x09
ATTINY_ADC_CHANNEL_OFFSET = 0x07
BATTERY_ADC_CHANNEL = 0

SSD1306_I2C_ADDRESS = 0x3C
DISPLAY_WIDTH = 128
DISPLAY_HEIGHT = 32

DATA_MOUNT_DIR = "/sd"
DISPLAY_REFRESH_INTERVAL = 0.85
LOOP_SLEEP = 0.05
POWER_OFF_FALLBACK_SECONDS = 20.0

# With active_low=True libgpiod reports the *logical* edge, so a physical
# button press (line pulled low) is a rising edge.
PRESS_EDGE = gpiod.EdgeEvent.Type.RISING_EDGE
RELEASE_EDGE = gpiod.EdgeEvent.Type.FALLING_EDGE


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------


class MpvPlayer:
    """Thin JSON-IPC client for a headless mpv subprocess."""

    def __init__(
        self,
        sock_path: str = "/tmp/mpv.sock",
        audio_device: str | None = None,
    ) -> None:
        self.sock_path = sock_path
        Path(sock_path).unlink(missing_ok=True)

        cmd = [
            "mpv",
            "--no-video",
            "--idle=yes",
            "--shuffle",
            "--loop-playlist=inf",
            "--audio-samplerate=44100",
            "--audio-format=s16",
            "--volume=100",
            "--volume-max=100",
            f"--input-ipc-server={sock_path}",
        ]
        if audio_device:
            cmd.append(f"--audio-device={audio_device}")

        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._wait_for_socket()

    def _wait_for_socket(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if Path(self.sock_path).exists():
                try:
                    response = self.command(["get_property", "mpv-version"])
                except OSError:
                    pass
                else:
                    if response.get("error") == "success":
                        return
            time.sleep(0.05)
        raise RuntimeError("Timed out waiting for mpv IPC socket")

    def command(self, args: list[str]) -> dict:
        payload = json.dumps({"command": args}).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1.0)
            client.connect(self.sock_path)
            client.sendall(payload)
            chunks: list[bytes] = []
            while True:
                data = client.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break

        text = b"".join(chunks).decode("utf-8", errors="replace")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and "error" in message:
                return message
        return {}

    def get_property(self, name: str) -> object | None:
        response = self.command(["get_property", name])
        if response.get("error") != "success":
            return None
        return response.get("data")

    def load_folder(self, music_dir: str) -> None:
        files = sorted(
            str(path)
            for path in Path(music_dir).rglob("*")
            if path.is_file() and path.suffix.lower() in {".mp3", ".wav"}
        )
        if not files:
            raise FileNotFoundError(f"No MP3 or WAV files found in {music_dir}")

        # Load the first track, then append the rest to mpv's playlist queue.
        self.command(["loadfile", files[0], "replace"])
        for path in files[1:]:
            self.command(["loadfile", path, "append"])
        # --shuffle only applies to the initial (single-item) playlist, so
        # explicitly shuffle after appending the remaining tracks.
        self.command(["playlist-shuffle"])

    def toggle_pause(self) -> None:
        self.command(["cycle", "pause"])

    def next_track(self) -> None:
        self.command(["playlist-next", "force"])

    def prev_track(self) -> None:
        self.command(["playlist-prev", "force"])

    def toggle_loop_one(self) -> None:
        # Toggle between no single-file loop ("no") and repeating this track ("inf").
        current = self.get_property("loop-file")
        next_value = "inf" if current in (None, False, "no") else "no"
        self.command(["set_property", "loop-file", next_value])

    def get_now_playing(self) -> dict[str, str]:
        metadata = self.get_property("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        normalised = {str(key).lower(): value for key, value in metadata.items()}

        path = self.get_property("path")
        path = path if isinstance(path, str) else ""
        fallback_title = Path(path).stem if path else "Idle"

        title = normalised.get("title") or fallback_title
        artist = normalised.get("artist") or "Unknown Artist"
        return {
            "title": str(title),
            "artist": str(artist),
            "path": path,
        }

    @property
    def is_paused(self) -> bool:
        return bool(self.get_property("pause"))

    @property
    def should_loop(self) -> bool:
        return self.get_property("loop-file") not in (None, False, "no")

    def get_elapsed_time(self) -> int:
        position = self.get_property("time-pos")
        if isinstance(position, (int, float)):
            return int(position)
        return 0

    def stop(self) -> None:
        with suppress(OSError):
            self.command(["quit"])
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            with suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=3)
        with suppress(OSError):
            Path(self.sock_path).unlink(missing_ok=True)

    # Kept for callers that used the old CircuitPython-style name.
    def stop_audio(self) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


class InputHandler:
    def __init__(
        self,
        target_pin: int,
        audio_manager: MpvPlayer,
        display_manager: OledRenderer,
        dac_object: TLV320Headphone,
        chip_path: str = GPIO_CHIP,
        debounce_ns: int = BUTTON_DEBOUNCE_NS,
    ) -> None:
        self.pin = target_pin
        self.audio_manager = audio_manager
        self.display_manager = display_manager
        self.dac_object = dac_object
        self.chip_path = chip_path
        self.debounce_ns = debounce_ns

        self.should_power_off = False
        self.button_was_pressed = False
        self.press_start_time = 0
        self.last_edge_time = 0
        self.hold_triggered = False

        if self.pin == BUTTON_PIN_CENTER:
            self.hold_threshold = BUTTON_HOLD_THRESHOLD_POWER_NS
        else:
            self.hold_threshold = BUTTON_HOLD_THRESHOLD_DEFAULT_NS

        settings = gpiod.LineSettings(
            direction=Direction.INPUT,
            bias=Bias.PULL_UP,
            edge_detection=Edge.BOTH,
            active_low=True,
        )
        self._request = gpiod.request_lines(
            self.chip_path,
            consumer=f"input-pin-{self.pin}",
            config={self.pin: settings},
        )

    def check_button(self) -> None:
        now = time.monotonic_ns()

        # Drain queued edge events.  Timestamps from the kernel are used for
        # debounce and hold timing so a busy loop cannot stretch a press.
        while self._request.wait_edge_events(timeout=0):
            for event in self._request.read_edge_events():
                if event.line_offset != self.pin:
                    continue
                if event.timestamp_ns - self.last_edge_time < self.debounce_ns:
                    continue
                self.last_edge_time = event.timestamp_ns

                if event.event_type == PRESS_EDGE and not self.button_was_pressed:
                    self.press_start_time = event.timestamp_ns
                    self.button_was_pressed = True
                    self.hold_triggered = False

                elif event.event_type == RELEASE_EDGE and self.button_was_pressed:
                    if not self.hold_triggered:
                        self.click_action()
                    self.button_was_pressed = False
                    self.hold_triggered = False

        if (
            self.button_was_pressed
            and not self.hold_triggered
            and (now - self.press_start_time) >= self.hold_threshold
        ):
            self.hold_action()

    def hold_action(self) -> None:
        self.hold_triggered = True
        if self.pin == BUTTON_PIN_CENTER:
            self.set_should_power_off()
        elif self.pin == BUTTON_PIN_LEFT:
            self.audio_manager.toggle_loop_one()
        self.display_manager.mark_dirty()

    def click_action(self) -> None:
        if self.pin == BUTTON_PIN_CENTER:
            self.audio_manager.toggle_pause()
        elif self.pin == BUTTON_PIN_UP:
            self.dac_object.increase_volume()
        elif self.pin == BUTTON_PIN_DOWN:
            self.dac_object.decrease_volume()
        elif self.pin == BUTTON_PIN_LEFT:
            self.audio_manager.prev_track()
        elif self.pin == BUTTON_PIN_RIGHT:
            self.audio_manager.next_track()
        self.display_manager.mark_dirty()

    def set_should_power_off(self) -> None:
        self.should_power_off = True

    def close(self) -> None:
        with suppress(Exception):
            self._request.release()


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------


class Ssd1306Raw:
    """Minimal SSD1306 driver using raw smbus2 transfers."""

    def __init__(
        self,
        bus_num: int = 1,
        address: int = SSD1306_I2C_ADDRESS,
        width: int = DISPLAY_WIDTH,
        height: int = DISPLAY_HEIGHT,
        rotation: int = 180,
    ) -> None:
        self.address = address
        self.width = width
        self.height = height
        self.rotation = rotation
        self._bus = smbus2.SMBus(bus_num)
        self._lock = threading.Lock()
        self._init_display()

    def _write_commands(self, *commands: int) -> None:
        with self._lock:
            self._bus.write_i2c_block_data(self.address, 0x00, list(commands))

    def _init_display(self) -> None:
        segment_remap = 0xA1 if self.rotation == 180 else 0xA0
        com_scan = 0xC8 if self.rotation == 180 else 0xC0
        com_pins = 0x02 if self.height == 32 else 0x12
        self._write_commands(
            0xAE,  # display off
            0xD5,
            0x80,  # clock divide
            0xA8,
            self.height - 1,  # multiplex ratio
            0xD3,
            0x00,  # display offset
            0x40,  # start line 0
            0x8D,
            0x14,  # charge pump on
            0x20,
            0x00,  # horizontal addressing
            segment_remap,
            com_scan,
            0xDA,
            com_pins,  # COM pins
            0x81,
            0xCF,  # contrast
            0xD9,
            0xF1,  # pre-charge
            0xDB,
            0x40,  # VCOMH
            0xA4,  # resume RAM display
            0xA6,  # normal (not inverted)
            0xAF,  # display on
        )

    def _pack_pages(self, image: Image.Image) -> bytes:
        """Convert a row-major 1-bit image into SSD1306 page layout."""
        pages = self.height // 8
        buffer = bytearray(self.width * pages)
        for y in range(self.height):
            page_base = (y // 8) * self.width
            bit = 1 << (y % 8)
            for x in range(self.width):
                if image.getpixel((x, y)):
                    buffer[page_base + x] |= bit
        return bytes(buffer)

    def show(self, image: Image.Image) -> None:
        if image.mode != "1":
            image = image.convert("1", dither=Image.Dither.NONE)
        if image.size != (self.width, self.height):
            image = image.resize((self.width, self.height), Image.Resampling.NEAREST)

        payload = self._pack_pages(image)
        with self._lock:
            self._bus.write_i2c_block_data(self.address, 0x00, [0x21, 0, self.width - 1])
            self._bus.write_i2c_block_data(self.address, 0x00, [0x22, 0, self.height // 8 - 1])
            for start in range(0, len(payload), 32):
                self._bus.write_i2c_block_data(
                    self.address,
                    0x40,
                    list(payload[start : start + 32]),
                )

    def sleep(self) -> None:
        self._write_commands(0xAE)

    def close(self) -> None:
        with suppress(Exception):
            self._bus.close()


class OledRenderer:
    """Pillow-based 1-bit renderer for the 128x32 SSD1306 panel."""

    _ICON_NAMES = (
        "title",
        "artist",
        "paused",
        "playing",
        "repeaton",
        "batt0",
        "batt1",
        "batt2",
        "batt3",
        "battcharge",
    )

    def __init__(
        self,
        display: Ssd1306Raw | None = None,
        assets_dir: str | Path | None = None,
    ) -> None:
        self.display = display if display is not None else Ssd1306Raw()
        self._assets_dir = (
            Path(assets_dir)
            if assets_dir is not None
            else Path(__file__).resolve().parent / "assets"
        )
        self._icons = {name: self._load_icon(name) for name in self._ICON_NAMES}
        self._font = self._load_font()
        self.should_refresh = True

    def _load_icon(self, name: str) -> Image.Image:
        with Image.open(self._assets_dir / f"{name}.bmp") as source:
            return source.convert("1", dither=Image.Dither.NONE)

    @staticmethod
    def _load_font() -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        try:
            return ImageFont.load_default(size=8)
        except TypeError, ImportError:
            return ImageFont.load_default()

    @staticmethod
    def _fit_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
        if draw.textlength(text, font=font) <= max_width:
            return text
        ellipsis = "..."
        while text and draw.textlength(text + ellipsis, font=font) > max_width:
            text = text[:-1]
        return text + ellipsis

    @staticmethod
    def _battery_icon(voltage: float) -> str:
        if voltage > 4.2:
            return "battcharge"
        if voltage < 3.6:
            return "batt0"
        if voltage < 3.7:
            return "batt1"
        if voltage < 3.8:
            return "batt2"
        return "batt3"

    def update_base_display(
        self,
        data: tuple[str, str],
        elapsed: int,
        is_paused: bool,
        is_repeating: bool,
        voltage: float,
    ) -> None:
        frame = Image.new("1", (self.display.width, self.display.height), 0)
        draw = ImageDraw.Draw(frame)

        title = self._fit_text(draw, data[0], self._font, 96)
        artist_width = 40 if is_repeating else 96
        artist = self._fit_text(draw, data[1], self._font, artist_width)
        minutes, seconds = divmod(max(0, elapsed), 60)
        elapsed_text = f"{minutes}:{seconds:02d}"

        draw.text((16, 0), title, font=self._font, fill=1)
        draw.text((16, 8), artist, font=self._font, fill=1)
        draw.text((16, 24), elapsed_text, font=self._font, fill=1)

        frame.paste(self._icons["title"], (0, 0))
        frame.paste(self._icons["artist"], (0, 8))
        frame.paste(self._icons["paused" if is_paused else "playing"], (0, 16))
        if is_repeating:
            frame.paste(self._icons["repeaton"], (56, 8))
        frame.paste(self._icons[self._battery_icon(voltage)], (112, 0))

        self.display.show(frame)
        self.should_refresh = False

    def mark_dirty(self) -> None:
        self.should_refresh = True

    def shutdown_display(self) -> None:
        frame = Image.new("1", (self.display.width, self.display.height), 0)
        draw = ImageDraw.Draw(frame)
        text = "Shutting down..."
        width = draw.textlength(text, font=self._font)
        draw.text(
            ((self.display.width - width) / 2, 8),
            text,
            font=self._font,
            fill=1,
        )
        self.display.show(frame)
        time.sleep(1)
        self.display.sleep()

    def close(self) -> None:
        self.display.close()


# ---------------------------------------------------------------------------
# Battery
# ---------------------------------------------------------------------------


class AttinyAdc:
    """Battery voltage reader for the ATtiny8x7 seesaw ADC."""

    def __init__(
        self,
        bus_num: int = 1,
        address: int = ATTINY_I2C_ADDRESS,
        channel: int = BATTERY_ADC_CHANNEL,
    ) -> None:
        self.address = address
        self.channel = channel
        self._bus = smbus2.SMBus(bus_num)

    def read_raw(self) -> int:
        register = ATTINY_ADC_CHANNEL_OFFSET + self.channel
        write = smbus2.i2c_msg.write(self.address, [ATTINY_ADC_BASE, register])
        self._bus.i2c_rdwr(write)
        time.sleep(0.008)

        read = smbus2.i2c_msg.read(self.address, 2)
        self._bus.i2c_rdwr(read)
        data = bytes(read)
        return (data[0] << 8) | data[1]

    def read_voltage(self) -> float:
        raw = self.read_raw()
        voltage = (raw * ADC_REF_VOLTAGE) / ADC_MAX_VALUE
        return round(voltage * VOLTAGE_DIVIDER_RATIO, 4)

    def close(self) -> None:
        with suppress(Exception):
            self._bus.close()


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------


class MP3Player:
    def __init__(self) -> None:
        self.current_system_voltage = 4.2

        self.dac = TLV320Headphone()
        self.display_manager = OledRenderer()
        self.audio_manager = MpvPlayer()
        try:
            self.audio_manager.load_folder(DATA_MOUNT_DIR)
        except FileNotFoundError as error:
            print(error)

        self.battery_adc = AttinyAdc()
        self.input_handlers = [
            InputHandler(BUTTON_PIN_CENTER, self.audio_manager, self.display_manager, self.dac),
            InputHandler(BUTTON_PIN_UP, self.audio_manager, self.display_manager, self.dac),
            InputHandler(BUTTON_PIN_LEFT, self.audio_manager, self.display_manager, self.dac),
            InputHandler(BUTTON_PIN_DOWN, self.audio_manager, self.display_manager, self.dac),
            InputHandler(BUTTON_PIN_RIGHT, self.audio_manager, self.display_manager, self.dac),
        ]

    def error_handler(self, error: Exception) -> None:
        print(error)
        try:
            with (Path(DATA_MOUNT_DIR) / "error.log").open("a") as log_file:
                log_file.write(f"{time.time()}\n")
                print_exception(error, file=log_file)
        except OSError as log_error:
            print(f"SD card unavailable. Error: {log_error}")
        self.power_off()

    def power_off(self) -> None:
        with suppress(Exception):
            self.audio_manager.stop()
        with suppress(Exception):
            self.display_manager.shutdown_display()
        with suppress(Exception):
            self.display_manager.close()
        for handler in getattr(self, "input_handlers", []):
            handler.close()
        with suppress(Exception):
            self.dac.close()
        with suppress(Exception):
            self.battery_adc.close()

        # Halt the OS cleanly.  A non-daemon fallback timer drops the boost
        # converter's enable line if the halt does not complete in time.
        fallback = threading.Timer(
            POWER_OFF_FALLBACK_SECONDS,
            self._set_power_enable,
            args=(False,),
        )
        fallback.start()
        with suppress(OSError):
            subprocess.run(["poweroff"], check=False)

    @staticmethod
    def _set_power_enable(enabled: bool) -> None:
        value = Value.ACTIVE if enabled else Value.INACTIVE
        with suppress(Exception):
            request = gpiod.request_lines(
                GPIO_CHIP,
                consumer="power-enable",
                config={POWER_EN_PIN: gpiod.LineSettings(direction=Direction.OUTPUT)},
                output_values={POWER_EN_PIN: value},
            )
            try:
                request.set_value(POWER_EN_PIN, value)
            finally:
                request.release()

    def update_battery_voltage(self) -> None:
        try:
            self.current_system_voltage = self.battery_adc.read_voltage()
        except OSError as error:
            print(f"Battery read failed: {error}")

    def should_power_off(self) -> bool:
        if any(handler.should_power_off for handler in self.input_handlers):
            return True
        return 1.0 < self.current_system_voltage < 3.45

    def run(self) -> None:
        last_update = 0.0
        try:
            while True:
                for handler in self.input_handlers:
                    handler.check_button()

                now = time.monotonic()
                if (
                    self.display_manager.should_refresh
                    or now - last_update >= DISPLAY_REFRESH_INTERVAL
                ):
                    self.update_battery_voltage()
                    track = self.audio_manager.get_now_playing()
                    self.display_manager.update_base_display(
                        (track["title"], track["artist"]),
                        self.audio_manager.get_elapsed_time(),
                        self.audio_manager.is_paused,
                        self.audio_manager.should_loop,
                        self.current_system_voltage,
                    )
                    last_update = now

                if self.should_power_off():
                    self.power_off()
                    return

                time.sleep(LOOP_SLEEP)
        except Exception as error:
            self.error_handler(error)
