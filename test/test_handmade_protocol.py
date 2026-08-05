import struct
from pathlib import Path

import pytest

from emu import Emulator


FIRMWARE = Path(__file__).parent.parent / "handmade" / "build" / "firmware.bin"
CONTROL_REGS = (0xB480, 0xC656, 0xE764, 0xC659, 0xB455, *range(0xB264, 0xB268), *range(0xB26C, 0xB270), 0xB250, 0xB251)
DMA_APERTURES = {
    0xB264: 0x08, 0xB265: 0x00, 0xB266: 0x08, 0xB267: 0x08,
    0xB26C: 0x08, 0xB26D: 0x20, 0xB26E: 0x08, 0xB26F: 0x28,
    0xB250: 0x00, 0xB251: 0x00,
}
BRIDGE_CONFIG = {
    0xB410: 0x1B, 0xB411: 0x21, 0xB412: 0x24, 0xB413: 0x63,
    0xB415: 0x06, 0xB416: 0x04, 0xB417: 0x00, 0xB418: 0x24,
    0xB419: 0x63, 0xB41A: 0x1B, 0xB41B: 0x21,
    0xB420: 0x1B, 0xB421: 0x21, 0xB422: 0x24, 0xB423: 0x63,
    0xB425: 0x06, 0xB426: 0x04, 0xB427: 0x00, 0xB428: 0x24,
    0xB429: 0x63, 0xB42A: 0x1B, 0xB42B: 0x21,
}
BANK1_ROUTING = {0x4084: 0x22, 0x5084: 0x22, 0x6043: 0x70, 0x6025: 0x80}


@pytest.fixture
def handmade_emulator():
    if not FIRMWARE.exists(): pytest.skip("build handmade firmware first with `make -C handmade wrapped`")
    emu = Emulator(log_uart=False, usb_delay=1000)
    emu.load_firmware(str(FIRMWARE))
    emu.reset()
    emulate_forwarding_commit(emu)
    emu.hw.usb_controller.connect(speed=2)
    emu.run(max_cycles=100000)
    return emu


@pytest.fixture
def handmade_usb3_emulator():
    if not FIRMWARE.exists(): pytest.skip("build handmade firmware first with `make -C handmade wrapped`")
    emu = Emulator(log_uart=False, usb_delay=1000)
    emu.load_firmware(str(FIRMWARE))
    emu.reset()
    emulate_forwarding_commit(emu)
    # The emulator's C startup clears low XDATA, while a hardware CPU reset retains it.
    for addr, value in zip(range(0xBC3, 0xBC7), bytes.fromhex("a55aa55a")):
        emu.memory.xdata_read_hooks[addr] = lambda _, value=value: value
    emu.hw.regs[0xB450] = 0x78
    emu.hw.usb_controller.connect(speed=2)
    emu.run(max_cycles=500000)
    return emu


def emulate_forwarding_commit(emu):
    def write_b455(hw, addr, value):
        hw.regs[addr] = 0x02 if value == 0x04 else value
    emu.hw.write_callbacks[0xB455] = write_b455


def queue_handmade_control(emu, request_type, request, value=0, index=0, length=0):
    emu.hw.usb_controller.inject_control_transfer(request_type, request, value, index, length)
    # The generic injector models the stock handler. Handmade firmware dispatches EP0 on 9101.1.
    emu.hw.regs[0x9101] = 0x02
    emu.hw.regs[0xC802] = 0x01
    emu.hw.regs[0x9091] = 0x01


def run_control(emu, cycles=100000): emu.run(max_cycles=emu.cpu.cycles + cycles)


@pytest.mark.parametrize("requested,expected", [(8, 8), (16, 16), (64, 16)])
def test_firmware_info_record(handmade_emulator, requested, expected):
    emu = handmade_emulator
    queue_handmade_control(emu, 0xC0, 0xF4, length=requested)
    run_control(emu)

    record = bytes(emu.hw.regs.get(0x9E00 + i, 0) for i in range(16))
    assert struct.unpack("<4sBBHII", record) == (b"TG24", 1, 0, 16, 0x7F, 4)
    assert (emu.hw.regs.get(0x9003), emu.hw.regs.get(0x9004)) == (0, expected)


def test_cold_boot_commits_gpu_post_train_state(handmade_usb3_emulator):
    emu = handmade_usb3_emulator
    assert {addr: emu.hw.regs.get(addr, 0) for addr in DMA_APERTURES} == DMA_APERTURES
    assert {addr: emu.hw.regs.get(addr, 0) for addr in BRIDGE_CONFIG} == BRIDGE_CONFIG
    assert {addr: emu.memory.xdata[addr] for addr in BANK1_ROUTING} == BANK1_ROUTING
    assert emu.hw.regs[0xB431] == 0x0C
    assert emu.hw.regs[0xB481] & 0x03 == 0x03
    assert emu.hw.regs[0xB2D5] == 0x01
    assert emu.hw.regs[0xC428] & 0x20
    assert emu.hw.regs[0xC450] & 0x04
    assert emu.hw.regs[0xC4EB] & 0x01
    assert emu.hw.regs[0xC4ED] & 0x01


def record_control_writes(emu, addresses=CONTROL_REGS):
    events = []
    for addr in addresses:
        original = emu.hw.write_callbacks.get(addr)
        def record(hw, written_addr, value, original=original):
            events.append((written_addr, value))
            if original is not None: original(hw, written_addr, value)
            else: hw.regs[written_addr] = value
        emu.hw.write_callbacks[addr] = record
    return events


def run_status_in(emu):
    emu.hw.regs.update({0x9101: 0x02, 0xC802: 0x01, 0x9091: 0x10})
    emu.hw._pending_usb_interrupt = True
    run_control(emu)


def run_link_event(emu):
    emu.hw.regs.update({0x9101: 0x10, 0xC802: 0x01})
    emu.hw._pending_usb_interrupt = True
    run_control(emu)


def test_link_event_9302_bit5_is_acknowledged_before_bit2(handmade_emulator):
    emu = handmade_emulator
    acks = []
    emu.hw.regs.update({0x9302: 0x24, 0x9300: 0})

    def record_w1c(hw, addr, value):
        acks.append(value)
        hw.regs[addr] &= ~value
    emu.hw.write_callbacks[0x9302] = record_w1c

    run_link_event(emu)
    assert acks == [0x20]
    assert emu.hw.regs[0x9302] == 0x04

    run_link_event(emu)
    assert acks == [0x20, 0x04]
    assert emu.hw.regs[0x9302] == 0


def test_f2_setup_republishes_sram_producer(handmade_emulator):
    emu = handmade_emulator
    emu.hw.regs.update({0xC401: 0xA0, 0xC414: 0x85, 0xC429: 0xE7})
    events = record_control_writes(emu, (0xC401, 0xC414, 0xC429))
    queue_handmade_control(emu, 0x40, 0xF2, value=1, index=0x0203)
    run_control(emu)

    assert events == [
        (0xC401, 0xA2), (0xC414, 0x85), (0xC429, 0xE0), (0xC401, 0xA0),
        (0xC414, 0x83), (0xC429, 0x03),
    ]


def test_consecutive_f2_writes_each_republish_and_release_producer(handmade_emulator):
    emu = handmade_emulator
    emu.hw.regs.update({0xC401: 0xA0, 0xC414: 0x05, 0xC429: 0xE7})
    events = record_control_writes(emu, (0xC401, 0xC414, 0xC429))

    for slot in (3, 7):
        queue_handmade_control(emu, 0x40, 0xF2, value=1, index=0x0100 | slot)
        run_control(emu)
        run_status_in(emu)

    assert events == [
        (0xC401, 0xA2), (0xC414, 0x85), (0xC429, 0xE0), (0xC401, 0xA0),
        (0xC414, 0x83), (0xC429, 0x03), (0xC414, 0x03),
        (0xC401, 0xA2), (0xC414, 0x83), (0xC429, 0x00), (0xC401, 0xA0),
        (0xC414, 0x87), (0xC429, 0x07), (0xC414, 0x07),
    ]


@pytest.mark.parametrize("direction,expected", [(0x0000, 0x03), (0x8000, 0x83)])
def test_f2_status_releases_only_bulk_out_producer(handmade_emulator, direction, expected):
    emu = handmade_emulator
    events = record_control_writes(emu, (0xC414,))
    queue_handmade_control(emu, 0x40, 0xF2, value=direction | 1, index=0x0203)
    run_control(emu)
    mark = len(events)

    run_status_in(emu)

    assert emu.hw.regs[0xC414] == expected
    assert events[mark:] == ([(0xC414, 0x03)] if direction == 0 else [])


def test_new_setup_cancels_pending_f2_release(handmade_emulator):
    emu = handmade_emulator
    emu.hw.regs[0xC414] = 0x85
    queue_handmade_control(emu, 0x40, 0xF2, value=1, index=0x0203)
    run_control(emu)

    queue_handmade_control(emu, 0xC0, 0xF4, length=16)
    run_control(emu)
    run_status_in(emu)

    assert emu.hw.regs[0xC414] == 0x83


def test_f3_power_on_commits_lane_control_after_training(handmade_emulator):
    emu = handmade_emulator
    queue_handmade_control(emu, 0x40, 0xF3, value=1)
    emu.hw.regs[0xB450] = 0x78
    emu.hw.regs[0xC659] = 0
    events = record_control_writes(emu)
    run_control(emu)

    assert events[:5] == [(0xB480, 0x01), (0xC656, 0x20), (0xE764, 0x1C), (0xB480, 0x00), (0xC659, 0x01)]
    assert events[5:15] == list(DMA_APERTURES.items())
    assert [value for addr, value in events if addr == 0xB455] == [0x02, 0x04, 0x02]
    assert {addr: emu.hw.regs.get(addr, 0) for addr in DMA_APERTURES} == DMA_APERTURES
    assert emu.hw.regs[0xB431] == 0x0C


def test_f3_power_on_repairs_reduced_dma_apertures(handmade_emulator):
    emu = handmade_emulator
    emu.hw.regs.update({0xB267: 0x02, 0xB26F: 0x22, 0xB450: 0x78, 0xC659: 0})
    queue_handmade_control(emu, 0x40, 0xF3, value=1)
    run_control(emu)

    assert emu.hw.regs[0xB267] == 0x08
    assert emu.hw.regs[0xB26F] == 0x28


def test_set_configuration_cycles_dma_bridge_reset(handmade_emulator):
    emu = handmade_emulator
    events = []
    emu.hw.regs.update({0xB298: 0x10, 0xC450: 0x02})
    def record_reset(hw, addr, value):
        events.append(value)
        hw.regs[addr] = value
    emu.hw.write_callbacks[0xB298] = record_reset
    queue_handmade_control(emu, 0x00, 0x09)
    run_control(emu)

    assert events == [0x14, 0x10]


def test_f3_power_off_asserts_perst_before_removing_rails(handmade_emulator):
    emu = handmade_emulator
    queue_handmade_control(emu, 0x40, 0xF3, value=0)
    emu.hw.regs.update({0xB480: 0x00, 0xC656: 0x20, 0xE764: 0x1C, 0xC659: 0x01})
    events = record_control_writes(emu)
    run_control(emu)

    assert events[:4] == [(0xB480, 0x01), (0xE764, 0x00), (0xC659, 0x00), (0xC656, 0x00)]
