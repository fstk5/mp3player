from __future__ import annotations

from pathlib import Path
import time
import traceback
import json
import socket
import subprocess
from gc import collect
from traceback import print_exception

import mpv
import gpiod
import smbus2

import queue
import threading
import time
from gpiod.line import Bias, Direction, Edge, Value


# Configuration constants
BUTTON_HOLD_THRESHOLD_DEFAULT_NS = 750_000_000
BUTTON_HOLD_THRESHOLD_POWER_NS = 1_500_000_000
BUTTON_DEBOUNCE_NS = 50_000_000
VOLTAGE_DIVIDER_RATIO = 2.0
ADC_MAX_VALUE = 65535
ADC_REF_VOLTAGE = 3.3
AUDIO_STOP_DELAY = 0.05  # seconds to wait after stopping audio


class MpvPlayer:
    def __init__(self, sock_path: str = "/tmp/mpv.sock", audio_device: str | None = None):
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
                    self.command(["get_property", "mpv-version"])
                    return
                except OSError:
                    pass
            time.sleep(0.05)
        raise RuntimeError("Timed out waiting for mpv IPC socket")

    def command(self, args: list) -> dict:
        payload = json.dumps({"command": args}).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1.0)
            client.connect(self.sock_path)
            client.sendall(payload)
            chunks = []
            while True:
                data = client.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
        line = b"".join(chunks).decode("utf-8", errors="replace").splitlines()[0]
        return json.loads(line)

    def load_folder(self, music_dir: str) -> None:
        files = sorted(
            str(p)
            for p in Path(music_dir).rglob("*")
            if p.is_file() and p.suffix.lower() in {".mp3", ".wav"}
        )
        if not files:
            raise FileNotFoundError(f"No MP3 or WAV files found in {music_dir}")

        # Load the first track, then append the rest to mpv's playlist queue
        self.command(["loadfile", files[0], "replace"])
        for path in files[1:]:
            self.command(["loadfile", path, "append"])

    def toggle_pause(self) -> None:
        self.command(["cycle", "pause"])

    def next_track(self) -> None:
        self.command(["playlist-next", "force"])

    def prev_track(self) -> None:
        self.command(["playlist-prev", "force"])

    def toggle_loop_one(self) -> None:
        # Cycles between no single-file loop ('no') and repeating current track ('inf')
        resp = self.command(["get_property", "loop-file"])
        current = resp.get("data")
        next_val = "inf" if current in (None, False, "no") else "no"
        self.command(["set_property", "loop-file", next_val])

    def get_now_playing(self) -> dict:
        meta = self.command(["get_property", "metadata"]).get("data") or {}
        path = self.command(["get_property", "path"]).get("data") or ""
        fallback_title = Path(path).stem if path else "Idle"
        return {
            "title": meta.get("title") or meta.get("TITLE") or fallback_title,
            "artist": meta.get("artist") or meta.get("ARTIST") or "Unknown Artist",
            "path": path,
        }

    def stop(self) -> None:
        try:
            self.command(["quit"])
        except OSError:
            pass
        if self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=3)


class InputHandler:
    def __init__(
        self,
        targetPin: int,
        audio_manager: MpvPlayer,
        display_manager: DisplayManager,
        chip_path: str = "/dev/gpiochip0",
        debounce_ns: int = BUTTON_DEBOUNCE_NS,
    ) -> None:
        self.audio_manager = audio_manager
        self.display_manager = display_manager
        self.pin = targetPin
        self.chip_path = chip_path
        self.debounce_ns = debounce_ns

        self.should_power_off = False
        self.button_was_pressed = False
        self.press_start_time = 0
        self.last_edge_time = 0
        self.hold_triggered = False

        if self.pin == 1:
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

        # Drain any queued edge events to update press/release state cleanly
        while self._request.wait_edge_events(timeout=0):
            for event in self._request.read_edge_events():
                if event.line_offset != self.pin:
                    continue
                if now - self.last_edge_time < self.debounce_ns:
                    continue
                self.last_edge_time = now

                if event.event_type == Edge.FALLING and not self.button_was_pressed:
                    # Button was just pressed down, do not trigger any event yet
                    self.press_start_time = now
                    self.button_was_pressed = True
                    self.hold_triggered = False

                elif event.event_type == Edge.RISING and self.button_was_pressed:
                    # Button was just released
                    if not self.hold_triggered:
                        self.click_action()
                    self.button_was_pressed = False
                    self.hold_triggered = False

        # Button is currently being held down
        if (
            self.button_was_pressed
            and not self.hold_triggered
            and (now - self.press_start_time) >= self.hold_threshold
        ):
            self.hold_action()

    def hold_action(self) -> None:
        self.hold_triggered = True
        if self.pin == 26:
            self.set_should_power_off()
        elif self.pin == 5:
            self.audio_manager.toggle_loop_one()
        self.display_manager.mark_dirty()

    def click_action(self) -> None:
        if self.pin in 26:
            self.audio_manager.toggle_pause()
        elif self.pin == 13:
            self.audio_manager.increase_volume()
        elif self.pin == 5:
            self.audio_manager.prev_track()
        elif self.pin == 19:
            self.audio_manager.next_track()
        self.display_manager.mark_dirty()

    def set_should_power_off(self) -> None:
        self.should_power_off = True

    def close(self) -> None:
        if hasattr(self, "_request"):
            self._request.release()


class DisplayManager:
    def __init__(self, i2c: busio.I2C) -> None:
        display_bus = i2cdisplaybus.I2CDisplayBus(i2c, device_address=0x3C)
        self.display_device = adafruit_displayio_ssd1306.SSD1306(display_bus, width=128, height=32)
        self.display = self.display_device
        self.display.auto_refresh = False
        self.display.rotation = 180
        self.splash = displayio.Group()
        self.splash.append(displayio.Group())
        self.display.root_group = self.splash

        self.should_refresh = False

        self.info_group = displayio.Group()
        self.title_text = label.Label(terminalio.FONT, text="", color=0xFFFFFF, x=16, y=0)
        self.artist_text = label.Label(terminalio.FONT, text="", color=0xFFFFFF, x=16, y=8)
        self.elapsed_text = label.Label(terminalio.FONT, text="", color=0xFFFFFF, x=16, y=24)

        # initialize icons
        title_icon = displayio.OnDiskBitmap("/assets/title.bmp")
        self.drawn_title_icon = displayio.TileGrid(
            title_icon, pixel_shader=displayio.ColorConverter(), x=0, y=0
        )

        artist_icon = displayio.OnDiskBitmap("/assets/artist.bmp")
        self.drawn_artist_icon = displayio.TileGrid(
            artist_icon, pixel_shader=displayio.ColorConverter(), x=0, y=8
        )

        paused_icon = displayio.OnDiskBitmap("/assets/paused.bmp")
        self.drawn_paused_icon = displayio.TileGrid(
            paused_icon, pixel_shader=displayio.ColorConverter(), x=0, y=25
        )

        playing_icon = displayio.OnDiskBitmap("/assets/playing.bmp")
        self.drawn_playing_icon = displayio.TileGrid(
            playing_icon, pixel_shader=displayio.ColorConverter(), x=0, y=25
        )

        enabled_repeat_icon = displayio.OnDiskBitmap("/assets/repeaton.bmp")
        self.drawn_enabled_repeat_icon = displayio.TileGrid(
            enabled_repeat_icon, pixel_shader=displayio.ColorConverter(), x=56, y=8
        )

        del (
            title_icon,
            artist_icon,
            paused_icon,
            playing_icon,
            enabled_repeat_icon,
        )
        collect()

        battery_level_0_icon = displayio.OnDiskBitmap("/assets/batt0.bmp")
        battery_level_1_icon = displayio.OnDiskBitmap("/assets/batt1.bmp")
        battery_level_2_icon = displayio.OnDiskBitmap("/assets/batt2.bmp")
        battery_level_3_icon = displayio.OnDiskBitmap("/assets/batt3.bmp")
        battery_level_charging_icon = displayio.OnDiskBitmap("/assets/battcharge.bmp")
        self.drawn_battery_icons = [
            displayio.TileGrid(
                battery_level_0_icon,
                pixel_shader=displayio.ColorConverter(),
                x=112,
                y=0,
            ),
            displayio.TileGrid(
                battery_level_1_icon,
                pixel_shader=displayio.ColorConverter(),
                x=112,
                y=0,
            ),
            displayio.TileGrid(
                battery_level_2_icon,
                pixel_shader=displayio.ColorConverter(),
                x=112,
                y=0,
            ),
            displayio.TileGrid(
                battery_level_3_icon,
                pixel_shader=displayio.ColorConverter(),
                x=112,
                y=0,
            ),
            displayio.TileGrid(
                battery_level_charging_icon,
                pixel_shader=displayio.ColorConverter(),
                x=112,
                y=0,
            ),
        ]

        del (
            battery_level_0_icon,
            battery_level_1_icon,
            battery_level_2_icon,
            battery_level_3_icon,
            battery_level_charging_icon,
        )
        collect()

        self.info_group.append(self.drawn_title_icon)
        self.info_group.append(self.title_text)
        self.info_group.append(self.drawn_artist_icon)
        self.info_group.append(self.artist_text)
        self.info_group.append(self.elapsed_text)

    def update_base_display(
        self,
        data: tuple[str, str],
        elapsed: int,
        is_paused: bool,
        is_repeating: bool,
        voltage: float,
    ) -> None:
        # Safely clear the info_group
        while len(self.info_group) > 0:
            self.info_group.pop()

        # Update label text strings (do not create new Label objects!)
        self.title_text.text = data[0]
        self.artist_text.text = data[1]
        minutes, seconds = divmod(elapsed, 60)
        self.elapsed_text.text = f"{minutes}:{seconds:02d}"

        # Append static base layers back
        self.info_group.append(self.drawn_title_icon)
        self.info_group.append(self.title_text)
        self.info_group.append(self.drawn_artist_icon)
        self.info_group.append(self.artist_text)
        self.info_group.append(self.elapsed_text)

        # Append dynamic status icons
        if is_paused:
            self.info_group.append(self.drawn_paused_icon)
        else:
            self.info_group.append(self.drawn_playing_icon)

        if is_repeating:
            self.info_group.append(self.drawn_enabled_repeat_icon)

        if voltage > 4.2:
            self.info_group.append(self.drawn_battery_icons[4])
        elif voltage < 3.6:
            self.info_group.append(self.drawn_battery_icons[0])
        elif voltage < 3.7:
            self.info_group.append(self.drawn_battery_icons[1])
        elif voltage < 3.8:
            self.info_group.append(self.drawn_battery_icons[2])
        else:
            self.info_group.append(self.drawn_battery_icons[3])

        self.display.refresh()
        collect()
        self.should_refresh = False

    def mark_dirty(self) -> None:
        self.should_refresh = True

    def shutdown_display(self) -> None:
        if len(self.splash) > 0:
            self.splash.pop()
        shutdown_group = displayio.Group()
        shutdown_text = label.Label(
            terminalio.FONT, text="Shutting down...", color=0xFFFFFF, x=16, y=8
        )
        shutdown_group.append(shutdown_text)
        self.splash.append(shutdown_group)
        self.display.refresh()
        time.sleep(1)
        self.display.sleep()
        del (
            shutdown_group,
            shutdown_text,
            self.splash,
            self.display,
            self.display_device,
            self.drawn_title_icon,
            self.drawn_artist_icon,
            self.drawn_paused_icon,
            self.drawn_playing_icon,
            self.drawn_enabled_repeat_icon,
            self.drawn_battery_icons,
        )
        collect()


class MP3Player:
    def __init__(self) -> None:
        displayio.release_displays()
        self.i2c = board.I2C()
        self.seesaw = Seesaw(self.i2c)
        pin_mask = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 3) | (1 << 20)
        self.seesaw.pin_mode_bulk(pin_mask, self.seesaw.INPUT_PULLUP)
        self.audio_manager = AudioManager(self.i2c, self.seesaw)
        self.display_manager = DisplayManager(self.i2c)
        self.input_handlers = [
            InputHandler(26, self.audio_manager, self.display_manager),  # select
            InputHandler(13, self.audio_manager, self.display_manager),  # up
            InputHandler(5, self.audio_manager, self.display_manager),  # left
            InputHandler(6, self.audio_manager, self.display_manager),  # down
            InputHandler(19, self.audio_manager, self.display_manager),  # right
        ]
        self.current_system_voltage = 4.2
        self.battery_pin = analogio.AnalogIn(board.D1)

    def error_handler(self, error: Exception) -> None:
        print(error)
        try:
            with Path("/error/error.log").open("a") as f:
                f.write(str(time.time()) + "\n")
                print_exception(error, file=f)
        except Exception as e:
            print("SD card unavailable. Error: " + str(e))
        self.power_off()

    def power_off(self) -> None:
        try:
            self.audio_manager.stop_audio()
        except Exception as e:
            print("Error stopping audio. Error: " + str(e))
        try:
            self.display_manager.shutdown_display()
        except Exception as e:
            print("Error shutting down display. Error: " + str(e))
        displayio.release_displays()
        wakeup = pin.PinAlarm(pin=board.D0, value=False, pull=True)
        alarm.exit_and_deep_sleep_until_alarms(wakeup)

    def update_battery_voltage(self) -> None:
        raw = self.battery_pin.value
        system_voltage = (raw * ADC_REF_VOLTAGE) / ADC_MAX_VALUE
        self.current_system_voltage = round((system_voltage * VOLTAGE_DIVIDER_RATIO), 4)

    def should_power_off(self) -> bool:
        for handler in self.input_handlers:
            if handler.should_power_off:
                return True
        return 3.45 > self.current_system_voltage > 1

    def run(self) -> None:
        ticker = 0
        try:
            last_update = time.monotonic()
            while True:
                for handler in self.input_handlers:
                    handler.check_button()
                now = time.monotonic()
                self.audio_manager.song_end_listener()
                if now - last_update > 0.85:
                    self.update_battery_voltage()
                    self.display_manager.update_base_display(
                        self.audio_manager.current_audio_data,
                        self.audio_manager.get_elapsed_time(),
                        self.audio_manager.is_paused,
                        self.audio_manager.should_loop,
                        self.current_system_voltage,
                    )
                    last_update = now

                if self.should_power_off():
                    self.power_off()

                ticker += 1
                if ticker >= 480:
                    collect()
                    ticker = 0
                time.sleep(0.175)
        except Exception as e:
            self.error_handler(e)
