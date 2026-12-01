import time
from contextlib import suppress

import gpiod
import smbus2

I2C_ADDR = 0x18


class TLV320Headphone:
    def __init__(self, bus_num=1, rst_pin=23):
        self.bus = smbus2.SMBus(bus_num)
        self.vol: int = -35
        self._hardware_reset(rst_pin)
        self._init_headphone_44k1()

    @staticmethod
    def _hardware_reset(pin):
        # Toggle RST low -> high using libgpiod v2
        with gpiod.request_lines(
            "/dev/gpiochip0",
            consumer="tlv320-rst",
            config={pin: gpiod.LineSettings(direction=gpiod.line.Direction.OUTPUT)},
        ) as req:
            req.set_value(pin, gpiod.line.Value.INACTIVE)
            time.sleep(0.01)
            req.set_value(pin, gpiod.line.Value.ACTIVE)
            time.sleep(0.01)

    def _page(self, page):
        self.bus.write_byte_data(I2C_ADDR, 0x00, page)

    def _reg(self, page, reg, val):
        self._page(page)
        self.bus.write_byte_data(I2C_ADDR, reg, val)

    def _init_headphone_44k1(self):
        # 1. Software reset
        self._reg(0, 0x01, 0x01)
        time.sleep(0.01)

        # 2. Clocking: PLL_CLKIN = BCLK (0x01), CODEC_CLKIN = PLL_CLK (0x03) -> 0x07
        # BCLK for 44.1kHz 16-bit stereo = 1.4112 MHz; PLL P=1, R=2, J=32 -> 90.3168 MHz
        self._reg(0, 0x04, 0x07)  # PLL_CLKIN=BCLK, CODEC_CLKIN=PLL
        self._reg(0, 0x06, 0x20)  # PLL J = 32
        self._reg(0, 0x07, 0x00)  # PLL D MSB = 0
        self._reg(0, 0x08, 0x00)  # PLL D LSB = 0
        self._reg(0, 0x05, 0x92)  # Power up PLL, P=1, R=2

        # Dividers: NDAC=8, MDAC=2, DOSR=128 -> 90.3168MHz / (8 * 2 * 128) = 44.1 kHz
        self._reg(0, 0x0B, 0x88)  # NDAC powered up, value = 8
        self._reg(0, 0x0C, 0x82)  # MDAC powered up, value = 2
        self._reg(0, 0x0D, 0x00)  # DOSR MSB = 0
        self._reg(0, 0x0E, 0x80)  # DOSR LSB = 128

        # 3. Audio Interface: Standard I2S, 16-bit word length
        self._reg(0, 0x1B, 0x00)

        # 4. DAC Processing & Power-up
        self._reg(0, 0x3C, 0x01)  # PRB_P1 processing block
        self._reg(0, 0x3F, 0xD4)  # Power up Left & Right DACs, normal data path
        self._reg(0, 0x40, 0x00)  # Unmute Left & Right DACs

        # 5. Page 1: Route DACs to Headphone Drivers (HPL/HPR) & power them up
        self._reg(1, 0x23, 0x44)  # Route Left DAC to HPL, Right DAC to HPR
        self._reg(1, 0x1F, 0xC4)  # Power up HPL & HPR drivers
        self._reg(1, 0x28, 0x06)  # Unmute HPL driver (0 dB gain)
        self._reg(1, 0x29, 0x06)  # Unmute HPR driver (0 dB gain)

        # Analog volume to HPL/HPR (0x00 = 0dB max, higher = attenuation)
        self._reg(1, 0x24, 0x90)  # Enable HPL analog vol + set initial level
        self._reg(1, 0x25, 0x90)  # Enable HPR analog vol + set initial level

    def set_volume_db(self, db):
        """Set digital DAC volume in dB (-63.5 to 0.0 dB)."""
        db = max(-63.5, min(0.0, db))
        val = round(db * 2) & 0xFF
        self._reg(0, 0x41, val)  # Left DAC digital vol
        self._reg(0, 0x42, val)  # Right DAC digital vol

    def increase_volume(self):
        self.vol += 2
        if self.vol > 0:
            self.vol = 0

        self.set_volume_db(self.vol)

    def decrease_volume(self):
        self.vol -= 2
        if self.vol < -48:
            self.vol = -48

        self.set_volume_db(self.vol)

    def close(self):
        with suppress(Exception):
            self.bus.close()
