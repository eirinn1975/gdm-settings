'''
Prepare login screen background images.

Effects that a GNOME Shell extension would apply live (blur, brightness,
gradients) are rendered into an image file once, when settings are applied,
so that the login screen only has to display a plain image.
'''

import gi
gi.require_version('GdkPixbuf', '2.0')
gi.require_version('Gdk', '4.0')
from gi.repository import GdkPixbuf, Gdk, GLib

# Size of generated images. 'cover' scaling adapts them to any screen.
GENERATED_WIDTH = 1920
GENERATED_HEIGHT = 1080

# Larger images are scaled down before effects are applied: the result is
# blurred or darkened anyway, and a smaller file loads faster at login.
MAX_PROCESSED_SIZE = 3840


def parse_color(color: str) -> tuple[int, int, int]:
    '''Parse a CSS color into 8-bit (red, green, blue)'''

    rgba = Gdk.RGBA()
    if not rgba.parse(color):
        raise ValueError(f'Invalid color: {color!r}')
    return tuple(round(channel * 255) for channel in (rgba.red, rgba.green, rgba.blue))


def make_gradient(start_color: str, end_color: str, direction: str, output: str) -> None:
    '''
    Write a PNG with a linear gradient from start_color to end_color.
    direction is 'vertical' (top to bottom) or 'horizontal' (left to right).
    '''

    start = parse_color(start_color)
    end = parse_color(end_color)
    width, height = GENERATED_WIDTH, GENERATED_HEIGHT
    steps = height if direction == 'vertical' else width

    def color_at(position: int) -> bytes:
        t = position / (steps - 1)
        return bytes(round(a + (b - a) * t) for a, b in zip(start, end))

    if direction == 'vertical':
        data = b''.join(color_at(y) * width for y in range(height))
    else:
        data = b''.join(color_at(x) for x in range(width)) * height

    pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(data), GdkPixbuf.Colorspace.RGB, False, 8, width, height, width * 3)
    pixbuf.savev(output, 'png', [], [])


def _blur(pixbuf: GdkPixbuf.Pixbuf, radius: int) -> GdkPixbuf.Pixbuf:
    '''
    Approximate a gaussian blur of the given radius by scaling down and back
    up in steps of 2 with smooth interpolation (a scaling pyramid). Single
    large steps leave blocky artifacts.
    '''

    width, height = pixbuf.get_width(), pixbuf.get_height()
    target_factor = max(radius / 2, 1)

    sizes = [(width, height)]
    factor = 1
    while factor * 2 <= target_factor:
        factor *= 2
        sizes.append((max(round(width / factor), 1), max(round(height / factor), 1)))
    if factor < target_factor:
        sizes.append((max(round(width / target_factor), 1), max(round(height / target_factor), 1)))

    for size in sizes[1:]:
        pixbuf = pixbuf.scale_simple(*size, GdkPixbuf.InterpType.BILINEAR)
    for size in reversed(sizes[:-1]):
        pixbuf = pixbuf.scale_simple(*size, GdkPixbuf.InterpType.BILINEAR)

    return pixbuf


def _darken(pixbuf: GdkPixbuf.Pixbuf, brightness: float) -> GdkPixbuf.Pixbuf:
    '''Multiply the image by brightness (0 = black, 1 = unchanged)'''

    width, height = pixbuf.get_width(), pixbuf.get_height()
    result = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, width, height)
    result.fill(0x000000ff)
    pixbuf.composite(result, 0, 0, width, height, 0, 0, 1, 1,
                     GdkPixbuf.InterpType.NEAREST, round(255 * brightness))
    return result


def needs_processing(blur: int, brightness: float) -> bool:
    return blur > 0 or brightness < 1.0


def process_image(image: str, blur: int, brightness: float, output: str) -> None:
    '''Write a blurred and/or darkened copy of image to output (as JPEG)'''

    pixbuf = GdkPixbuf.Pixbuf.new_from_file(image)
    pixbuf = pixbuf.apply_embedded_orientation() or pixbuf

    width, height = pixbuf.get_width(), pixbuf.get_height()
    if max(width, height) > MAX_PROCESSED_SIZE:
        scale = MAX_PROCESSED_SIZE / max(width, height)
        pixbuf = pixbuf.scale_simple(round(width * scale), round(height * scale),
                                     GdkPixbuf.InterpType.HYPER)

    if blur > 0:
        pixbuf = _blur(pixbuf, blur)

    # Also drops the alpha channel, which JPEG doesn't support
    pixbuf = _darken(pixbuf, brightness)

    pixbuf.savev(output, 'jpeg', ['quality'], ['92'])
