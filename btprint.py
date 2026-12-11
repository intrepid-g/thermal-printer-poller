"""Print text or a PNG on an M120-style BLE thermal printer.

    btprint 'Line one\nLine two'
    btprint -i picture.png
    btprint --feed 8 'more paper after'     # blank lines after the print (default 4, 0-255)
    btprint --no-rule 'no separator line'   # skip the rule drawn under each print
    btprint todo '{"title":"Grocery run","subtitle":"Mon 16 Nov 2026","show_totals":true,
                   "items":[{"text":"Milk","done":false},{"text":"Bananas","done":true}]}'
    btprint todo < list.json                # JSON from stdin when no argument is given

The printer's BLE address (a macOS-assigned UUID) is asked once, then saved.
"""

import asyncio
import json
from datetime import date
import sys

import usb.backend.libusb1
import usb.core
import usb.util
from bleak import BleakClient, BleakScanner
from PIL import Image, ImageDraw, ImageFont

import config
from todo import draw_todo, parse_todo

WRITE_CHAR = "0000ff02-0000-1000-8000-00805f9b34fb"
WIDTH = 384
CHUNK = 180
DEFAULT_FEED = 4
RULE_HEIGHT = 12  # rows of paper the separator takes; the line itself is 3 px thick
USB_VENDOR, USB_PRODUCT = 0x0483, 0x5740  # the M120 as macOS lists it: USB printer class, bulk OUT endpoint
USB_CHUNK = 4096
LIBUSB_PATHS = ("/opt/homebrew/lib/libusb-1.0.dylib", "/usr/local/lib/libusb-1.0.dylib")  # launchd has no brew env
NAME_HINT = "Q244"  # how this printer advertises itself; a scan lists these first


def wrap(text: str, font, max_width: int) -> list[str]:
    """Greedy word wrap per line; a word wider than the paper is left to clip (ponytail: split by character if it ever matters)."""
    out = []
    for line in text.split("\n"):
        current = ""
        for word in line.split(" "):
            candidate = f"{current} {word}" if current else word
            if current and font.getlength(candidate) > max_width:
                out.append(current)
                current = word
            else:
                current = candidate
        out.append(current)
    return out


def render(text: str) -> Image.Image:
    font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 40)
    lines = wrap(text, font, WIDTH - 20)
    image = Image.new("1", (WIDTH, len(lines) * 56 + 20), 1)
    draw = ImageDraw.Draw(image)
    for i, line in enumerate(lines):
        draw.text((10, 10 + i * 56), line, font=font, fill=0)
    return image


def from_image(path) -> Image.Image:
    image = Image.open(path).convert("L")
    return image.resize((WIDTH, int(image.height * WIDTH / image.width))).convert("1")


def ask_address(_prompt: str) -> str:
    """Scan for BLE devices and let the user pick one, or paste an address."""
    print("Scanning for Bluetooth devices (5 s)...", file=sys.stderr)
    found = asyncio.run(BleakScanner.discover(timeout=5))
    found.sort(key=lambda d: not (d.name or "").startswith(NAME_HINT))
    for i, device in enumerate(found):
        print(f"  {i}: {device.name or '(unnamed)'}  {device.address}", file=sys.stderr)
    choice = input("Number from the list, or paste the printer's address: ").strip()
    return found[int(choice)].address if choice.isdigit() and int(choice) < len(found) else choice


def printer_address() -> str:
    return config.get("printer_addr", "", ask=ask_address)


def with_rule(image: Image.Image) -> Image.Image:
    """Append a horizontal rule so consecutive prints are visibly separated."""
    out = Image.new("1", (WIDTH, image.height + RULE_HEIGHT), 1)
    out.paste(image, (0, 0))
    y = image.height + RULE_HEIGHT // 2
    ImageDraw.Draw(out).rectangle((0, y - 1, WIDTH, y + 1), fill=0)
    return out


def feed_lines(override: int | None = None) -> int:
    value = override if override is not None else int(config.get_optional("feed", str(DEFAULT_FEED)))
    return max(0, min(255, value))


def rule_enabled(override: bool | None = None) -> bool:
    if override is not None:
        return override
    return config.get_optional("rule", "1").strip().lower() not in ("0", "false", "no", "off")


def usb_backend():
    for path in LIBUSB_PATHS:
        backend = usb.backend.libusb1.get_backend(find_library=lambda _name, path=path: path)
        if backend:
            return backend
    return usb.backend.libusb1.get_backend()


def usb_device():
    """The printer if USB is enabled and it is plugged in now, else None. Each call looks afresh."""
    # USB stays opt-in: with the M120 switched OFF its USB chip still enumerates and accepts writes silently, so
    # USB cannot tell "printer off" from "printer on" and jobs would be marked printed with no paper. BLE advertising
    # only exists while it is on, so BLE is the honest online check.
    if config.get_optional("usb", "0").strip().lower() in ("0", "false", "no", "off"):
        return None
    return usb.core.find(idVendor=USB_VENDOR, idProduct=USB_PRODUCT, backend=usb_backend())


BAND_ROWS = 1024  # one GS v 0 block per band: a long list is many short blocks, never one huge one (height is 2 bytes)


def payload(image: Image.Image, feed: int) -> bytes:
    bands = []
    for top in range(0, image.height, BAND_ROWS):
        band = image.crop((0, top, WIDTH, min(top + BAND_ROWS, image.height)))
        raster = band.point(lambda p: 0 if p else 1).convert("1").tobytes()
        bands.append(b"\x1dv0\x00" + (WIDTH // 8).to_bytes(2, "little") + band.height.to_bytes(2, "little") + raster)
    return b"\x1b@" + b"".join(bands) + b"\x1bd" + bytes([feed])


def send_usb(device, data: bytes) -> None:
    usb.util.claim_interface(device, 0)
    try:
        out = usb.util.find_descriptor(
            device.get_active_configuration()[(0, 0)],
            custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT,
        )
        for i in range(0, len(data), USB_CHUNK):
            out.write(data[i : i + USB_CHUNK], timeout=10000)
    finally:
        usb.util.release_interface(device, 0)
        usb.util.dispose_resources(device)


async def reachable(address: str, timeout: float = 8) -> bool:
    """True when the printer is advertising now (a scan returns as soon as it is seen)."""
    return await BleakScanner.find_device_by_address(address, timeout=timeout) is not None


def printer_online() -> bool:
    return usb_device() is not None or asyncio.run(reachable(printer_address()))


NOTIFY_CHAR = "0000ff03-0000-1000-8000-00805f9b34fb"
QUIET_S, MAX_WAIT_S = 3.0, 120.0  # the printer notifies while it prints; hang up only after QUIET_S of silence
# tried QUIET_S alone → long images cut off at ~800 rows: the printer goes quiet while it still prints, and the
# hang-up drops the rest of its buffer. So also stay connected for the time the paper takes to come out.
ROWS_PER_S = 25  # ponytail: conservative M120 estimate (measured ~36); slower is only a longer wait


def min_print_seconds(rows: int) -> float:
    return min(MAX_WAIT_S, rows / ROWS_PER_S)


async def send(image: Image.Image, address: str, feed: int) -> None:
    data = payload(image, feed)
    loop = asyncio.get_running_loop()
    last = loop.time()

    def heard(_handle, _data) -> None:
        nonlocal last
        last = loop.time()

    async with BleakClient(address, timeout=20) as client:
        await client.start_notify(NOTIFY_CHAR, heard)
        done_at = loop.time() + min_print_seconds(image.height)
        for i in range(0, len(data), CHUNK):
            await client.write_gatt_char(WRITE_CHAR, data[i : i + CHUNK], response=True)
            # tried response=False + sleep(0.02), then acked writes alone → long images (~70 KB) cut off midway:
            # the printer buffer overflows and drops bytes. Pace the send near the paper speed instead.
            await asyncio.sleep(CHUNK / (ROWS_PER_S * WIDTH // 8))
        start = loop.time()
        while (loop.time() - last < QUIET_S or loop.time() < done_at) and loop.time() - start < MAX_WAIT_S:
            await asyncio.sleep(0.25)


def print_image(image: Image.Image, feed: int | None = None, rule: bool | None = None) -> None:
    if rule_enabled(rule):
        image = with_rule(image)
    device = usb_device()  # USB first: no pairing, no advertising to lose; BLE is the fallback
    if device is not None:
        send_usb(device, payload(image, feed_lines(feed)))
    else:
        asyncio.run(send(image, printer_address(), feed_lines(feed)))


MENLO = "/System/Library/Fonts/Menlo.ttc"  # monospace: the check-box list lines up


def todo_image(raw: str) -> Image.Image:
    """A to-do JSON document drawn with check-boxes; SystemExit with a message when it is bad."""
    try:
        data = json.loads(raw)
        todo = parse_todo(data.get("title"), data.get("subtitle"), data.get("items"),
                          bool(data.get("show_totals")), bool(data.get("only_todos")), date.today(),
                          data.get("sort"))
    except (ValueError, AttributeError) as exc:
        sys.exit(f"btprint todo: {exc}")
    return draw_todo(todo, ImageFont.truetype(MENLO, 22), ImageFont.truetype(MENLO, 28, index=1), WIDTH)


def main() -> None:
    args, feed, rule = sys.argv[1:], None, None
    while args and args[0] in ("--feed", "--no-rule"):
        if args[0] == "--no-rule":
            rule, args = False, args[1:]
        else:
            feed, args = int(args[1]), args[2:]
    if not args:
        sys.exit("usage: btprint [--feed N] [--no-rule] 'text' | -i image.png | todo [json]")
    if args[0] == "todo":
        image = todo_image(" ".join(args[1:]) or sys.stdin.read())
    else:
        image = from_image(args[1]) if args[0] == "-i" else render(" ".join(args).replace("\\n", "\n"))
    print_image(image, feed, rule)


if __name__ == "__main__":
    main()
